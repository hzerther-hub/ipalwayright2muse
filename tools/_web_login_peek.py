# -*- coding: utf-8 -*-
"""Print only shapes of the open login browsers. No secret values."""
import json
import sys

sys.path[:0] = [r"E:\muse\ipalwayright2muse", r"E:\muse\ipalwayright2muse\lib"]
from cdp import CDP, http_json  # noqa: E402

tabs = [t for t in http_json("http://127.0.0.1:9341/json/list") if t.get("type") == "page"]
page = CDP(tabs[0]["webSocketDebuggerUrl"], timeout=15)
page.send("Runtime.enable")
raw = page.js("localStorage.getItem('userToken')") or ""
obj = json.loads(raw)
print("userToken", type(obj).__name__)
if isinstance(obj, dict):
    for key, value in obj.items():
        if isinstance(value, str):
            print(" field", key, "strlen", len(value))
        else:
            print(" field", key, type(value).__name__, value if not isinstance(value, (dict, list)) else "complex")
info = page.js("localStorage.getItem('__appKit_userInfo')") or ""
print("userInfo strlen", len(info))
try:
    parsed = json.loads(info)
    if isinstance(parsed, dict):
        print("userInfo keys", ",".join(parsed.keys()))
        token = parsed.get("token")
        print("userInfo.token strlen", len(token) if isinstance(token, str) else type(token).__name__)
except ValueError:
    print("userInfo not json")
page.close()
