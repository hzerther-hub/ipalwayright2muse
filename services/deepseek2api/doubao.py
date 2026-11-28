# -*- coding: utf-8 -*-
"""Drive the logged-in Doubao tab through CDP（页面驱动，不走内部接口）。

豆包网页的内部接口带设备指纹和一大串客户端状态，直接打不稳；右侧登录标签页
本来就有会话，这里照 chatgpt.py 的方式：往输入框打字、读最后一条回复。
生图/生视频流程里豆包会连环弹确认卡（时长取舍、参数确认、额度确认），
_run 里全程自动点「继续」类选项——调用方要求生成即视为同意消耗额度。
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
HOST = "doubao.com"
ACCOUNTS = os.path.join(media.WORKSPACE_DATA, "doubao-accounts.json")
_LOCK = threading.Lock()
THREAD_LIMIT = 12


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
        raise UpstreamError(503, "豆包登录窗口没开，请先点「打开登录窗口」") from exc
    chosen = None
    for tab in tabs:
        url = tab.get("url") or ""
        if tab.get("type") == "page" and HOST in url and tab.get("webSocketDebuggerUrl"):
            chosen = tab
            break
    if not chosen:
        raise UpstreamError(503, "登录窗口里还没有 doubao.com 的页面")
    page = CDP(chosen["webSocketDebuggerUrl"], timeout=30)
    page.send("Runtime.enable")
    page.send("DOM.enable")
    href = page.js("location.href") or ""
    if HOST not in href:
        page.send("Page.navigate", {"url": "https://www.doubao.com/chat/"})
        time.sleep(2)
    return page


_FOCUS_BOX_JS = r"""
JSON.stringify((() => {
  const el = [...document.querySelectorAll('[contenteditable="true"]')]
    .filter(e => e.offsetParent !== null)[0];
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + 24)};
})())
"""

_SEND_BTN_JS = r"""
(function(){
  const btn = document.querySelector('[data-testid="chat_input_send_button"]')
    || [...document.querySelectorAll('button, [role="button"]')]
      .filter(b => b.offsetParent !== null
                   && ((b.getAttribute('aria-label') || '') + ' ' + (b.dataset.testid || '')).match(/send|发送/i))[0];
  if (btn && !btn.disabled && !btn.getAttribute('aria-disabled')) { btn.click(); return 'clicked'; }
  return 'skip';
})()
"""

# 豆包生成流程的确认有两类：选项卡（改为 5 秒 / 按要求生成 / 各种额度确认）和普通确认按钮。
# 选项卡文案会变，但「暂不生成」这个放弃项永远存在——锚定它，点它前面紧邻的那个
# 可见叶子（就是"继续"项），不依赖具体文案。另配关键词快路径。
_ANSWER_JS = r"""
(function(){
  const all = [...document.querySelectorAll('*')]
    .filter(e => e.children.length === 0 && e.offsetParent !== null && (e.innerText || '').trim());
  // 0) 「正在询问用户」的问题卡：锚定标记，向上找到含 2-8 个选项的最内层容器，
  //    点第一个非放弃类选项（放弃项如「暂不生成/不需要」）。不依赖选项具体文案。
  const askLeaves = all.filter(e => (e.innerText || '').trim() === '正在询问用户' && e.offsetParent !== null);
  const ask = askLeaves.length ? askLeaves[askLeaves.length - 1] : null;
  if (ask) {
    let scope = ask.parentElement;
    for (let i = 0; scope && i < 8; i++) {
      const leaves = [...scope.querySelectorAll('*')]
        .filter(e => e.children.length === 0 && e.offsetParent !== null)
        .map(e => ({el: e, t: (e.innerText || '').trim()}))
        .filter(o => o.t && o.t.length >= 2 && o.t.length <= 40 && o.t !== '正在询问用户'
                     && !/^(暂不|不需要|取消|关闭|跳过|不了|否|自定义)/.test(o.t));
      const uniq = [];
      const seenT = new Set();
      for (const o of leaves) { if (!seenT.has(o.t)) { seenT.add(o.t); uniq.push(o); } }
      if (uniq.length >= 2 && uniq.length <= 8) {
        const pick = uniq[0];
        const target = pick.el.closest('li,[role="button"],button,[class*="option"],[class*="item"],[class*="card"]') || pick.el;
        target.click();
        pick.el.click();
        return 'ask:' + pick.t.slice(0, 20);
      }
      scope = scope.parentElement;
    }
  }
  // 1) 锚定「暂不生成」等放弃项，点它前面紧邻的选项（生图/生视频确认卡）
  const idx = all.findIndex(e => (e.innerText || '').trim() === '暂不生成');
  if (idx >= 0) {
    for (let i = idx - 1; i >= Math.max(0, idx - 6); i--) {
      const t = (all[i].innerText || '').trim();
      if (t && t !== '自定义描述' && t.length <= 40 && !/^(生成|视频|图片|海报)$/.test(t)) {
        const target = all[i].closest('li,[role="button"],button,[class*="option"],[class*="item"],[class*="card"]') || all[i];
        target.click();
        all[i].click();
        return 'card:' + t;
      }
    }
  }
  // 2) proceed 关键词快路径
  const proceed = /^(改为\s*\d+\s*秒|按要求生成|开始生成|继续生成|确认生成|仍要生成|同意并继续|继续)$/;
  const hit = all.filter(e => proceed.test((e.innerText || '').trim()))[0];
  if (hit) {
    const target = hit.closest('li,[role="button"],button,[class*="option"],[class*="item"],[class*="card"]') || hit;
    target.click();
    hit.click();
    return 'card:' + (hit.innerText || '').trim();
  }
  // 3) 普通确认按钮
  const words = /^(确认|确定|同意|知道了|我知道了)$/;
  const btns = [...document.querySelectorAll('button')]
    .filter(b => b.offsetParent !== null && words.test((b.innerText || '').trim()));
  if (btns.length) {
    btns[btns.length - 1].click();
    return 'btn:' + (btns[btns.length - 1].innerText || '').trim();
  }
  return '';
})
"""

_POLL_JS = r"""
(function(){
  const items = [...document.querySelectorAll('[data-message-id]')];
  const replies = items.filter(e => !String(e.className).includes('justify-end'));
  const last = replies.length ? replies[replies.length - 1] : null;
  let text = last ? (last.innerText || '') : '';
  text = text.split('\n')
    .filter(line => !/^(复制|重新生成|分享|点赞|点踩|收藏|朗读|反馈)$/.test(line.trim()))
    .join('\n').trim();
  const streaming = !![...document.querySelectorAll('button, [role="button"], div[aria-label]')]
    .find(b => ((b.getAttribute('aria-label') || '') + ' ' + (b.dataset.testid || '')).match(/stop|停止|终止/i)
               && b.offsetParent !== null);
  const imgs = last ? [...last.querySelectorAll('img')]
    .filter(img => (img.naturalWidth || 0) > 200)
    .map(img => img.currentSrc || img.src || '')
    .filter(src => /^https?:/.test(src)) : [];
  const vids = last ? [...last.querySelectorAll('video')].map(v => ({
    src: v.currentSrc || v.src || '',
    source: (v.querySelector('source') || {}).src || '',
    poster: v.poster || '',
  })).filter(v => v.src || v.source) : [];
  return JSON.stringify({n: items.length, text: text, streaming: streaming,
                         id: last ? (last.getAttribute('data-message-id') || '') : '',
                         gen: imgs.length + vids.length, imgs: imgs, vids: vids});
})
"""

# 兜底抓图：https 直接拿，blob/data 用 canvas 转 data URL（长图压到 1280 宽）。
_CLEAN_REPLY = r"""
(function(){
  const items = [...document.querySelectorAll('[data-message-id]')];
  const replies = items.filter(e => !String(e.className).includes('justify-end'));
  const last = replies.length ? replies[replies.length - 1] : null;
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
      out.push(canvas.toDataURL('image/jpeg', 0.85));
    } catch (e) {}
  }
  return JSON.stringify(out);
})()
"""


def _poll(page):
    return page.js("(%s)()" % _POLL_JS) or "{}"


def _answer(page):
    """看到确认卡就点继续；返回动作描述（空串=没有要点的）。"""
    try:
        return page.js("(%s)()" % _ANSWER_JS) or ""
    except Exception:  # noqa: BLE001
        return ""


def _message_count(page):
    raw = page.js("document.querySelectorAll('[data-message-id]').length") or 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _new_chat(page):
    page.js(
        """
        (function(){
          const el = [...document.querySelectorAll('a,button,div[role="button"],span')]
            .find(e => ['新对话', '新聊天', '开启新对话', 'New chat'].includes((e.innerText || '').trim())
                       || (e.getAttribute('aria-label') || '').match(/新对话|新聊天|New chat/i));
          if (el) el.click();
        })()
        """
    )
    time.sleep(1.5)
    if HOST not in (page.js("location.href") or ""):
        page.send("Page.navigate", {"url": "https://www.doubao.com/chat/"})
        time.sleep(1.5)


def _wants_generated_image(prompt):
    """Only real draw requests. A question that merely mentions 图 is still text."""
    text = (prompt or "").lower()
    marks = (
        "画一张", "画个", "画一幅", "帮我画", "给我画", "画一个",
        "生成一张", "生成图片", "生一张图", "出图",
        "draw a", "draw an", "generate an image", "generate image",
    )
    return any(mark in text for mark in marks)


def _focus_editor(page):
    """真实点击编辑器（信任事件），豆包框架才会接管焦点和输入。"""
    box = page.js(_FOCUS_BOX_JS, await_promise=True)
    try:
        d = json.loads(box or "null")
    except Exception:  # noqa: BLE001
        d = None
    if not d:
        raise UpstreamError(502, "豆包页面上找不到输入框")
    page.send("Input.dispatchMouseEvent", {
        "type": "mousePressed", "x": int(d["x"]), "y": int(d["y"]),
        "button": "left", "clickCount": 1})
    page.send("Input.dispatchMouseEvent", {
        "type": "mouseReleased", "x": int(d["x"]), "y": int(d["y"]),
        "button": "left", "clickCount": 1})
    time.sleep(0.3)
    return d


def _run(prompt, timeout, wants_image=False, expect_video=False):
    """发消息、自动应答确认卡、轮询回复。豆包对话被 _LOCK 串行。"""
    media.throttle("doubao")
    media.mark_use(ACCOUNTS, "doubao-web")
    with _LOCK:
        # 页面驱动要求标签可见：让 desk 先切到豆包，再等编辑器可见。
        import web_login
        web_login._mark_open("doubao")
        page = _page()
        deadline_vis = time.time() + 5
        while time.time() < deadline_vis:
            if page.js(
                "!![...document.querySelectorAll('[contenteditable=\"true\"]')]"
                ".filter(e => e.offsetParent !== null && !e.classList.contains('ql-clipboard')).length"
            ):
                break
            time.sleep(0.3)
        try:
            if _message_count(page) >= THREAD_LIMIT * 2:
                _new_chat(page)
            try:
                prev = json.loads(_poll(page))
            except ValueError:
                prev = {}
            # 信任输入路径：真实点击编辑器（框架接管焦点）→ Ctrl+A 覆盖 →
            # insertText（等效真实键入，豆包新版编辑器才会注册内容）→ Enter 发送。
            # execCommand 打字不进框架状态，点发送会变成空消息。
            _focus_editor(page)
            page.send("Input.dispatchKeyEvent", {
                "type": "keyDown", "modifiers": 2, "key": "a", "code": "KeyA",
                "windowsVirtualKeyCode": 65, "nativeVirtualKeyCode": 65})
            page.send("Input.dispatchKeyEvent", {
                "type": "keyUp", "modifiers": 2, "key": "a", "code": "KeyA",
                "windowsVirtualKeyCode": 65})
            page.send("Input.insertText", {"text": prompt or ""})
            time.sleep(0.4)
            page.send("Input.dispatchKeyEvent", {
                "type": "rawKeyDown", "key": "Enter", "code": "Enter",
                "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
            page.send("Input.dispatchKeyEvent", {
                "type": "keyUp", "key": "Enter", "code": "Enter",
                "windowsVirtualKeyCode": 13})
            time.sleep(1)
            page.js(_SEND_BTN_JS)  # 兜底：再点一次发送按钮
            deadline = time.time() + timeout
            deadline = time.time() + timeout
            sent = ""
            stable = 0
            started = False
            images = []
            videos = []
            prev_id = str(prev.get("id") or "")
            wants = wants_image or _wants_generated_image(prompt)
            while time.time() < deadline:
                time.sleep(0.5)
                action = _answer(page)
                if action and not started:
                    time.sleep(0.8)
                try:
                    state = json.loads(_poll(page))
                except ValueError:
                    continue
                if expect_video and (state.get("vids") or []):
                    videos = [v.get("source") or v.get("src") for v in state["vids"]]
                    videos = [v for v in videos if v]
                    text = state.get("text") or sent
                    if videos:
                        break
                text = state.get("text") or ""
                # 额度耗尽时豆包会以文字告知（如「7 天免费额度已用完，预计 X 恢复」），
                # 直接把这句话当结果返回，不要傻等图片到超时。
                if re.search(r"免费额度.{0,6}用完|额度已用完|额度.{0,4}耗尽|预计.{0,24}恢复", text):
                    return {"text": text, "images": [], "videos": []}
                found = [url for url in (state.get("imgs") or []) if url not in images]
                # 只有「新回复」里的图才算这次生成的；用消息 id 区分，不能比数量
                # （上一轮也带图时数量相等，比大小会永远过不去直到超时）
                is_new = str(state.get("id") or "") != prev_id
                moved = (
                    state.get("n", 0) > prev.get("n", 0)
                    or text != (prev.get("text") or "")
                    or (state.get("streaming") and not prev.get("streaming"))
                )
                if not moved and not started:
                    continue
                started = True
                if wants and found and is_new:
                    images.extend(found)
                    stable = 0
                if text != sent:
                    sent = text
                    stable = 0
                else:
                    stable += 1
                if expect_video:
                    # 视频可能长时间生成中；文本稳定很久也没视频就按纯文本返回
                    if stable >= 40:
                        break
                    continue
                if started and not state.get("streaming") and stable >= 4 and text:
                    if wants and (not is_new or not (state.get("imgs") or [])):
                        continue
                    break
            if not started:
                raise UpstreamError(504, "豆包没有开始回复")
            if wants and not images:
                try:
                    images = json.loads(page.js("(%s)()" % _CLEAN_REPLY) or "[]")
                except ValueError:
                    images = []
            return {"text": media.markdown_breaks(sent), "images": images, "videos": videos}
        finally:
            page.close()


def chat(prompt, files=None, timeout=180):
    files = files or []
    if files:
        raise UpstreamError(400, "豆包网页对话暂不支持附件，先只接文字")
    return _run(prompt, timeout)


def generate_image(prompt, timeout=300):
    """画图：强制等图。返回 {"text", "images": [url 或 data-url]}。"""
    prompt = str(prompt or "").strip()
    if not prompt:
        raise UpstreamError(400, "缺少画面描述")
    return _run(prompt, timeout, wants_image=True)


def generate_video(prompt, timeout=600):
    """文生视频：等 <video> 元素（生成前豆包会连环确认，自动点继续）。

    返回 {"text", "videos": [src]}。图生视频要传参考图，暂未接。
    """
    prompt = str(prompt or "").strip()
    if not prompt:
        raise UpstreamError(400, "缺少视频描述")
    return _run(prompt, timeout, expect_video=True)
