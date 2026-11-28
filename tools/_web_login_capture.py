# -*- coding: utf-8 -*-
"""Open visible DeepSeek and ChatGPT login windows and save the session.

The person logs in by hand. This script only reads the browser afterwards
and writes the account-pool files. It prints cookie names, never values.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "lib"))

from cdp import CDP, http_json  # noqa: E402

CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
PROFILE_ROOT = os.path.join(os.path.expanduser("~"), "muse2api-profiles", "web-login")
STATUS_PATH = os.path.join(REPO, "services", "web-login-status.json")
WAIT_SECONDS = int(os.environ.get("WEB_LOGIN_WAIT", "420"))

SITES = [
    {
        "id": "deepseek",
        "port": 9341,
        "url": "https://chat.deepseek.com/sign_in",
        "position": "40,40",
        "accounts": os.path.join(REPO, "services", "deepseek2api", "data", "accounts.json"),
        "label": "deepseek-web",
    },
    {
        "id": "chatgpt",
        "port": 9342,
        "url": "https://chatgpt.com/auth/login",
        "position": "620,80",
        "accounts": os.path.join(REPO, "services", "chatgpt2api", "data", "accounts.json"),
        "label": "chatgpt-web",
    },
]


def port_open(port):
    import socket
    sock = socket.socket()
    try:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


def launch(site):
    if port_open(site["port"]):
        print("REUSE %s port %s" % (site["id"], site["port"]), flush=True)
        return None
    profile = os.path.join(PROFILE_ROOT, site["id"])
    os.makedirs(profile, exist_ok=True)
    proc = subprocess.Popen(
        [CHROME,
         "--remote-debugging-port=%d" % site["port"],
         "--user-data-dir=%s" % profile,
         "--no-first-run",
         "--no-default-browser-check",
         "--window-size=1100,820",
         "--window-position=%s" % site["position"],
         site["url"]],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc


def connect(port):
    last = None
    for _ in range(40):
        try:
            tabs = [t for t in http_json("http://127.0.0.1:%d/json/list" % port)
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                    and str(t.get("url") or "").startswith("http")]
            if tabs:
                page = CDP(tabs[0]["webSocketDebuggerUrl"], timeout=20)
                page.send("Network.enable")
                page.send("Runtime.enable")
                return page
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.5)
    raise RuntimeError("CDP 未就绪: %s" % last)


def cookies_of(page):
    message = page.send("Network.getAllCookies")
    return (message.get("result") or {}).get("cookies") or []


def local_keys(page):
    raw = page.js(
        "JSON.stringify(Object.keys(window.localStorage || {}))"
    ) or "[]"
    try:
        return json.loads(raw)
    except ValueError:
        return []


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
    # 未登录时 userToken.value 是 null，ds_session_id 也会存在，不能当成登录。
    ready = len(token) > 20
    names = sorted({c.get("name") for c in cookies if c.get("name")})
    return ready, token, names


def chatgpt_ready(page, cookies):
    names = [c.get("name") for c in cookies]
    has_session = any((n or "").startswith("__Secure-next-auth.session-token") for n in names)
    token = ""
    if has_session:
        raw = page.js(
            "fetch('/api/auth/session',{credentials:'include'}).then(r=>r.text())",
            await_promise=True,
            timeout=20,
        ) or ""
        try:
            token = str((json.loads(raw) or {}).get("accessToken") or "")
        except ValueError:
            token = ""
    return has_session, token, sorted({n for n in names if n})


def cookie_map(cookies, host_part):
    out = {}
    exp = {}
    for cookie in cookies:
        domain = cookie.get("domain") or ""
        if host_part not in domain:
            continue
        name = cookie.get("name")
        if not name:
            continue
        out[name] = cookie.get("value") or ""
        expires = cookie.get("expires") or 0
        try:
            expires = int(expires)
        except (TypeError, ValueError):
            expires = 0
        if expires > 0:
            exp[name] = expires
    return out, exp


def save_account(path, label, cookies, expires, token):
    try:
        with open(path, encoding="utf-8") as handle:
            accounts = json.load(handle)
    except (OSError, ValueError):
        accounts = []
    if not isinstance(accounts, list):
        accounts = []
    now = int(time.time())
    account = {
        "id": uuid.uuid4().hex[:12],
        "label": label,
        "cookies": cookies,
        "token": token or "",
        "cookies_exp": expires,
        "proxy": {},
        "enabled": True,
        "ok": True if token or cookies else None,
        "created_at": now,
        "last_used": None,
        "use_count": 0,
        "note": "网页登录后写入",
    }
    accounts.append(account)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(accounts, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return account["id"]


def write_status(payload):
    os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
    with open(STATUS_PATH, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=1)


def main():
    procs = []
    pages = {}
    for site in SITES:
        procs.append(launch(site))
        pages[site["id"]] = connect(site["port"])
        print("OPENED %s %s" % (site["id"], site["url"]), flush=True)

    saved = {}
    deadline = time.time() + WAIT_SECONDS
    while time.time() < deadline and len(saved) < len(SITES):
        summary = {}
        for site in SITES:
            if site["id"] in saved:
                summary[site["id"]] = "saved"
                continue
            page = pages[site["id"]]
            try:
                jar = cookies_of(page)
            except Exception as exc:  # noqa: BLE001
                summary[site["id"]] = "cdp-error:%s" % type(exc).__name__
                continue
            if site["id"] == "deepseek":
                ready, token, names = deepseek_ready(page, jar)
                host = "deepseek.com"
            else:
                ready, token, names = chatgpt_ready(page, jar)
                host = "chatgpt.com"
            summary[site["id"]] = {
                "ready": ready,
                "cookie_names": names,
                "has_token": bool(token),
            }
            if not ready:
                continue
            cookies, expires = cookie_map(jar, host)
            account_id = save_account(site["accounts"], site["label"], cookies, expires, token)
            saved[site["id"]] = {
                "id": account_id,
                "cookie_names": sorted(cookies),
                "has_token": bool(token),
            }
            print("SAVED %s id=%s cookies=%s token=%s" % (
                site["id"], account_id, ",".join(sorted(cookies)), bool(token)), flush=True)
        write_status({"saved": saved, "pending": summary, "at": int(time.time())})
        if len(saved) < len(SITES):
            time.sleep(3)
    print("DONE saved=%s" % ",".join(sorted(saved)) or "none", flush=True)
    return 0 if len(saved) == len(SITES) else 2


if __name__ == "__main__":
    sys.exit(main())
