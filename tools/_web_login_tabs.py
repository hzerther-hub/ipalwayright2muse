# -*- coding: utf-8 -*-
"""List open login-browser tabs by URL only."""
import sys

sys.path[:0] = [r"E:\muse\ipalwayright2muse", r"E:\muse\ipalwayright2muse\lib"]
from cdp import http_json  # noqa: E402

for name, port in (("deepseek", 9341), ("chatgpt", 9342)):
    print("PORT", name)
    try:
        tabs = http_json("http://127.0.0.1:%d/json/list" % port)
    except Exception as exc:  # noqa: BLE001
        print("  down", type(exc).__name__)
        continue
    for tab in tabs:
        if tab.get("type") != "page":
            continue
        print(" ", tab.get("url"))
