# -*- coding: utf-8 -*-
"""Save the already-open login browsers. Prints ids and names only."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import _web_login_capture as cap  # noqa: E402


def finish(site):
    page = cap.connect(site["port"])
    url = page.js("location.href") or ""
    jar = cap.cookies_of(page)
    if site["id"] == "deepseek":
        ready, token, names = cap.deepseek_ready(page, jar)
        host = "deepseek.com"
    else:
        ready, token, names = cap.chatgpt_ready(page, jar)
        host = "chatgpt.com"
    print("%s url=%s ready=%s token=%s cookies=%s" % (
        site["id"], url, ready, bool(token), len(names)))
    if not ready:
        page.close()
        return 1
    cookies, expires = cap.cookie_map(jar, host)
    account_id = cap.save_account(site["accounts"], site["label"], cookies, expires, token)
    print("SAVED %s id=%s cookie_count=%s token=%s" % (
        site["id"], account_id, len(cookies), bool(token)))
    page.close()
    return 0


if __name__ == "__main__":
    wanted = set(sys.argv[1:] or [site["id"] for site in cap.SITES])
    code = 0
    for site in cap.SITES:
        if site["id"] in wanted:
            code |= finish(site)
    sys.exit(code)
