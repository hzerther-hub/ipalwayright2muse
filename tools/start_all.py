r"""统一启动器 —— 一次拉起链式中继、muse2api、面板与全部 *2api 服务。

这个仓库有好几摊需要同时在跑的东西：链式中继、muse2api、面板本身，
以及 services/ 下的每一个 *2api 服务。以前要么手工开一堆终端，要么点面板
里的按钮——两边都做不到「重启电脑后一键复原」。

这个脚本就是那把一键：

    python tools\start_all.py              # 全部启动（按依赖顺序）
    python tools\start_all.py status       # 谁在跑、谁没跑
    python tools\start_all.py stop         # 全部停止
    python tools\start_all.py restart      # 全部重启
    python tools\start_all.py start deepseek2api panel   # 只起指定的几个
    python tools\start_all.py stop --exclude chain       # 停掉除链子以外的全部

服务清单是**发现**出来的，不是写死的：

  1. ``upstreams.json`` 里登记的上游（面板也在这个文件之外单独处理）
  2. ``services/*/app.py`` —— 每个目录自动算一个服务，端口从 app.py 里的
     ``PORT`` 默认值读出来。加一个服务目录就能被接管，不用改这个脚本
  3. 面板自己（:18611）与链式中继（:17891）

已经在跑的服务不会被重复拉起：端口在监听就跳过。所以这个脚本可以反复执行，
幂等。

端口默认只绑 127.0.0.1。要给局域网别的机器用，加 ``--host 0.0.0.0``。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SERVICES_DIR = os.path.join(REPO, "services")
RUN_DIR = os.path.join(REPO, "data", "run")

PANEL_PORT = 18611
CHAIN_PORT = 17891
DEFAULT_HOST = "127.0.0.1"

# 启动顺序：链子先跑（muse2api 的出口靠它），再 muse2api，再面板，
# 最后是各个 *2api 服务。面板排在 muse2api 后面是有意的——面板启动即开始
# 跑看门狗，muse2api 先在位，第一轮核验才有意义。
ORDER = ["chain", "muse2api", "deepseek2api", "panel"]

# ---------------------------------------------------------------- 颜色输出
def _setup_console():
    """让中文在任何 Windows 控制台里都不乱码。

    控制台默认是 GBK（cp936），而重定向到管道时读文件的工具按 UTF-8 解。
    统一改成 UTF-8 输出，并把控制台代码页切到 65001——两边都对。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleOutputCP(65001)
            kernel32.SetConsoleCP(65001)
        except Exception:  # noqa: BLE001
            pass


_setup_console()

if sys.stdout.isatty() and os.environ.get("NO_COLOR") is None:
    C = {"g": "\033[32m", "r": "\033[31m", "y": "\033[33m",
         "b": "\033[36m", "d": "\033[90m", "x": "\033[0m", "B": "\033[1m"}
else:
    C = {k: "" for k in ("g", "r", "y", "b", "d", "x", "B")}


def say(msg=""):
    print(msg, flush=True)


def ok(msg):
    say("%s[ok]%s %s" % (C["g"], C["x"], msg))


def warn(msg):
    say("%s[!!]%s %s" % (C["y"], C["x"], msg))


def bad(msg):
    say("%s[xx]%s %s" % (C["r"], C["x"], msg))


def info(msg):
    say("%s[--]%s %s" % (C["d"], C["x"], msg))


def head(msg):
    say("")
    say("%s%s%s" % (C["B"], msg, C["x"]))


# ---------------------------------------------------------------- 小工具
def port_listening(port, host="127.0.0.1", timeout=1.0):
    """这个端口有没有人在听。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def http_ok(url, timeout=10.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except (urllib.error.URLError, OSError, ValueError):
        return False


def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % int(pid)],
                             capture_output=True)
        return str(pid) in out.stdout.decode("utf-8", "replace")
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def listening_pid(port):
    """占着这个端口的 PID（netstat，跨平台够用）。"""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    text = out.stdout.decode("utf-8", "replace")
    for line in text.splitlines():
        if "LISTENING" not in line.upper():
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        try:
            if int(parts[1].rsplit(":", 1)[1]) != int(port):
                continue
            return int(parts[-1])
        except (ValueError, IndexError):
            continue
    return None


def pid_file(name):
    return os.path.join(RUN_DIR, "%s.pid" % name)


def log_file(name):
    return os.path.join(RUN_DIR, "%s.log" % name)


def read_pid(name):
    path = pid_file(name)
    try:
        with open(path, encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def write_pid(name, pid):
    os.makedirs(RUN_DIR, exist_ok=True)
    with open(pid_file(name), "w", encoding="utf-8") as fh:
        fh.write(str(pid))


def clear_pid(name):
    try:
        os.remove(pid_file(name))
    except OSError:
        pass


# ---------------------------------------------------------------- 服务清单
def _panel_env_value(key, default=""):
    """读 panel.env（键名大写匹配）。"""
    try:
        with open(os.path.join(REPO, "panel.env"), encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return os.environ.get(key, "").strip() or default


def muse_dir():
    return os.path.abspath(_panel_env_value(
        "MUSE2API_DIR", os.path.join(os.path.dirname(REPO), "muse2api")))


def _port_from_app(path):
    """从 app.py 里读 ``PORT", "18613"`` 这种默认值。"""
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    match = re.search(r'PORT"\s*,\s*"(\d+)"', text)
    return int(match.group(1)) if match else None


def _load_upstreams():
    path = os.path.join(REPO, "upstreams.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _resolve(path, fallback=None):
    """相对路径按「先找同级目录，再找仓库内」的顺序解析。"""
    if not path or str(path).startswith("<"):
        return fallback
    path = os.path.expanduser(str(path))
    if os.path.isabs(path):
        return os.path.normpath(path)
    sibling = os.path.join(os.path.dirname(REPO), path)
    if os.path.exists(sibling):
        return os.path.normpath(sibling)
    return os.path.normpath(os.path.join(REPO, path))


def manifest(host=DEFAULT_HOST):
    """所有该跑的服务。返回 [{name, port, cwd, cmd, health, kind}]。"""
    services = []

    # --- 链式中继：start_chain.py 自己会拉起 chain_proxy.py 并写 chain.pid
    services.append({
        "name": "chain", "port": CHAIN_PORT, "kind": "chain",
        "cwd": REPO, "cmd": [sys.executable, os.path.join(HERE, "start_chain.py")],
        "health": None, "note": "本地 -> 跳板 -> 静态住宅 SOCKS5",
    })

    # --- muse2api：面板管的上游，部署在同级目录
    mdir = muse_dir()
    services.append({
        "name": "muse2api", "port": 18610, "kind": "uvicorn",
        "cwd": mdir,
        "cmd": [sys.executable, "-m", "uvicorn", "app:app",
                "--host", host, "--port", "18610"],
        "health": "/healthz",
        "note": "muse.ai 网页版反代（生图/生视频）",
    })

    # --- 面板自己
    services.append({
        "name": "panel", "port": PANEL_PORT, "kind": "python",
        "cwd": REPO, "cmd": [sys.executable, os.path.join(REPO, "server.py")],
        "health": "/api/status", "note": "静态出口 IP 面板（控制面）",
    })

    # --- services/*/app.py 自动发现
    registered = _load_upstreams()
    seen = {s["name"] for s in services}
    if os.path.isdir(SERVICES_DIR):
        for entry in sorted(os.listdir(SERVICES_DIR)):
            app_py = os.path.join(SERVICES_DIR, entry, "app.py")
            if not os.path.isfile(app_py):
                continue
            name = entry
            spec = registered.get(name)
            if spec:
                # upstreams.json 里登记过 —— 以它为准（cwd 可能指向别处的部署）
                base = (spec.get("base") or "").rstrip("/")
                port = 0
                match = re.search(r":(\d+)$", base)
                if match:
                    port = int(match.group(1))
                if not port:
                    port = _port_from_app(app_py) or 0
                cwd = _resolve(spec.get("cwd"), os.path.join(SERVICES_DIR, entry))
                cmd = spec.get("start")
                if isinstance(cmd, list) and cmd:
                    cmd = list(cmd)
                    if cmd[0] == "python":
                        cmd[0] = sys.executable
                    # 强制按 --host 重写（配置里写死 0.0.0.0 也不往外开）
                    if "--host" in cmd:
                        cmd[cmd.index("--host") + 1] = host
                    else:
                        cmd += ["--host", host]
                else:
                    cmd = [sys.executable, "-m", "uvicorn", "app:app",
                           "--host", host, "--port", str(port)]
                services.append({
                    "name": name, "port": port, "kind": "uvicorn",
                    "cwd": cwd, "cmd": cmd, "health": "/healthz",
                    "note": spec.get("note") or "",
                })
            else:
                port = _port_from_app(app_py) or 0
                if not port:
                    warn("%s 读不出端口，跳过" % name)
                    continue
                services.append({
                    "name": name, "port": port, "kind": "uvicorn",
                    "cwd": os.path.join(SERVICES_DIR, entry),
                    "cmd": [sys.executable, "-m", "uvicorn", "app:app",
                            "--host", host, "--port", str(port)],
                    "health": "/healthz", "note": "未在 upstreams.json 登记，自动发现",
                })
            seen.add(name)

    # --- upstreams.json 里登记了、但 services/ 下没有目录的上游
    for name, spec in registered.items():
        if name in seen or not isinstance(spec, dict):
            continue
        base = (spec.get("base") or "").rstrip("/")
        match = re.search(r":(\d+)$", base)
        if not match:
            continue
        port = int(match.group(1))
        cmd = spec.get("start")
        if not (isinstance(cmd, list) and cmd):
            continue
        cmd = list(cmd)
        if cmd[0] == "python":
            cmd[0] = sys.executable
        if "--host" in cmd:
            cmd[cmd.index("--host") + 1] = host
        else:
            cmd += ["--host", host]
        services.append({
            "name": name, "port": port, "kind": "uvicorn",
            "cwd": _resolve(spec.get("cwd"), REPO), "cmd": cmd,
            "health": "/healthz", "note": spec.get("note") or "",
        })

    # 排序：ORDER 里的在前，其余按名字
    def sort_key(svc):
        name = svc["name"]
        if name in ORDER:
            return (0, ORDER.index(name), name)
        return (1, 0, name)

    services.sort(key=sort_key)
    return services


# ---------------------------------------------------------------- API Key
def ensure_key_env(cwd, key_env, service_name):
    """保证 <cwd>/.env 里有稳定的 API Key。

    ContractMixin.api_key() 找不到 .env 时会**每次启动现生成一个**随机 key
    并写进 data/.generated_key —— 意味着重启一次，客户端手里的 key 就废了。
    这里补一个写进 .env 的固定 key。
    """
    if not key_env:
        return None
    env_path = os.path.join(cwd, ".env")
    if os.path.isfile(env_path):
        try:
            with open(env_path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip().startswith(key_env + "="):
                        return None
        except OSError:
            pass
    import secrets
    value = "m2a_" + secrets.token_hex(24)
    try:
        os.makedirs(cwd, exist_ok=True)
        with open(env_path, "a", encoding="utf-8") as fh:
            fh.write("%s=%s\n" % (key_env, value))
    except OSError as exc:
        warn("%s 写 .env 失败：%s" % (service_name, exc))
        return None
    ok("%s 生成 API Key 并写入 %s" % (service_name, os.path.relpath(env_path, REPO)))
    return value


def key_env_of(cwd):
    """从 app.py 里读 key_env = "XXX_KEY"。"""
    app_py = os.path.join(cwd, "app.py")
    try:
        with open(app_py, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    match = re.search(r'key_env\s*=\s*"([A-Z0-9_]+)"', text)
    return match.group(1) if match else None


# ---------------------------------------------------------------- 启停
def spawn(svc):
    """拉起一个服务，返回 (ok, pid, message)。"""
    name = svc["name"]
    os.makedirs(RUN_DIR, exist_ok=True)

    if svc["kind"] == "chain":
        proc = subprocess.run(svc["cmd"], cwd=svc["cwd"],
                              capture_output=True, timeout=120)
        out = (proc.stdout or b"").decode("utf-8", "replace").strip()
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        time.sleep(1.0)
        if port_listening(svc["port"]):
            pid = None
            try:
                with open(os.path.join(REPO, "data", "chain.pid"), encoding="utf-8") as fh:
                    pid = int(fh.read().strip())
            except (OSError, ValueError):
                pid = None
            if pid:
                write_pid(name, pid)
            return True, pid, out or err or "链式中继已启动"
        return False, None, (err or out or "链式中继没起来，看 data/chain.log")

    cwd = svc["cwd"]
    if not os.path.isdir(cwd):
        return False, None, "目录不存在：%s" % cwd
    if not os.path.isfile(os.path.join(cwd, "app.py")) \
            and not svc["cmd"][1].endswith("server.py"):
        return False, None, "%s 里没有 app.py" % cwd

    key_env = key_env_of(cwd)
    if key_env:
        ensure_key_env(cwd, key_env, name)

    try:
        log = open(log_file(name), "a", encoding="utf-8", buffering=1)
    except OSError:
        log = subprocess.DEVNULL
    creation = 0
    if os.name == "nt":
        creation = (getattr(subprocess, "DETACHED_PROCESS", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    try:
        proc = subprocess.Popen(svc["cmd"], cwd=cwd, stdout=log,
                                stderr=subprocess.STDOUT,
                                creationflags=creation, close_fds=True)
    except Exception as exc:  # noqa: BLE001
        return False, None, "启动失败：%s" % exc
    write_pid(name, proc.pid)
    return True, proc.pid, "pid %s" % proc.pid


def wait_healthy(svc, timeout=25.0):
    """等健康检查通过。返回 True/False。"""
    deadline = time.time() + timeout
    port = svc["port"]
    while time.time() < deadline:
        if svc["kind"] == "chain":
            if port_listening(port):
                return True
        elif svc["health"]:
            # 面板的 /api/status 要汇总所有上游，天然比 /healthz 慢，
            # 给它更长的单次超时，免得慢就是「不健康」。
            probe_timeout = 45.0 if svc["name"] == "panel" else 8.0
            if http_ok("http://127.0.0.1:%d%s" % (port, svc["health"]),
                       timeout=probe_timeout):
                return True
        elif port_listening(port):
            return True
        time.sleep(0.6)
    return False


def stop_service(svc):
    """停一个服务。"""
    name = svc["name"]
    pid = read_pid(name)
    running_pid = listening_pid(svc["port"])

    if name == "chain":
        if not port_listening(svc["port"]) and not pid:
            return True, "本来就没跑"
        subprocess.run(svc["cmd"] + ["--stop"], cwd=svc["cwd"],
                       capture_output=True, timeout=60)
        time.sleep(1.0)
        if port_listening(svc["port"]):
            # start_chain.py 的 pid 没杀掉，退回按端口杀
            if running_pid:
                kill_pid(running_pid)
                time.sleep(1.0)
        clear_pid(name)
        return (not port_listening(svc["port"])), "已停止"

    targets = []
    if pid and pid_alive(pid):
        targets.append(pid)
    if running_pid and running_pid not in targets:
        targets.append(running_pid)
    if not targets:
        clear_pid(name)
        return True, "本来就没跑"

    for target in targets:
        kill_pid(target)
    time.sleep(1.2)
    clear_pid(name)
    still = port_listening(svc["port"])
    return (not still), ("已停止 pid %s" % ", ".join(str(t) for t in targets)
                         if not still else "杀掉了但端口还在听")


def kill_pid(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"],
                       capture_output=True, timeout=30)
    else:
        try:
            os.kill(int(pid), 15)
        except OSError:
            pass


# ---------------------------------------------------------------- 命令
def cmd_status(services):
    head("服务状态")
    width = max(len(s["name"]) for s in services) + 2
    for svc in services:
        pid = read_pid(svc["name"]) or listening_pid(svc["port"])
        up = port_listening(svc["port"])
        if up:
            state = "%s运行%s" % (C["g"], C["x"])
        else:
            state = "%s停止%s" % (C["d"], C["x"])
        say("  %-*s %-12s 端口 %-6s pid %s" % (
            width, svc["name"], state, svc["port"], pid or "-"))
    say("")
    return 0


def cmd_start(services, only=None, wait=25.0):
    head("启动服务")
    failed = []
    for svc in services:
        name = svc["name"]
        if only and name not in only:
            continue
        if port_listening(svc["port"]):
            pid = listening_pid(svc["port"])
            say("  %-*s %s已在跑%s（端口 %s，pid %s）" % (
                22, name, C["d"], C["x"], svc["port"], pid or "?"))
            continue
        started, pid, msg = spawn(svc)
        if not started:
            bad("%s 启动失败：%s" % (name, msg))
            failed.append(name)
            continue
        if wait_healthy(svc, timeout=wait):
            ok("%s 已启动（端口 %s，pid %s）" % (name, svc["port"], pid))
        else:
            warn("%s 起来了但健康检查没通过（端口 %s，pid %s）" % (
                name, svc["port"], pid))
            tail = tail_log(name)
            if tail:
                say("     日志末尾：")
                for line in tail:
                    say("       %s" % line)
            failed.append(name)

    head("结果")
    running = [s["name"] for s in services
               if port_listening(s["port"]) and (not only or s["name"] in only)]
    say("  运行中：%s" % (", ".join(running) if running else "（无）"))
    if failed:
        bad("  没起来：%s" % ", ".join(failed))
        return 1
    ok("  全部就绪")
    say("")
    say("  面板：http://127.0.0.1:%d" % PANEL_PORT)
    return 0


def cmd_stop(services, only=None):
    head("停止服务")
    for svc in services:
        name = svc["name"]
        if only and name not in only:
            continue
        good, msg = stop_service(svc)
        if good:
            ok("%s %s" % (name, msg))
        else:
            bad("%s %s" % (name, msg))
    return 0


def tail_log(name, lines=8):
    path = log_file(name)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            content = fh.read().splitlines()
    except OSError:
        return []
    return content[-lines:]


def main():
    global DEFAULT_HOST

    ap = argparse.ArgumentParser(
        description="统一启动/停止 面板 + muse2api + 链式中继 + 全部 *2api 服务")
    ap.add_argument("action", nargs="?", default="start",
                    choices=["start", "stop", "restart", "status"])
    ap.add_argument("names", nargs="*", help="只处理这几个服务（默认全部）")
    ap.add_argument("--host", default=DEFAULT_HOST,
                    help="绑定地址（默认 127.0.0.1；0.0.0.0 = 开放给局域网）")
    ap.add_argument("--wait", type=float, default=25.0,
                    help="每个服务的健康检查等待秒数（默认 25）")
    ap.add_argument("--exclude", default="",
                    help="逗号分隔的要跳过的服务名")
    args = ap.parse_args()

    DEFAULT_HOST = args.host

    services = manifest(args.host)
    excluded = {n.strip() for n in args.exclude.split(",") if n.strip()}
    if excluded:
        services = [s for s in services if s["name"] not in excluded]
    only = set(args.names) if args.names else None
    if only:
        known = {s["name"] for s in services}
        unknown = only - known
        if unknown:
            bad("不认识的务：%s" % ", ".join(sorted(unknown)))
            return 2
        services = [s for s in services if s["name"] in only]

    if args.action == "status":
        return cmd_status(services)
    if args.action == "stop":
        return cmd_stop(services, only)
    if args.action == "start":
        return cmd_start(services, only, args.wait)
    if args.action == "restart":
        cmd_stop(services, only)
        say("")
        return cmd_start(services, only, args.wait)
    return 2


if __name__ == "__main__":
    sys.exit(main())
