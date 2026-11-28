# -*- coding: utf-8 -*-
"""Mureka.ai（昆仑万维，中文特化 + 免费金币档）网页生歌通道。

2026-11 抓包确定的内部契约（tools_mureka_capture.py 实测）：
- 提交  POST /api/pgc/feed/generate
        body {"time":<ms>,"prompt":{"content":str},"refer":null,"title":"",
              "duration_milliseconds":null,"mode":3,"model":"mureka-9.5"}
        → {"code":0,"data":{"conn_id":"...","feed":{"feed_id":<int>}}}
- 轮询  GET /api/pgc/feed/list?page=1&page_size=20
        找到 feed_id 那条，state=3 时 songs[] 里带 mp3_url（一次任务出 2 首）
- 音频  https://static-cos.mureka.cn/<mp3_url>（mp3_url 是相对路径）
- 账户  GET /api/user/account → gold/can_generate（每日免费金币，约 4 首/天）

只要 cookie，不需要页面里那堆 X-* 头。登录态在右侧 Mureka 标签里养着。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time

import requests

import media
import proxy_switch

BASE = "https://www.mureka.cn"
HOST = "mureka.cn"
ACCOUNTS = os.path.join(media.WORKSPACE_DATA, "mureka-accounts.json")
_LOCK = threading.Lock()


class UpstreamError(media.MediaError):
    pass


def _session(account):
    http = requests.Session()
    http.trust_env = False
    url = proxy_switch.url_for("mureka")
    if url:
        http.proxies = {"http": url, "https": url}
    for name, value in (account.get("cookies") or {}).items():
        try:
            http.cookies.set(name, value, domain=".mureka.cn")
        except Exception:  # noqa: BLE001
            continue
    http.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                      " (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Referer": BASE + "/create",
    })
    return http


def accounts_ready():
    try:
        return bool(media.load_accounts(ACCOUNTS))
    except Exception:  # noqa: BLE001
        return False


COS_BASE = "https://static-cos.mureka.cn/"
GENERATE_PATH = "/api/pgc/feed/generate"
FEED_PATH = "/api/pgc/feed/list?page=1&page_size=20"
ACCOUNT_PATH = "/api/user/account"
DEFAULT_MODEL = "mureka-7.5all"
MODEL_LIST_PATH = "/api/pgc/model/list"


def pick_model(account, wanted=None):
    """选模型：显式指定优先；否则用账号当前/默认模型；再不行取无 VIP 门槛的免费档。"""
    if wanted:
        return wanted
    try:
        http = _session(account)
        resp = http.get(BASE + MODEL_LIST_PATH, timeout=20)
        data = _unwrap(resp, "查询模型列表") or {}
    except UpstreamError:
        data = {}
    cur = (data.get("current_model") or {}).get("model")
    if cur:
        return cur
    dft = (data.get("default_model") or {}).get("model")
    if dft:
        return dft
    for item in data.get("official_models") or []:
        if not item.get("min_tier") and item.get("model"):
            return item["model"]
    return DEFAULT_MODEL


def _unwrap(resp, what):
    """Mureka 统一 {"code":0,"msg":"OK","data":...} 包裹（code 200 也算成功）。"""
    if resp.status_code in (401, 403):
        raise UpstreamError(502, "Mureka 登录态失效，请在右侧标签重新登录")
    if resp.status_code == 429:
        raise UpstreamError(502, "Mureka 限流，稍后再试")
    try:
        body = resp.json()
    except ValueError:
        raise UpstreamError(502, "Mureka %s 没有返回 JSON（HTTP %s）" % (what, resp.status_code))
    code = body.get("code")
    if code not in (0, 200):
        message = str(body.get("msg") or code)
        raise UpstreamError(502, "Mureka %s 失败：%s" % (what, message[:160]))
    return body.get("data")


def account_info(account):
    """账户金币/是否能生成。返回 data dict。"""
    http = _session(account)
    try:
        resp = http.get(BASE + ACCOUNT_PATH + "?time=%d" % int(time.time() * 1000),
                        timeout=20)
    except requests.RequestException as exc:
        raise UpstreamError(502, "连不上 Mureka：%s" % str(exc)[:80])
    return _unwrap(resp, "查询账户") or {}


def _submit(http, prompt, model):
    payload = {
        "time": int(time.time() * 1000),
        "prompt": {"content": str(prompt)[:2000]},
        "refer": None,
        "title": "",
        "duration_milliseconds": None,
        "mode": 3,
        "model": model or DEFAULT_MODEL,
    }
    try:
        resp = http.post(BASE + GENERATE_PATH, json=payload, timeout=60)
    except requests.Timeout:
        raise UpstreamError(504, "Mureka 提交任务超时")
    except requests.RequestException as exc:
        raise UpstreamError(502, "连不上 Mureka：%s" % str(exc)[:80])
    data = _unwrap(resp, "提交生歌") or {}
    feed = data.get("feed") or {}
    feed_id = feed.get("feed_id") or data.get("feed_id")
    if not feed_id:
        raise UpstreamError(502, "Mureka 没有返回 feed_id：%s"
                            % json.dumps(data, ensure_ascii=False)[:160])
    return feed_id


def _poll_feed(http, feed_id, timeout):
    """轮询作品列表，直到这次任务的曲子带 mp3_url。"""
    deadline = time.time() + timeout
    last_state = ""
    idle = 0
    while time.time() < deadline:
        time.sleep(5)
        try:
            resp = http.get(BASE + FEED_PATH, timeout=20)
            data = _unwrap(resp, "查询作品列表") or {}
        except UpstreamError:
            raise
        except requests.RequestException:
            continue
        for feed in data.get("list") or []:
            if str(feed.get("feed_id")) != str(feed_id):
                continue
            last_state = str(feed.get("state") or "")
            songs = [s for s in (feed.get("songs") or []) if s.get("mp3_url")]
            if songs:
                return songs
            if last_state == "3":
                idle += 1
                if idle >= 2:
                    raise UpstreamError(502, "Mureka 任务完成但没有歌曲（state=3）")
            break
    raise UpstreamError(504, "Mureka 生歌超时（最后状态 %s）" % (last_state or "未知"))


def generate_music(prompt, timeout=420, model=None, instrumental=None):
    """Mureka 网页生歌。返回 {"text": 标题+描述, "audios": [mp3 直链]}。"""
    prompt = str(prompt or "").strip()
    if not prompt:
        raise UpstreamError(400, "缺少歌曲描述")
    with _LOCK:
        media.throttle("mureka")
        try:
            account = media.pick_account(ACCOUNTS)
        except media.MediaError as exc:
            raise UpstreamError(503, "Mureka 还没登录：右侧「Mureka」标签用手机号/微信登录"
                                     "后再试（%s）" % exc.message)
        media.mark_use(ACCOUNTS, account)
        http = _session(account)
        info = account_info(account)
        gold = int(info.get("gold") or 0)
        if not info.get("can_generate"):
            raise UpstreamError(
                402, "Mureka 免费金币不够一次生成（当前 %s，每日上限 %s），明天恢复或换账号"
                % (gold, info.get("all_gold") or "?" ))
        resolved = pick_model(account, model)
        feed_id = _submit(http, prompt, resolved)
        songs = _poll_feed(http, feed_id, timeout)
        audios = []
        parts = []
        for song in songs:
            rel = song.get("mp3_url") or ""
            if rel:
                audios.append(COS_BASE + rel.lstrip("/"))
            title = (song.get("title") or "").strip()
            desc = (song.get("description") or "").strip()
            piece = "《%s》" % title if title else ""
            if desc:
                piece += "\n%s" % desc
            if piece:
                parts.append(piece)
        if not audios:
            raise UpstreamError(502, "Mureka 任务完成但没有音频地址")
        return {"text": "\n\n".join(parts), "audios": audios}
