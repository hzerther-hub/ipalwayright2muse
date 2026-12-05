"""极简 Chrome DevTools Protocol 客户端（仅依赖 websocket-client / requests）。

这两个依赖是**可选的**：面板本身零第三方依赖，只有「登录取 cookie」与
「浏览器出口实测」这两个功能用得到它们。缺了就明确报缺哪个，而不是让
整个面板起不来。
"""
from __future__ import annotations

import json
import time

import threading

try:
    import requests
except ImportError:  # optional - only the login/browser features need it
    requests = None

try:
    import websocket
except ImportError:  # optional
    websocket = None


def _missing(package, pip_name=None):
    return RuntimeError(
        "缺少可选依赖 %s——面板的登录与浏览器实测功能用不了，"
        "其余功能不受影响。装它：pip install %s"
        % (package, pip_name or package))


class CDPError(RuntimeError):
    pass


class CDP:
    def __init__(self, ws_url: str, timeout: float = 90.0, max_size: int = 256 << 20):
        if websocket is None:
            raise _missing("websocket-client")
        self.ws = websocket.create_connection(ws_url, timeout=timeout, max_size=max_size)
        self.timeout = timeout
        self._id = 0
        self._lock = threading.Lock()

    def send(self, method: str, params: dict | None = None, timeout: float | None = None):
        with self._lock:
            self._id += 1
            mid = self._id
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            deadline = time.time() + (timeout or self.timeout)
            while time.time() < deadline:
                try:
                    msg = json.loads(self.ws.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                except Exception:  # noqa: BLE001
                    continue
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise CDPError(f"{method}: {msg['error']}")
                    return msg
            raise TimeoutError(f"CDP {method} 超时")

    def js(self, expr: str, await_promise: bool = False, timeout: float | None = None):
        r = self.send("Runtime.evaluate",
                      {"expression": expr, "returnByValue": True,
                       "awaitPromise": await_promise}, timeout)
        res = r.get("result", {}).get("result", {})
        if "value" in res:
            return res["value"]
        return r.get("result")

    def pump(self, seconds: float, on_event=None, sock_timeout: float = 2.0):
        """在 seconds 秒内持续读取事件，交给回调处理。"""
        end = time.time() + seconds
        self.ws.settimeout(sock_timeout)
        while time.time() < end:
            try:
                ev = json.loads(self.ws.recv())
            except Exception:  # noqa: BLE001
                continue
            if on_event and "method" in ev:
                on_event(ev)

    def close(self):
        with self._lock:
            try:
                self.ws.close()
            except Exception:  # noqa: BLE001
                pass


def http_json(url: str, timeout: float = 5.0):
    if requests is None:
        raise _missing("requests")
    # requests 默认读 HTTP_PROXY/HTTPS_PROXY 环境变量，而这个项目整个就是
    # 架在本地代理上的——走代理去问 127.0.0.1 的 CDP 端点必然连不上，
    # 登录取 cookie、签到、发帖会一起废掉。跟 upstream.py / api_providers.py
    # 一样，把环境代理关掉。
    session = requests.Session()
    session.trust_env = False
    return session.get(url, timeout=timeout).json()
