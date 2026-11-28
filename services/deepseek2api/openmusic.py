# -*- coding: utf-8 -*-
"""OpenMusic.ai 网页生歌通道（cookie 直调内部 API，网页免费积分档）。

2026-11 抓包确定的内部契约（见 tools_openmusic_capture.py）：
- 提交  POST /api/music/songs
        body {"instrumental": bool, "prompt": str, "mode": "SIMPLE",
              "songTaskType": "song", "model": "V2_5"(可选)}
        → {"code":200,"data":{"taskId":"<providerTaskId>"}}
- 找歌  GET /api/workspaces/my-workspace/songs?page=1&pageSize=20&hideDisliked=true&sort=newest
        列表里 task.providerTaskId == taskId 的条目带数字 songId（一次任务出 2 首）
- 轮询  GET /api/music/songs/status?songIds=<id1,id2>
        status: PENDING→GENERATING→COMPLETED；完成后给 title/lyrics/duration/audioUrl
        （audioUrl 是 cdn-media.openmusic.ai 的 mp3 直链）
- 积分  GET /common-api/v1/user → permissions_quota[creation_credits].{limit,used,remaining}
        Free 档 25 积分，一次任务扣 5，耗完只剩官方 API 档（openmusic/V2_5）可走。

登录态在右侧 OpenMusic 标签里养着，cookie 由 web_login watcher 自动入库。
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

BASE = "https://www.openmusic.ai"
HOST = "openmusic.ai"
ACCOUNTS = os.path.join(media.WORKSPACE_DATA, "openmusic-accounts.json")

GENERATE_PATH = "/api/music/songs"
LIST_PATH = ("/api/workspaces/my-workspace/songs?page=1&pageSize=20"
             "&hideDisliked=true&sort=newest")
STATUS_PATH = "/api/music/songs/status?songIds="
USER_PATH = "/common-api/v1/user"

DONE = ("COMPLETED",)
BAD = ("FAILED", "ERROR", "CANCELED", "CANCELLED")
_LOCK = threading.Lock()


class UpstreamError(media.MediaError):
    pass


def _session(account):
    http = requests.Session()
    http.trust_env = False
    url = proxy_switch.url_for("openmusic")
    if url:
        http.proxies = {"http": url, "https": url}
    cookies = account.get("cookies") or {}
    for name, value in cookies.items():
        try:
            http.cookies.set(name, value, domain="www.openmusic.ai")
        except Exception:  # noqa: BLE001
            continue
    http.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                      " (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Referer": BASE + "/zh/ai-music-generator",
        "X-Requested-With": "fetch",
    })
    return http


def _unwrap(resp, what):
    """openmusic 统一 {"code":200,"message":...,"data":...} 包裹。"""
    if resp.status_code in (401, 403):
        raise UpstreamError(502, "OpenMusic 登录态失效，请在右侧标签重新登录")
    if resp.status_code == 429:
        raise UpstreamError(502, "OpenMusic 限流，稍后再试")
    try:
        body = resp.json()
    except ValueError:
        raise UpstreamError(502, "OpenMusic %s 没有返回 JSON（HTTP %s）" % (what, resp.status_code))
    code = body.get("code")
    if code not in (200, 0):
        message = str(body.get("message") or code)
        if "credit" in message.lower() or "insufficient" in message.lower():
            raise UpstreamError(402, "OpenMusic 免费积分不足：%s" % message[:120])
        raise UpstreamError(502, "OpenMusic %s 失败：%s" % (what, message[:160]))
    return body.get("data")


def user_quota(account):
    """查积分。返回 (remaining, limit, used, username)。"""
    http = _session(account)
    try:
        resp = http.get(BASE + USER_PATH, timeout=20)
    except requests.RequestException as exc:
        raise UpstreamError(502, "连不上 OpenMusic：%s" % str(exc)[:80])
    data = _unwrap(resp, "查询积分") or {}
    username = ((data.get("user") or {}).get("username")) or ""
    remaining, limit, used = 0, 0, 0
    for item in data.get("permissions_quota") or []:
        if (item.get("permission_name") or "") == "creation_credits":
            limit = int(item.get("limit") or 0)
            used = int(item.get("used") or 0)
            remaining = int(item.get("remaining") or 0)
            break
    return remaining, limit, used, username


def _submit(http, payload):
    try:
        resp = http.post(BASE + GENERATE_PATH, json=payload, timeout=60)
    except requests.Timeout:
        raise UpstreamError(504, "OpenMusic 提交任务超时")
    except requests.RequestException as exc:
        raise UpstreamError(502, "连不上 OpenMusic：%s" % str(exc)[:80])
    data = _unwrap(resp, "提交生歌") or {}
    task_id = data.get("taskId") or ""
    if not task_id:
        raise UpstreamError(502, "OpenMusic 没有返回任务 id：%s" % json.dumps(data, ensure_ascii=False)[:160])
    return task_id


def _find_song_ids(http, task_id):
    """从我的工作区最新列表里找这次任务的 songId（一次任务通常 2 首）。"""
    try:
        resp = http.get(BASE + LIST_PATH, timeout=20)
    except requests.RequestException:
        return []
    try:
        data = _unwrap(resp, "查询歌曲列表") or []
    except UpstreamError:
        return []
    ids = []
    for song in data:
        task = song.get("task") or {}
        if (task.get("providerTaskId") or "") == task_id:
            sid = str(song.get("id") or "")
            if sid:
                ids.append(sid)
    return ids


def _poll_status(http, ids, timeout, want_all=True):
    """轮询到 COMPLETED。返回歌曲 dict 列表。"""
    deadline = time.time() + timeout
    last_state = ""
    while time.time() < deadline:
        time.sleep(5)
        try:
            resp = http.get(BASE + STATUS_PATH + ",".join(ids), timeout=20)
            songs = _unwrap(resp, "查询任务状态") or []
        except UpstreamError:
            raise
        except requests.RequestException:
            continue
        if not songs:
            continue
        states = {str(s.get("status") or "") for s in songs}
        if any(s in BAD for s in states):
            bad = next(s for s in songs if str(s.get("status")) in BAD)
            raise UpstreamError(502, "OpenMusic 任务失败：%s"
                                % (bad.get("errorMsg") or bad.get("status") or "未知"))
        done = [s for s in songs if str(s.get("status")) in DONE and s.get("audioUrl")]
        last_state = ",".join(sorted(states))
        if done and (len(done) == len(ids) or not want_all):
            return done
    raise UpstreamError(504, "OpenMusic 生歌超时（最后状态 %s）" % (last_state or "未知"))


def _safe_name(text):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(text or "")).strip()
    return name[:60] or "song"


def list_songs(limit=30):
    """我的工作区里已生成的歌（最新在前）。给管理页「我生成的歌」面板用。"""
    account = media.pick_account(ACCOUNTS)
    http = _session(account)
    try:
        resp = http.get(BASE + LIST_PATH, timeout=20)
    except requests.RequestException as exc:
        raise UpstreamError(502, "连不上 OpenMusic：%s" % str(exc)[:80])
    try:
        data = _unwrap(resp, "查询歌曲列表") or []
    except UpstreamError:
        raise
    out = []
    for song in data[: int(limit or 30)]:
        sid = str(song.get("id") or "")
        if not sid:
            continue
        out.append({
            "id": sid,
            "title": (song.get("title") or "").strip() or ("歌曲 " + sid),
            "status": str(song.get("status") or ""),
            "audioUrl": song.get("audioUrl") or "",
            "duration": song.get("duration") or 0,
            "createdAt": song.get("createdAt") or song.get("created_at") or "",
            "lyrics": (song.get("lyrics") or "").strip(),
        })
    return out


SONGS_DIR = os.path.join(media.WORKSPACE_DATA, "openmusic-mp3")


def download_song(song_id, title=None):
    """把某首歌的 mp3 存到本地 data/openmusic-mp3/，返回绝对路径。"""
    sid = str(song_id or "").strip()
    if not sid:
        raise UpstreamError(400, "缺少歌曲 id")
    song = next((s for s in list_songs(limit=200) if s["id"] == sid), None)
    if song is None:
        raise UpstreamError(404, "账号里找不到这首歌（id=%s）" % sid)
    url = song.get("audioUrl") or ""
    if not url:
        raise UpstreamError(404, "《%s》还没有音频地址（状态 %s）" % (song["title"], song["status"] or "未知"))
    account = media.pick_account(ACCOUNTS)
    http = _session(account)
    try:
        resp = http.get(url, timeout=90, headers={"Referer": BASE + "/"})
    except requests.RequestException as exc:
        raise UpstreamError(502, "下载 OpenMusic 音频失败：%s" % str(exc)[:80])
    if resp.status_code != 200 or not resp.content:
        raise UpstreamError(502, "OpenMusic 音频下载失败（HTTP %s，%s 字节）"
                            % (resp.status_code, len(resp.content or b"")))
    os.makedirs(SONGS_DIR, exist_ok=True)
    name = "%s-%s.mp3" % (_safe_name(title or song["title"]), sid)
    path = os.path.abspath(os.path.join(SONGS_DIR, name))
    with open(path, "wb") as handle:
        handle.write(resp.content)
    return path


def generate_music(prompt, timeout=420, model=None, instrumental=None):
    """OpenMusic 网页生歌。返回 {"text": 标题+歌词, "audios": [mp3 直链]}。"""
    prompt = str(prompt or "").strip()
    if not prompt:
        raise UpstreamError(400, "缺少歌曲描述")
    with _LOCK:
        media.throttle("openmusic")
        account = media.pick_account(ACCOUNTS)
        media.mark_use(ACCOUNTS, account)
        http = _session(account)
        remaining, limit, used, username = user_quota(account)
        if remaining <= 0:
            raise UpstreamError(
                402,
                "OpenMusic 免费积分已用完（%d/%d）%s。等积分恢复或在右侧标签换账号，"
                "或改用官方付费 API 档 openmusic/V2_5" % (used, limit, "（%s）" % username if username else ""))
        if instrumental is None:
            instrumental = bool(re.search(r"纯音乐|无人声|instrumental|no vocals?", prompt, re.I))
        payload = {
            "instrumental": bool(instrumental),
            "prompt": prompt[:5000],
            "mode": "SIMPLE",
            "songTaskType": "song",
        }
        if model:
            payload["model"] = model
        task_id = _submit(http, payload)
        # 列表几秒内会出现新条目；最多找 6 次，找齐 songIds 后轮询
        ids = []
        for _ in range(6):
            time.sleep(3)
            ids = _find_song_ids(http, task_id)
            if ids:
                break
        if not ids:
            raise UpstreamError(502, "OpenMusic 提交了任务但列表里找不到歌曲条目（taskId=%s）" % task_id[:32])
        songs = _poll_status(http, ids, timeout)
        audios, text_parts = [], []
        for song in songs:
            url = song.get("audioUrl") or ""
            if url:
                audios.append(url)
            title = (song.get("title") or "").strip()
            lyrics = (song.get("lyrics") or "").strip()
            part = "《%s》" % title if title else ""
            if lyrics:
                part += "\n%s" % lyrics
            if part:
                text_parts.append(part)
        if not audios:
            raise UpstreamError(502, "OpenMusic 任务完成但没有音频地址")
        return {"text": "\n\n".join(text_parts), "audios": audios}
