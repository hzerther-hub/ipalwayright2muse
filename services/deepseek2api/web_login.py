# -*- coding: utf-8 -*-
"""Open DeepSeek, ChatGPT and LongCat login windows and store the session.

The person logs in by hand in the window this module opens. Afterwards the
watcher reads that window and writes cookies plus token into the account
files. Values are never printed.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
MUSE = os.path.dirname(REPO)
WORKSPACE_DATA = os.path.join(MUSE, "deepseek2api", "data")
# desk 轮询这个文件，把右侧标签切到刚点开的站点（见 desk.py 的 _check_open_mark）。
OPEN_MARK = os.path.join(HERE, "data", "login_open.json")
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "lib"))
# 项目自带 lib/（cdp.py 在这里）——REPO 推算到盘根时兜底
sys.path.insert(0, os.path.join(HERE, "lib"))

from cdp import CDP, http_json  # noqa: E402

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
PROFILE_ROOT = os.path.join(os.path.expanduser("~"), "muse2api-profiles", "web-login")

SITES = [
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "account_label": "deepseek-web",
        "url": "https://chat.deepseek.com/sign_in",
        "host": "deepseek.com",
        "port": 9342,
        "position": "40,40",
        "paths": [
            os.path.join(HERE, "data", "accounts.json"),
            os.path.join(WORKSPACE_DATA, "accounts.json"),
        ],
    },
    {
        "id": "chatgpt",
        "label": "ChatGPT",
        "account_label": "chatgpt-web",
        "url": "https://chatgpt.com/auth/login",
        "host": "chatgpt.com",
        "port": 9342,
        "position": "680,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "chatgpt-accounts.json"),
        ],
    },
    {
        "id": "longcat",
        "label": "LongCat",
        "account_label": "longcat-web",
        "url": ("https://passport.meituan.com/useraccount/login"
                "?service=3909c890&pageTitle=LongCat+AI"
                "&risk_partner=953&risk_app=216&risk_platform=1"
                "&continue=https%3A%2F%2Fpassport.meituan.com%2Fuser%2Fapi%2Fv1%2Flogin%2FsetToken"
                "%3Fcontinue%3Dhttps%253A%252F%252Flongcat.chat%252Fapi%252Fv1%252Fuser-login"
                "%253Fcontinue%253Dhttps%25253A%25252F%25252Flongcat.chat%25252F"),
        "host": "longcat.chat",
        "port": 9342,
        "position": "80,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "longcat-accounts.json"),
        ],
        "extra_hosts": ("meituan.com", "meituan.net", "sankuai.com"),
    },
    {
        "id": "zhipu",
        "label": "智谱清言",
        "account_label": "zhipu-web",
        "url": "https://chatglm.cn/",
        "host": "chatglm.cn",
        "port": 9342,
        "position": "80,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "zhipu-accounts.json"),
        ],
        "ready_cookie": "chatglm_token",
    },
    {
        "id": "doubao",
        "label": "豆包",
        "account_label": "doubao-web",
        "url": "https://www.doubao.com/chat/",
        "host": "doubao.com",
        "port": 9342,
        "position": "80,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "doubao-accounts.json"),
        ],
        "ready_cookie": "sessionid",
    },
    {
        "id": "gemini",
        "label": "Gemini",
        "account_label": "gemini-web",
        "url": "https://gemini.google.com/app",
        "host": "google.com",
        "port": 9342,
        "position": "80,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "gemini-accounts.json"),
        ],
        "ready_cookie": "SAPISID",
    },
    {
        "id": "jimeng",
        "label": "即梦",
        "account_label": "jimeng-web",
        "url": "https://jimeng.jianying.com/ai-tool/home",
        "host": "jianying.com",
        "port": 9342,
        "position": "80,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "jimeng-accounts.json"),
        ],
        "ready_cookie": "sessionid",
    },
    {
        "id": "openmusic",
        "label": "OpenMusic",
        "account_label": "openmusic-web",
        "url": "https://www.openmusic.ai/login",
        "host": "openmusic.ai",
        "port": 9342,
        "position": "80,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "openmusic-accounts.json"),
        ],
        # 会话 cookie：OPENMUSIC_SESSION_ID（ACCESS_TOKEN 匿名访客也可能拿到）
        "ready_cookie": "OPENMUSIC_SESSION_ID",
    },
    {
        "id": "mureka",
        "label": "Mureka",
        "account_label": "mureka-web",
        "url": "https://www.mureka.cn/",
        "host": "mureka.cn",
        "port": 9342,
        "position": "80,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "mureka-accounts.json"),
        ],
        "extra_hosts": ("mureka.ai",),
        # 登录后确认会话 cookie 名再收紧
        "ready_cookie": "",
    },
    {
        "id": "sunoapiorg",
        "label": "SunoAPI.org",
        "account_label": "sunoapiorg-web",
        "url": "https://sunoapi.org/",
        "host": "sunoapi.org",
        "port": 9342,
        "position": "80,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "sunoapiorg-accounts.json"),
        ],
        # 首次登录后确认会话 cookie 名再收紧
        "ready_cookie": "",
    },
    {
        "id": "reddit",
        "label": "Reddit",
        "account_label": "reddit-web",
        "url": "https://www.reddit.com/",
        "host": "reddit.com",
        "port": 9342,
        "position": "80,40",
        "paths": [
            os.path.join(WORKSPACE_DATA, "reddit-accounts.json"),
        ],
        "ready_cookie": "token_v2",
    },
]

_LOCK = threading.Lock()
_SAVED = {}
_ERRORS = {}
_STARTED = False


def _site(site_id):
    for site in SITES:
        if site["id"] == site_id:
            return site
    return None


def port_open(port):
    sock = socket.socket()
    try:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


def launch(site):
    """登录页在桌面窗口右侧的标签里。这里不另开 Chrome。"""
    if port_open(9342):
        return False
    subprocess.Popen(
        [sys.executable, os.path.join(HERE, "desk.py")],
        cwd=HERE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return True


def connect(port, host, extra=()):
    hosts = (host,) + tuple(extra or ())
    last = None
    for _ in range(20):
        try:
            pages = [t for t in http_json("http://127.0.0.1:%d/json/list" % port)
                     if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                     and str(t.get("url") or "").startswith("http")]
            # 管理页和 ChatGPT 在同一个窗口里。不能把管理页当成登录窗口，否则左边会被打开成 ChatGPT。
            pages = [t for t in pages
                     if "127.0.0.1" not in str(t.get("url") or "")
                     and "localhost" not in str(t.get("url") or "")]
            matched = [t for t in pages if any(item in str(t.get("url") or "") for item in hosts)]
            primary = [t for t in matched if host in str(t.get("url") or "")]
            chosen = primary or matched
            if chosen:
                page = CDP(chosen[0]["webSocketDebuggerUrl"], timeout=20)
                page.send("Network.enable")
                page.send("Runtime.enable")
                return page
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.3)
    detail = type(last).__name__ if last else "no-tab"
    raise RuntimeError("登录窗口还没打开（%s）" % detail)


def cookies_of(page, site):
    """只取这个标签对应网站的 cookie，不拿窗口里其它页面的。"""
    hosts = (site["host"],) + tuple(site.get("extra_hosts") or ())
    urls = []
    for host in hosts:
        urls.append("https://%s/" % host)
        urls.append("https://www.%s/" % host)
    try:
        href = page.js("location.href") or ""
    except Exception:  # noqa: BLE001
        href = ""
    if href.startswith("http"):
        urls.append(href.split("#", 1)[0])
    found = {}
    message = page.send("Network.getCookies", {"urls": urls})
    for cookie in (message.get("result") or {}).get("cookies") or []:
        name = cookie.get("name")
        if name:
            found[name] = cookie
    message = page.send("Network.getAllCookies")
    for cookie in (message.get("result") or {}).get("cookies") or []:
        name = cookie.get("name")
        domain = cookie.get("domain") or ""
        if name and name not in found and any(host in domain for host in hosts):
            found[name] = cookie
    return list(found.values())


def local_value(page, key):
    return page.js(
        "(function(){try{return localStorage.getItem(%s)||'';}catch(e){return '';}})()"
        % json.dumps(key)
    ) or ""


def deepseek_ready(page, cookies):
    raw = (local_value(page, "userToken") or "").strip()
    token = ""
    if raw.startswith("{"):
        try:
            value = json.loads(raw).get("value")
        except ValueError:
            value = ""
        if isinstance(value, str):
            token = value.strip()
    elif raw and raw.lower() not in ("null", "none"):
        token = raw
    names = sorted({c.get("name") for c in cookies if c.get("name")})
    return len(token) > 20, token, names


def chatgpt_ready(page, cookies):
    names = [c.get("name") for c in cookies]
    has_session = any((n or "").startswith("__Secure-next-auth.session-token") for n in names)
    token = ""
    if has_session:
        try:
            raw = page.js(
                "fetch('https://chatgpt.com/api/auth/session',{credentials:'include'}).then(r=>r.text())",
                await_promise=True,
                timeout=20,
            ) or ""
            token = str((json.loads(raw) or {}).get("accessToken") or "")
        except Exception:  # noqa: BLE001
            token = ""
    return has_session, token, sorted({n for n in names if n})


_LONGCAT_JS = r"""
(() => {
  const prefer = ["token","accessToken","access_token","userToken","Authorization","passport_token","mt_token"];
  let token = "";
  const take = (v) => { if (!token && typeof v === "string" && v.length > 20) token = v; };
  try {
    for (const k of Object.keys(localStorage)) {
      const v = localStorage.getItem(k) || "";
      if (prefer.indexOf(k) >= 0) take(v);
      if (v && v.charAt(0) === "{") {
        try {
          const o = JSON.parse(v);
          prefer.forEach(key => take(o && o[key]));
          if (o && typeof o.value === "string" && /token/i.test(k)) take(o.value);
        } catch (e) {}
      }
    }
  } catch (e) {}
  return JSON.stringify({href: location.href, token: token});
})()
"""


def longcat_ready(page, cookies):
    href = ""
    token = ""
    try:
        data = json.loads(page.js(_LONGCAT_JS) or "{}")
        href = data.get("href") or ""
        token = data.get("token") or ""
    except Exception:  # noqa: BLE001
        pass
    auth = []
    for cookie in cookies:
        name = cookie.get("name") or ""
        if not re.search(r"token|passport|sso|userId|userid", name, re.I):
            continue
        if re.search(r"lxsdk|uuid|dfp|log", name, re.I):
            continue
        if len(cookie.get("value") or "") > 20:
            auth.append(name)
    on_login = ("passport.meituan.com" in href or "/sign_in" in href or "/signin" in href)
    ready = (not on_login) and (len(token) > 20 or bool(auth))
    names = sorted({c.get("name") for c in cookies if c.get("name")})
    return ready, token if len(token) > 20 else "", names


def generic_ready(site, page, cookies):
    """智谱清言、豆包这类站点：登录态看 localStorage/cookie 里的 token 值。

    站点可配 ready_cookie：没有这个 cookie 就不算登录（豆包给匿名访客也发
    ttwid/msToken 这类长值，光看"有长值"会误判）。
    """
    href = ""
    token = ""
    try:
        data = json.loads(page.js(_LONGCAT_JS) or "{}")
        href = data.get("href") or ""
        token = data.get("token") or ""
    except Exception:  # noqa: BLE001
        pass
    auth = []
    for cookie in cookies:
        name = cookie.get("name") or ""
        if not re.search(r"token|session|auth|sso|passport", name, re.I):
            continue
        if re.search(r"device|uuid|dfp|trace|visitor|csrf|exp", name, re.I):
            continue
        if len(cookie.get("value") or "") > 20:
            auth.append(name)
    need = site.get("ready_cookie")
    has_need = bool(need) and any((c.get("name") or "") == need for c in cookies)
    if need and not has_need:
        ready = False
    else:
        on_login = bool(re.search(r"login|signin|sign_in|passport", href, re.I))
        ready = (not on_login) and (len(token) > 20 or bool(auth) or has_need)
    names = sorted({c.get("name") for c in cookies if c.get("name")})
    return ready, token if len(token) > 20 else "", names


def ready_of(site, page, cookies):
    if site["id"] == "deepseek":
        return deepseek_ready(page, cookies)
    if site["id"] == "chatgpt":
        return chatgpt_ready(page, cookies)
    if site["id"] in ("zhipu", "doubao", "gemini", "jimeng", "openmusic", "mureka", "sunoapiorg", "reddit"):
        return generic_ready(site, page, cookies)
    return longcat_ready(page, cookies)


def cookie_map(cookies, site):
    hosts = (site["host"],) + tuple(site.get("extra_hosts") or ())
    out, exp = {}, {}
    for cookie in cookies:
        domain = cookie.get("domain") or ""
        if not any(host in domain for host in hosts):
            continue
        name = cookie.get("name")
        if not name:
            continue
        out[name] = cookie.get("value") or ""
        try:
            expires = int(cookie.get("expires") or 0)
        except (TypeError, ValueError):
            expires = 0
        if expires > 0:
            exp[name] = expires
    return out, exp


def _load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _write(path, accounts):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(accounts, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def upsert(site, cookies, expires, token):
    account_id = None
    for path in site["paths"]:
        accounts = _load(path)
        now = int(time.time())
        current = next((a for a in accounts if a.get("label") == site["account_label"]), None)
        if current is None:
            current = {
                "id": account_id or uuid.uuid4().hex[:12],
                "label": site["account_label"],
                "enabled": True,
                "created_at": now,
                "last_used": None,
                "use_count": 0,
            }
            accounts.append(current)
        account_id = current.get("id") or account_id
        kept_token = token or current.get("token") or ""
        current.update({
            "cookies": cookies,
            "token": kept_token,
            "cookies_exp": expires,
            "proxy": current.get("proxy") or {},
            "enabled": True,
            "ok": True if kept_token or cookies else None,
            "note": "网页登录后写入",
        })
        _write(path, accounts)
    return account_id


def _brief(site):
    path = site["paths"][0]
    current = next((a for a in _load(path) if a.get("label") == site["account_label"]), None)
    if not current:
        return None
    return {
        "id": current.get("id") or "",
        "has_token": bool(current.get("token")),
        "cookie_count": len(current.get("cookies") or {}),
    }


def capture(site):
    """Read one open login window. Returns a short status dict, never secrets."""
    if not port_open(site["port"]):
        return {"ok": False, "state": "closed"}
    page = connect(site["port"], site["host"], site.get("extra_hosts"))
    try:
        href = page.js("location.href") or ""
        hosts = (site["host"],) + tuple(site.get("extra_hosts") or ())
        if not any(item in href for item in hosts):
            page.send("Page.navigate", {"url": site["url"]})
            _ERRORS.pop(site["id"], None)
            return {"ok": False, "state": "waiting"}
        jar = cookies_of(page, site)
        ready, token, names = ready_of(site, page, jar)
        if not ready:
            _ERRORS.pop(site["id"], None)
            return {"ok": False, "state": "waiting", "cookie_names": names}
        cookies, expires = cookie_map(jar, site)
        mark = (tuple(sorted(cookies)),
                hashlib.sha256((token or "").encode("utf-8")).hexdigest())
        if _SAVED.get(site["id"]) == mark:
            brief = _brief(site) or {}
            return {"ok": True, "state": "saved", "account_id": brief.get("id", ""),
                    "has_token": bool(token), "cookie_count": len(cookies)}
        account_id = upsert(site, cookies, expires, token)
        _SAVED[site["id"]] = mark
        _ERRORS.pop(site["id"], None)
        return {"ok": True, "state": "saved", "account_id": account_id,
                "has_token": bool(token), "cookie_count": len(cookies)}
    finally:
        page.close()


def _mark_open(site_id):
    """点开站点就写标记，desk 收到后把右侧标签切过去。"""
    try:
        _write(OPEN_MARK, {"id": site_id, "ts": int(time.time() * 1000)})
    except OSError:
        pass


def open_url(url):
    """让 desk 在右侧「Key」标签里打开任意网页（API Key 申请页等）。"""
    try:
        _write(OPEN_MARK, {"id": "__url__", "url": url, "ts": int(time.time() * 1000)})
    except OSError:
        pass


def open_site(site_id):
    site = _site(site_id)
    if not site:
        return {"ok": False, "message": "没有这个站点"}
    _mark_open(site_id)
    try:
        launched = launch(site)
        if launched:
            for _ in range(40):
                if port_open(9342):
                    break
                time.sleep(0.5)
        focus(site)
    except Exception as exc:  # noqa: BLE001
        _ERRORS[site_id] = str(exc)
        return {"ok": False, "message": str(exc)}
    _ERRORS.pop(site_id, None)
    return {"ok": True, "id": site_id, "url": site["url"], "launched": launched,
            "message": "已在右侧标签打开，请在这个窗口里登录"}


def _profile_pids(site):
    marker = os.path.join(PROFILE_ROOT, site["id"]).replace("\\", "/").lower()
    try:
        import psutil
    except ImportError:
        return []
    found = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        name = (proc.info.get("name") or "").lower()
        if "chrome" not in name:
            continue
        cmd = " ".join(proc.info.get("cmdline") or []).replace("\\", "/").lower()
        if marker in cmd:
            found.append(proc.info["pid"])
    return found


def raise_desk():
    """把已经开着的桌面窗口拿到前面。登录页在右侧标签里，不另弹 Chrome。"""
    user32 = ctypes.windll.user32
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]
    hwnds = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if buf.value == "deepseek2api":
            hwnds.append(hwnd)
        return True

    user32.EnumWindows(visit, 0)
    for hwnd in hwnds:
        user32.ShowWindow(hwnd, 9)
        user32.SetWindowPos(hwnd, wintypes.HWND(-1), 20, 20, 1680, 960, 0x0040)
        user32.SetWindowPos(hwnd, wintypes.HWND(-2), 20, 20, 1680, 960, 0x0040)
    return len(hwnds)


def focus(site):
    """把右侧对应标签拿到前面。已经登录就留在当前页。"""
    _mark_open(site["id"])
    page = connect(site["port"], site["host"], site.get("extra_hosts"))
    try:
        href = page.js("location.href") or ""
        on_login = site["url"].split("?", 1)[0] in href
        on_app = site["host"] in href and "passport.meituan.com" not in href
        if not (on_login or (_brief(site) and on_app)):
            page.send("Page.navigate", {"url": site["url"]})
        try:
            # 新版调试协议移除了 Browser.getWindowForTarget。缺了不影响登录，窗口由 raise_desk 拉到前面。
            info = page.send("Browser.getWindowForTarget")
            window_id = (info.get("result") or {}).get("windowId")
            if window_id:
                page.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": {
                    "left": 80, "top": 40, "width": 1200, "height": 860, "windowState": "normal",
                }})
        except Exception:  # noqa: BLE001
            pass
        page.send("Page.bringToFront")
    finally:
        page.close()
    raise_desk()


def open_all():
    for site in SITES:
        try:
            open_site(site["id"])
        except Exception as exc:  # noqa: BLE001
            _ERRORS[site["id"]] = str(exc)
        time.sleep(0.6)


def status():
    rows = []
    for site in SITES:
        window = port_open(site["port"])
        brief = _brief(site)
        if window and not brief:
            state = "waiting"
        elif brief:
            state = "saved"
        else:
            state = "closed"
        rows.append({
            "id": site["id"],
            "label": site["label"],
            "url": site["url"],
            "window_open": window,
            "state": state,
            "has_token": bool(brief and brief["has_token"]),
            "cookie_count": brief["cookie_count"] if brief else 0,
            "account_id": brief["id"] if brief else "",
            "error": _ERRORS.get(site["id"], ""),
        })
    return {"sites": rows}


def watch():
    while True:
        for site in SITES:
            if not port_open(site["port"]):
                continue
            try:
                with _LOCK:
                    capture(site)
            except Exception as exc:  # noqa: BLE001
                _ERRORS[site["id"]] = (str(exc).splitlines() or ["登录窗口读取失败"])[0][:80]
        time.sleep(3)


def start_watcher():
    global _STARTED
    if _STARTED:
        return
    _STARTED = True
    threading.Thread(target=watch, name="web-login", daemon=True).start()
