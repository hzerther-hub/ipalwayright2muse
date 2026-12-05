# -*- coding: utf-8 -*-
"""官方免费 API 档位的接入层（API Key 模式）。

Groq / OpenRouter / GitHub Models / 智谱 Flash / 硅基流动，都是 OpenAI 兼容的
/chat/completions。key 存 data/api-keys.json（只存不打印），模型用
「provider/模型ID」调用，统一从 /v1/chat/completions 转发过去。
海外三家默认走 ChatGPT 那路代理，国内两家直连。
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

KEYS_FILE = os.path.join(media.WORKSPACE_DATA, "api-keys.json")

# 各家 key 的形态：用于从 Key 标签页面自动捕获（用户创建后软件自己抓取）
# 形态要紧：太松会把页面里的随便一串字符当成 key 抓回去。
KEY_PATTERNS = {
    "openrouter": r"sk-or-v1-[0-9a-zA-Z-]{25,}",
    "groq": r"gsk_[0-9a-zA-Z]{20,}",
    "github": r"(?:github_pat_[0-9a-zA-Z_]{20,}|ghp_[0-9a-zA-Z]{20,})",
    "zhipu": r"[0-9a-fA-F]{32}\.[A-Za-z0-9]{16,}",
    "siliconflow": r"sk-[a-z0-9]{40,}",
    "gmail": r"[a-z]{4}(?: [a-z]{4}){3}",
    # openmusic key 形态官网没写死：认前缀（om- / openmusic_ / sk-），别认裸长串
    "openmusic": r"(?:om[-_][0-9a-zA-Z]{24,}|openmusic[-_][0-9a-zA-Z]{24,}|sk-[0-9a-zA-Z]{32,})",
    # sunoapi.org 的 key 带 sk- 前缀，必须带前缀才认
    "sunoapiorg": r"sk-[0-9a-zA-Z]{32,}",
}

PROVIDERS = {
    "groq": {
        "label": "Groq",
        "base": "https://api.groq.com/openai/v1",
        "key_url": "https://console.groq.com/keys",
        "proxy_site": "groq",
        "note": "约 1000 请求/天，开源模型，速度最快；模型 ID 以控制台为准（GET /models 实拉）",
        "models": [
            ("openai/gpt-oss-120b", "OpenAI 开源 120B"),
            ("openai/gpt-oss-20b", "OpenAI 开源 20B，更快"),
            ("qwen/qwen3.8-27b", "Qwen3.8 27B"),
        ],
    },
    "openrouter": {
        "label": "OpenRouter",
        "base": "https://openrouter.ai/api/v1",
        "key_url": "https://openrouter.ai/settings/keys",
        "proxy_site": "openrouter",
        "note": "免费模型 50 请求/天，充 $10 一次后 1000/天；免费池经常变（现 12 个），任意官方模型 ID 都能直传",
        "models": [
            ("nvidia/nemotron-3-ultra-550b-a55b:free", "Nemotron 550B 旗舰免费档"),
            ("google/gemma-4-31b-it:free", "Gemma 4 31B 免费档"),
            ("baidu/ernie-5.5-flash-preview:free", "文心 5.5 Flash 预览，中文友好"),
        ],
    },
    "github": {
        "label": "GitHub Models",
        "base": "https://models.github.ai/inference",
        "key_url": "https://github.com/settings/personal-access-tokens",
        "proxy_site": "github",
        "note": "GitHub 账号即可，低档模型约 150 请求/天；PAT 需勾 Models: read",
        "models": [
            ("openai/gpt-4.1-mini", "GPT-4.1 mini"),
            ("openai/gpt-4o-mini", "GPT-4o mini"),
            ("meta/Llama-3.3-70B-Instruct", "Llama 3.3 70B"),
        ],
    },
    "zhipu": {
        "label": "智谱 Flash",
        "base": "https://open.bigmodel.cn/api/paas/v4",
        "key_url": "https://open.bigmodel.cn/console/overview",
        "proxy_site": "zhipu",
        "note": "Flash 系列官方免费，国内直连；申请页打开控制台后，左侧找「API 密钥」",
        "models": [
            ("glm-4.5-flash", "GLM-4.5-Flash，官方免费"),
            ("glm-4-flash", "GLM-4-Flash，官方免费"),
        ],
    },
    "siliconflow": {
        "label": "硅基流动",
        "base": "https://api.siliconflow.cn/v1",
        "key_url": "https://cloud.siliconflow.cn/account/ak",
        "proxy_site": "siliconflow",
        "note": "一批小模型永久免费，国内直连",
        "models": [
            ("Qwen/Qwen2.5-7B-Instruct", "Qwen2.5 7B，免费档"),
            ("THUDM/glm-4-9b-chat", "GLM-4 9B，免费档"),
            ("deepseek-ai/DeepSeek-R1-Distill-Qwen-7B", "R1 蒸馏 7B，免费档"),
        ],
    },
    "gmail": {
        "label": "Gmail 应用密码",
        "base": "",
        "key_url": "https://mail.google.com/mail/u/0/#inbox",
        "proxy_site": None,
        "note": "可选项：验证码助手默认用右侧已登录的 Gmail 会话，无需此项。仅当想走 IMAP 通道时才需要（要过 Google 身份验证 + 开两步验证）",
        "models": [],
    },
    # kind=music：非 OpenAI 对话格式的生歌任务 API，走 music_generate 提交+轮询
    "openmusic": {
        "label": "OpenMusic API",
        "base": "https://www.openmusic.ai/openapi/v1",
        "key_url": "https://www.openmusic.ai/open-api/dashboard/keys",
        "proxy_site": "openmusic",
        "kind": "music",
        "note": "AI 生歌（Suno 类），付费 $0.10/首、新用户绑卡送 $0.50；key 在开发者后台 Keys 页创建。网页免费档（15 首/年）走 openmusic-music",
        "models": [
            ("V2_5", "V2.5 主力模型"),
            ("V2", "V2"),
            ("V1_PLUS", "V1+"),
            ("MurekaV8", "Mureka V8"),
            ("Lyria3Pro", "Google Lyria 3 Pro"),
            ("ElevenLabs", "ElevenLabs 音乐"),
        ],
    },
    # kind=music + health_path：Suno 转售 API，任务制生歌，余额查询免费验 key
    "sunoapiorg": {
        "label": "SunoAPI.org 应急",
        "base": "https://api.sunoapi.org/api/v1",
        "key_url": "https://sunoapi.org/api-key",
        "proxy_site": "sunoapiorg",
        "kind": "music",
        "health_path": "/generate/get-remaining-credits",
        "note": "Suno 官方模型的按量转售 API，$5=1000 credits 起充，全部通道挂了时兜底+跑测试用；key 在 sunoapi.org/api-key 创建。music-auto 的链尾",
        "models": [
            ("V6", "Suno V6 最新主力"),
            ("V6_WILD", "V6 WILD 实验版"),
            ("V6_MINI", "V6 MINI 轻量快"),
        ],
    },
}


class ProviderError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def load_keys():
    try:
        with open(KEYS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_keys(keys):
    os.makedirs(os.path.dirname(KEYS_FILE), exist_ok=True)
    tmp = KEYS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(keys, f, ensure_ascii=False, indent=1)
    os.replace(tmp, KEYS_FILE)


def key_of(provider):
    value = load_keys().get(provider) or ""
    if isinstance(value, list):
        value = value[0] if value else ""
    return str(value).strip()


def parse_model(model):
    """'groq/llama-3.3-70b-versatile' -> ('groq', 'llama-3.3-70b-versatile')。"""
    provider, _, rest = str(model or "").partition("/")
    if rest and provider in PROVIDERS:
        return provider, rest.strip()
    return None, None


def model_rows():
    """给 /v1/models 的行。配没配 key 都展示，调用时再提示去面板填。"""
    rows = []
    for pid, cfg in PROVIDERS.items():
        configured = bool(key_of(pid))
        for mid, desc in cfg["models"]:
            rows.append({
                "id": "%s/%s" % (pid, mid),
                "object": "model",
                "owned_by": cfg["label"],
                "description": "%s；%s" % (desc, "key 已配" if configured else "未配 key，到管理页填"),
            })
    return rows


# 「自动捕获」：点「申请」后监听 Key 标签，用户在网页上创建 key 的瞬间自动抓取入库
_CAPTURE = {"provider": "", "until": 0.0, "state": "", "tail": ""}
_CAPTURE_LOCK = threading.Lock()
_CAPTURE_STARTED = False


def set_capture_target(provider, minutes=15):
    if provider not in PROVIDERS:
        return
    with _CAPTURE_LOCK:
        _CAPTURE.update({"provider": provider, "until": time.time() + minutes * 60,
                         "state": "监听中：在右侧创建 key 后自动捕获", "tail": ""})


def capture_status():
    with _CAPTURE_LOCK:
        d = dict(_CAPTURE)
    d["label"] = PROVIDERS.get(d.get("provider") or "", {}).get("label", "")
    return d


def _dig_key_on_keytab(pattern):
    """在 Key 标签页里挖匹配形态的 key：文本节点 + React fiber + 输入框。"""
    import os
    import sys
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(os.path.dirname(here))  # 仓库根：services/deepseek2api → 上一级
    for path in (os.path.join(here, "lib"), os.path.join(repo, "lib"), repo):
        if path not in sys.path:
            sys.path.insert(0, path)
    from cdp import CDP, http_json  # noqa: E402
    try:
        tabs = http_json("http://127.0.0.1:9342/json/list", timeout=4)
    except Exception:  # noqa: BLE001
        return ""
    known = ("chat.deepseek.com", "chatgpt.com", "longcat.chat", "chatglm.cn",
             "doubao.com", "gemini.google.com", "mail.google.com", "jianying.com",
             "github.com", "sunoapi.org", "openmusic.ai", "groq.com", "bigmodel.cn",
             "127.0.0.1", "localhost")
    picked = None
    for t in tabs:
        if t.get("type") != "page" or not t.get("webSocketDebuggerUrl"):
            continue
        u = str(t.get("url") or "")
        if not u.startswith("http") or any(k in u for k in known):
            continue
        picked = t
        break
    if not picked:
        return ""
    page = None
    try:
        page = CDP(picked["webSocketDebuggerUrl"], timeout=15)
        js = """
(function(pat){
  const re = new RegExp(pat);
  const out = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const m = (walker.currentNode.textContent || '').match(re);
    if (m) out.push(m[0]);
  }
  const els = [...document.querySelectorAll('*')].filter(e => e.offsetParent !== null).slice(0, 4000);
  for (const el of els) {
    const fk = Object.keys(el).find(k => k.startsWith('__reactFiber'));
    let fiber = el[fk];
    let hops = 0;
    while (fiber && hops < 12) {
      try {
        const s = JSON.stringify(fiber.memoizedProps, (k, v) => typeof v === 'function' ? String(v).slice(0, 500) : v);
        if (s) { const m = s.match(re); if (m) out.push(m[0]); }
      } catch (e) {}
      fiber = fiber.return;
      hops++;
    }
  }
  for (const inp of document.querySelectorAll('input, textarea')) {
    const m = ((inp.value || '')).match(re);
    if (m) out.push(m[0]);
  }
  const uniq = [...new Set(out)].filter(s => s.length >= 20);
  return JSON.stringify(uniq.slice(0, 3));
})(%s)
""" % json.dumps(pattern)
        raw = page.js(js, timeout=20) or "[]"
        arr = json.loads(raw) if isinstance(raw, str) else []
        return (arr[0] if arr else "")
    except Exception:  # noqa: BLE001
        return ""
    finally:
        if page:
            page.close()


def start_capture_watcher():
    global _CAPTURE_STARTED
    if _CAPTURE_STARTED:
        return
    _CAPTURE_STARTED = True
    threading.Thread(target=_capture_loop, name="key-capture", daemon=True).start()


def _capture_loop():
    while True:
        time.sleep(3)
        with _CAPTURE_LOCK:
            provider = _CAPTURE.get("provider") or ""
            active = time.time() < float(_CAPTURE.get("until") or 0)
        if not provider or not active:
            continue
        pattern = KEY_PATTERNS.get(provider)
        if not pattern:
            continue
        found = _dig_key_on_keytab(pattern)
        if not found:
            continue
        with _CAPTURE_LOCK:
            stored = key_of(provider)
            if found == stored:
                _CAPTURE.update({"state": "已捕获（与现有相同）", "until": 0.0, "tail": found[-6:]})
                continue
            keys = load_keys()
            keys[provider] = found
            save_keys(keys)
            _CAPTURE.update({"state": "已自动捕获，模型立即可用", "until": 0.0,
                             "tail": found[-6:], "provider": provider})


def view():
    """管理页展示用，key 打码。"""
    rows = []
    for pid, cfg in PROVIDERS.items():
        key = key_of(pid)
        masked = (key[:6] + "…" + key[-4:]) if len(key) > 12 else ""
        rows.append({
            "id": pid,
            "label": cfg["label"],
            "key_url": cfg["key_url"],
            "note": cfg["note"],
            "configured": bool(key),
            "masked": masked,
        })
    return {"rows": rows}


# 通道健康检查缓存：60 秒内重复点「检测可用性」不重复打上游
_PING_CACHE = {}


def _ping_provider(pid, cfg, key):
    """对该家发一个几 token 的迷你对话，验证 key/模型/额度全链路。"""
    if cfg.get("kind") == "music":
        return _ping_music_provider(pid, cfg, key)
    payload = {
        "model": cfg["models"][0][0],
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 5,
    }
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    if pid == "openrouter":
        headers["HTTP-Referer"] = "http://127.0.0.1:18612/"
    try:
        resp = _session(cfg).post(cfg["base"] + "/chat/completions", headers=headers,
                                  json=payload, timeout=20)
    except requests.Timeout:
        return False, "超时（代理/网络）"
    except requests.RequestException:
        return False, "连不上（检查代理）"
    try:
        if resp.status_code == 200:
            return True, "可用"
        if resp.status_code in (401, 403):
            return False, "key 无效"
        if resp.status_code == 429:
            return False, "限流/超额"
        if resp.status_code == 404:
            return False, "模型 ID 过时"
        return False, "HTTP %s" % resp.status_code
    finally:
        resp.close()


def health():
    """逐家已配 key 的通道做真实小请求检测，60 秒缓存。返回 {provider: {ok, state}}。"""
    out = {}
    for pid, cfg in PROVIDERS.items():
        key = key_of(pid)
        if not cfg.get("models"):
            # 无对话模型的工具型条目（如 Gmail 应用密码）：只报配置状态
            out[pid] = {"ok": bool(key), "state": "已配置" if key else "未配置"}
            continue
        if not key:
            out[pid] = {"ok": False, "state": "未配 key"}
            continue
        cached = _PING_CACHE.get(pid)
        if cached and time.time() - cached[0] < 60:
            out[pid] = {"ok": cached[1], "state": cached[2]}
            continue
        try:
            ok, state = _ping_provider(pid, cfg, key)
        except Exception as exc:  # noqa: BLE001
            ok, state = False, "检测失败：%s" % str(exc)[:60]
        _PING_CACHE[pid] = (time.time(), ok, state)
        out[pid] = {"ok": ok, "state": state}
    return out


def save(incoming):
    keys = load_keys()
    for pid, key in (incoming or {}).items():
        if pid not in PROVIDERS:
            continue
        key = (key or "").strip()
        if key == "-":
            keys.pop(pid, None)
        elif key:
            keys[pid] = key
    save_keys(keys)
    return {"ok": True, "configured": sorted(p for p in PROVIDERS if key_of(p))}


def _session(cfg):
    http = requests.Session()
    http.trust_env = False
    site = cfg.get("proxy_site")
    if site:
        url = proxy_switch.url_for(site)
        if url:
            http.proxies = {"http": url, "https": url}
    return http


# 上游报错只回一句短消息：原始 body 里可能有内部地址、令牌，别整个透给客户端。
_SAFE_FIELDS = ("biz_msg", "msg", "message", "detail", "error", "errorMessage")
_URL_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")


def _safe_field(data, limit=120, default=""):
    """从上游返回的 dict 里挑一个短消息字段出来（链接一律抹掉）。"""
    if isinstance(data, dict):
        for key in _SAFE_FIELDS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return _URL_RE.sub("[地址已隐去]", value.strip())[:limit]
    return default


def _safe_detail(resp, limit=120):
    """上游错误响应里的安全短消息（取不到就给通用说法）。"""
    try:
        data = resp.json()
    except ValueError:
        data = None
    return _safe_field(data, limit) or "上游没有给出错误说明"


def _ping_music_provider(pid, cfg, key):
    """音乐型 API（openmusic）：用免费的任务状态查询验 key，不花钱。"""
    if cfg.get("health_path"):
        return _ping_music_balance(pid, cfg, key)
    body = {"unique_id": "healthcheck-probe"}
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    try:
        resp = _session(cfg).post(cfg["base"] + "/music/tasks/status",
                                  headers=headers, json=body, timeout=20)
    except requests.Timeout:
        return False, "超时（代理/网络）"
    except requests.RequestException:
        return False, "连不上（检查代理）"
    try:
        data = resp.json()
    except ValueError:
        data = {}
    resp.close()
    message = _safe_field(data, 60) or ("HTTP %s" % resp.status_code)
    if resp.status_code in (401, 403) or data.get("code") in (401, 403):
        return False, "key 无效"
    if resp.status_code >= 500:
        return False, "上游 HTTP %s" % resp.status_code
    if resp.status_code == 429:
        return False, "限流/超额"
    # 认证通过后，查不存在任务也会给出业务错误（如 task not found）——key 有效
    return True, "key 有效（%s）" % message[:40]


def _ping_music_balance(pid, cfg, key):
    """带 health_path 的音乐 API（sunoapi.org）：GET 免费余额接口验 key + 报余额。"""
    headers = {"Authorization": "Bearer " + key}
    try:
        resp = _session(cfg).get(cfg["base"] + cfg["health_path"],
                                 headers=headers, timeout=20)
    except requests.Timeout:
        return False, "超时（代理/网络）"
    except requests.RequestException:
        return False, "连不上（检查代理）"
    try:
        data = resp.json()
    except ValueError:
        data = {}
    resp.close()
    if resp.status_code in (401, 403) or data.get("code") in (401, 403):
        return False, "key 无效"
    if resp.status_code == 429 or data.get("code") == 429:
        return True, "key 有效，积分不足（429）"
    if resp.status_code >= 400:
        return False, "HTTP %s：%s" % (resp.status_code, str(data.get("msg") or "")[:60])
    if isinstance(data.get("code"), int) and data["code"] not in (200, 0):
        return False, str(data.get("msg") or data["code"])[:60]
    credits = ((data.get("data") or {}).get("credits"))
    return True, "key 有效，余额 %s credits" % (credits if credits is not None else "?")


def music_payload(model, prompt, instrumental=None, n=None, duration=None,
                  duration_ms=None, vocal_gender=None, title=None, style=None,
                  lyrics=None, negative_tags=None):
    """按 openmusic 官方 API 的请求体规范清洗参数（长度/范围裁剪）。"""
    payload = {"model": model or "V2_5", "mode": "simple", "prompt": (prompt or "")[:5000]}
    if lyrics or title:
        payload["mode"] = "custom"
    if instrumental is not None:
        payload["instrumental"] = bool(instrumental)
    if n:
        payload["n"] = max(1, min(int(n), 3))
    if duration:
        payload["duration"] = max(10, min(int(duration), 360))
    if duration_ms:
        payload["duration_ms"] = max(3000, min(int(duration_ms), 600000))
    if vocal_gender in ("m", "f", "male", "female"):
        payload["vocal_gender"] = "m" if vocal_gender.startswith("m") else "f"
    if title:
        payload["title"] = title[:100]
    if style:
        payload["style"] = style[:1000]
    if lyrics:
        payload["lyrics"] = lyrics[:5000]
    if negative_tags:
        payload["negative_tags"] = negative_tags[:500]
    return payload


def music_generate(provider, payload, timeout=600):
    """openmusic 官方 API：提交生歌任务并轮询到完成。

    payload 是清洗后的请求体（model/mode/prompt/instrumental/n/...）。
    返回最终 data（含 songs 列表）。任务失败抛 ProviderError。
    """
    cfg = PROVIDERS[provider]
    key = key_of(provider)
    if not key:
        raise ProviderError(503, "先在管理页「API Key 接入」里填 %s 的 key" % cfg["label"])
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    http = _session(cfg)
    try:
        resp = http.post(cfg["base"] + "/music/generate", headers=headers,
                         json=payload, timeout=60)
    except requests.Timeout:
        raise ProviderError(504, "%s 提交任务超时" % cfg["label"])
    except requests.RequestException:
        raise ProviderError(502, "连不上 %s，检查代理设置" % cfg["label"])
    if resp.status_code >= 400:
        detail = _safe_detail(resp)
        resp.close()
        if resp.status_code in (401, 403):
            raise ProviderError(502, "%s 的 key 无效或没权限" % cfg["label"])
        if resp.status_code == 429:
            raise ProviderError(502, "%s 限流或超额" % cfg["label"])
        raise ProviderError(502, "%s 提交失败 HTTP %s：%s" % (cfg["label"], resp.status_code, detail))
    try:
        body = resp.json()
        resp.close()
    except ValueError:
        resp.close()
        raise ProviderError(502, "%s 没有返回 JSON" % cfg["label"])
    if isinstance(body.get("code"), int) and body["code"] not in (0, 200):
        raise ProviderError(502, "%s 提交失败：%s" % (cfg["label"], body.get("message") or body["code"]))
    data = body.get("data") or {}
    task_id = (data.get("unique_id") or data.get("uniqueId")
               or data.get("task_id") or data.get("taskId") or "")
    if not task_id:
        # 有些实现同步返回结果
        songs = _music_songs(data)
        if songs:
            return {"songs": songs, "lyrics": _music_lyrics(data), "data": data}
        raise ProviderError(502, "%s 没有返回任务 id" % cfg["label"])

    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        time.sleep(5)
        try:
            probe = _music_task_status(http, cfg, headers, task_id)
        except ProviderError:
            raise
        except requests.RequestException as exc:
            last = str(exc)[:80]
            continue
        data = probe.get("data") or {}
        songs = _music_songs(data)
        done = bool(data.get("is_complete") or data.get("isComplete")) or bool(songs)
        failed = str(data.get("status") or "").lower() in ("failed", "error", "cancelled", "canceled")
        if failed:
            raise ProviderError(502, "%s 任务失败：%s"
                                % (cfg["label"], _safe_field(data, 80) or "未知原因"))
        if done:
            return {"songs": songs, "lyrics": _music_lyrics(data), "data": data}
        last = data.get("status") or "pending"
    raise ProviderError(504, "%s 生歌超时（最后状态 %s）" % (cfg["label"], last or "未知"))


def _music_task_status(http, cfg, headers, task_id):
    """查任务状态。请求体先试 {"unique_id": ...}，被参数错误拒绝时换 {"unique_ids": [...]}。"""
    base = cfg["base"] + "/music/tasks/status"
    for body in ({"unique_id": task_id}, {"unique_ids": [task_id]}):
        resp = http.post(base, headers=headers, json=body, timeout=30)
        if resp.status_code >= 500:
            resp.close()
            raise ProviderError(502, "%s 状态查询 HTTP %s" % (cfg["label"], resp.status_code))
        try:
            probe = resp.json()
        except ValueError:
            resp.close()
            raise ProviderError(502, "%s 状态查询没有返回 JSON" % cfg["label"])
        resp.close()
        code = probe.get("code")
        if resp.status_code in (401, 403) or code in (401, 403):
            raise ProviderError(502, "%s 的 key 无效" % cfg["label"])
        if resp.status_code == 429:
            raise ProviderError(502, "%s 限流或超额" % cfg["label"])
        if resp.status_code >= 400 or (isinstance(code, int) and code not in (0, 200)):
            message = str(probe.get("message") or resp.status_code)
            if "unique" in message.lower() or resp.status_code in (400, 422):
                continue  # 换下一种请求体形态
            raise ProviderError(502, "%s 状态查询失败：%s" % (cfg["label"], message[:120]))
        return probe
    raise ProviderError(502, "%s 状态查询请求体两种形态都被拒绝" % cfg["label"])


def _music_songs(data):
    """从任务数据里尽量宽容地抽歌曲（url 兼容 snake/camel 各种字段名）。"""
    if not isinstance(data, dict):
        return []
    songs = data.get("songs") or data.get("data") or data.get("items") or []
    if isinstance(songs, dict):
        songs = [songs]
    out = []
    for song in songs:
        if not isinstance(song, dict):
            continue
        audio = (song.get("audio_url") or song.get("audioUrl") or song.get("url")
                 or song.get("stream_audio_url") or song.get("streamAudioUrl")
                 or song.get("source_audio_url") or song.get("sourceAudioUrl") or "")
        if not audio:
            continue
        out.append({
            "url": audio,
            "title": song.get("title") or "",
            "duration": song.get("duration") or song.get("duration_s") or "",
            "cover": (song.get("cover_url") or song.get("coverUrl")
                      or song.get("image_url") or song.get("imageUrl") or ""),
        })
    return out


def _music_lyrics(data):
    if not isinstance(data, dict):
        return ""
    return str(data.get("lyrics") or "")


def sunoapiorg_generate(provider, prompt, instrumental=None, title=None,
                        style=None, lyrics=None, negative_tags=None,
                        model="V6", timeout=600):
    """sunoapi.org（Suno 转售 API）：提交生歌任务并轮询 record-info 到完成。

    callBackUrl 是官方必填项，传本机占位地址（我们靠轮询拿结果，不依赖回调）。
    返回 {"songs": [{url,title,duration,cover}], "lyrics": ""}。
    """
    cfg = PROVIDERS[provider]
    key = key_of(provider)
    if not key:
        raise ProviderError(503, "先在管理页「API Key 接入」里填 %s 的 key" % cfg["label"])
    prompt = str(prompt or "").strip()
    lyrics = str(lyrics or "").strip()
    if not prompt and not lyrics:
        raise ProviderError(400, "缺少歌曲描述")
    custom = bool(lyrics)
    payload = {
        "prompt": lyrics or prompt[:3000],
        "customMode": custom,
        "instrumental": bool(instrumental),
        "model": model or "V6",
        # 官方必填，但不依赖回调——只在本机回环里打一下，结果靠轮询
        "callBackUrl": "http://127.0.0.1:18612/v1/music-callback",
    }
    if custom:
        if style:
            payload["style"] = style[:1000]
        if title:
            payload["title"] = title[:80]
        if negative_tags:
            payload["negativeTags"] = negative_tags[:1000]
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    http = _session(cfg)
    try:
        resp = http.post(cfg["base"] + "/generate", headers=headers,
                         json=payload, timeout=60)
    except requests.Timeout:
        raise ProviderError(504, "%s 提交任务超时" % cfg["label"])
    except requests.RequestException:
        raise ProviderError(502, "连不上 %s，检查代理设置" % cfg["label"])
    try:
        body = resp.json()
        resp.close()
    except ValueError:
        resp.close()
        raise ProviderError(502, "%s 没有返回 JSON（HTTP %s）" % (cfg["label"], resp.status_code))
    code = body.get("code")
    if resp.status_code in (401, 403) or code in (401, 403):
        raise ProviderError(502, "%s 的 key 无效" % cfg["label"])
    if code == 429 or resp.status_code == 429:
        raise ProviderError(402, "%s 积分不足，去 sunoapi.org 充值" % cfg["label"])
    if code not in (200, 0):
        raise ProviderError(502, "%s 提交失败：%s" % (cfg["label"], body.get("msg") or code))
    task_id = ((body.get("data") or {}).get("taskId")) or ""
    if not task_id:
        raise ProviderError(502, "%s 没有返回 taskId" % cfg["label"])

    BAD = ("CREATE_TASK_FAILED", "GENERATE_AUDIO_FAILED", "CALLBACK_EXCEPTION",
           "SENSITIVE_WORD_ERROR")
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        time.sleep(6)
        try:
            probe = http.get(cfg["base"] + "/generate/record-info",
                             headers=headers, params={"taskId": task_id}, timeout=30)
        except requests.RequestException:
            continue
        try:
            body = probe.json()
        except ValueError:
            continue
        probe_code = body.get("code")
        if probe_code == 429:
            raise ProviderError(402, "%s 积分不足" % cfg["label"])
        if probe_code not in (200, 0):
            raise ProviderError(502, "%s 状态查询失败：%s"
                                % (cfg["label"], body.get("msg") or probe_code))
        data = body.get("data") or {}
        status = str(data.get("status") or "")
        last = status
        if status in BAD:
            raise ProviderError(502, "%s 任务失败：%s（%s）"
                                % (cfg["label"], status, str(data.get("errorMessage") or "")[:80]))
        if status == "SUCCESS":
            songs = []
            for clip in ((data.get("response") or {}).get("sunoData") or []):
                url = clip.get("audioUrl") or clip.get("streamAudioUrl") or ""
                if url:
                    songs.append({
                        "url": url,
                        "title": clip.get("title") or "",
                        "duration": clip.get("duration") or "",
                        "cover": clip.get("imageUrl") or "",
                    })
            if not songs:
                raise ProviderError(502, "%s 任务完成但没有音频地址" % cfg["label"])
            return {"songs": songs, "lyrics": "", "data": data}
    raise ProviderError(504, "%s 生歌超时（最后状态 %s）" % (cfg["label"], last or "未知"))


def chat(provider, payload):
    """转发 /chat/completions。payload 里的 model 已去掉 provider 前缀。

    流式返回原始响应（调用方逐块转发并 close），非流式返回解析好的 dict。
    """
    cfg = PROVIDERS[provider]
    key = key_of(provider)
    if not key:
        raise ProviderError(503, "先在管理页「API Key 接入」里填 %s 的 key" % cfg["label"])
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
    }
    if provider == "openrouter":
        headers["HTTP-Referer"] = "http://127.0.0.1:18612/"
        headers["X-Title"] = "deepseek2api"
    try:
        resp = _session(cfg).post(
            cfg["base"] + "/chat/completions",
            headers=headers,
            json=payload,
            timeout=180,
            stream=bool(payload.get("stream")),
        )
    except requests.Timeout:
        raise ProviderError(504, "%s 上游超时" % cfg["label"])
    except requests.RequestException:
        raise ProviderError(502, "连不上 %s，检查代理设置" % cfg["label"])
    if resp.status_code >= 400:
        detail = _safe_detail(resp)
        resp.close()
        if resp.status_code in (401, 403):
            raise ProviderError(502, "%s 的 key 无效或没权限" % cfg["label"])
        if resp.status_code == 429:
            raise ProviderError(502, "%s 限流或超额（429），免费额度用完或太快" % cfg["label"])
        raise ProviderError(502, "%s 返回 HTTP %s：%s" % (cfg["label"], resp.status_code, detail))
    if payload.get("stream"):
        return resp
    try:
        data = resp.json()
    except ValueError:
        resp.close()
        raise ProviderError(502, "%s 没有返回 JSON" % cfg["label"])
    resp.close()
    return data
