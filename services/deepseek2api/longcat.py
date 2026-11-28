# -*- coding: utf-8 -*-
"""Replay a logged-in LongCat web session.

The page exposes chat, image generation and video generation. Dropdowns
from the composer are kept here so the API can send the same options:

  图片比例  1:1 2:3 3:2 3:4 4:3 9:16 16:9
  视频比例  1:1 3:4 4:3 9:16 16:9
  风格      默认风格 / 人像摄影 / 电影写真 / 电商营销 / 中国风 / 卡通 / 赛博朋克
  视频模式  视频生成（文字或图片） / 视频续写（把原视频延长 6 秒）
  参考图    appendix-upload 后放进 files
"""
from __future__ import annotations

import json
import os
import uuid

import requests

import media

SITE = "https://longcat.chat"
ACCOUNTS = os.path.join(media.WORKSPACE_DATA, "longcat-accounts.json")

IMAGE_SIZES = [
    {"id": "1:1", "width": 1, "height": 1, "label": "1:1 头像"},
    {"id": "2:3", "width": 2, "height": 3, "label": "2:3 自拍照"},
    {"id": "3:2", "width": 3, "height": 2, "label": "3:2 横幅广告"},
    {"id": "3:4", "width": 3, "height": 4, "label": "3:4 手机拍照"},
    {"id": "4:3", "width": 4, "height": 3, "label": "4:3 文章配图"},
    {"id": "9:16", "width": 9, "height": 16, "label": "9:16 手机壁纸"},
    {"id": "16:9", "width": 16, "height": 9, "label": "16:9 桌面壁纸"},
]
VIDEO_SIZES = [
    {"id": "1:1", "width": 1, "height": 1, "label": "1:1"},
    {"id": "3:4", "width": 3, "height": 4, "label": "3:4"},
    {"id": "4:3", "width": 4, "height": 3, "label": "4:3"},
    {"id": "9:16", "width": 9, "height": 16, "label": "9:16"},
    {"id": "16:9", "width": 16, "height": 9, "label": "16:9"},
]
STYLES = [
    {"id": "default", "label": "默认风格"},
    {"id": "portraitPhotography", "label": "人像摄影"},
    {"id": "cinematicPortrait", "label": "电影写真"},
    {"id": "promotional", "label": "电商营销"},
    {"id": "chineseStyle", "label": "中国风"},
    {"id": "anime", "label": "卡通"},
    {"id": "cyberpunk", "label": "赛博朋克"},
]
VIDEO_MODES = [
    {"id": "single", "label": "视频生成",
     "desc": "通过文字或图片生成视频内容"},
    {"id": "continuation", "label": "视频续写",
     "desc": "将原始视频延长 6 秒，并可自定义延长内容"},
]

AGENTS = {
    "chat": "1",
    "image": "genImage",
    "video": "genVideo",
    "multimodal": "multiModal",
    "research": "deepResearch",
    "agent": "deepAgent",
}


class UpstreamError(media.MediaError):
    pass


def options():
    return {
        "image_sizes": IMAGE_SIZES,
        "video_sizes": VIDEO_SIZES,
        "styles": STYLES,
        "video_modes": VIDEO_MODES,
        "modes": [
            {"id": "chat", "label": "对话", "model": "longcat-chat"},
            {"id": "image", "label": "图片生成", "model": "longcat-image",
             "desc": "描述画面，或上传参考图优化，可选比例和风格"},
            {"id": "video", "label": "视频生成", "model": "longcat-video",
             "desc": "文字或图片生成视频；视频续写把原视频延长 6 秒"},
            {"id": "research", "label": "深度研究", "model": "longcat-research",
             "desc": "输入研究主题和要求，自动生成详细报告"},
        ],
        "reference": {
            "image": "参考图，图片生成和视频生成都可以带",
            "video": "视频续写需要上传原始视频",
        },
    }


def _size(kind, value):
    table = IMAGE_SIZES if kind == "image" else VIDEO_SIZES
    raw = (value or "").strip() or "16:9"
    raw = raw.lower().replace("x", ":").replace("*", ":")
    aliases = {"square": "1:1", "portrait": "9:16", "landscape": "16:9"}
    raw = aliases.get(raw, raw)
    for item in table:
        if item["id"] == raw:
            return item
        if "%d:%d" % (item["width"], item["height"]) == raw:
            return item
    raise UpstreamError(400, "不支持的%s比例 %s。可选：%s" % (
        "图片" if kind == "image" else "视频",
        value,
        "、".join(item["id"] for item in table)))


def _style(value):
    raw = (value or "default").strip() or "default"
    aliases = {
        "默认": "default", "默认风格": "default",
        "人像摄影": "portraitPhotography", "人像": "portraitPhotography",
        "电影写真": "cinematicPortrait", "电影": "cinematicPortrait",
        "电商营销": "promotional", "电商": "promotional",
        "中国风": "chineseStyle",
        "卡通": "anime", "动漫": "anime",
        "赛博朋克": "cyberpunk",
    }
    raw = aliases.get(raw, raw)
    for item in STYLES:
        if item["id"] == raw or item["label"] == raw:
            return item
    raise UpstreamError(400, "不支持的风格 %s。可选：%s" % (
        value, "、".join(item["label"] for item in STYLES)))


def _video_mode(value):
    raw = (value or "single").strip() or "single"
    aliases = {
        "视频生成": "single", "generate": "single", "t2v": "single",
        "视频续写": "continuation", "continue": "continuation",
        "续写": "continuation", "i2v": "single",
    }
    raw = aliases.get(raw, raw)
    for item in VIDEO_MODES:
        if item["id"] == raw or item["label"] == raw:
            return item
    raise UpstreamError(400, "不支持的视频模式 %s。可选：视频生成、视频续写" % value)


def _headers(accept="application/json"):
    return {
        "origin": SITE,
        "referer": SITE + "/",
        "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/160.0.0.0 Safari/537.36"),
        "accept": accept,
        "X-Requested-With": "XMLHttpRequest",
        "X-Client-Language": "zh",
    }


def _http():
    http = requests.Session()
    http.trust_env = False
    import proxy_switch
    url = proxy_switch.url_for("longcat")
    if url:
        http.proxies = {"http": url, "https": url}
    return http


def _cookies(account):
    cookies = account.get("cookies") or {}
    if not cookies:
        raise UpstreamError(503, "LongCat 账号没有 cookie，请重新打开登录窗口")
    return cookies


def _check_json(resp, what):
    if resp.status_code in (401, 403):
        raise UpstreamError(502, "LongCat 网页登录已失效，请重新打开登录窗口")
    try:
        body = resp.json()
    except ValueError:
        raise UpstreamError(502, "%s失败：LongCat 没有返回 JSON" % what)
    code = body.get("code")
    if code not in (None, 0, "0"):
        raise UpstreamError(502, "%s失败：%s" % (what, body.get("message") or code))
    return body


def quota(account=None):
    account = account or media.pick_account(ACCOUNTS)
    http = _http()
    try:
        resp = http.get(
            SITE + "/api/v1/configList",
            headers=_headers(),
            cookies=_cookies(account),
            timeout=20,
        )
    except requests.RequestException:
        raise UpstreamError(502, "连不上 LongCat 网页")
    body = _check_json(resp, "读取额度")
    data = body.get("data") or {}
    return {
        "image_left": data.get("genImageLeftCount"),
        "video_left": data.get("genVideoLeftCount"),
        "deep_research_left": data.get("deepResearchLeftCount"),
        "deep_agent_left": data.get("deepAgentLeftCount"),
    }


def create_session(account, agent_id):
    http = _http()
    try:
        resp = http.post(
            SITE + "/api/v1/session-create",
            headers={**_headers(), "content-type": "application/json"},
            cookies=_cookies(account),
            json={"model": "", "agentId": agent_id},
            timeout=20,
        )
    except requests.RequestException:
        raise UpstreamError(502, "连不上 LongCat 网页")
    body = _check_json(resp, "创建会话")
    data = body.get("data") or {}
    cid = data.get("conversationId")
    if not cid:
        raise UpstreamError(502, "LongCat 没有返回会话 id")
    return cid, data, http


def upload(account, http, item):
    payload = item.get("data")
    name = item.get("name") or "file.bin"
    mime = item.get("mime") or "application/octet-stream"
    if not payload and item.get("url"):
        try:
            fetched = http.get(item["url"], timeout=60)
        except requests.RequestException:
            raise UpstreamError(502, "下载参考文件失败")
        if fetched.status_code >= 400:
            raise UpstreamError(502, "下载参考文件失败")
        payload = fetched.content
        mime = fetched.headers.get("content-type") or mime
    if not payload:
        raise UpstreamError(400, "参考文件是空的")
    try:
        resp = http.post(
            SITE + "/api/v1/appendix-upload",
            headers={k: v for k, v in _headers().items() if k.lower() != "accept"},
            cookies=_cookies(account),
            files={"file": (name, payload, mime)},
            timeout=180,
        )
    except requests.RequestException:
        raise UpstreamError(502, "上传参考文件失败")
    body = _check_json(resp, "上传参考文件")
    data = body.get("data") or {}
    url = data.get("url") or data.get("fileUrl") or ""
    key = data.get("key") or data.get("fileKey") or ""
    if not url and not key:
        raise UpstreamError(502, "LongCat 上传成功但没有返回文件地址")
    ext = (name.rsplit(".", 1)[-1] if "." in name else "").lower()
    return {
        "fileId": str(data.get("fileId") or uuid.uuid4()),
        "fileName": name,
        "fileUrl": url,
        "fileExt": ext,
        "fileKey": key,
        "width": item.get("width") or 0,
        "height": item.get("height") or 0,
        "uploadingStatus": "success",
        "progress": 100,
    }


def upload_all(account, http, files):
    out = []
    for item in files or []:
        out.append(upload(account, http, item))
    return out


def _open_stream(account, http, payload):
    try:
        resp = http.post(
            SITE + "/api/v1/chat-completion-V2",
            headers=_headers("text/event-stream,application/json"),
            cookies=_cookies(account),
            json=payload,
            timeout=600,
            stream=True,
        )
    except requests.Timeout:
        raise UpstreamError(504, "LongCat 请求超时")
    except requests.RequestException:
        raise UpstreamError(502, "LongCat 请求失败")
    if resp.status_code in (401, 403):
        resp.close()
        raise UpstreamError(502, "LongCat 网页登录已失效，请重新打开登录窗口")
    ctype = (resp.headers.get("content-type") or "").lower()
    if "json" in ctype and "event-stream" not in ctype:
        try:
            body = resp.json()
        except ValueError:
            body = {}
        resp.close()
        raise UpstreamError(502, body.get("message") or "LongCat 对话失败")
    if resp.status_code >= 400:
        resp.close()
        raise UpstreamError(502, "LongCat 返回 HTTP %s" % resp.status_code)
    # 响应没标 charset 时 requests 会按 Latin-1 解，中文会坏掉。
    resp.encoding = "utf-8"
    return resp


def _urls_from(value, found):
    if isinstance(value, str) and value.startswith("http"):
        found.append(value)
        return
    if isinstance(value, dict):
        for key in ("url", "videoUrl", "coverImage", "displayUrl", "originUrl", "fileUrl"):
            item = value.get(key)
            if isinstance(item, str) and item.startswith("http"):
                found.append(item)
        for item in value.values():
            if isinstance(item, (dict, list)):
                _urls_from(item, found)
        return
    if isinstance(value, list):
        for item in value:
            _urls_from(item, found)


def iter_sse(resp):
    for raw in resp.iter_lines(decode_unicode=True):
        if not raw:
            continue
        line = raw.strip()
        if line.startswith("event:"):
            continue
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            yield json.loads(payload)
        except ValueError:
            continue


def collect_stream(resp):
    text = []
    images = []
    videos = []
    last_status = ""
    for frame in iter_sse(resp):
        if not isinstance(frame, dict):
            continue
        last_status = str(frame.get("status") or frame.get("chatStatus") or last_status)
        event = frame.get("event") if isinstance(frame.get("event"), dict) else {}
        kind = str(event.get("type") or "").lower()
        content = event.get("content") if isinstance(event.get("content"), str) else ""
        if not content:
            top = frame.get("content")
            if isinstance(top, str):
                content = top
                kind = kind or "content"
        if content and not content.startswith("http") and kind in ("", "content", "answer", "text"):
            text.append(content)
        urls = []
        _urls_from(frame, urls)
        chat_type = str(frame.get("chatType") or frame.get("type") or "").lower()
        for url in urls:
            low = url.lower()
            if any(low.endswith(ext) or ext in low for ext in (".mp4", ".webm", ".mov", "video")):
                if url not in videos:
                    videos.append(url)
            elif url not in images:
                images.append(url)
        if chat_type in ("video", "gen_video", "video_generate") and urls:
            for url in urls:
                if url not in videos:
                    videos.append(url)
        if chat_type in ("image", "gen_image", "image_generate") and urls:
            for url in urls:
                if url not in images and url not in videos:
                    images.append(url)
        if str(frame.get("finishType") or "").lower() == "sensitive":
            raise UpstreamError(502, "LongCat 判定内容敏感，生成被打断")
    return "".join(text), images, videos


def research(account, prompt, files=None):
    media.throttle("longcat")
    media.mark_use(ACCOUNTS, account)
    files = files or []
    cid, _meta, http = create_session(account, AGENTS["research"])
    uploaded = upload_all(account, http, files)
    payload = {
        "conversationId": cid,
        "content": prompt or "",
        "agentId": AGENTS["research"],
        "files": uploaded,
        "parentMessageId": 0,
    }
    resp = _open_stream(account, http, payload)
    try:
        text, images, videos = collect_stream(resp)
    finally:
        resp.close()
    return {"text": media.markdown_breaks(text), "images": images, "videos": videos, "conversation_id": cid}


def chat(account, prompt, files=None, thinking=False):
    media.throttle("longcat")
    media.mark_use(ACCOUNTS, account)
    files = files or []
    agent = AGENTS["multimodal"] if files else AGENTS["chat"]
    cid, _meta, http = create_session(account, agent)
    uploaded = upload_all(account, http, files)
    payload = {
        "conversationId": cid,
        "content": prompt or "",
        "agentId": agent,
        "files": uploaded,
        "reasonEnabled": 1 if thinking else 0,
        "searchEnabled": 0,
        "parentMessageId": 0,
    }
    resp = _open_stream(account, http, payload)
    try:
        text, images, videos = collect_stream(resp)
    finally:
        resp.close()
    return {"text": media.markdown_breaks(text), "images": images, "videos": videos, "conversation_id": cid}


def generate_image(account, prompt, size="16:9", style="default", files=None):
    media.throttle("longcat")
    media.mark_use(ACCOUNTS, account)
    ratio = _size("image", size)
    chosen = _style(style)
    cid, _meta, http = create_session(account, AGENTS["image"])
    uploaded = upload_all(account, http, files or [])
    payload = {
        "conversationId": cid,
        "content": prompt or "",
        "agentId": AGENTS["image"],
        "files": uploaded,
        "creationParam": {
            "width": ratio["width"],
            "height": ratio["height"],
            "style": chosen["id"],
        },
        "parentMessageId": 0,
    }
    resp = _open_stream(account, http, payload)
    try:
        text, images, videos = collect_stream(resp)
    finally:
        resp.close()
    return {
        "text": media.markdown_breaks(text),
        "images": images,
        "videos": videos,
        "conversation_id": cid,
        "size": ratio["id"],
        "style": chosen["id"],
    }


def generate_video(account, prompt, size="16:9", mode="single", files=None):
    media.throttle("longcat")
    media.mark_use(ACCOUNTS, account)
    ratio = _size("video", size)
    chosen = _video_mode(mode)
    files = files or []
    if chosen["id"] == "continuation" and not files:
        raise UpstreamError(400, "视频续写需要上传原始视频（参考文件）")
    cid, _meta, http = create_session(account, AGENTS["video"])
    uploaded = upload_all(account, http, files)
    payload = {
        "conversationId": cid,
        "content": prompt or "",
        "agentId": AGENTS["video"],
        "files": uploaded,
        "creationParam": {
            "width": ratio["width"],
            "height": ratio["height"],
            "videoMode": chosen["id"],
        },
        "parentMessageId": 0,
    }
    resp = _open_stream(account, http, payload)
    try:
        text, images, videos = collect_stream(resp)
    finally:
        resp.close()
    return {
        "text": media.markdown_breaks(text),
        "images": images,
        "videos": videos,
        "conversation_id": cid,
        "size": ratio["id"],
        "video_mode": chosen["id"],
    }
