# -*- coding: utf-8 -*-
"""Drive the logged-in Reddit tab through CDP（页面驱动发帖）。

prompt 约定：
  第一行  r/社区名        （可选，默认发到 r/test 沙盒区）
  第二行  标题            （自动补音乐区合规格式：[流派] 歌名 by Suno AI）
  其余    正文

Reddit 的发帖表单是普通 DOM（textarea[name=title] / textarea[name=text]），
用 React 兼容的原生 setter 填值后点发布按钮。未登录时返回 503 提示先登录。
注意：Reddit 对自动化发帖频率敏感，通道已带节流；新账号请先手动发几帖养号。
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time

import media

PORT = 9342
HOST = "reddit.com"
ACCOUNTS = os.path.join(media.WORKSPACE_DATA, "reddit-accounts.json")
_LOCK = threading.Lock()
DEFAULT_COMMUNITY = "test"


class UpstreamError(media.MediaError):
    pass


def _page(community):
    import sys
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(os.path.dirname(here))  # 仓库根：services/deepseek2api → 上一级
    for path in (os.path.join(here, "lib"), os.path.join(repo, "lib"), repo):
        if path not in sys.path:
            sys.path.insert(0, path)
    from cdp import CDP, http_json  # noqa: E402

    try:
        tabs = http_json("http://127.0.0.1:%d/json/list" % PORT, timeout=4)
    except Exception as exc:  # noqa: BLE001
        raise UpstreamError(503, "Reddit 标签页没开，请先点「打开登录窗口」") from exc
    chosen = None
    for tab in tabs:
        url = tab.get("url") or ""
        if tab.get("type") == "page" and HOST in url and tab.get("webSocketDebuggerUrl"):
            chosen = tab
            break
    if not chosen:
        raise UpstreamError(503, "登录窗口里还没有 reddit.com 的页面")
    page = CDP(chosen["webSocketDebuggerUrl"], timeout=30)
    page.send("Runtime.enable")
    if not _logged_in(page):
        page.close()
        raise UpstreamError(503, "请先在右侧 Reddit 标签登录（未检测到 token_v2）")
    target = "https://www.reddit.com/r/%s/submit" % community
    if "/submit" not in (page.js("location.href") or ""):
        page.send("Page.navigate", {"url": target})
        time.sleep(8)
    # 先点「创建帖子」模式标签，标题框才会出现（默认可能停在别的标签）
    page.js(r"""
(() => {
  const tab = [...document.querySelectorAll('button, [role="button"], div, span')]
    .filter(e => e.getClientRects().length > 0 && (e.innerText || '').trim() === '创建帖子')[0];
  if (tab) { tab.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true})); return 'tab-clicked'; }
  return 'no-tab';
})()
""")
    time.sleep(2)
    return page


def _logged_in(page):
    try:
        r = page.send("Network.getCookies", {"urls": ["https://www.reddit.com/"]})
        page.send("Network.enable")
        return any(c.get("name") == "token_v2" for c in (r.get("result") or {}).get("cookies") or [])
    except Exception:  # noqa: BLE001
        return False


def _parse_prompt(prompt):
    lines = [l for l in (prompt or "").strip().split("\n") if l.strip()]
    community = DEFAULT_COMMUNITY
    if lines and re.match(r"^r/[A-Za-z0-9_]+$", lines[0].strip()):
        community = lines[0].strip()[2:]
        lines = lines[1:]
    if not lines:
        raise UpstreamError(400, "缺少标题内容")
    title = lines[0].strip()
    body = "\n".join(lines[1:]).strip()
    # 音乐区合规格式：[流派] 歌名 by 名字（缺啥补啥）
    if not re.match(r"^\[[^\]]+\]", title):
        title = "[AI Music] " + title
    if not re.search(r"\bby\b", title, re.I):
        title = title + " by Suno AI"
    return community, title, body


_FILL_JS = r"""
(function(title, body){
  const form = document.querySelector('textarea[name="title"]')?.closest('form')
            || document.querySelector('form[action*="submit"]');
  const t = form ? form.querySelector('textarea[name="title"], input[name="title"]')
                 : document.querySelector('textarea[name="title"], input[name="title"]');
  const b = form ? form.querySelector('textarea[name="text"], textarea[name="body"]')
                 : document.querySelector('textarea[name="text"], textarea[name="body"]');
  if (!t || !b) return 'no-fields';
  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
  setter.call(t, title);
  t.dispatchEvent(new Event('input', {bubbles: true}));
  setter.call(b, body);
  b.dispatchEvent(new Event('input', {bubbles: true}));
  const btn = form ? [...form.querySelectorAll('button')]
                       .find(x => /^(发布|Post|创建|Create|提交|Submit)$/i.test((x.innerText || '').trim()))
                 : null;
  if (btn) { btn.click(); return 'clicked'; }
  if (form && form.submit) { form.submit(); return 'form-submit'; }
  return 'no-btn';
})(__TITLE__, __BODY__)
"""


def _js_string(value):
    """JSON 编码后是合法 JS 字符串；顺手把 U+2028/2029 换成转义写法。"""
    return json.dumps(value).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _fill_and_submit(page, title, body):
    """填表脚本用 __TITLE__/__BODY__ 占位，别用单字母（会被模板里的字母顶掉）。"""
    if _FILL_JS.count("__TITLE__") != 1 or _FILL_JS.count("__BODY__") != 1:
        raise UpstreamError(500, "发帖脚本模板与占位符冲突")
    js = _FILL_JS.replace("__TITLE__", _js_string(title)).replace("__BODY__", _js_string(body))
    return page.js(js, await_promise=True) or ""


def post(prompt, timeout=180):
    """发帖。prompt：首行 r/社区（可选），次行标题，其余正文。返回 {"text", "url"}。"""
    community, title, body = _parse_prompt(prompt)
    media.throttle("reddit")
    media.mark_use(ACCOUNTS, "reddit-web")
    with _LOCK:
        page = _page(community)
        try:
            # 等表单字段出现（新页面偶尔只渲染正文，重载一次兜底）
            ready = False
            for _ in range(6):
                r = page.js("(!!document.querySelector('textarea[name=\"title\"]')) + '/' + (!!document.querySelector('textarea[name=\"text\"]'))")
                if r and r.startswith("true/true"):
                    ready = True
                    break
                time.sleep(2)
            if not ready:
                page.send("Page.reload", {"ignoreCache": True})
                time.sleep(8)
            result = _fill_and_submit(page, title, body)
            if result == "no-fields":
                raise UpstreamError(502, "发帖表单字段没找到（页面结构可能变了）")
            deadline = time.time() + 60
            url = ""
            while time.time() < deadline:
                time.sleep(2)
                href = page.js("location.href") or ""
                if "/comments/" in href:
                    url = href.split("?")[0]
                    break
            if not url:
                href = page.js("location.href") or ""
                raise UpstreamError(504, "发帖后未跳转到帖子页：%s" % href[:80])
            return {"text": "已发布：" + url, "url": url, "images": [], "videos": []}
        finally:
            page.close()
