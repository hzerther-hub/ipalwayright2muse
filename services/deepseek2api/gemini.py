# -*- coding: utf-8 -*-
"""Drive the logged-in Gemini tab through CDP（页面驱动）。

Gemini 网页没有好打的内部接口（请求带大量上下文和签名），照 chatgpt.py 的
方式：往 Quill 输入框打字、Enter 发送、轮询 model-response 的文本。
登录态在 qt-desk 配置里（watcher 持续抓 google.com 的 cookie 入库）。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

import media

PORT = 9342
HOST = "gemini.google.com"
ACCOUNTS = os.path.join(media.WORKSPACE_DATA, "gemini-accounts.json")
_LOCK = threading.Lock()
THREAD_LIMIT = 12


class UpstreamError(media.MediaError):
    pass


def _page():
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
        raise UpstreamError(503, "Gemini 标签页没开，请先点「打开登录窗口」") from exc
    chosen = None
    for tab in tabs:
        url = tab.get("url") or ""
        if tab.get("type") == "page" and HOST in url and tab.get("webSocketDebuggerUrl"):
            chosen = tab
            break
    if not chosen:
        raise UpstreamError(503, "登录窗口里还没有 gemini.google.com 的页面")
    page = CDP(chosen["webSocketDebuggerUrl"], timeout=30)
    page.send("Runtime.enable")
    page.send("DOM.enable")
    href = page.js("location.href") or ""
    if HOST not in href:
        page.send("Page.navigate", {"url": "https://gemini.google.com/app"})
        time.sleep(3)
    if "/login" in (page.js("location.href") or ""):
        raise UpstreamError(503, "Gemini 登录态失效，请在右侧标签里重新登录")
    return page


_SEND_JS = r"""
(function(text){
  const box = [...document.querySelectorAll('.ql-editor[contenteditable="true"]')]
    .filter(e => e.offsetParent !== null && !e.classList.contains('ql-clipboard'))[0]
    || document.querySelector('rich-textarea [contenteditable="true"]');
  if (!box) return 'no-box';
  box.focus();
  // Gemini 开了 Trusted Types，不能碰 innerHTML；selectAll+insertText 换内容。
  document.execCommand('selectAll', false, null);
  document.execCommand('insertText', false, text);
  const btn = [...document.querySelectorAll('button')]
    .filter(b => ((b.getAttribute('aria-label') || '')).match(/发送|Send/i) && b.offsetParent !== null
                 && !b.disabled && !b.getAttribute('aria-disabled'))[0];
  if (btn) { btn.click(); return 'clicked'; }
  return 'typed';
})
"""

_ENTER_JS = r"""
(function(){
  const box = [...document.querySelectorAll('.ql-editor[contenteditable="true"]')]
    .filter(e => e.offsetParent !== null && !e.classList.contains('ql-clipboard'))[0];
  if (!box) return 'no-box';
  box.focus();
  for (const type of ['keydown', 'keyup']) {
    box.dispatchEvent(new KeyboardEvent(type, {bubbles: true, cancelable: true,
      key: 'Enter', code: 'Enter', keyCode: 13, which: 13}));
  }
  return 'enter';
})
"""

_POLL_JS = r"""
(function(){
  const replies = [...document.querySelectorAll('model-response, [data-message-id="model"], .model-response-text')];
  const last = replies.length ? replies[replies.length - 1] : null;
  let text = last ? (last.innerText || '') : '';
  text = text.split('\n')
    .filter(line => !/^(复制|分享|朗读|修改|查看其他版本|双击以修改|导出|👍|👎)$/.test(line.trim()))
    .join('\n').trim();
  const streaming = !![...document.querySelectorAll('button, .stop-icon, mat-icon')]
    .find(b => ((b.getAttribute('aria-label') || '')).match(/停止|Stop/i) && b.offsetParent !== null);
  const done = !!(last && last.getAttribute && last.getAttribute('model-state') === 'done');
  return JSON.stringify({n: replies.length, text: text, streaming: streaming || (last && !done),
                         done: done, gen: 0, imgs: []});
})
"""

_NEW_CHAT_URL = "https://gemini.google.com/app"


def _message_count(page):
    raw = page.js("document.querySelectorAll('model-response, [data-message-id=\"model\"]').length") or 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _new_chat(page):
    page.send("Page.navigate", {"url": _NEW_CHAT_URL})
    time.sleep(3)


def chat(prompt, files=None, timeout=240):
    files = files or []
    if files:
        raise UpstreamError(400, "Gemini 网页对话暂不支持附件，先只接文字")
    media.throttle("gemini")
    media.mark_use(ACCOUNTS, "gemini-web")
    with _LOCK:
        # 页面驱动要求标签可见：让 desk 把右侧切到 Gemini，再等编辑器可见。
        import web_login
        web_login._mark_open("gemini")
        page = _page()
        try:
            deadline_vis = time.time() + 5
            while time.time() < deadline_vis:
                if page.js(
                    "!![...document.querySelectorAll('.ql-editor[contenteditable=\"true\"]')]"
                    ".filter(e => e.offsetParent !== null && !e.classList.contains('ql-clipboard')).length"
                ):
                    break
                time.sleep(0.3)
            if _message_count(page) >= THREAD_LIMIT:
                _new_chat(page)
            try:
                prev = json.loads(_poll(page))
            except ValueError:
                prev = {}
            result = page.js("%s(%s)" % (_SEND_JS, json.dumps(prompt or "")))
            if isinstance(result, dict):
                desc = ((result.get("result") or {}).get("result") or {}).get("description") or json.dumps(result, ensure_ascii=False)[:200]
                raise UpstreamError(502, "Gemini 打字脚本出错：%s" % desc)
            if result == "no-box":
                raise UpstreamError(502, "Gemini 页面上找不到输入框")
            editor_after = page.js(
                "((...document.querySelectorAll('.ql-editor[contenteditable=\"true\"]')"
                ".filter(e => e.offsetParent !== null && !e.classList.contains('ql-clipboard')))"
                "[0] || {}).innerText || ''") or ""
            if not str(editor_after).strip():
                raise UpstreamError(502, "Gemini 打字失败（编辑器为空），SEND=%s" % result)
            if result == "typed":
                # 发送按钮没点到时用合成 Enter 兜底（Quill 对 JS 键盘事件有响应，实测通过）
                page.js("(%s)()" % _ENTER_JS)
            deadline = time.time() + timeout
            sent = ""
            stable = 0
            started = False
            prev_state = prev
            while time.time() < deadline:
                time.sleep(0.5)
                try:
                    state = json.loads(_poll(page))
                except ValueError:
                    continue
                prev_state = state
                text = state.get("text") or ""
                moved = (
                    state.get("n", 0) > prev.get("n", 0)
                    or text != (prev.get("text") or "")
                    or (state.get("streaming") and not prev.get("streaming"))
                )
                if not moved and not started:
                    continue
                started = True
                if text != sent:
                    sent = text
                    stable = 0
                else:
                    stable += 1
                if started and sent and (state.get("done") or (not state.get("streaming") and stable >= 5)):
                    break
            if not started:
                raise UpstreamError(504, "Gemini 没有开始回复，最后轮询=%s" % str(prev_state)[:200])
            if not sent.strip():
                raise UpstreamError(502, "Gemini 返回了空内容")
            return {"text": media.markdown_breaks(sent), "images": [], "videos": []}
        finally:
            page.close()


def generate_image(prompt, timeout=240):
    """Gemini 生图（网页免费档，英文提示词最稳）。返回 {"images": [data-url/直链]}。"""
    prompt = str(prompt or "").strip()
    if not prompt:
        raise UpstreamError(400, "缺少画面描述")
    media.throttle("gemini")
    media.mark_use(ACCOUNTS, "gemini-web")
    with _LOCK:
        page = _page()
        try:
            if _message_count(page) >= THREAD_LIMIT:
                _new_chat(page)
            result = page.js("%s(%s)" % (_SEND_JS, json.dumps(prompt)))
            if result == 'typed':
                page.js(_ENTER_JS)
            if result == 'no-box':
                raise UpstreamError(502, "Gemini 页面上找不到输入框")
            deadline = time.time() + timeout
            imgs = []
            stable = 0
            started = False
            while time.time() < deadline:
                time.sleep(2)
                try:
                    st = json.loads(_poll_imgs(page) or '{}')
                except (ValueError, TypeError):
                    continue
                if st.get('imgs'):
                    started = True
                    if st['imgs'] == imgs:
                        stable += 1
                    else:
                        imgs = st['imgs']
                        stable = 0
                    if stable >= 2:
                        break
            if not started and not imgs:
                raise UpstreamError(504, "Gemini 没有开始生成图片（免费账号可能无此能力或提示词被拦）")
            if imgs:
                try:
                    grabbed = json.loads(page.js(_GRAB_JS, await_promise=True, timeout=60) or "[]")
                    if grabbed:
                        imgs = grabbed
                except Exception:  # noqa: BLE001
                    pass
            if not imgs:
                raise UpstreamError(504, "Gemini 没有生成图片")
            return {"text": "", "images": imgs}
        finally:
            page.close()


def _poll(page):
    return page.js("(%s)()" % _POLL_JS) or "{}"


_IMG_POLL_JS = r"""
(function(){
  const reps = [...document.querySelectorAll('model-response')];
  const last = reps.length ? reps[reps.length - 1] : null;
  const imgs = last ? [...last.querySelectorAll('img')]
    .filter(i => (i.naturalWidth || 0) > 200)
    .map(i => (i.currentSrc || i.src || '').slice(0, 200)) : [];
  return JSON.stringify({n: reps.length, imgs: imgs});
})
"""

_GRAB_JS = r"""
(async function(){
  const reps = [...document.querySelectorAll('model-response')];
  const last = reps.length ? reps[reps.length - 1] : null;
  const out = [];
  for (const img of (last ? [...last.querySelectorAll('img')] : [])) {
    const src = img.currentSrc || img.src || '';
    if ((img.naturalWidth || 0) <= 200) continue;
    if (/^https?:/.test(src)) { out.push(src); continue; }
    try {
      const maxW = 1280;
      const scale = Math.min(1, maxW / (img.naturalWidth || maxW));
      const canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round((img.naturalWidth || maxW) * scale));
      canvas.height = Math.max(1, Math.round((img.naturalHeight || maxW) * scale));
      canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
      out.push(canvas.toDataURL('image/jpeg', 0.9));
    } catch (e) {}
  }
  return JSON.stringify(out);
})()
"""


def _poll_imgs(page):
    return page.js("(%s)()" % _IMG_POLL_JS) or "{}"
