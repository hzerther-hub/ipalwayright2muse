r"""One-shot launcher for the iKuuuVPN -> IPDEEP chain relay.

Writes the chain relay configuration into data/chain.env (or uses the values you
pass in) and starts the relay as a background process.

Usage (PowerShell):
  python tools\start_chain.py --socks-host 1.2.3.4 --socks-port 1080 --socks-user USER --socks-pass PASS

Then point muse2api at the relay:
  - account proxy field : http://127.0.0.1:17891
  - Chrome --proxy-server: http://127.0.0.1:17891
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(ROOT, "data", "chain.env")
LOG_FILE = os.path.join(ROOT, "data", "chain.log")
RELAY_PID = os.path.join(ROOT, "data", "chain.pid")
DEFAULT_LISTEN = "127.0.0.1:17891"
DEFAULT_UPSTREAM = "http://127.0.0.1:7890"


def load_env_file(path):
    values = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                values[key.strip()] = val.strip()
    return values


def save_env_file(path, values):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# Chain relay config for muse2api\n")
        fh.write("# client -> 127.0.0.1:17891 -> iKuuuVPN(7890) -> IPDEEP SOCKS5 -> target\n")
        for key in sorted(values):
            fh.write("%s=%s\n" % (key, values[key]))


def detect_egress(proxy):
    req = urllib.request.Request(
        "http://ip-api.com/json/?fields=query,countryCode,city,as,isp",
        headers={"User-Agent": "muse2api-chain/1.0"},
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )
    with opener.open(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def parse_listen(value):
    """'127.0.0.1:17891' -> ('127.0.0.1', 17891)."""
    host, _, port = (value or DEFAULT_LISTEN).rpartition(":")
    if not host:
        host = "127.0.0.1"
    try:
        return host, int(port)
    except ValueError:
        return host, int(DEFAULT_LISTEN.rsplit(":", 1)[1])


def port_open(host, port, timeout=1.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def pid_alive(pid):
    """True / False / None - None means "could not tell".

    tasklist talks to the Windows process service and is known to hang, so
    it gets a timeout; a timeout is "unknown", not "dead".
    """
    if not pid:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(["tasklist", "/FI", "PID eq %d" % int(pid)],
                                 capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        text = out.stdout.decode("utf-8", "replace")
        for line in text.splitlines():
            parts = line.split()
            # columns: image name, pid, session name, session#, memory
            if len(parts) >= 2 and parts[1].isdigit() \
                    and int(parts[1]) == int(pid):
                return True
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def read_relay_pid():
    """PID from the relay pid file, or None when it is missing or corrupt."""
    try:
        with open(RELAY_PID, "r", encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--socks-host", default=None, help="IPDEEP SOCKS5 host")
    ap.add_argument("--socks-port", default=None, type=int)
    ap.add_argument("--socks-user", default=None)
    ap.add_argument("--socks-pass", default=None)
    ap.add_argument("--listen", default=None)
    ap.add_argument("--upstream", default=None, help="iKuuuVPN HTTP proxy")
    ap.add_argument("--stop", action="store_true")
    args = ap.parse_args()

    stored = load_env_file(ENV_FILE)

    if args.stop:
        if not os.path.exists(RELAY_PID):
            print("no chain relay pid file")
            return 0
        pid = read_relay_pid()
        if pid is None:
            # Truncated or empty pid file: there is nothing to kill, and the
            # file is garbage - clear it so the next start is not confused.
            print("chain relay pid file is unreadable, removing it")
            if os.path.exists(RELAY_PID):
                os.remove(RELAY_PID)
            return 1
        try:
            proc = subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                                  capture_output=True, timeout=30)
            rc = proc.returncode
        except (OSError, subprocess.SubprocessError) as exc:
            rc = -1
            print("taskkill failed:", exc)
        time.sleep(0.8)
        host, port = parse_listen(stored.get("CHAIN_LISTEN"))
        alive = pid_alive(pid)
        listening = port_open(host, port)
        if listening or alive:
            # Not stopped. Keep the pid file: dropping it here would leave a
            # live relay that nothing can stop any more.
            print("stop failed: taskkill rc %d, port %d %s, pid %s %s" % (
                rc, port, "still listening" if listening else "free",
                pid, {True: "still alive", False: "gone"}.get(alive, "state unknown")))
            return 1
        if os.path.exists(RELAY_PID):
            os.remove(RELAY_PID)
        print("stopped chain relay pid", pid)
        return 0

    cfg = {
        "CHAIN_LISTEN": args.listen or stored.get("CHAIN_LISTEN", DEFAULT_LISTEN),
        "CHAIN_HTTP_PROXY": args.upstream or stored.get("CHAIN_HTTP_PROXY", DEFAULT_UPSTREAM),
        "CHAIN_SOCKS_HOST": args.socks_host or stored.get("CHAIN_SOCKS_HOST", ""),
        "CHAIN_SOCKS_PORT": str(args.socks_port or stored.get("CHAIN_SOCKS_PORT", "1080")),
        "CHAIN_SOCKS_USER": args.socks_user or stored.get("CHAIN_SOCKS_USER", ""),
        "CHAIN_SOCKS_PASS": args.socks_pass or stored.get("CHAIN_SOCKS_PASS", ""),
        "CHAIN_LOG": LOG_FILE,
    }
    save_env_file(ENV_FILE, cfg)
    print("config written to", ENV_FILE)

    env = dict(os.environ)
    env.update(cfg)

    logfh = open(LOG_FILE, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "tools", "chain_proxy.py")],
        env=env,
        stdout=logfh,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    # chain_proxy.py can die right at bind() when the port is taken. Only
    # write the pid file - and only claim success - once the child is still
    # alive AND the port is really listening.
    host, port = parse_listen(cfg["CHAIN_LISTEN"])
    deadline = time.time() + 8.0
    listening = False
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        if port_open(host, port):
            listening = True
            break
        time.sleep(0.3)
    if proc.poll() is not None:
        print("chain relay exited immediately (code %s), see %s"
              % (proc.returncode, LOG_FILE))
        return 1
    if not listening:
        # 没起来就别留个半死不活的东西在后台
        try:
            proc.kill()
        except OSError:
            pass
        print("chain relay is not listening on %s, see %s"
              % (cfg["CHAIN_LISTEN"], LOG_FILE))
        return 1
    with open(RELAY_PID, "w", encoding="utf-8") as fh:
        fh.write(str(proc.pid))
    print("chain relay started, pid", proc.pid)
    time.sleep(1)

    listen = cfg["CHAIN_LISTEN"]
    proxy = "http://" + listen
    print("\n--- egress through relay ---")
    try:
        print(json.dumps(detect_egress(proxy), ensure_ascii=False))
    except Exception as exc:
        print("probe failed:", type(exc).__name__, exc)
        print("check", LOG_FILE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
