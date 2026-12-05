# -*- coding: utf-8 -*-
"""访问闸门的单元测试。

不联网、不碰真实配置：验证码在本模块内部造，配置用一个假的 ``_CONFIG``
顶上，跑完还原。HTTP 那一层用 ``server.Handler`` 起一个临时实例打。

    python tools/_access_code_test.py
"""
from __future__ import annotations

import http.client
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)


def _setup_console():
    """控制台默认 GBK，输出中文会花。统一改成 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


_setup_console()

import access  # noqa: E402

FAILURES = []


def check(name, cond, detail=""):
    mark = "PASS" if cond else "FAIL"
    print("[%s] %-40s %s" % (mark, name, detail))
    if not cond:
        FAILURES.append(name)


class FakeConfig:
    """把 access._config() 顶掉，测试期间不碰真的 panel.env。"""

    def __init__(self, values):
        self.values = values
        self.saved = None

    def __enter__(self):
        self.saved = access._config
        values = self.values

        def fake():
            return values
        access._config = fake
        access.reset_cache()
        return self

    def __exit__(self, *exc):
        access._config = self.saved
        access.reset_cache()
        return False


# ------------------------------------------------------------------ 纯逻辑
def test_normalisation():
    with FakeConfig({"PANEL_ACCESS_CODE": "  ab-12  "}):
        info = access.ensure_code()
        check("明文配置被识别", info["source"] == "config", info["source"])
        check("大小写无关", access.check("AB-12"))
        check("首尾空格无关", access.check("  ab-12 "))
        check("错的大小写也认", access.check("Ab-12"))
        check("错的码不认", not access.check("ab-13"))
        check("空码不认", not access.check(""))
        check("None 不认", not access.check(None))


def test_hash_config():
    digest = access._sha256(access._norm("Secret-1"))
    with FakeConfig({"PANEL_ACCESS_CODE_SHA256": "sha256:" + digest}):
        info = access.ensure_code()
        check("哈希配置被识别", info["source"] == "config-hash", info["source"])
        check("哈希配置不泄露明文", info["plain"] == "", repr(info["plain"]))
        check("哈希配置能验过", access.check("secret-1"))
        check("哈希配置拒绝别的", not access.check("secret-2"))


def test_required_flag():
    with FakeConfig({"PANEL_ACCESS_CODE": "x", "PANEL_ACCESS_CODE_REQUIRED": "0"}):
        check("闸门可以被显式关掉", not access.required())
        info = access.ensure_code()
        check("关掉时不生成验证码", info["source"] == "disabled", info["source"])
    with FakeConfig({"PANEL_ACCESS_CODE": "x"}):
        check("默认闸门是开的", access.required())


def test_lock_mode():
    with FakeConfig({"PANEL_ACCESS_CODE": "x", "PANEL_LOCK_MODE": "startup"}):
        check("startup 模式认得", access.lock_mode() == "startup")
        check("startup 模式拒绝空码", not access.startup_code_ok(""))
        check("startup 模式接受对的", access.startup_code_ok("x"))
    with FakeConfig({"PANEL_ACCESS_CODE": "x"}):
        check("默认是 runtime 模式", access.lock_mode() == "runtime")
        check("runtime 模式不看码", access.startup_code_ok(""))


def test_sessions():
    with FakeConfig({"PANEL_ACCESS_CODE": "pw"}):
        token = access.unlock("pw", "1.2.3.4")
        check("对的码拿到会话", bool(token))
        check("会话有效", access.is_unlocked(token))
        check("别人的 token 无效", not access.is_unlocked("nope"))
        check("空 token 无效", not access.is_unlocked(""))
        check("锁定后会话失效", access.lock(token))
        check("锁定后 token 作废", not access.is_unlocked(token))


def test_rate_limit():
    with FakeConfig({"PANEL_ACCESS_CODE": "pw"}):
        client = "9.9.9.9"
        access.reset_failures(client)
        check("一开始有 5 次机会", access.attempts_left(client) == 5,
              str(access.attempts_left(client)))
        # 第 5 次错误就该进冷却
        for _ in range(access.MAX_ATTEMPTS):
            access.unlock("bad", client)
        cool = access.cooldown_left(client)
        check("连错 %d 次进冷却" % access.MAX_ATTEMPTS, cool > 0,
              "cooldown=%ss" % cool)
        check("冷却中不能试", access.unlock("pw", client) is None)
        check("冷却中剩余次数为 0", access.attempts_left(client) == 0)
        check("冷却时间可读", access.cooldown_left(client) > 0)
        # 别的客户端不受牵连
        check("别的客户端不受影响", access.attempts_left("8.8.8.8") == 5)
        access.reset_failures(client)
        check("重置后恢复", access.attempts_left(client) == 5)


def test_code_file():
    """生成 → 落盘 → 重启后还是同一个码。

    用临时目录，不碰真实的 data/access_code.txt。
    """
    import shutil
    import tempfile
    tmpdir = tempfile.mkdtemp(prefix="m2a-access-")
    path = os.path.join(tmpdir, "access_code.txt")
    saved = access.CODE_FILE
    access.CODE_FILE = path
    try:
        with FakeConfig({}):
            info = access.ensure_code()
            check("没配置就生成一个", info["source"] == "generated", info["source"])
            code = info["plain"]
            check("生成的码不为空", bool(code))
            check("生成的码已落盘", os.path.exists(path))
            # 模拟重启：清缓存后再读，应该还是同一个
            access.reset_cache()
            again = access.ensure_code()
            check("重启后还是同一个码", again["plain"] == code)
            check("落盘的码能验过", access.check(code))
    finally:
        access.CODE_FILE = saved
        access.reset_cache()
        shutil.rmtree(tmpdir, ignore_errors=True)


# ------------------------------------------------------------------ HTTP 层
class _Server(threading.Thread):
    """在临时端口上起一个真的 Handler。"""

    def __init__(self):
        super().__init__(daemon=True)
        from http.server import ThreadingHTTPServer
        import server as panel_server
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), panel_server.Handler)
        self.port = self.httpd.server_address[1]

    def run(self):
        self.httpd.serve_forever()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _request(port, method, path, payload=None, cookie=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    headers = {}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8", "replace")
    set_cookie = resp.getheader("Set-Cookie") or ""
    conn.close()
    try:
        data = json.loads(raw)
    except ValueError:
        data = {"_raw": raw[:200]}
    return resp.status, data, set_cookie


def test_http_gate():
    with FakeConfig({"PANEL_ACCESS_CODE": "http-pw"}):
        srv = _Server()
        srv.start()
        time.sleep(0.4)
        try:
            status, data, _ = _request(srv.port, "GET", "/api/ping")
            check("探活端点始终放行", status == 200, "status=%s" % status)

            status, data, _ = _request(srv.port, "GET", "/api/session")
            check("session 端点始终放行", status == 200, "status=%s" % status)
            check("session 说要验证码", data.get("required") is True)
            check("session 说还没解锁", data.get("unlocked") is False)

            status, data, _ = _request(srv.port, "GET", "/api/status")
            check("锁着时业务端点 401", status == 401, "status=%s" % status)
            check("401 带 locked 标记", data.get("locked") is True)

            status, data, _ = _request(srv.port, "POST", "/api/apikey/rotate")
            check("锁着时写操作也 401", status == 401, "status=%s" % status)

            status, data, cookie = _request(srv.port, "POST", "/api/unlock",
                                             {"code": "wrong"})
            check("错的码不解锁", status == 401, "status=%s" % status)
            check("错的码不种 cookie", "m2a_access=" not in cookie)

            status, data, cookie = _request(srv.port, "POST", "/api/unlock",
                                             {"code": "http-pw"})
            check("对的码解锁成功", status == 200 and data.get("ok") is True)
            check("解锁后种了 cookie", "m2a_access=" in cookie)
            jar = cookie.split(";")[0]

            status, data, _ = _request(srv.port, "GET", "/api/status",
                                        cookie=jar)
            check("带 cookie 就能用了", status == 200, "status=%s" % status)

            status, data, _ = _request(srv.port, "POST", "/api/lock",
                                        cookie=jar)
            check("锁定端点放行", status == 200, "status=%s" % status)
            status, data, _ = _request(srv.port, "GET", "/api/status",
                                        cookie=jar)
            check("锁定后 cookie 作废", status == 401, "status=%s" % status)
        finally:
            srv.stop()


def main():
    print("access code gate tests\n")
    test_normalisation()
    test_hash_config()
    test_required_flag()
    test_lock_mode()
    test_sessions()
    test_rate_limit()
    test_code_file()
    test_http_gate()
    print("\n%d checks failed" % len(FAILURES))
    for name in FAILURES:
        print("   - %s" % name)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
