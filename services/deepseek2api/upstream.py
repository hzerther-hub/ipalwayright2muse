# -*- coding: utf-8 -*-
"""Replay a logged-in DeepSeek web session as a chat completion.

Each call creates a web chat session, solves the PoW challenge, then reads
the SSE stream. Cookie and token values stay in the account file.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import socket
import sys
import urllib.parse

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from web2api import pow as ds_pow  # noqa: E402

SITE = "https://chat.deepseek.com"
SESSION_PATH = "/api/v0/chat_session/create"
CHALLENGE_PATH = "/api/v0/chat/create_pow_challenge"
COMPLETION_PATH = "/api/v0/chat/completion"
DELETE_PATH = "/api/v0/chat_session/delete"


class UpstreamError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type", "text") == "text":
                parts.append(item.get("text") or "")
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def render_prompt(messages):
    rows = []
    for message in messages or []:
        role = getattr(message, "role", None) or (message.get("role") if isinstance(message, dict) else "") or "user"
        content = getattr(message, "content", None)
        if content is None and isinstance(message, dict):
            content = message.get("content")
        text = message_text(content).strip()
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


def _headers(account, accept="application/json"):
    token = (account.get("token") or "").strip()
    if not token:
        raise UpstreamError(503, "DeepSeek 账号没有网页 token，请重新打开登录窗口")
    headers = {
        "authorization": "Bearer " + token,
        "content-type": "application/json",
        "origin": SITE,
        "referer": SITE + "/",
        "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/160.0.0.0 Safari/537.36"),
        "x-client-platform": "web",
        "x-client-locale": "zh_CN",
        "accept": accept,
    }
    cookies = account.get("cookies") or {}
    if cookies:
        headers["cookie"] = "; ".join("%s=%s" % (k, v) for k, v in cookies.items())
    return headers


def _session():
    http = requests.Session()
    http.trust_env = False
    import proxy_switch
    url = proxy_switch.url_for("deepseek")
    if url:
        http.proxies = {"http": url, "https": url}
    return http


def _biz_message(resp):
    try:
        body = resp.json()
    except ValueError:
        return "DeepSeek 网页返回 HTTP %s" % resp.status_code
    msg = ""
    if isinstance(body, dict):
        data = body.get("data")
        if isinstance(data, dict):
            msg = data.get("biz_msg") or data.get("message") or ""
        msg = msg or body.get("msg") or body.get("message") or ""
    msg = str(msg or "").strip()
    if not msg or len(msg) > 160:
        return "DeepSeek 网页返回 HTTP %s" % resp.status_code
    return msg


def _check(resp, what):
    if resp.status_code in (401, 403):
        raise UpstreamError(502, "DeepSeek 网页登录已失效，请重新打开登录窗口")
    if resp.status_code >= 400:
        raise UpstreamError(502, "%s失败：%s" % (what, _biz_message(resp)))
    try:
        body = resp.json()
    except ValueError:
        raise UpstreamError(502, "%s失败：DeepSeek 没有返回 JSON" % what)
    if not isinstance(body, dict):
        # 返回的不是一个对象：包一层，别让调用方 .get() 报 AttributeError
        return {"raw": body}
    if body.get("code") not in (None, 0):
        message = _biz_message(resp)
        if "INVALID_TOKEN" in message or "Missing Token" in message:
            raise UpstreamError(502, "DeepSeek 网页登录已失效，请在登录窗口重新登录")
        raise UpstreamError(502, "%s失败：%s" % (what, message))
    return body


def _pow_header(http, headers, target_path=COMPLETION_PATH):
    try:
        resp = http.post(
            SITE + CHALLENGE_PATH,
            headers=headers,
            json={"target_path": target_path},
            timeout=30,
        )
    except requests.Timeout:
        raise UpstreamError(504, "向 DeepSeek 申请 PoW 超时")
    except requests.RequestException:
        raise UpstreamError(502, "连不上 DeepSeek 网页")
    body = _check(resp, "申请 PoW")
    challenge = ((body.get("data") or {}).get("biz_data") or {}).get("challenge") or {}
    solved = ds_pow.solve(challenge)
    if not solved:
        raise UpstreamError(502, "PoW 求解失败。确认本机有 Node，并且 wasm 能下载")
    return base64.b64encode(
        json.dumps(solved, separators=(",", ":")).encode()
    ).decode()


def _public_url_ok(url):
    """只放行公网 http(s) 链接：内网/回环/链路本地一律不下载（防 SSRF）。"""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise UpstreamError(400, "参考文件链接只支持 http/https")
    host = parsed.hostname or ""
    if not host:
        raise UpstreamError(400, "参考文件链接没有主机名")
    if os.environ.get("DEEPSEEK2API_ALLOW_PRIVATE_URL") == "1":
        return url
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError) as exc:
        raise UpstreamError(400, "参考文件链接的主机名解析不了") from exc
    for info in infos:
        try:
            addr = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_reserved or addr.is_multicast or addr.is_unspecified):
            raise UpstreamError(400, "参考文件链接指向内网地址，不允许")
    return url


def _fetch_reference(http, url, mime):
    """下载参考文件：只走公网 http(s)，出错抛干净的错误，不把异常漏成 500。"""
    _public_url_ok(url)
    try:
        fetched = http.get(url, timeout=60)
    except requests.Timeout as exc:
        raise UpstreamError(504, "下载参考文件超时") from exc
    except requests.RequestException as exc:
        raise UpstreamError(502, "下载参考文件失败：%s" % str(exc)[:80]) from exc
    try:
        if fetched.status_code >= 400:
            raise UpstreamError(502, "下载参考文件失败（HTTP %s）" % fetched.status_code)
        payload = fetched.content
        mime = fetched.headers.get("content-type") or mime
    finally:
        fetched.close()
    return payload, mime


def upload_files(account, http, headers, files):
    ids = []
    for item in files or []:
        payload = item.get("data")
        name = item.get("name") or "file.bin"
        mime = item.get("mime") or "application/octet-stream"
        if not payload and item.get("url"):
            payload, mime = _fetch_reference(http, item["url"], mime)
        if not payload:
            raise UpstreamError(400, "参考文件是空的")
        pow_header = _pow_header(http, headers, "/api/v0/file/upload_file")
        send = {k: v for k, v in headers.items() if k.lower() != "content-type"}
        send["x-ds-pow-response"] = pow_header
        send["accept"] = "application/json"
        try:
            resp = http.post(
                SITE + "/api/v0/file/upload_file",
                headers=send,
                files={"file": (name, payload, mime)},
                timeout=120,
            )
        except requests.RequestException:
            raise UpstreamError(502, "上传到 DeepSeek 失败")
        body = _check(resp, "上传文件")
        biz = (body.get("data") or {}).get("biz_data") or {}
        file_id = (biz.get("file") or {}).get("id") or biz.get("file_id") or biz.get("id")
        if not file_id:
            raise UpstreamError(502, "DeepSeek 上传成功但没有返回文件 id")
        ids.append(file_id)
    return ids


def open_completion(account, prompt, thinking, files=None):
    """Return (response, session_id, http). Caller closes the response."""
    headers = _headers(account)
    http = _session()
    try:
        created = http.post(
            SITE + SESSION_PATH,
            headers=headers,
            json={"character_id": None},
            timeout=30,
        )
    except requests.Timeout:
        raise UpstreamError(504, "创建 DeepSeek 会话超时")
    except requests.RequestException:
        raise UpstreamError(502, "连不上 DeepSeek 网页")
    body = _check(created, "创建会话")
    biz = (body.get("data") or {}).get("biz_data") or {}
    session_id = ((biz.get("chat_session") or {}).get("id")
                  or biz.get("id") or biz.get("chat_session_id"))
    if not session_id:
        raise UpstreamError(502, "DeepSeek 没有返回会话 id")
    file_ids = upload_files(account, http, headers, files)
    pow_header = _pow_header(http, headers)
    send = dict(headers)
    send["x-ds-pow-response"] = pow_header
    send["accept"] = "text/event-stream"
    try:
        resp = http.post(
            SITE + COMPLETION_PATH,
            headers=send,
            json={
                "chat_session_id": session_id,
                "parent_message_id": None,
                "prompt": prompt,
                "ref_file_ids": file_ids,
                "thinking_enabled": bool(thinking),
                "search_enabled": False,
            },
            timeout=180,
            stream=True,
        )
    except requests.Timeout:
        _delete_session(http, headers, session_id)
        raise UpstreamError(504, "DeepSeek 对话超时")
    except requests.RequestException:
        _delete_session(http, headers, session_id)
        raise UpstreamError(502, "DeepSeek 对话请求失败")
    if resp.status_code in (401, 403):
        resp.close()
        _delete_session(http, headers, session_id)
        raise UpstreamError(502, "DeepSeek 网页登录已失效，请重新打开登录窗口")
    if resp.status_code >= 400:
        message = _biz_message(resp)
        resp.close()
        _delete_session(http, headers, session_id)
        raise UpstreamError(502, "对话失败：" + message)
    return resp, session_id, http, headers


def _delete_session(http, headers, session_id):
    if not session_id:
        return
    try:
        http.post(
            SITE + DELETE_PATH,
            headers=headers,
            json={"chat_session_id": session_id},
            timeout=15,
        )
    except requests.RequestException:
        pass


def probe(account):
    headers = _headers(account)
    http = _session()
    try:
        resp = http.post(
            SITE + CHALLENGE_PATH,
            headers=headers,
            json={"target_path": COMPLETION_PATH},
            timeout=30,
        )
    except requests.Timeout:
        raise UpstreamError(504, "DeepSeek 会话检测超时")
    except requests.RequestException:
        raise UpstreamError(502, "连不上 DeepSeek 网页")
    _check(resp, "检测会话")
    return True


class StreamParser:
    """Turn DeepSeek's path/operation SSE frames into text deltas.

    Content arrives as APPEND on ``response/fragments/-1/content``. Later
    frames omit the path and only carry ``v``. A THINK fragment is reasoning;
    a RESPONSE fragment is the answer. A later snapshot of the fragment list
    may repeat text already streamed, so only the new suffix is emitted.
    """

    def __init__(self):
        self.fragments = []
        self.path = ""
        self.op = ""

    def feed(self, frame):
        found = []
        self._apply(frame, found)
        return found

    def _apply(self, frame, found):
        if not isinstance(frame, dict):
            return
        if frame.get("p"):
            self.path = frame["p"]
        if frame.get("o"):
            self.op = frame["o"]
        path = self.path
        op = self.op
        value = frame.get("v")

        if isinstance(value, dict) and isinstance(value.get("response"), dict):
            self._replace((value["response"].get("fragments") or []), found)
            return
        if path == "response/fragments" and isinstance(value, list) and value and isinstance(value[0], dict) and "type" in value[0]:
            if op == "APPEND":
                self._append_fragments(value, found)
            else:
                self._replace(value, found)
            return
        if isinstance(value, list) and value and all(isinstance(item, dict) and ("p" in item or "o" in item) for item in value):
            for item in value:
                self._apply(item, found)
            return
        if isinstance(value, str) and "fragments" in path and path.endswith("/content"):
            self._append_text(path, value, found)

    def _append_text(self, path, text, found):
        if not text:
            return
        index = _fragment_index(path)
        if index < 0 or index >= len(self.fragments):
            index = len(self.fragments) - 1
        if index < 0:
            self.fragments.append({"id": None, "type": "RESPONSE", "text": ""})
            index = 0
        frag = self.fragments[index]
        frag["text"] += text
        _emit(frag["type"], text, found)

    def _append_fragments(self, items, found):
        for item in items:
            frag = {"id": item.get("id"), "type": item.get("type") or "RESPONSE", "text": ""}
            self.fragments.append(frag)
            self._emit_suffix(frag, item.get("content") or "", found)

    def _replace(self, items, found):
        previous = {frag["id"]: frag for frag in self.fragments if frag.get("id") is not None}
        merged = []
        for item in items:
            if not isinstance(item, dict):
                continue
            fid = item.get("id")
            frag = previous.get(fid) if fid is not None else None
            if frag is None:
                frag = {"id": fid, "type": item.get("type") or "RESPONSE", "text": ""}
            else:
                frag["type"] = item.get("type") or frag["type"]
            self._emit_suffix(frag, item.get("content") or "", found)
            merged.append(frag)
        if merged:
            self.fragments = merged

    def _emit_suffix(self, frag, text, found):
        previous = frag["text"]
        if text.startswith(previous):
            delta = text[len(previous):]
        elif not previous:
            delta = text
        else:
            delta = ""
        if delta:
            frag["text"] += delta
            _emit(frag["type"], delta, found)
        elif text and text != previous:
            frag["text"] = previous + text
            _emit(frag["type"], text, found)


def _fragment_index(path):
    parts = (path or "").split("/")
    try:
        raw = parts[parts.index("fragments") + 1]
    except (ValueError, IndexError):
        return -1
    if raw == "-1":
        return -1
    try:
        return int(raw)
    except ValueError:
        return -1


def _emit(fragment_type, text, found):
    if not text:
        return
    if fragment_type == "THINK":
        found.append(("reasoning", text))
    elif fragment_type in ("RESPONSE", "", None):
        found.append(("content", text))


def iter_deltas(resp):
    parser = StreamParser()
    event = ""
    for raw in resp.iter_lines(decode_unicode=True):
        if not raw:
            continue
        line = raw.strip()
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
            continue
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            frame = json.loads(payload)
        except ValueError:
            continue
        if event == "error":
            message = ""
            if isinstance(frame, dict):
                message = frame.get("message") or frame.get("msg") or ""
            raise UpstreamError(502, "DeepSeek 中断了对话" + (("：" + str(message)[:120]) if message else ""))
        for kind, text in parser.feed(frame):
            yield kind, text


def collect(resp):
    content = []
    reasoning = []
    for kind, text in iter_deltas(resp):
        if kind == "reasoning":
            reasoning.append(text)
        else:
            content.append(text)
    return "".join(content), "".join(reasoning)


def _self_check():
    parser = StreamParser()
    frames = [
        {"v": {"response": {"fragments": [{"id": 1, "type": "RESPONSE", "content": "你"}]}}},
        {"p": "response/fragments/-1/content", "o": "APPEND", "v": "好"},
        {"v": "呀"},
        {"p": "response/status", "o": "SET", "v": "FINISHED"},
    ]
    content = []
    for frame in frames:
        for kind, text in parser.feed(frame):
            assert kind == "content"
            content.append(text)
    assert "".join(content) == "你好呀", content

    parser = StreamParser()
    frames = [
        {"v": {"response": {"fragments": [{"id": 1, "type": "THINK", "content": "想"}]}}},
        {"p": "response/fragments/-1/content", "o": "APPEND", "v": "一下"},
        {"p": "response/fragments/-1/elapsed_secs", "o": "SET", "v": 1.2},
        {"p": "response/fragments", "v": [
            {"id": 1, "type": "THINK", "content": "想一下"},
            {"id": 2, "type": "RESPONSE", "content": "2"},
        ]},
    ]
    content, reasoning = [], []
    for frame in frames:
        for kind, text in parser.feed(frame):
            (reasoning if kind == "reasoning" else content).append(text)
    assert "".join(reasoning) == "想一下", reasoning
    assert "".join(content) == "2", content
