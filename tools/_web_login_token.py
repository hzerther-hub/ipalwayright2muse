# -*- coding: utf-8 -*-
"""Fill the ChatGPT account with the access token from the logged-in tab."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import _web_login_capture as cap  # noqa: E402

PATH = os.path.join(cap.REPO, "services", "chatgpt2api", "data", "accounts.json")
page = cap.connect(9342)
url = page.js("location.href") or ""
raw = page.js(
    "fetch('/api/auth/session',{credentials:'include'}).then(r=>r.text())",
    await_promise=True,
    timeout=20,
) or ""
token = ""
try:
    token = str((json.loads(raw) or {}).get("accessToken") or "")
except ValueError:
    token = ""
page.close()

with open(PATH, encoding="utf-8") as handle:
    accounts = json.load(handle)
account = accounts[-1]
account["token"] = token
account["ok"] = bool(token)
tmp = PATH + ".tmp"
with open(tmp, "w", encoding="utf-8") as handle:
    json.dump(accounts, handle, ensure_ascii=False, indent=1)
os.replace(tmp, PATH)
names = sorted((account.get("cookies") or {}))
print("url=%s token=%s token_len=%s cookie_count=%s session=%s" % (
    url, bool(token), len(token), len(names),
    any(n.startswith("__Secure-next-auth.session-token") for n in names)))
