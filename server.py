# -*- coding: utf-8 -*-
"""Local static-IP compliance panel - HTTP server.

Stdlib only. Serves the JSON API and the single-file front end on
127.0.0.1:18611. It runs as its own process so it stays reachable even
when muse2api is down (the panel can restart it).

    python local-panel/server.py
"""
from __future__ import annotations

import getpass
import json
import os
import sys
import traceback
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import access  # noqa: E402
import core  # noqa: E402
import guarantee  # noqa: E402
import invite as invite_module  # noqa: E402
import login as muse_login  # noqa: E402
import upstreams  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, "static")
HOST = "127.0.0.1"
PORT = core.PANEL_PORT

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


class Handler(BaseHTTPRequestHandler):
    server_version = "muse2api-local-panel/1.0"
    # 没有这个超时，客户端声明一个 Content-Length 然后什么都不发，
    # 就能把一个工作线程永远占住——ThreadingHTTPServer 的线程是
    # daemon 的，攒多了整个服务就僵在那儿。
    timeout = 30
    # 请求体上限。面板的请求都很小（验证码、开关、节点信息）。
    MAX_BODY = 8 * 1024 * 1024

    # keep the console readable
    def log_message(self, fmt, *args):
        sys.stderr.write("[panel] %s - %s\n" % (self.address_string(), fmt % args))

    # ---------------------------------------------------------------- helpers
    def _read_json(self):
        """Parse the request body as JSON; an empty body is an empty dict."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        if length > self.MAX_BODY:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return {}

    def _cookie(self, name):
        """Read one cookie out of the request header."""
        raw = self.headers.get("Cookie")
        if not raw:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:  # noqa: BLE001 - a malformed header is just "no cookie"
            return ""
        morsel = jar.get(name)
        return morsel.value if morsel else ""

    def _client(self):
        try:
            return self.client_address[0]
        except (AttributeError, IndexError):
            return "-"

    def _send_json(self, payload, status=200, extra_headers=None):
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or []):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _set_cookie(self, name, value, max_age=None):
        parts = ["%s=%s" % (name, value), "Path=/", "HttpOnly", "SameSite=Strict"]
        if max_age is not None:
            parts.append("Max-Age=%d" % max_age)
        return ("Set-Cookie", "; ".join(parts))

    # ---------------------------------------------------------------- gate
    # The panel can read proxy credentials, start/stop services and log into
    # muse.ai on the operator's behalf. "Bound to 127.0.0.1" only stops the
    # network - not the next program on this box, and not the LAN exposure
    # that `start_all.py --host 0.0.0.0` opens up. The access code closes
    # that gap: without it, every /api/* is refused.
    OPEN_API = ("/api/ping", "/api/session", "/api/unlock")

    def _gate_open(self):
        """Is this request allowed through?"""
        if not access.required():
            return True
        token = self._cookie(access.COOKIE_NAME)
        return bool(token) and access.is_unlocked(token)

    def _send_locked(self):
        self._send_json({
            "ok": False,
            "locked": True,
            "error": "需要访问验证码",
        }, status=401)

    def _send_unlocked_json(self, payload):
        """Send JSON that also drops the access cookie."""
        self._send_json(payload, extra_headers=[
            self._set_cookie(access.COOKIE_NAME, "", max_age=0),
        ])

    def _send_file(self, relpath):
        safe = os.path.normpath(relpath).lstrip("\\/").replace("\\", "/")
        if safe in ("", "."):
            safe = "index.html"
        full = os.path.join(STATIC_DIR, safe.replace("/", os.sep))
        if not os.path.isfile(full) or not os.path.abspath(full).startswith(
                os.path.abspath(STATIC_DIR)):
            self._send_json({"error": "not found"}, status=404)
            return
        with open(full, "rb") as fh:
            body = fh.read()
        ctype = CONTENT_TYPES.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---------------------------------------------------------------- routing
    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            # ---- 闸门 ----
            # 先过闸门，再动全局状态：没通过闸门的请求不该有能力
            # 把面板切到别的上游。
            if path.startswith("/api/") and path not in self.OPEN_API:
                if not self._gate_open():
                    self._send_locked()
                    return
            # ?upstream=<id> switches which registered upstream the panel talks to.
            wanted = (query.get("upstream") or [""])[0].strip()
            if wanted:
                core.set_upstream(wanted)
            if path == "/api/ping":
                # 探活端点：不给任何数据，只证明进程活着。
                # start_all.py 用它做健康检查——锁着也得能探活。
                self._send_json({"ok": True})
                return
            if path == "/api/session":
                client = self._client()
                unlocked = (not access.required()) or access.is_unlocked(
                    self._cookie(access.COOKIE_NAME))
                self._send_json({
                    "ok": True,
                    "required": access.required(),
                    "unlocked": unlocked,
                    "lock_mode": access.lock_mode(),
                    "attempts_left": access.attempts_left(client),
                    "cooldown_seconds": access.cooldown_left(client),
                })
                return
            if path == "/api/status":
                self._send_json(core.status())
                return
            if path == "/api/layout":
                self._send_json(core.muse_dir_state())
                return
            if path == "/api/invite":
                snap = invite_module.READER.cached()
                if snap is None:
                    snap = invite_module.READER.read()
                self._send_json(snap)
                return
            if path == "/api/quota":
                self._send_json(invite_module.quota_view())
                return
            if path == "/api/upstreams":
                ids = upstreams.ids()
                self._send_json({"upstreams": ids,
                                 "current": core.upstream_id(),
                                 "egress": {uid: upstreams.egress_of(uid) for uid in ids},
                                 "links": {
                                     uid: (upstreams.get(uid) or {}).get("links") or []
                                     for uid in ids
                                 }})
                return
            if path == "/api/exit":
                ip = (query.get("ip") or [""])[0].strip()
                self._send_json(core.exit_overview() if not ip else core.check_ip(ip))
                return
            if path == "/api/muse2api":
                self._send_json(core.muse2api_safety())
                return
            if path == "/api/guarantee":
                self._send_json(guarantee.WATCHDOG.snapshot())
                return
            if path == "/api/login/status":
                reveal = (query.get("reveal") or ["0"])[0] == "1"
                self._send_json(muse_login.MANAGER.status(reveal_cookies=reveal))
                return
            if path == "/api/login/pool":
                reveal = (query.get("reveal") or ["0"])[0] == "1"
                self._send_json({"accounts": muse_login.MANAGER.pool_overview(reveal)})
                return
            if path == "/api/apikey":
                self._send_json(core.api_key_info())
                return
            if path == "/api/catalog":
                self._send_json(core.catalog())
                return
            if path == "/api/hop":
                self._send_json(core.hop())
                return
            if path == "/api/ipdeep":
                self._send_json(core.ipdeep_status())
                return
            if path == "/api/static-proxy":
                self._send_json(core.static_switch_state())
                return
            if path.startswith("/api/"):
                self._send_json({"error": "unknown endpoint"}, status=404)
                return
            self._send_file(path)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._send_json({"error": "%s: %s" % (type(exc).__name__, exc)}, status=500)

    def do_POST(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        path = "/" + "/".join(parts)
        try:
            # ---- 闸门 ----
            if path.startswith("/api/") and path not in self.OPEN_API:
                if not self._gate_open():
                    self._send_locked()
                    return
            # ---- 解锁 / 锁定 ----
            if path == "/api/unlock":
                payload = self._read_json()
                client = self._client()
                wait = access.cooldown_left(client)
                if wait > 0:
                    self._send_json({
                        "ok": False, "locked": True,
                        "error": "错误次数过多，请 %d 秒后再试" % wait,
                        "cooldown_seconds": wait,
                    }, status=429)
                    return
                token = access.unlock(payload.get("code", ""), client)
                if not token:
                    cool = access.cooldown_left(client)
                    left = access.attempts_left(client)
                    message = ("错误次数过多，请 %d 秒后再试" % cool
                               if cool else "验证码不对")
                    self._send_json({
                        "ok": False, "locked": True, "error": message,
                        "attempts_left": left, "cooldown_seconds": cool,
                    }, status=401)
                    return
                self._send_json({"ok": True, "message": "已解锁"},
                                extra_headers=[
                                    self._set_cookie(access.COOKIE_NAME, token,
                                                     max_age=access.SESSION_TTL),
                                ])
                return
            if path == "/api/lock":
                access.lock(self._cookie(access.COOKIE_NAME))
                self._send_unlocked_json({"ok": True, "message": "已锁定"})
                return
            # ---- API Key ----
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "apikey" \
                    and parts[2] == "rotate":
                self._send_json(core.api_key_rotate())
                return
            # ---- 邀请码 ----
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "invite" \
                    and parts[2] == "refresh":
                self._send_json(invite_module.READER.read(force=True))
                return
            # ---- muse.ai 登录 ----
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "login":
                action = parts[2]
                if action == "start":
                    payload = self._read_json()
                    result = muse_login.MANAGER.start(
                        payload.get("email", ""), payload.get("password", ""),
                        payload.get("label", ""))
                elif action == "otp":
                    payload = self._read_json()
                    result = muse_login.MANAGER.submit_otp(
                        payload.get("code", ""), payload.get("session_id", ""))
                elif action == "import":
                    payload = self._read_json()
                    result = muse_login.MANAGER.import_to_pool(
                        payload.get("session_id", ""), payload.get("label", ""))
                else:
                    self._send_json({"ok": False, "message": "unknown action"},
                                    status=400)
                    return
                self._send_json(result)
                return
            # /api/guarantee/check - re-run the verification right now
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "guarantee" \
                    and parts[2] == "check":
                report = guarantee.WATCHDOG.run_now(enforce=True)
                self._send_json(report)
                return
            # ---- IPDEEP 上游凭据（两种粘贴格式）----
            if len(parts) == 2 and parts[0] == "api" and parts[1] == "ipdeep":
                payload = self._read_json()
                text = payload.get("text", "")
                if payload.get("apply"):
                    result = core.apply_ipdeep_proxy(
                        text, restart=bool(payload.get("restart", True)))
                else:
                    result = core.parse_ipdeep_proxy(text)
                if not result.get("ok"):
                    self._send_json(result, status=400)
                    return
                self._send_json(result)
                return
            # /api/static-proxy {on: bool} - muse2api 出口开关：走 IPDEEP
            # 静态住宅链路，还是清空代理直连。
            if len(parts) == 2 and parts[0] == "api" and parts[1] == "static-proxy":
                payload = self._read_json()
                self._send_json(core.set_static_switch(bool(payload.get("on"))))
                return
            # /api/service/{target}/{action}
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "service":
                target, action = parts[2], parts[3]
                known = set(upstreams.ids()) | {"chain"}
                if target not in known:
                    self._send_json({"ok": False,
                                     "message": "unknown target: %s" % target},
                                    status=400)
                    return
                if action == "start":
                    result = core.service_start(target)
                elif action == "stop":
                    result = core.service_stop(target)
                elif action == "restart":
                    result = core.service_restart(target)
                else:
                    self._send_json({"ok": False, "message": "unknown action"}, status=400)
                    return
                result["status"] = core.service_status(target)
                self._send_json(result)
                return
            self._send_json({"error": "unknown endpoint"}, status=404)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._send_json({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)},
                             status=500)


def _startup_gate(argv):
    """硬闸门：``PANEL_LOCK_MODE=startup`` 时，进程启动前必须交出验证码。

    验证码从三个地方来，优先级从高到低：命令行 ``--code <验证码>``、
    环境变量 ``PANEL_ACCESS_CODE_INPUT``、交互式输入。都不对就退出——
    宁可不开面板，也不要开一个谁都能用的面板。
    """
    if access.lock_mode() != "startup":
        return True
    supplied = ""
    if "--code" in argv:
        idx = argv.index("--code")
        if idx + 1 < len(argv):
            supplied = argv[idx + 1]
    if not supplied:
        supplied = os.environ.get("PANEL_ACCESS_CODE_INPUT", "").strip()
    if access.startup_code_ok(supplied):
        return True
    if not supplied and sys.stdin is not None and sys.stdin.isatty():
        try:
            supplied = getpass.getpass("面板访问验证码：")
        except (EOFError, KeyboardInterrupt):
            supplied = ""
    if access.startup_code_ok(supplied):
        return True
    print("访问验证码不对，面板拒绝启动。", file=sys.stderr)
    print("当前验证码：`python access.py --show`（或看 data/access_code.txt）",
          file=sys.stderr)
    print("也可以用 `python server.py --code <验证码>` 直接传入。", file=sys.stderr)
    return False


def main(argv=None):
    argv = list(argv if argv is not None else sys.argv[1:])
    if not _startup_gate(argv):
        return 1
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("local-panel listening on http://%s:%d" % (HOST, PORT), flush=True)
    print("repo: %s" % core.REPO, flush=True)
    if access.required():
        info = access.describe()
        print("访问闸门：开（模式 %s，验证码来源 %s）"
              % (info.get("lock_mode"), info.get("source")), flush=True)
        if info.get("source") == "generated":
            print("验证码：%s" % access.ensure_code().get("plain", ""), flush=True)
            print("（也可以 `python access.py --show` 再看一次）", flush=True)
    # The watchdog re-verifies the egress guarantee on a timer, so the panel
    # keeps the promise even when nobody has the page open.
    guarantee.WATCHDOG.start()
    print("guarantee watchdog started (every %ds)" % guarantee.WATCHDOG.interval,
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye", flush=True)
    finally:
        guarantee.WATCHDOG.stop()
        server.server_close()


if __name__ == "__main__":
    sys.exit(main() or 0)
