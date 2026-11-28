# -*- coding: utf-8 -*-
"""Talk to a self-hosted SunoApi instance（Suno 免费账号池生歌，⚠️ 后果自付）。

SunoApi（github.com/SunoApi/SunoApi 等开源实现）用一批 Suno 免费账号自建服务：
POST /api/music 提交生歌（custom_mode=false 时 prompt=歌曲描述，true 时 prompt=歌词），
GET /api/feed 捞最新产物，GET /api/get_limit 查账号额度。
免费档产物按 Suno 条款不可商用、账号池随时可能被风控封禁——只做测试/兜底，
别当生产主干；用了这条通道产出的歌拿去商用，后果自付。

配置（环境变量）：
  SUNOAPI_BASE   自建 SunoApi 服务地址，默认 http://127.0.0.1:3000
  SUNOAPI_SECRET 可选鉴权串（服务端开了 token 校验时随 Bearer 头带上）
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

import requests

import media

BASE = (os.environ.get("SUNOAPI_BASE") or "http://127.0.0.1:3000").rstrip("/")
SECRET = os.environ.get("SUNOAPI_SECRET") or ""
_LOCK = threading.Lock()

# 兜底扫描用：音频直链按扩展名认（audio_url 字段则不过滤扩展名）
_AUDIO_URL_RE = re.compile(
    r"https?://[^\s\"'<>\\]+?\.(?:mp3|wav|m4a|ogg|flac)(?:\?[^\s\"'<>\\]*)?", re.I)


class UpstreamError(media.MediaError):
    pass


def _headers():
    headers = {"Content-Type": "application/json"}
    if SECRET:
        headers["Authorization"] = "Bearer " + SECRET
    return headers


def _walk_audio_urls(obj, bucket):
    """各版本 SunoApi 的返回层级五花八门，任意嵌套里把 audio_url 类字段都收上来。"""
    if isinstance(obj, dict):
        for key in ("audio_url", "audioUrl", "audio_src", "source_audio_url"):
            url = obj.get(key)
            if isinstance(url, str) and url.startswith("http"):
                bucket.append(url.strip())
        for value in obj.values():
            _walk_audio_urls(value, bucket)
    elif isinstance(obj, list):
        for item in obj:
            _walk_audio_urls(item, bucket)


def _extract(data):
    bucket = []
    _walk_audio_urls(data, bucket)
    if not bucket:
        raw = json.dumps(data, ensure_ascii=False)
        bucket = [m.group(0) for m in _AUDIO_URL_RE.finditer(raw)]
    urls, seen = [], set()
    for url in bucket:
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def _quota_hint(data):
    """get_limit 的返回各家不一，挑出像额度的键拼一句短提示。"""
    if not isinstance(data, dict):
        return ""
    parts = []
    for key, value in data.items():
        if isinstance(value, (int, float)) and re.search(
                r"credit|limit|count|quota|left|total", key, re.I):
            parts.append("%s=%s" % (key, value))
        if len(parts) >= 2:
            break
    return "（" + " ".join(parts) + "）" if parts else ""


def status_hint(timeout=8):
    """给模型体检用：连上自建实例并报一句额度概况；失败抛 UpstreamError。"""
    try:
        resp = requests.get(BASE + "/api/get_limit", headers=_headers(), timeout=timeout)
    except requests.ConnectionError as exc:
        raise UpstreamError(503, "SunoApi(%s) 未启动/连不上" % BASE) from exc
    except requests.Timeout as exc:
        raise UpstreamError(504, "SunoApi(%s) 额度查询超时" % BASE) from exc
    if resp.status_code != 200:
        raise UpstreamError(502, "SunoApi get_limit HTTP %d" % resp.status_code)
    try:
        return "自建池就绪 " + _quota_hint(resp.json())
    except ValueError:
        return "自建池就绪"


def _poll_feed(session, seconds):
    """有的实现提交即返回、产物稍后才出现在 /api/feed，兜底轮询。"""
    deadline = time.time() + max(seconds, 60)
    while time.time() < deadline:
        time.sleep(5)
        try:
            resp = session.get(BASE + "/api/feed", timeout=15)
            if resp.status_code == 200:
                urls = _extract(resp.json())
                if urls:
                    return urls
        except (requests.RequestException, ValueError):
            continue
    return []


def generate_music(prompt, title=None, style=None, lyrics=None,
                   instrumental=None, timeout=600):
    """提交生歌并等到直链。返回 {"text": 额度提示, "audios": [直链]}，口径同 openmusic。"""
    prompt = str(prompt or "").strip()
    lyrics = str(lyrics or "").strip()
    if not prompt and not lyrics:
        raise UpstreamError(400, "缺少歌曲描述")
    tags = str(style or "").strip()
    if instrumental:
        tags = ",".join(x for x in [tags, "instrumental, no vocals"] if x)
    payload = {
        # 自定义模式（给了歌词）时 prompt 语义是歌词；简单模式时是歌曲描述
        "prompt": lyrics or prompt,
        "custom_mode": bool(lyrics),
        "title": str(title or "").strip() or time.strftime("Song %H%M%S"),
        "tags": tags,
    }
    media.throttle("sunoapi")
    started = time.time()
    with _LOCK:
        session = requests.Session()
        session.headers.update(_headers())
        # 大多数实现 POST 里同步等到生成完成（1-2 分钟），读超时给足
        try:
            resp = session.post(BASE + "/api/music", json=payload, timeout=(10, timeout))
        except requests.ConnectionError as exc:
            raise UpstreamError(503, "SunoApi 服务连不上（%s），请先部署并启动 "
                                     "SunoApi（github.com/SunoApi/SunoApi）" % BASE) from exc
        except requests.Timeout as exc:
            raise UpstreamError(504, "SunoApi 生歌超时（%ds）" % timeout) from exc
        if resp.status_code in (401, 403):
            raise UpstreamError(502, "SunoApi 鉴权被拒（检查服务端 token 与 SUNOAPI_SECRET）")
        if resp.status_code != 200:
            raise UpstreamError(502, "SunoApi 提交失败 HTTP %d：%s"
                                % (resp.status_code, resp.text[:160]))
        try:
            data = resp.json()
        except ValueError as exc:
            raise UpstreamError(502, "SunoApi 返回不是 JSON：%s" % resp.text[:160]) from exc
        text = json.dumps(data, ensure_ascii=False)
        hit = re.search(r"(?:insufficient credit|out of credit|quota|额度不足|积分不足|今日已达上限)[^\"]{0,60}",
                        text, re.I)
        urls = _extract(data)
        if not urls:
            urls = _poll_feed(session, timeout - (time.time() - started))
        if not urls:
            hint = hit.group(0) if hit else ""
            raise UpstreamError(504, "SunoApi 没有返回音频直链" + ("，提示：" + hint if hint else "")
                                + "（免费账号今日额度可能已用完）")
        return {"text": hit.group(0) if hit else "", "audios": urls[:4]}
