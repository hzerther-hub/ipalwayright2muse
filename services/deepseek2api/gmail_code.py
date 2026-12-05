# -*- coding: utf-8 -*-
"""Gmail 验证码助手：用右侧已登录的 Google 会话读验证码邮件并自动填入目标页。

流程：拿 Gemini 标签（Google 登录态）去 Gmail 搜最新验证码邮件 → 提取 6 位码
→ 读完后把该标签恢复回 Gemini → 到目标标签（默认 github.com）填码并提交。
全程是本服务驱动自己的浏览器，软件内闭环。
"""
from __future__ import annotations

import json
import re
import time

READER_FALLBACK = ("mail.google.com", "gemini.google.com", "google.com")
CODE_RE = re.compile(r"\b(\d{6})\b")


def _attach(prefix, timeout=8):
    import os
    import sys
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(os.path.dirname(here))  # 仓库根：services/deepseek2api → 上一级
    for path in (os.path.join(here, "lib"), os.path.join(repo, "lib"), repo):
        if path not in sys.path:
            sys.path.insert(0, path)
    from cdp import CDP, http_json  # noqa: E402
    try:
        tabs = http_json("http://127.0.0.1:9342/json/list", timeout=4)
    except Exception:  # noqa: BLE001
        return None
    for t in tabs:
        if t.get("type") == "page" and prefix in str(t.get("url") or "") and t.get("webSocketDebuggerUrl"):
            try:
                return CDP(t["webSocketDebuggerUrl"], timeout=timeout)
            except Exception:  # noqa: BLE001
                continue
    return None


def _read_code_from_gmail(reader, sender):
    """在 Gmail（已登录）里搜最新验证码邮件，返回 6 位验证码或空串。"""
    query = "from%3A(" + sender.replace("@", "%40") + ")+newer_than%3A1d"
    reader.send("Page.navigate", {"url": "https://mail.google.com/mail/u/0/#search/" + query})
    time.sleep(7)
    texts = reader.js("(document.body.innerText || \"\")") or ""
    codes = CODE_RE.findall(texts)
    if codes:
        return codes[0]
    # 列表摘要里没有就打开最新一封读正文
    reader.js(r"""
(() => {
  const row = document.querySelector('tr.zA');
  if (row) row.dispatchEvent(new MouseEvent('click', {bubbles: true}));
  return 'ok';
})()
""")
    time.sleep(5)
    texts = reader.js("(document.body.innerText || \"\")") or ""
    codes = CODE_RE.findall(texts)
    return codes[0] if codes else ""


def read_code(sender="noreply@github.com"):
    """从 Gmail 读最新验证码。优先专用 Gmail 标签（读完回收件箱），其次 Gemini 标签。"""
    for prefix in READER_FALLBACK:
        reader = _attach(prefix)
        if not reader:
            continue
        is_mail_tab = "mail.google.com" in prefix
        used_gemini = "gemini.google.com" in prefix
        code = ""
        try:
            code = _read_code_from_gmail(reader, sender)
            if code:
                return code
        except Exception:  # noqa: BLE001
            pass
        finally:
            if used_gemini:
                # 用 Gemini 标签当阅读器，读完恢复原页面
                try:
                    reader.send("Page.navigate", {"url": "https://gemini.google.com/app"})
                except Exception:  # noqa: BLE001
                    pass
            reader.close()
        if is_mail_tab and not code:
            break  # 专用 Gmail 标签没读到，不必再去 Gemini 找
    return ""


def _fill_code(page, code):
    js = """
(function(code){
  const selectors = ['#device-verification-code',
                     'input[autocomplete="one-time-code"]',
                     'input[name*="otp" i]',
                     'input[placeholder*="XXX" i]',
                     'input[aria-label*="code" i]',
                     'input[name*="device" i]'];
  let box = null;
  for (const sel of selectors) {
    box = [...document.querySelectorAll(sel)].filter(e => e.offsetParent !== null)[0];
    if (box) break;
  }
  if (!box) {
    box = [...document.querySelectorAll('input[type="text"]')]
      .filter(e => e.offsetParent !== null
                   && ((e.maxLength && e.maxLength <= 8) || /XXX/i.test(e.placeholder || '')))[0];
  }
  if (!box) return 'no-input';
  box.focus();
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
  setter.call(box, '');
  setter.call(box, code);
  box.dispatchEvent(new Event('input', {bubbles: true}));
  box.dispatchEvent(new Event('change', {bubbles: true}));
  return 'filled';
})(%s)
""" % json.dumps(code)
    return page.js(js)


def _click_verify(page):
    return page.js(r"""
(() => {
  const btn = [...document.querySelectorAll('button, [role="button"], input[type="submit"]')]
    .filter(b => b.offsetParent !== null
                 && /verify|验证|提交|submit/i.test((b.innerText || '') + ' ' + (b.value || ''))
                 && !b.disabled)[0];
  if (btn) { btn.click(); return 'verify-clicked'; }
  return 'no-verify-btn';
})()
""")


def read_and_fill(target="github.com", sender="noreply@github.com"):
    """读最新验证码并填入目标标签的验证表单。返回状态 dict。"""
    code = read_code(sender)
    if not code:
        return {"ok": False,
                "message": "Gmail 里没读到新验证码（确认邮件已到，或点页面上的 Re-send 后再按一次）"}
    page = _attach(target)
    if not page:
        return {"ok": False, "message": "右侧没有找到 %s 的标签页" % target}
    try:
        fill = _fill_code(page, code)
        if fill == "no-input":
            return {"ok": False, "message": "目标页面上没找到验证码输入框（确认验证页还在）"}
        time.sleep(0.6)
        verify = _click_verify(page)
        time.sleep(3)
        after = page.js("(document.body.innerText || \"\")") or ""
        ok = not re.search(r"invalid|Incorrect|不正确|无效|expired|过期", after[:3000], re.I)
        return {"ok": ok, "code_masked": code[:2] + "****",
                "message": "已填入验证码并%s（%s / %s）" % (
                    "提交" if verify != "no-verify-btn" else "等待自动提交",
                    fill, verify)}
    finally:
        page.close()
