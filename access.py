# -*- coding: utf-8 -*-
"""访问验证码 —— 面板的准入闸门。

面板不是只读的：它能读代理凭据、启停服务、替人登录 muse.ai。
「只监听 127.0.0.1」挡不住同机上的另一个程序，更挡不住
``tools/start_all.py --host 0.0.0.0`` 把面板开放到局域网。
这一层补的就是这个口子——没有正确验证码，所有 ``/api/*`` 都不给碰。

配置（环境变量优先于 panel.env）::

    PANEL_ACCESS_CODE=...            明文验证码
    PANEL_ACCESS_CODE_SHA256=...     只存 sha256 十六进制（不想让明文落盘）
    PANEL_ACCESS_CODE_REQUIRED=0     关掉闸门（默认是开的）
    PANEL_LOCK_MODE=startup          硬闸门：进程启动时就必须交出验证码

前两个都没配就现生成一个，写进 ``data/access_code.txt``（已 gitignore，
权限按 0600 尽力设置）。生成的那一份是明文，省得运维去翻哈希。

验证码归一化：去空白 + 转大写。两边都用同一套规则，所以大小写和首尾空格
都不影响结果。算哈希时也用归一化后的字符串——``python access.py --hash
"你的码"`` 可以直接拿到正确的哈希。

两种锁定模式：

``runtime``（默认）
    面板照常启动，但所有 API 都锁着；浏览器里先输验证码才能用。
    适合「服务由脚本托管、人在浏览器里操作」的常态。

``startup``
    进程启动时就必须拿到验证码，拿不到直接退出。适合「面板不应该在没有
    验证码的情况下存在于进程表里」的场景。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sys
import threading
import time


import core

# 生成的验证码用的字符集：剔掉 0/O/1/I/l 这些看错的
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

# 一次解锁的有效期（秒）。滑动续期——每次通过校验就重新计时。
SESSION_TTL = 12 * 3600

# 连续错几次开始冷却
MAX_ATTEMPTS = 5
# 首次冷却多少秒；连续再错就翻倍，封顶
BASE_COOLDOWN = 60
MAX_COOLDOWN = 600
# 失败计数的记忆窗口（秒）：超过这个时间没再错，计数归零
FAIL_WINDOW = 900

COOKIE_NAME = "m2a_access"

# 明文代码落盘的地方
CODE_FILE = os.path.join(core.DATA, "access_code.txt")


# ------------------------------------------------------------------ 小工具
def _norm(value):
    """验证码归一化：去空白 + 大写。配置值和用户输入走同一条路。"""
    return str(value or "").strip().upper()


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _as_bool(value, default=True):
    if value is None:
        return default
    value = str(value).strip().lower()
    if not value:
        return default
    return value not in ("0", "false", "no", "off", "none")


def _generate_code():
    """生成一个人能抄下来的验证码。分组是为了少抄错。"""
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    return raw[:4] + "-" + raw[4:]


# ------------------------------------------------------------------ 状态
_lock = threading.Lock()
_state = {"resolved": False, "hash": "", "plain": "", "source": ""}
_sessions = {}        # token -> 过期时间戳
_failures = {}        # client -> {"count", "since", "cooldown_until"}


# ------------------------------------------------------------------ 配置
def _config():
    return getattr(core, "_CONFIG", {}) or {}


def required():
    """闸门是否开着。默认开着——这是安全项，不该靠「没配置」来关。"""
    return _as_bool(_config().get("PANEL_ACCESS_CODE_REQUIRED", "1"), True)


def lock_mode():
    """``startup`` = 启动即闸门；``runtime`` = 运行时锁屏。"""
    mode = str(_config().get("PANEL_LOCK_MODE", "runtime")).strip().lower()
    return mode if mode in ("startup", "runtime") else "runtime"


def _configured_plain():
    return _norm(_config().get("PANEL_ACCESS_CODE", ""))


def _configured_hash():
    raw = str(_config().get("PANEL_ACCESS_CODE_SHA256", "") or "").strip().lower()
    if raw.startswith("sha256:"):
        raw = raw.split(":", 1)[1]
    return raw


def _read_code_file():
    """读 data/access_code.txt。返回 dict 或 None。"""
    try:
        with open(CODE_FILE, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        values[key.strip().lower()] = val.strip()
    if not values.get("sha256"):
        return None
    return values


def _write_code_file(code):
    """把生成的验证码写盘。尽力收紧权限。"""
    os.makedirs(core.DATA, exist_ok=True)
    body = (
        "# 面板访问验证码（自动生成，勿删——删了会换一个新的）\n"
        "code=%s\n"
        "sha256=%s\n"
        "generated_at=%s\n"
    ) % (code, _sha256(_norm(code)), int(time.time()))
    tmp = CODE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(body)
    try:
        os.replace(tmp, CODE_FILE)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        with open(CODE_FILE, "w", encoding="utf-8") as fh:
            fh.write(body)
    try:
        os.chmod(CODE_FILE, 0o600)
    except OSError:
        pass  # Windows 上没这回事，忽略


def ensure_code():
    """确定「当前应该认哪个验证码」。

    返回 dict：``{"hash", "plain", "source"}``。``plain`` 只有在源码是明文
    配置或本机生成文件时才有值——纯哈希配置下拿不到明文，这是故意的。
    """
    with _lock:
        if _state["resolved"]:
            return dict(_state)

        if not required():
            # 闸门关着，不需要验证码，也别往磁盘上写东西
            _state.update(resolved=True, hash="", plain="", source="disabled")
            return dict(_state)

        plain = _configured_plain()
        if plain:
            _state.update(resolved=True, hash=_sha256(plain), plain=plain,
                          source="config")
            return dict(_state)

        digest = _configured_hash()
        if digest:
            _state.update(resolved=True, hash=digest, plain="", source="config-hash")
            return dict(_state)

        stored = _read_code_file()
        if stored:
            _state.update(resolved=True, hash=stored["sha256"],
                          plain=stored.get("code", ""), source="file")
            return dict(_state)

        code = _generate_code()
        try:
            _write_code_file(code)
        except OSError:
            # data/ 写不了（只读目录、权限不够）不该让整个面板 500。
            # 码还在内存里，面板照常上锁——只是重启后要重新生成。
            pass
        _state.update(resolved=True, hash=_sha256(_norm(code)), plain=code,
                      source="generated")
        return dict(_state)


def reset_cache():
    """丢掉缓存的验证码（改完 panel.env 后调用）。"""
    with _lock:
        _state.update(resolved=False, hash="", plain="", source="")


# ------------------------------------------------------------------ 校验
def check(code):
    """验证码对不对。用常数时间比较，避免时序侧信道。"""
    expected = ensure_code().get("hash") or ""
    if not expected:
        # 没有可用验证码 = 不设防（配置坏了也不该把门焊死）
        return True
    if not code:
        return False
    return hmac.compare_digest(_sha256(_norm(code)), expected)


# ------------------------------------------------------------------ 会话
def _now():
    return time.time()


def unlock(code, client=""):
    """校验并建立会话。成功返回 token，失败返回 None。"""
    client = client or "-"
    if cooldown_left(client) > 0:
        return None
    if not check(code):
        register_failure(client)
        return None
    token = secrets.token_urlsafe(32)
    with _lock:
        _sessions[token] = _now() + SESSION_TTL
        _failures.pop(client, None)
    return token


def is_unlocked(token):
    """这个 token 现在还有效吗。有效就顺手续期。"""
    if not token:
        return False
    with _lock:
        expires = _sessions.get(token)
        if expires is None:
            return False
        if expires <= _now():
            _sessions.pop(token, None)
            return False
        _sessions[token] = _now() + SESSION_TTL
        return True


def lock(token):
    """撤销一个会话（用户点「锁定」）。"""
    if not token:
        return False
    with _lock:
        return _sessions.pop(token, None) is not None


def active_sessions():
    with _lock:
        return len([t for t, e in _sessions.items() if e > _now()])


# ------------------------------------------------------------------ 防爆破
def _failure_record(client):
    rec = _failures.get(client)
    now = _now()
    if rec is None:
        rec = {"count": 0, "since": now, "cooldown_until": 0.0}
        _failures[client] = rec
    elif now - rec["since"] > FAIL_WINDOW:
        # 冷却窗口过了，重新计数
        rec["count"] = 0
        rec["since"] = now
        rec["cooldown_until"] = 0.0
    return rec


def cooldown_left(client=""):
    """还要等多少秒才能再试。"""
    client = client or "-"
    with _lock:
        rec = _failure_record(client)
        left = rec["cooldown_until"] - _now()
        return int(left) + 1 if left > 0 else 0


def attempts_left(client=""):
    """还能试几次（冷却中返回 0）。"""
    client = client or "-"
    with _lock:
        rec = _failure_record(client)
        if rec["cooldown_until"] > _now():
            return 0
        return max(0, MAX_ATTEMPTS - rec["count"])


def register_failure(client=""):
    """记一次错误。返回 (剩余次数, 冷却秒数)。"""
    client = client or "-"
    with _lock:
        rec = _failure_record(client)
        rec["count"] += 1
        if rec["count"] >= MAX_ATTEMPTS:
            over = rec["count"] - MAX_ATTEMPTS
            delay = min(BASE_COOLDOWN * (2 ** over), MAX_COOLDOWN)
            rec["cooldown_until"] = _now() + delay
            return 0, int(delay)
        return max(0, MAX_ATTEMPTS - rec["count"]), 0


def reset_failures(client=""):
    with _lock:
        _failures.pop(client or "-", None)


# ------------------------------------------------------------------ 启动闸门
def startup_code_ok(supplied):
    """硬闸门：启动时交上来的码对不对。"""
    if lock_mode() != "startup":
        return True
    return check(supplied)


def describe():
    """给前端/运维看的一份说明（不含明文验证码）。"""
    info = ensure_code()
    return {
        "required": required(),
        "lock_mode": lock_mode(),
        "source": info.get("source", ""),
        "code_file": CODE_FILE if info.get("source") == "generated" else "",
    }


# ------------------------------------------------------------------ 命令行
def _cli(argv):
    """``python access.py --show`` / ``--hash <码>`` —— 运维用的小工具。"""
    if "--hash" in argv:
        idx = argv.index("--hash")
        if idx + 1 >= len(argv):
            print("用法：python access.py --hash <验证码>")
            return 2
        raw = argv[idx + 1]
        print(_sha256(_norm(raw)))
        print("（把上面这行填进 panel.env 的 PANEL_ACCESS_CODE_SHA256）",
              file=sys.stderr)
        return 0

    info = ensure_code()
    if "--show" in argv:
        if info.get("plain"):
            print(info["plain"])
            return 0
        print("当前用的是哈希配置的验证码，明文不可见（这是故意的）。")
        return 0

    print("闸门：%s" % ("开" if required() else "关"))
    print("模式：%s" % lock_mode())
    print("来源：%s" % (info.get("source") or "-"))
    if info.get("source") == "generated":
        print("验证码：%s" % info.get("plain"))
        print("文件：%s" % CODE_FILE)
    print("用法：python access.py --show | --hash <验证码>")
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
