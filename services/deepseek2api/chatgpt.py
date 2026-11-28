# -*- coding: utf-8 -*-
"""Drive the logged-in ChatGPT window through CDP.

Cloudflare blocks raw HTTP replay. The login window on port 9342 already
has the session, so this adapter types into that page and reads the reply.
Images and audio go in through the hidden file input.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid

import media

PORT = 9342
HOST = "chatgpt.com"
ACCOUNTS = os.path.join(media.WORKSPACE_DATA, "chatgpt-accounts.json")
_LOCK = threading.Lock()


class UpstreamError(media.MediaError):
    pass


def _page():
    import sys
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, repo)
    sys.path.insert(0, os.path.join(repo, "lib"))
    from cdp import CDP, http_json  # noqa: E402

    try:
        tabs = http_json("http://127.0.0.1:%d/json/list" % PORT, timeout=4)
    except Exception as exc:  # noqa: BLE001
        raise UpstreamError(503, "ChatGPT 登录窗口没开，请先点「打开登录窗口」") from exc
    chosen = None
    for tab in tabs:
        url = tab.get("url") or ""
        if tab.get("type") == "page" and HOST in url and tab.get("webSocketDebuggerUrl"):
            chosen = tab
            break
    if not chosen:
        raise UpstreamError(503, "登录窗口里还没有 chatgpt.com 的页面")
    page = CDP(chosen["webSocketDebuggerUrl"], timeout=30)
    page.send("Runtime.enable")
    page.send("DOM.enable")
    href = page.js("location.href") or ""
    if HOST not in href:
        page.send("Page.navigate", {"url": "https://chatgpt.com/"})
        time.sleep(2)
    return page


_SEND_JS = r"""
(function(text){
  const box = document.querySelector('#prompt-textarea')
    || document.querySelector('[contenteditable="true"]')
    || document.querySelector('textarea');
  if (!box) return 'no-box';
  box.focus();
  if (box.tagName === 'TEXTAREA') {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
    setter.call(box, text);
    box.dispatchEvent(new Event('input', {bubbles:true}));
  } else {
    box.innerHTML = '';
    box.innerText = text;
    box.dispatchEvent(new InputEvent('input', {bubbles:true, data:text}));
  }
  const btn = document.querySelector('#composer-submit-button')
    || document.querySelector('button[data-testid="send-button"]')
    || document.querySelector('button[aria-label*="发送"]')
    || document.querySelector('button[aria-label*="Send"]');
  if (btn && !btn.disabled) { btn.click(); return 'clicked'; }
  return 'typed';
})
"""

def _generated_image_js():
    return r"""
      const generated = [...document.querySelectorAll('img')].filter(img => {
        const alt = img.alt || '';
        const src = img.currentSrc || img.src || '';
        if (/已生成图像|Generated image/i.test(alt)) return (img.naturalWidth || 0) > 32;
        if ((img.naturalWidth || 0) < 300) return false;
        if (src.startsWith('blob:')) return true;
        return /oaiusercontent|oaidalle|dalle|estuary|images\.openai/.test(src);
      });
    """


_POLL_JS = r"""
(function(before, prompt){
  const nodes = [...document.querySelectorAll('[data-message-author-role="assistant"], [data-turn="assistant"]')];
  let last = nodes.length ? (nodes[nodes.length - 1].innerText || '') : '';
  if (!last.trim()) {
    const all = ((document.querySelector('main') || document.body).innerText || '');
    const prior = before || '';
    let i = 0;
    const n = Math.min(prior.length, all.length);
    while (i < n && prior[i] === all[i]) i++;
    last = all.slice(i);
    const said = last.split(/ChatGPT said:|ChatGPT 说：|ChatGPT 说:/);
    if (said.length > 1) last = said[said.length - 1];
    else if (prompt && last.indexOf(prompt) >= 0) last = '';
  }
  last = last.replace(/^\s*(ChatGPT said:|ChatGPT 说：|ChatGPT 说:)/i, '')
    .replace(/ChatGPT 可能会出错[\s\S]*/g, '')
    .replace(/ChatGPT can make mistakes[\s\S]*/g, '')
    .replace(/\s*Latest response[\s\S]*/g, '')
    .replace(/\s*Ask ChatGPT[\s\S]*/g, '')
    .trim();
  const streaming = !!(document.querySelector('button[data-testid="stop-button"]')
    || document.querySelector('button[aria-label*="停止"]')
    || document.querySelector('button[aria-label*="Stop"]'));
  %s
  const https = generated.map(img => img.currentSrc || img.src || '')
    .filter(src => /^https?:/.test(src));
  return JSON.stringify({n: nodes.length, text: last, streaming, gen: generated.length, imgs: https});
})
""" % _generated_image_js()

_GRAB_JS = r"""
(async function(){
  %s
  const out = [];
  for (const img of generated) {
    const src = img.currentSrc || img.src || '';
    if (/^https?:/.test(src)) { out.push(src); continue; }
    try {
      const maxW = 1280;
      const scale = Math.min(1, maxW / (img.naturalWidth || maxW));
      const canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round((img.naturalWidth || maxW) * scale));
      canvas.height = Math.max(1, Math.round((img.naturalHeight || maxW) * scale));
      canvas.getContext('2d').drawImage(img, 0, 0, canvas.width, canvas.height);
      out.push(canvas.toDataURL('image/jpeg', 0.85));
    } catch (e) {}
  }
  return JSON.stringify(out);
})()
""" % _generated_image_js()


def _input_accept(page, node_id):
    desc = page.send("DOM.describeNode", {"nodeId": node_id})
    attrs = ((desc.get("result") or {}).get("node") or {}).get("attributes") or []
    paired = dict(zip(attrs[0::2], attrs[1::2]))
    return (paired.get("accept") or "").lower()


def _pick_file_input(page, node_ids, paths):
    """Prefer the upload box that accepts video and other files, not only images."""
    exts = [os.path.splitext(path)[1].lower().lstrip(".") for path in paths]
    chosen = node_ids[-1]
    best = -1
    for node_id in node_ids:
        accept = _input_accept(page, node_id)
        if not accept or "*/*" in accept:
            score = 100
        else:
            score = sum(1 for ext in exts if ext and ext in accept)
        if score > best:
            chosen = node_id
            best = score
    return chosen


def _file_inputs(page):
    doc = page.send("DOM.getDocument")
    root = ((doc.get("result") or {}).get("root") or {}).get("nodeId")
    found = page.send("DOM.querySelectorAll", {"nodeId": root, "selector": "input[type=file]"})
    return (found.get("result") or {}).get("nodeIds") or []


def _node_id_for(page, element_id, paths):
    node_ids = _file_inputs(page)
    if element_id:
        found = page.send("DOM.querySelector", {
            "nodeId": ((page.send("DOM.getDocument").get("result") or {}).get("root") or {}).get("nodeId"),
            "selector": "#%s" % element_id,
        })
        node_id = (found.get("result") or {}).get("nodeId") or 0
        if node_id:
            return node_id
    if not node_ids:
        return 0
    return _pick_file_input(page, node_ids, paths)


def _arm_upload(page, paths):
    """Open the attach menu and use the input that menu item actually clicks."""
    page.js(
        """
        (function(){
          const open = [...document.querySelectorAll('button')].some(el => {
            const t = (el.innerText || '').trim();
            return t.startsWith('Add photos') || t.startsWith('添加照片') || t.includes('从电脑上传');
          });
          if (open) return;
          const plus = [...document.querySelectorAll('button')].find(el => {
            const label = el.getAttribute('aria-label') || '';
            return label === 'Add files and more' || label.includes('添加文件');
          });
          if (plus) plus.click();
        })()
        """
    )
    time.sleep(0.4)
    raw = page.js(
        """
        (function(){
          const hits = [];
          const orig = HTMLInputElement.prototype.click;
          HTMLInputElement.prototype.click = function(){ hits.push(this.id || ''); };
          try {
            const button = [...document.querySelectorAll('button')].find(el => {
              const t = (el.innerText || '').trim();
              return t.startsWith('Add photos') || t.startsWith('添加照片') || t.includes('从电脑上传');
            });
            if (button) button.click();
          } finally {
            HTMLInputElement.prototype.click = orig;
          }
          const before = document.querySelectorAll('button[aria-label="User attachment"], button[aria-label="用户附件"]').length;
          return JSON.stringify({id: hits[0] || '', before: before});
        })()
        """
    ) or "{}"
    try:
        picked = json.loads(raw)
    except ValueError:
        picked = {}
    return _node_id_for(page, picked.get("id") or "", paths), int(picked.get("before") or 0)


def _attachment_count(page):
    raw = page.js(
        "document.querySelectorAll('button[aria-label=\"User attachment\"], button[aria-label=\"用户附件\"]').length"
    ) or 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _attach(page, files):
    if not files:
        return
    paths = []
    for item in files:
        payload = item.get("data")
        if not payload:
            continue
        ext = (item.get("name") or "file.bin").rsplit(".", 1)[-1]
        handle, path = tempfile.mkstemp(suffix="." + ext)
        os.close(handle)
        with open(path, "wb") as f:
            f.write(payload)
        paths.append(path)
    if not paths:
        return
    node_id, before = _arm_upload(page, paths)
    if not node_id:
        for path in paths:
            try:
                os.remove(path)
            except OSError:
                pass
        raise UpstreamError(502, "ChatGPT 页面上找不到上传框")
    page.send("DOM.setFileInputFiles", {"nodeId": node_id, "files": paths})
    page.send("Input.dispatchKeyEvent", {
        "type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27,
    })
    page.send("Input.dispatchKeyEvent", {
        "type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27,
    })
    deadline = time.time() + 8
    while time.time() < deadline and _attachment_count(page) <= before:
        time.sleep(0.3)
    return paths


def _grab(page):
    """Turn blob images on the page into data URLs the caller can keep."""
    raw = page.js(_GRAB_JS, await_promise=True, timeout=60) or "[]"
    try:
        found = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(found, list):
        return []
    return [url for url in found if isinstance(url, str) and url.startswith(("http://", "https://", "data:image/"))]


THREAD_LIMIT = 16


def _message_count(page):
    raw = page.js("document.querySelectorAll('[data-message-author-role]').length") or 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _new_chat(page):
    """Leave the previous thread. A long page makes the next reply unreadable."""
    page.js(
        """
        (function(){
          const el = [...document.querySelectorAll('a,button')].find(e => {
            const t = (e.innerText || '').trim();
            return t === '新聊天' || t === 'New chat';
          });
          if (el) el.click();
        })()
        """
    )
    deadline = time.time() + 8
    while time.time() < deadline:
        time.sleep(0.3)
        href = page.js("location.href") or ""
        if "chatgpt.com" in href and "/c/" not in href:
            return
    page.send("Page.navigate", {"url": "https://chatgpt.com/"})
    time.sleep(1.5)


def _wants_generated_image(prompt):
    """Only real draw requests. A question that merely mentions 图 is still text."""
    text = (prompt or "").lower()
    marks = (
        "画一张", "画个", "画一幅", "帮我画", "给我画",
        "生成一张", "生成图片", "生一张图", "出图",
        "draw a", "draw an", "generate an image", "generate image",
    )
    return any(mark in text for mark in marks)


def _baseline(page):
    return page.js("((document.querySelector('main')||document.body).innerText||'')") or ""


def _poll(page, before, prompt):
    expr = "(%s)(%s,%s)" % (_POLL_JS, json.dumps(before or ""), json.dumps(prompt or ""))
    return page.js(expr) or "{}"


def chat(prompt, files=None, timeout=180):
    files = files or []
    media.throttle("chatgpt")
    media.mark_use(ACCOUNTS, "chatgpt-web")
    with _LOCK:
        # 页面驱动要求标签可见：让 desk 先切到 ChatGPT，再等输入框可见。
        import web_login
        web_login._mark_open("chatgpt")
        page = _page()
        deadline_vis = time.time() + 5
        while time.time() < deadline_vis:
            if page.js(
                "!![...document.querySelectorAll('#prompt-textarea, [contenteditable=\"true\"]')]"
                ".filter(e => e.offsetParent !== null).length"
            ):
                break
            time.sleep(0.3)
        temps = []
        try:
            if _message_count(page) >= THREAD_LIMIT:
                _new_chat(page)
            baseline = _baseline(page)
            try:
                prev = json.loads(_poll(page, baseline, prompt))
            except ValueError:
                prev = {}
            temps = _attach(page, files) or []
            result = page.js("%s(%s)" % (_SEND_JS, json.dumps(prompt or "")))
            if result == "typed":
                page.send("Input.dispatchKeyEvent", {
                    "type": "rawKeyDown", "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                })
                page.send("Input.dispatchKeyEvent", {
                    "type": "keyUp", "key": "Enter", "code": "Enter",
                    "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                })
            elif result == "no-box":
                raise UpstreamError(502, "ChatGPT 页面上找不到输入框")
            deadline = time.time() + timeout
            sent = ""
            stable = 0
            started = False
            images = []
            prev_gen = int(prev.get("gen") or 0)
            wants_image = _wants_generated_image(prompt)
            while time.time() < deadline:
                time.sleep(0.4)
                raw = _poll(page, baseline, prompt)
                try:
                    state = json.loads(raw)
                except ValueError:
                    continue
                text = state.get("text") or ""
                found = [url for url in (state.get("imgs") or []) if url not in images]
                gen = int(state.get("gen") or 0)
                moved = (
                    state.get("n", 0) > prev.get("n", 0)
                    or text != (prev.get("text") or "")
                    or (wants_image and bool(found))
                    or (wants_image and gen > prev_gen)
                    or (state.get("streaming") and not prev.get("streaming"))
                )
                if not moved and not started:
                    continue
                started = True
                if wants_image and found:
                    images.extend(found)
                    stable = 0
                if text != sent:
                    sent = text
                    stable = 0
                else:
                    stable += 1
                if not (started and not state.get("streaming") and stable >= 3):
                    continue
                if wants_image and gen <= prev_gen:
                    continue
                if wants_image and gen > prev_gen:
                    fresh = _grab(page)[prev_gen:]
                    if fresh:
                        images = fresh
                    else:
                        continue
                if sent or (wants_image and images):
                    break
            if not started and not images:
                raise UpstreamError(504, "ChatGPT 没有开始回复")
            if wants_image and not images:
                images = _grab(page)[prev_gen:]
            return {"text": media.markdown_breaks(sent), "images": images, "videos": []}
        finally:
            page.close()
            for path in temps:
                try:
                    os.remove(path)
                except OSError:
                    pass
