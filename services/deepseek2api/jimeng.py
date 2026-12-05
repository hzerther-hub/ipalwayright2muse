# -*- coding: utf-8 -*-
"""Drive the logged-in 即梦 tab through CDP（页面驱动，Seedream/Seedance 网页版）。

即梦（jimeng.jianying.com）的积分池和豆包完全独立。生图/生视频都走
/ai-tool/generate/?type=image|video 页面：填提示词 textarea.prompt-textarea、
点「创作」、轮询结果图/视频。登录守卫在入口——右侧标签扫码后模型自动可用。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

import media

PORT = 9342
HOST = "jimeng.jianying.com"
ACCOUNTS = os.path.join(media.WORKSPACE_DATA, "jimeng-accounts.json")
_LOCK = threading.Lock()

GEN_URL = "https://jimeng.jianying.com/ai-tool/generate/?type={type}"


class UpstreamError(media.MediaError):
    pass


def _page(kind):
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
        raise UpstreamError(503, "即梦标签页没开，请先点「打开登录窗口」") from exc
    chosen = None
    for tab in tabs:
        url = tab.get("url") or ""
        if tab.get("type") == "page" and HOST in url and tab.get("webSocketDebuggerUrl"):
            chosen = tab
            break
    if not chosen:
        raise UpstreamError(503, "登录窗口里还没有即梦的页面")
    page = CDP(chosen["webSocketDebuggerUrl"], timeout=30)
    page.send("Runtime.enable")
    page.send("DOM.enable")
    page.send("Page.navigate", {"url": GEN_URL.format(type=kind)})
    time.sleep(6)
    return page


def _logged_in(page):
    """登录态看 sessionid cookie（watcher 抓的就是它）。"""
    try:
        r = page.send("Network.getCookies", {"urls": ["https://jimeng.jianying.com/"]})
        return any(c.get("name") == "sessionid" for c in (r.get("result") or {}).get("cookies") or [])
    except Exception:  # noqa: BLE001
        return False


def _close_login_dialog(page):
    page.js(r"""
    (function(){
      document.querySelector('[class*="close"], [aria-label="关闭"], [aria-label="Close"]')
        ?.dispatchEvent(new MouseEvent('click', {bubbles: true}));
      document.body.dispatchEvent(new KeyboardEvent('keydown', {bubbles: true, key: 'Escape', keyCode: 27}));
    })()
    """)
    time.sleep(0.6)


_SEND_JS = r"""
(function(text){
  const box = [...document.querySelectorAll('textarea.prompt-textarea, textarea')]
    .filter(e => e.offsetParent !== null)[0];
  if (!box) return 'no-box';
  box.focus();
  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
  setter.call(box, text);
  box.dispatchEvent(new Event('input', {bubbles: true}));
  const btn = [...document.querySelectorAll('button, [role="button"], div[class*="btn"]')]
    .filter(b => b.offsetParent !== null && /^(创作|生成|立即生成)$/.test((b.innerText || '').trim())
             && !b.disabled && !b.getAttribute('aria-disabled'))[0];
  if (btn) { btn.click(); return 'clicked:' + (btn.innerText || '').trim(); }
  return 'typed';
})
"""

_POLL_JS = r"""
(function(){
  const imgs = [...document.querySelectorAll('img')]
    .filter(i => (i.naturalWidth || 0) > 200 && /sfile|byteimg|douyin|tos|zjcdn/.test(i.currentSrc || i.src || ''))
    .map(i => (i.currentSrc || i.src || '').slice(0, 200));
  const vids = [...document.querySelectorAll('video')]
    .map(v => (v.currentSrc || v.src || (v.querySelector('source') || {}).src || '').slice(0, 250))
    .filter(src => /^https?:/.test(src));
  return JSON.stringify({imgs: [...new Set(imgs)].slice(0, 6), vids: [...new Set(vids)].slice(0, 3)});
})
"""


def _run(kind, prompt, timeout, want):
    """kind: image|video。want: 'imgs'|'vids'。全程自动关登录弹窗。"""
    media.throttle("jimeng")
    media.mark_use(ACCOUNTS, "jimeng-web")
    with _LOCK:
        page = _page(kind)
        try:
            if not _logged_in(page):
                raise UpstreamError(503, "请先登录即梦：右侧「即梦」标签扫码（抖音或手机号）")
            _close_login_dialog(page)
            deadline_vis = time.time() + 5
            while time.time() < deadline_vis:
                if page.js(
                    "!![...document.querySelectorAll('textarea.prompt-textarea, textarea')]"
                    ".filter(e => e.offsetParent !== null).length"
                ):
                    break
                time.sleep(0.3)
            result = page.js("%s(%s)" % (_SEND_JS, json.dumps(prompt or "")))
            if isinstance(result, dict):
                desc = ((result.get("result") or {}).get("result") or {}).get("description") or json.dumps(result, ensure_ascii=False)[:200]
                raise UpstreamError(502, "即梦打字脚本出错：%s" % desc)
            if result == "no-box":
                raise UpstreamError(502, "即梦页面上找不到提示词输入框")
            deadline = time.time() + timeout
            got = []
            stable = 0
            while time.time() < deadline:
                time.sleep(2)
                _close_login_dialog(page)
                try:
                    state = json.loads(poll_state(page))
                except ValueError:
                    continue
                items = state.get(want) or []
                if items == got and items:
                    stable += 1
                else:
                    stable = 0
                if items:
                    got = items
                if items and stable >= 3:
                    break
            if not got:
                raise UpstreamError(504, "即梦没有返回结果（可能额度用完或需要确认），页面文本=%s" %
                                    str(page.js("((document.body.innerText || '').match(/额度.{0,30}|积分.{0,30}/) || [''])[0]") or "")[:120])
            if want == "imgs":
                return {"text": "", "images": got, "videos": []}
            return {"text": "", "images": [], "videos": got}
        finally:
            page.close()


def poll_state(page):
    return page.js("(%s)()" % _POLL_JS) or "{}"


def generate_image(prompt, timeout=300):
    """即梦生图（Seedream 网页版）。返回 {"images": [直链]}。"""
    prompt = str(prompt or "").strip()
    if not prompt:
        raise UpstreamError(400, "缺少画面描述")
    return _run("image", prompt, timeout, "imgs")


def generate_video(prompt, timeout=600):
    """即梦生视频（Seedance 网页版，文生视频）。返回 {"videos": [直链]}。"""
    prompt = str(prompt or "").strip()
    if not prompt:
        raise UpstreamError(400, "缺少视频描述")
    return _run("video", prompt, timeout, "vids")
