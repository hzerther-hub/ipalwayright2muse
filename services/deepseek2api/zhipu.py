# -*- coding: utf-8 -*-
"""智谱清言（chatglm.cn 网页版）转 OpenAI 兼容对话。

上游是网页内部的 /chatglm/backend-api/assistant/stream（SSE 快照式，每帧带全文）。
鉴权三件套都来自右侧登录抓的 cookie：
  - Bearer = chatglm_token cookie（JWT，24 小时有效，页面自动续，watcher 会持续刷新）
  - device_id = 从 JWT claims 里解出来
  - X-Sign = MD5("{ts}-{nonce}-盐")，ts 是带校验位的毫秒时间戳（盐从网页 JS 扒的）
多轮历史一次发会 400，所以照 deepseek 的 render_prompt 方式渲染成单条用户消息。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import time
import uuid

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import media  # noqa: E402

ACCOUNTS = os.path.join(media.WORKSPACE_DATA, "zhipu-accounts.json")

SITE = "https://chatglm.cn"
STREAM_PATH = "/chatglm/backend-api/assistant/stream"
ASSISTANT_ID = "65940acff94777010aa6b796"
MODEL = "glm-5.3-flash"
SIGN_SALT = "8a1317a7468aa3ad86e997d08f3f31cb"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36")


class UpstreamError(media.MediaError):
    pass


def _md5(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _timestamp():
    t = str(int(time.time() * 1000))
    n = len(t)
    digits = [int(c) for c in t]
    check = (sum(digits) - digits[n - 2]) % 10
    return t[:n - 2] + str(check) + t[n - 1:]


def _claims(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except (ValueError, IndexError, TypeError):
        return {}


def _headers(account):
    cookies = account.get("cookies") or {}
    token = (cookies.get("chatglm_token") or "").strip()
    if not token:
        raise UpstreamError(503, "智谱清言没有 chatglm_token，请重新打开登录窗口")
    device = _claims(token).get("device_id") or ""
    ts = _timestamp()
    nonce = uuid.uuid4().hex
    headers = {
        "authorization": "Bearer " + token,
        "app-name": "chatglm",
        "x-app-platform": "pc",
        "x-app-version": "0.0.1",
        "x-device-id": device,
        "x-request-id": uuid.uuid4().hex,
        "x-timestamp": ts,
        "x-nonce": nonce,
        "x-sign": _md5("%s-%s-%s" % (ts, nonce, SIGN_SALT)),
        "content-type": "application/json;charset=utf-8",
        "accept": "text/event-stream",
        "origin": SITE,
        "referer": SITE + "/",
        "user-agent": USER_AGENT,
    }
    if cookies:
        headers["cookie"] = "; ".join("%s=%s" % kv for kv in cookies.items())
    return headers


def render_prompt(messages):
    """多轮历史渲染成一条用户消息（一次发历史会被 400）。"""
    rows = []
    for message in messages or []:
        if isinstance(message, dict):
            role = message.get("role") or "user"
            content = message.get("content")
        else:
            role = getattr(message, "role", None) or "user"
            content = getattr(message, "content", None)
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and item.get("type", "text") == "text":
                    parts.append(item.get("text") or "")
            text = "".join(parts)
        else:
            text = "" if content is None else str(content)
        text = text.strip()
        if text:
            rows.append((role, text))
    if len(rows) == 1 and rows[0][0] == "user":
        return rows[0][1]
    lines = []
    for role, text in rows:
        if role == "system":
            lines.append(text)
        else:
            lines.append("%s:\n%s" % (role, text))
    return "\n\n".join(lines)


def _session():
    http = requests.Session()
    http.trust_env = False
    return http  # 国内直连


def _stream_chat(account, prompt, timeout=180):
    """发渲染好的 prompt 到 assistant/stream，返回 (text, images)。

    服务端按 prompt 自动路由：画图类会走 CogView，图片直链
    （sfile.chatglm.cn）直接出现在 SSE 帧里，这里通用提取。
    """
    headers = _headers(account)
    payload = {
        "assistant_id": ASSISTANT_ID,
        "conversation_id": "",
        "chat_type": "user_chat",
        "meta_data": {
            "cogview": {"rm_label_watermark": True},
            "is_test": False,
            "input_question_type": "xxxx",
            "channel": "",
            "chat_mode": "",
            "reasoning_effort": "high",
            "selected_model": MODEL,
            "is_networking": True,
            "platform": "pc",
        },
        "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
    }
    try:
        resp = _session().post(SITE + STREAM_PATH, headers=headers, json=payload,
                               timeout=(30, timeout), stream=True)
    except requests.Timeout:
        raise UpstreamError(504, "智谱清言响应超时")
    except requests.RequestException:
        raise UpstreamError(502, "连不上智谱清言")
    if resp.status_code in (401, 403):
        resp.close()
        raise UpstreamError(502, "智谱清言登录已失效，请重新打开登录窗口")
    if resp.status_code >= 400:
        body = (resp.text or "").strip()[:200]
        resp.close()
        raise UpstreamError(502, "智谱清言返回 HTTP %s：%s" % (resp.status_code, body))
    last = ""
    images = []
    videos = []
    seen = set()
    try:
        for raw in resp.iter_lines(decode_unicode=True):
            if not raw or not raw.startswith("data:"):
                continue
            line = raw[5:].strip()
            if not line or line == "[DONE]":
                continue
            try:
                frame = json.loads(line)
            except ValueError:
                continue
            err = frame.get("last_error") or {}
            if err:
                raise UpstreamError(502, "智谱清言出错：%s" % json.dumps(err, ensure_ascii=False)[:150])
            for part in frame.get("parts") or []:
                if part.get("role") != "assistant":
                    continue
                for block in part.get("content") or []:
                    if block.get("type") == "text":
                        last = block.get("text") or last or ""
            blob = json.dumps(frame, ensure_ascii=False)
            for url in re.findall(r"https://sfile\.chatglm\.cn/[^\"'\\ ]+", blob):
                if url and url not in seen:
                    seen.add(url)
                    images.append(url)
            for url in re.findall(r"https://[^\"'\\ ]+\.(?:mp4|mov|webm)[^\"'\\ ]*", blob):
                if url and url not in seen:
                    seen.add(url)
                    videos.append(url)
            for url in re.findall(r"https://[^\"'\\ ]*douyinvod[^\"'\\ ]*", blob):
                if url and url not in seen:
                    seen.add(url)
                    videos.append(url)
            if frame.get("status") == "finish":
                break
    finally:
        resp.close()
    return last, images, videos


def chat(account, prompt, timeout=180):
    """发一段渲染好的 prompt，返回 {"text": str}。"""
    media.throttle("zhipu")
    media.mark_use(ACCOUNTS, account)
    text, _, _ = _stream_chat(account, prompt, timeout)
    if not text.strip():
        raise UpstreamError(502, "智谱清言没有返回内容")
    return {"text": media.markdown_breaks(text)}


def generate_image(account, prompt, timeout=300):
    """画图：同一条 stream 自动路由 CogView。返回 {"text", "images": [直链]}。"""
    media.throttle("zhipu")
    media.mark_use(ACCOUNTS, account)
    prompt = str(prompt or "").strip()
    if not prompt:
        raise UpstreamError(400, "缺少画面描述")
    text, images, _ = _stream_chat(account, prompt, timeout)
    if not text.strip() and not images:
        raise UpstreamError(502, "智谱清言没有返回内容")
    return {"text": text, "images": images}


def generate_video(account, prompt, timeout=600):
    """清影视频：同一条 stream 自动路由。返回 {"text", "videos": [直链]}。"""
    media.throttle("zhipu")
    media.mark_use(ACCOUNTS, account)
    prompt = str(prompt or "").strip()
    if not prompt:
        raise UpstreamError(400, "缺少视频描述")
    text, _, videos = _stream_chat(account, prompt, timeout)
    if not text.strip() and not videos:
        raise UpstreamError(502, "智谱清言没有返回内容")
    return {"text": text, "videos": videos}
