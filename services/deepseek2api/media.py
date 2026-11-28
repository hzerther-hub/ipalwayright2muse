# -*- coding: utf-8 -*-
"""Pull text, images and audio out of OpenAI-style message content."""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
MUSE = os.path.dirname(REPO)
WORKSPACE_DATA = os.path.join(MUSE, "deepseek2api", "data")

DATA_URL = re.compile(r"^data:([^;,]+)?(;base64)?,(.*)$", re.I | re.S)


class MediaError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def field(obj, name, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def load_accounts(path):
    try:
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
    except (OSError, ValueError):
        return []
    return [a for a in rows if a.get("enabled", True) and (a.get("token") or a.get("cookies"))]


def pick_account(path):
    accounts = load_accounts(path)
    if not accounts:
        raise MediaError(503, "账号池里没有可用会话，请先在面板打开登录窗口")
    return accounts[0]


# 同一站点两次上游调用的最小间隔（秒），可用环境变量 DEEPSEEK2API_MIN_INTERVAL 覆盖。
MIN_INTERVAL = float(os.environ.get("DEEPSEEK2API_MIN_INTERVAL") or 5)
_THROTTLE_LOCK = threading.Lock()
_LAST_CALL = {}


def throttle(site):
    """同一站点的上游调用至少隔 MIN_INTERVAL 秒，密了就排队等。"""
    while True:
        with _THROTTLE_LOCK:
            wait = MIN_INTERVAL - (time.monotonic() - _LAST_CALL.get(site, 0.0))
            if wait <= 0:
                _LAST_CALL[site] = time.monotonic()
                return
        time.sleep(min(wait, 0.5))


def mark_use(path, who):
    """上游调用后在账号文件里记 use_count/last_used，管理页账号池才有信息。"""
    if isinstance(who, dict):
        key, value = "id", who.get("id")
    else:
        key, value = "label", who
    if not value:
        return
    try:
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
        if not isinstance(rows, list):
            return
        hit = next((r for r in rows
                    if isinstance(r, dict) and r.get(key) == value), None)
        if hit is None:
            return
        hit["use_count"] = int(hit.get("use_count") or 0) + 1
        hit["last_used"] = int(time.time())
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except (OSError, ValueError):
        pass


def markdown_breaks(text):
    """单换行 → 双换行：Markdown 客户端会把单换行折成空格，变文字墙。"""
    if not text:
        return text
    return re.sub(r"(?<!\n)\n(?!\n)", "\n\n", text)


def decode_data_url(url):
    match = DATA_URL.match((url or "").strip())
    if not match:
        return None, None
    mime = (match.group(1) or "application/octet-stream").split(";")[0]
    raw = match.group(3) or ""
    if match.group(2):
        pad = "=" * ((4 - len(raw) % 4) % 4)
        data = base64.b64decode(raw + pad)
    else:
        data = raw.encode("utf-8")
    return data, mime


def guess_name(mime, prefix):
    ext = {
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/bmp": "bmp",
        "audio/wav": "wav",
        "audio/mpeg": "mp3",
        "audio/mp3": "mp3",
        "audio/webm": "webm",
        "audio/ogg": "ogg",
        "audio/mp4": "m4a",
        "video/mp4": "mp4",
        "video/webm": "webm",
        "video/quicktime": "mov",
    }.get((mime or "").lower(), "bin")
    return "%s-%s.%s" % (prefix, uuid.uuid4().hex[:8], ext)


def add_image(bucket, source, mime=None, name=None):
    if not source:
        return
    if isinstance(source, dict):
        url = source.get("url") or source.get("image_url") or ""
        if isinstance(url, dict):
            url = url.get("url") or ""
        b64 = source.get("b64_json") or source.get("data")
        mime = source.get("mime") or source.get("media_type") or mime
        name = source.get("filename") or source.get("name") or name
        if b64 and not str(url).startswith("data:"):
            pad = "=" * ((4 - len(b64) % 4) % 4)
            bucket.append({
                "kind": "image",
                "data": base64.b64decode(b64 + pad),
                "mime": mime or "image/png",
                "name": name or guess_name(mime or "image/png", "image"),
                "url": "",
            })
            return
        source = url
    if isinstance(source, str) and source.strip():
        data, found = decode_data_url(source)
        mime = found or mime or "image/png"
        bucket.append({
            "kind": "image",
            "data": data,
            "mime": mime,
            "name": name or guess_name(mime, "image"),
            "url": "" if data else source.strip(),
        })


def add_file(bucket, kind, source, mime=None, name=None, fmt=None):
    if not source:
        return
    if isinstance(source, dict):
        data = source.get("data")
        url = source.get("url") or ""
        mime = source.get("format") and {
            "wav": "audio/wav", "mp3": "audio/mpeg", "mp4": "video/mp4",
        }.get(str(source.get("format")).lower()) or source.get("mime") or mime
        name = source.get("name") or name
        if data:
            raw = data if isinstance(data, bytes) else base64.b64decode(data)
            bucket.append({
                "kind": kind,
                "data": raw,
                "mime": mime or "application/octet-stream",
                "name": name or guess_name(mime or "application/octet-stream", kind),
                "url": "",
            })
            return
        source = url
    if isinstance(source, str) and source.strip():
        data, found = decode_data_url(source)
        mime = found or mime or "application/octet-stream"
        bucket.append({
            "kind": kind,
            "data": data,
            "mime": mime,
            "name": name or guess_name(mime, kind),
            "url": "" if data else source.strip(),
        })


def parse_content(content):
    texts, files = [], []
    if content is None:
        return "", files
    if isinstance(content, str):
        return content, files
    if not isinstance(content, list):
        return str(content), files
    for item in content:
        if isinstance(item, str):
            texts.append(item)
            continue
        if not isinstance(item, dict):
            continue
        kind = (item.get("type") or "text").lower()
        if kind == "text":
            texts.append(item.get("text") or "")
        elif kind in ("image_url", "image"):
            add_image(files, item.get("image_url") or item.get("image") or item)
        elif kind in ("input_audio", "audio", "input_audio_url"):
            add_file(files, "audio", item.get("input_audio") or item.get("audio") or item)
        elif kind in ("video_url", "input_video", "video"):
            add_file(files, "video", item.get("video_url") or item.get("video") or item)
        elif kind in ("file", "input_file"):
            file_obj = item.get("file") or item
            mime = (file_obj.get("mime") if isinstance(file_obj, dict) else "") or ""
            kind_name = "image" if mime.startswith("image/") else (
                "video" if mime.startswith("video/") else (
                    "audio" if mime.startswith("audio/") else "file"))
            add_file(files, kind_name, file_obj, mime=mime)
    return "".join(texts), files


# 网页版一次塞不下 ZCode 的整段代理记录。超长时保留最近一轮，更早的内容从尾部截短。
PROMPT_MAX = 12000
SYSTEM_MAX = 2500
OLD_MAX = 1200
LATEST_MAX = 6000


def _clip(text, limit, keep="tail"):
    text = text or ""
    if len(text) <= limit:
        return text
    note = "…（内容过长，已截断）"
    if keep == "head":
        room = max(limit - len(note), 0)
        return text[:room] + note
    room = max(limit - len(note) - 1, 0)
    return note + "\n" + text[-room:]


def fit_prompt(rows):
    """Send only the latest user turn. The web page is not the ZCode agent."""
    users = [text for role, text in rows if role == "user"]
    if users:
        return _clip(users[-1], LATEST_MAX, "tail")
    dialog = [text for role, text in rows if role != "system"]
    if dialog:
        return _clip(dialog[-1], LATEST_MAX, "tail")
    if rows:
        return _clip(rows[-1][1], LATEST_MAX, "tail")
    return ""


_OMITTED_MEDIA = "Media omitted from provider request"
_WIN_FILE = re.compile(
    r"[A-Za-z]:\\(?:[^\\/:*?\"<>|\r\n]+\\)*[^\\/:*?\"<>|\r\n]+\."
    r"(?:jpe?g|png|webp|gif|bmp|mp4|webm|mov|mkv|avi|m4v|mp3|wav|m4a|ogg|flac|aac|pdf|docx?|pptx?|xlsx?|txt|md|csv|zip)",
    re.I,
)
_FILE_KIND = {
    "jpg": ("image", "image/jpeg"),
    "jpeg": ("image", "image/jpeg"),
    "png": ("image", "image/png"),
    "webp": ("image", "image/webp"),
    "gif": ("image", "image/gif"),
    "bmp": ("image", "image/bmp"),
    "mp4": ("video", "video/mp4"),
    "webm": ("video", "video/webm"),
    "mov": ("video", "video/quicktime"),
    "mkv": ("video", "video/x-matroska"),
    "avi": ("video", "video/x-msvideo"),
    "m4v": ("video", "video/mp4"),
    "mp3": ("audio", "audio/mpeg"),
    "wav": ("audio", "audio/wav"),
    "m4a": ("audio", "audio/mp4"),
    "ogg": ("audio", "audio/ogg"),
    "flac": ("audio", "audio/flac"),
    "aac": ("audio", "audio/aac"),
    "pdf": ("file", "application/pdf"),
    "doc": ("file", "application/msword"),
    "docx": ("file", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "ppt": ("file", "application/vnd.ms-powerpoint"),
    "pptx": ("file", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "xls": ("file", "application/vnd.ms-excel"),
    "xlsx": ("file", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "txt": ("file", "text/plain"),
    "md": ("file", "text/markdown"),
    "csv": ("file", "text/csv"),
    "zip": ("file", "application/zip"),
}
_FILE_LIMIT = 200 * 1024 * 1024


_SOURCE_MARK = re.compile(
    r"\[(?:Image|Video|Audio|File|PDF):\s*source:",
    re.I,
)


def media_was_omitted(prompt):
    text = prompt or ""
    return _OMITTED_MEDIA in text or _SOURCE_MARK.search(text) is not None


def _unwrap_paths(text):
    """ZCode wraps a Windows path in the middle of the file name."""
    prev = None
    text = text or ""
    while text != prev:
        prev = text
        text = re.sub(r"(?<=[A-Za-z0-9_\\.:-])\r?\n(?=[A-Za-z0-9_])", "", text)
    return text


def recover_local_files(prompt):
    """The client dropped the bytes but left the local path. Read that file."""
    if not media_was_omitted(prompt):
        return []
    files = []
    seen = set()
    for match in _WIN_FILE.finditer(_unwrap_paths(prompt)):
        path = match.group(0)
        if path in seen or not os.path.isfile(path):
            continue
        size = os.path.getsize(path)
        if size <= 0 or size > _FILE_LIMIT:
            continue
        seen.add(path)
        ext = path.rsplit(".", 1)[-1].lower()
        kind, mime = _FILE_KIND.get(ext, ("file", "application/octet-stream"))
        with open(path, "rb") as handle:
            data = handle.read()
        files.append({
            "kind": kind,
            "data": data,
            "mime": mime,
            "name": os.path.basename(path),
            "url": "",
        })
    return files


def strip_omitted_media(prompt):
    text = _unwrap_paths(prompt or "")
    text = re.sub(r"\[Attached [^\]]*\]", "", text, flags=re.I)
    text = re.sub(
        r"\[Media omitted from provider request because the selected model does not support [^\]]+\]",
        "",
        text,
        flags=re.I,
    )
    text = re.sub(r"\[(?:Image|Video|Audio|File|PDF):\s*source:[^\]]*\]", "", text, flags=re.I)
    return " ".join(text.split()).strip()


_ZCODE_REQUEST = re.compile(
    r"(?is)##\s*My request for(?:\s+ZCode)?\s*:\s*(.*)$"
)
_META_TAGS = (
    "in-app-browser-context",
    "ambient-ui-state",
    "system-reminder",
    "agent_transcript",
    "agent-context",
    "memory-skill-reminder",
    "media-output-reminder",
    "async-audit",
    "mcode-tools-master-reminder",
)
_AMBIENT_BLOCK = re.compile(
    r"(?is)<(%s)\b[^>]*>.*?</\1\s*>" % "|".join(_META_TAGS)
)
_AMBIENT_ORPHAN = re.compile(
    r"(?is)</?(?:%s)\b[^>]*>" % "|".join(_META_TAGS)
)
_CHECKPOINT_REQ = re.compile(
    r"(?is)\bCheckpoint\s+control\s*:\s*.*?(?:"
    r"required by the system prompt\.?|"
    r"(?:eight\s+)?checkpoint sections[^\n]*\.?"
    r")\s*"
)
_SECTION_HEAD = (
    r"Identity\s*&\s*Role|Time\s+Anchor|Location\s*&\s*User\s+Context|"
    r"Content\s+Boundaries|Medical\s+Rules|Financial\s+Rules|"
    r"Memory\s+Rules|Output\s+Style"
)
_CHECKPOINT_SECTIONS = re.compile(
    r"(?is)(?:(?:^|\n)\s*(?:%s)\s*:[^\n]*"
    r"(?:\n(?!\s*(?:%s)\s*:)[^\n]*)*){2,}" % (_SECTION_HEAD, _SECTION_HEAD)
)
WEB_META_SKIP = "（网页通道已忽略客户端压缩/摘要）"


def strip_client_wrappers(prompt):
    """剥掉编程工具塞进来的环境块、压缩指令和摘要，只留用户真正要说的话。"""
    text = (prompt or "").strip()
    if not text:
        return ""
    m = _ZCODE_REQUEST.search(text)
    if m:
        text = (m.group(1) or "").strip()
    for _ in range(8):
        nxt = _AMBIENT_BLOCK.sub("", text)
        if nxt == text:
            break
        text = nxt
    text = _AMBIENT_ORPHAN.sub("", text)
    text = _CHECKPOINT_REQ.sub("", text)
    text = _CHECKPOINT_SECTIONS.sub("", text)
    text = re.sub(r"(?im)^\s*##\s*My request for(?:\s+ZCode)?\s*:\s*", "", text)
    text = re.sub(r"(?im)^\s*User\s+message\s*:\s*", "", text)
    return text.strip()


def last_user_text(messages):
    last = None
    for message in messages or []:
        role = (field(message, "role") or "user").lower()
        if role == "user":
            last = message
    if last is None:
        return ""
    text, _files = parse_content(field(last, "content"))
    return (text or "").strip()


def is_web_meta_noise(text):
    """剥完后是否只剩客户端压缩/摘要/reminder（无真实用户话）。"""
    raw = (text or "").strip()
    if not raw:
        return False
    if strip_client_wrappers(raw):
        return False
    if _CHECKPOINT_REQ.search(raw) or re.search(r"(?i)\bCheckpoint\s+control\s*:", raw):
        return True
    if _CHECKPOINT_SECTIONS.search(raw) or _AMBIENT_BLOCK.search(raw):
        return True
    return False


def collect_messages(messages):
    """网页通道只用最后一条用户消息；不接历史、不接 checkpoint/reminder。"""
    last = None
    for message in messages or []:
        role = (field(message, "role") or "user").lower()
        if role == "user":
            last = message
    if last is None:
        return "", []
    text, files = parse_content(field(last, "content"))
    text = strip_client_wrappers((text or "").strip())
    if len(text) > LATEST_MAX:
        text = _clip(text, LATEST_MAX, "tail")
    return text, files


def extra_refs(*values):
    files = []
    for value in values:
        if not value:
            continue
        if isinstance(value, list):
            for item in value:
                add_image(files, item)
        else:
            add_image(files, value)
    return files
