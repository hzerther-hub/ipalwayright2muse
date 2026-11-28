# -*- coding: utf-8 -*-
import time
import web_login

site = web_login._site("deepseek")
page = web_login.connect(site["port"], site["host"], site.get("extra_hosts"))
try:
    href = page.js("location.href") or ""
    print("href", href.split("?")[0])
    if "sign_in" not in href:
        page.send("Page.navigate", {"url": site["url"]})
        time.sleep(1.5)
        href = page.js("location.href") or ""
        print("href", href.split("?")[0])
finally:
    page.close()
web_login.raise_os_windows(web_login._profile_pids(site))
