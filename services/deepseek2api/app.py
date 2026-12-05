# -*- coding: utf-8 -*-
"""deepseek2api — DeepSeek 网页版聊天，转成 OpenAI 兼容 API。

和 muse2api 同一个形态，但技术路线不同：

  muse2api      能力只在 UI 里（生图/生视频），必须驱动 Chromium 点按钮
  deepseek2api  网页版内部就有标准 chat 接口，直接调，不驱动 UI

内部接口是从网页版的 JS 包里扒出来的（tools/_probe_upstreams.py 可复现）：

  POST /api/v0/chat/completion             对话（SSE 流）
  POST /api/v0/chat/continue               续写
  POST /api/v0/chat/resume_stream          恢复流
  POST /api/v0/chat/create_pow_challenge   proof-of-work 挑战
  POST /api/v0/auth/ticket                 取 auth ticket

每个对话请求前要先过一道 PoW，答案由官方 wasm 求解（web2api/pow.py）。

**状态**：DeepSeek / ChatGPT / LongCat 网页对话已接到 /v1/chat/completions。
LongCat 图片、视频（含参考图、比例、风格、视频生成/续写）和深度研究也接到了。
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MEDIA_DIR = os.path.join(HERE, "data", "media")
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "web2api"))
sys.path.insert(0, os.path.join(REPO, "lib"))
# 项目自带 lib/（cdp.py 在这里）——REPO 推算到盘根时兜底
sys.path.insert(0, os.path.join(HERE, "lib"))

from typing import Any, NoReturn  # noqa: E402
import uuid  # noqa: E402

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from web2api.contract import ContractMixin  # noqa: E402
from web2api import sse as openai_sse  # noqa: E402
import api_providers  # noqa: E402
import checkin  # noqa: E402
import chatgpt  # noqa: E402
import doubao  # noqa: E402
import gemini  # noqa: E402
import reddit_post  # noqa: E402
import gmail_code  # noqa: E402
import jimeng  # noqa: E402
import longcat  # noqa: E402
import media  # noqa: E402
import mureka  # noqa: E402
import openmusic  # noqa: E402
import sunoapi  # noqa: E402
import upstream  # noqa: E402
import proxy_switch  # noqa: E402
import reddit  # noqa: E402
import web_login  # noqa: E402
import zhipu  # noqa: E402

SITE = "https://chat.deepseek.com"
COMPLETION_PATH = "/api/v0/chat/completion"
CHALLENGE_PATH = "/api/v0/chat/create_pow_challenge"


class DeepSeek2api(ContractMixin):
    service_name = "deepseek2api"
    models = [
        {"id": "deepseek-chat", "object": "model", "owned_by": "deepseek-web",
         "description": "DeepSeek 网页对话"},
        {"id": "deepseek-reasoner", "object": "model", "owned_by": "deepseek-web",
         "description": "DeepSeek 深度思考"},
        {"id": "chatgpt", "object": "model", "owned_by": "chatgpt-web",
         "description": "ChatGPT 网页对话"},
        {"id": "longcat-chat", "object": "model", "owned_by": "longcat-web",
         "description": "LongCat 对话"},
        {"id": "longcat-image", "object": "model", "owned_by": "longcat-web",
         "description": "LongCat 图片生成（参考图、比例、风格）"},
        {"id": "longcat-video", "object": "model", "owned_by": "longcat-web",
         "description": "LongCat 视频生成 / 视频续写（参考图、比例）"},
        {"id": "longcat-research", "object": "model", "owned_by": "longcat-web",
         "description": "LongCat 深度研究"},
        {"id": "doubao-chat", "object": "model", "owned_by": "doubao-web",
         "description": "豆包网页对话"},
        {"id": "doubao-image", "object": "model", "owned_by": "doubao-web",
         "description": "豆包图片生成（Seedream，网页版）"},
        {"id": "doubao-video", "object": "model", "owned_by": "doubao-web",
         "description": "豆包视频生成（Seedance，文生视频，会自动确认消耗额度）"},
        {"id": "zhipu-chat", "object": "model", "owned_by": "zhipu-web",
         "description": "智谱清言网页对话（GLM）"},
        {"id": "zhipu-image", "object": "model", "owned_by": "zhipu-web",
         "description": "智谱清言图片生成（CogView，网页版）"},
        {"id": "gemini-chat", "object": "model", "owned_by": "gemini-web",
         "description": "Gemini 网页对话"},
        {"id": "gemini-image", "object": "model", "owned_by": "gemini-web",
         "description": "Gemini 图片生成（网页免费档，英文提示词最稳）"},
        {"id": "reddit-post", "object": "model", "owned_by": "reddit-web",
         "description": "Reddit 发帖（页面驱动；首行 r/社区，次行标题，其余正文）"},
        {"id": "jimeng-image", "object": "model", "owned_by": "jimeng-web",
         "description": "即梦图片生成（Seedream，网页版；先在右侧标签登录即梦）"},
        {"id": "jimeng-video", "object": "model", "owned_by": "jimeng-web",
         "description": "即梦视频生成（Seedance，网页版；先在右侧标签登录即梦）"},
        {"id": "openmusic-music", "object": "model", "owned_by": "openmusic-web",
         "description": "OpenMusic 网页生歌（Suno 类；新账号 25 免费积分、一次任务扣 5 出 2 首；先在右侧标签登录 OpenMusic，提示词带「纯音乐」则纯音乐）"},
        {"id": "music-auto", "object": "model", "owned_by": "music-router",
         "description": "音乐智能路由：中文歌优先 Mureka；默认 Suno 主干 → OpenMusic 热备 → Mureka → SunoAPI.org 应急；失败自动降级，结果注明实际通道"},
        {"id": "mureka-music", "object": "model", "owned_by": "mureka-web",
         "description": "Mureka 网页生歌（昆仑万维，中文特化 + 每日免费金币，直调内部接口）"},
        {"id": "sunoapi-music", "object": "model", "owned_by": "sunoapi-self",
         "description": "SunoApi 自建账号池生歌（⚠️ 后果自付：免费档产物不可商用、账号池随时可能被风控；需自行部署 SunoApi 并设 SUNOAPI_BASE）"},
    ]
    data_dir = os.path.join(HERE, "data")
    key_env = "DEEPSEEK2API_KEY"

    def probe_account(self, account):
        if not account.get("token"):
            return {"ok": False, "message": "账号没有网页 token"}
        try:
            upstream.probe(account)
        except upstream.UpstreamError as exc:
            return {"ok": False, "message": exc.message}
        return {"ok": True, "message": "网页会话可用"}

    def proxy_test(self, account):
        proxy = account.get("proxy") or {}
        return {
            "ok": False,
            "proxy_configured": bool(proxy.get("server")),
            "proxy_reachable": False,
            "exit_ip": None,
            "session_ok": None,
            "message": "代理检测还没接上",
        }


svc = DeepSeek2api()
app = FastAPI(title="deepseek2api", version="0.2.0")

# 每日签到调度：桌面壳开着才会找到标签，当天已签自动跳过
checkin.start_scheduler()


def auth(authorization: str = Header(default=None)):
    token = (authorization or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    expected = svc.api_key()
    if not token or token != expected:
        raise HTTPException(
            401,
            "API Key 无效或缺失。填右上角的管理密钥，不是网页登录 token。")


# --------------------------------------------------------------------------
# 上游契约
# --------------------------------------------------------------------------

@app.get("/admin/status")
def status(_=Depends(auth)):
    return svc.contract_status()


def _win_clipboard_write(text):
    """直接写 Windows 系统剪贴板（QtWebEngine 内嵌浏览器的复制按钮写不进去，
    由后端 Python 代写，任何地方 Ctrl+V 都能粘贴）。PowerShell 最稳。"""
    import base64
    import subprocess
    b64 = base64.b64encode((text or "").encode("utf-8")).decode()
    cmd = ("Set-Clipboard -Value ([Text.Encoding]::UTF8.GetString("
           "[Convert]::FromBase64String('%s'))))" % b64)[:-1]
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                       capture_output=True, timeout=20)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or b"").decode("utf-8", errors="replace")[:120] or "写入剪贴板失败")


class ClipboardIn(BaseModel):
    text: str


@app.post("/admin/clipboard")
def clipboard_write(req: ClipboardIn, _=Depends(auth)):
    _win_clipboard_write(req.text or "")
    return {"ok": True, "len": len(req.text or "")}


class ProxySwitchIn(BaseModel):
    states: dict[str, bool] = Field(default_factory=dict)
    # 没带 proxy 就沿用已存的地址（带空串才表示清空）
    proxy: str | None = None


@app.get("/admin/proxy")
def get_proxy(_=Depends(auth)):
    return proxy_switch.view()


@app.get("/admin/proxy/geo")
def proxy_geo(_=Depends(auth)):
    """出口地理位置：代理出口 + 本机直连出口。"""
    return proxy_switch.geo()


@app.put("/admin/proxy")
def put_proxy(req: ProxySwitchIn, _=Depends(auth)):
    return proxy_switch.save(req.states, req.proxy)


@app.get("/admin/login/status")
def login_status(_=Depends(auth)):
    return web_login.status()


@app.post("/admin/login/{site_id}/open")
def login_open(site_id: str, _=Depends(auth)):
    result = web_login.open_site(site_id)
    if not result.get("ok") and result.get("message") == "没有这个站点":
        raise HTTPException(404, result["message"])
    return result


class AccountIn(BaseModel):
    label: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    expires: dict[str, int] = Field(default_factory=dict)
    proxy: dict | None = None
    token: str = ""


@app.post("/admin/accounts")
def add_account(req: AccountIn, _=Depends(auth)):
    return svc.contract_add_account(req.label, req.cookies, req.expires,
                                    req.proxy, req.token)


class AccountPatch(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    proxy: dict | None = None


@app.patch("/admin/accounts/{aid}")
def patch_account(aid: str, req: AccountPatch, _=Depends(auth)):
    return svc.contract_patch_account(aid, req.label, req.enabled, req.proxy)


@app.delete("/admin/accounts/{aid}")
def del_account(aid: str, _=Depends(auth)):
    return svc.contract_delete_account(aid)


@app.post("/admin/accounts/{aid}/proxy/test")
def test_account_proxy(aid: str, _=Depends(auth)):
    return svc.contract_proxy_test(aid)


@app.post("/admin/accounts/{aid}/test")
def test_account(aid: str, _=Depends(auth)):
    return svc.contract_probe_account(aid)


@app.get("/admin/connect")
def connect_info(request: Request, _=Depends(auth)):
    """给控制台展示调用地址和 Key，方便其它程序复制。

    必须鉴权：这个接口会回传真实的 API Key。少了 Depends(auth) 的话，
    任何能访问到本机端口的人都能直接拿到密钥。
    """
    base = str(request.base_url).rstrip("/")
    return {
        "base_url": base,
        "api_key": svc.api_key(),
        "chat_url": base + "/v1/chat/completions",
        "models_url": base + "/v1/models",
        "images_url": base + "/v1/images/generations",
        "videos_url": base + "/v1/videos",
        "options_url": base + "/v1/longcat/options",
    }


@app.get("/admin/apikey")
def get_apikey(request: Request, _=Depends(auth)):
    base = str(request.base_url).rstrip("/")
    return {
        "api_key": svc.api_key(),
        "base_url": base,
        "chat_url": base + "/v1/chat/completions",
        "models_url": base + "/v1/models",
        "images_url": base + "/v1/images/generations",
        "videos_url": base + "/v1/videos",
        "options_url": base + "/v1/longcat/options",
        "media_url": base + "/v1/media/{name}",
    }


@app.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(auth)):
    return svc.rotate_key()


class ApiKeysIn(BaseModel):
    keys: dict[str, str] = Field(default_factory=dict)


@app.get("/admin/apikeys")
def get_apikeys(_=Depends(auth)):
    return api_providers.view()


@app.put("/admin/apikeys")
def put_apikeys(req: ApiKeysIn, _=Depends(auth)):
    return api_providers.save(req.keys)


@app.post("/admin/openkey/{provider}")
def openkey(provider: str, _=Depends(auth)):
    """在右侧「Key」标签里打开对应厂商的 key 申请页，并监听创建动作自动捕获。"""
    url = api_providers.PROVIDERS.get(provider, {}).get("key_url")
    if not url:
        raise HTTPException(404, "没有这个 provider")
    web_login.open_url(url)
    api_providers.set_capture_target(provider)
    api_providers.start_capture_watcher()
    return {"ok": True, "url": url}


@app.get("/admin/capture/status")
def capture_status(_=Depends(auth)):
    return api_providers.capture_status()


WEB_CHANNEL_FILES = {
    "deepseek": lambda: svc.load_accounts(),
    "chatgpt": lambda: media.load_accounts(chatgpt.ACCOUNTS),
    "longcat": lambda: media.load_accounts(longcat.ACCOUNTS),
    "zhipu": lambda: media.load_accounts(zhipu.ACCOUNTS),
    "doubao": lambda: media.load_accounts(doubao.ACCOUNTS),
    "gemini": lambda: media.load_accounts(gemini.ACCOUNTS),
    "jimeng": lambda: media.load_accounts(os.path.join(media.WORKSPACE_DATA, "jimeng-accounts.json")),
    # 键名带 -web 后缀，避免覆盖 api_providers.health() 里 openmusic（官方 API）的状态
    "openmusic-web": lambda: media.load_accounts(os.path.join(media.WORKSPACE_DATA, "openmusic-accounts.json")),
    "mureka-web": lambda: media.load_accounts(os.path.join(media.WORKSPACE_DATA, "mureka-accounts.json")),
}


HELP_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>deepseek2api · 使用方式</title><style>
:root{--panel:#121a2b;--panel2:#0f1626;--line:#20293d;--text:#e7eaf3;--muted:#8590a8;--accent:#4f8cff}
*{box-sizing:border-box}
body{margin:0;color:var(--text);font:14px/1.7 "Segoe UI",system-ui,"Microsoft YaHei",sans-serif;
background:radial-gradient(1200px 600px at 15% -10%,#152140 0%,#0a0e17 55%) no-repeat,#0a0e17;min-height:100vh}
.wrap{max-width:860px;margin:0 auto;padding:34px 26px 60px}
h1{font-size:20px;margin:0 0 6px}
.sub{color:var(--muted);font-size:13px;margin:0 0 18px}
h3{font-size:15px;margin:22px 0 6px;color:var(--accent)}
p{margin:0 0 8px;color:var(--muted)}
code{font-family:ui-monospace,Consolas,monospace;font-size:12.5px;color:var(--text);
background:#0b1020;border:1px solid var(--line);border-radius:5px;padding:1px 6px}
b{color:var(--text)}
ul{margin:0 0 8px;padding-left:18px;color:var(--muted)}
li{margin:2px 0}
</style></head><body><div class="wrap">
<h1>deepseek2api · 使用方式</h1>
<p class="sub">把多家网页版 AI 和 5 家官方免费 API，统一成 OpenAI 兼容接口。左侧管理页配置，右侧标签登录各网站。</p>

<h3>① 给其它程序调用</h3>
<p>接口地址 <code>http://127.0.0.1:18612/v1/chat/completions</code>，Header 用 <code>Authorization: Bearer 管理密钥</code>（管理页右上角框里的 m2a_ 串）。模型列表 <code>GET /v1/models</code>（43 个）。任何聊天客户端（CherryStudio、NextChat、ZCode 等）填地址 + 密钥 + 模型名即可。</p>

<h3>② 模型命名</h3>
<p>网页回放直接用名字（<code>deepseek-chat</code>、<code>doubao-chat</code>、<code>gemini-chat</code>…）；API 档带前缀（<code>groq/openai/gpt-oss-120b</code>、<code>openrouter/…</code>、<code>github/openai/gpt-4.1-mini</code>、<code>zhipu/glm-4.5-flash</code>、<code>siliconflow/Qwen/…</code>、<code>openmusic/V2_5</code>、<code>sunoapiorg/V6</code>…）。AI 生歌另有专用端点 <code>POST /v1/audio/generations</code>（prompt 必填，可带 instrumental/title/style/lyrics/duration 等），模型可用 <code>music-auto</code> 智能路由。</p>

<h3>🎵 音乐供给矩阵（采购表 → 路由）</h3>
<table style="border-collapse:collapse;font-size:12.5px;color:var(--muted)">
<tr><th style="text-align:left;padding:2px 10px 2px 0">角色</th><th style="text-align:left;padding:2px 10px 2px 0">通道</th><th style="text-align:left;padding:2px 10px 2px 0">模型名</th><th style="text-align:left;padding:2px 10px 2px 0">策略</th></tr>
<tr><td>主干</td><td>Suno Pro 年付（¥643，250首）</td><td><code>sunoapi-music</code></td><td>默认出歌通道，现在就买；账号喂给自建 SunoApi 实例</td></tr>
<tr><td>扩容</td><td>Suno Premier 年付（¥1,930，1000首）</td><td><code>sunoapi-music</code></td><td>用户&gt;20 时替换 Pro</td></tr>
<tr><td>热备</td><td>OpenMusic 爱好版年付（¥1,688，250首）</td><td><code>openmusic-music</code> / <code>openmusic/V2_5</code></td><td>Suno 宕机/风控时接管；到 10 用户再买</td></tr>
<tr><td>中文特化</td><td>Mureka Pro（~¥840/年）</td><td><code>mureka-music</code></td><td>中文歌优先走它，国内人民币付款；有中文歌需求再加</td></tr>
<tr><td>应急</td><td>sunoapi.org（¥35 起，按量）</td><td><code>sunoapiorg/V6</code></td><td>全部挂了兜底、跑测试；顺手充 $5</td></tr>
<tr><td>零成本</td><td>Suno 免费 5 首/天 + Mureka 免费 4 首/天</td><td><code>music-auto</code>（demo 关键词自动走免费档）</td><td>不可商用——只做 demo、试听、宣传素材；<b>每日签到领积分</b>（管理页可手动触发）</td></tr>
</table>
<p><code>music-auto</code> 路由：中文歌 → Mureka 优先；带 demo/试听字样 → 免费档优先；其余 → Suno 主干 → OpenMusic 热备 → Mureka → SunoAPI.org 应急，失败自动降级，返回开头注明实际通道。</p>

<h3>③ 网页登录与验证码</h3>
<p>右侧标签里登录一次即可，凭证自动入库（管理页「网页登录」看状态，7 个站点）。遇到邮箱验证码：管理页点 <b>「Gmail 读验证码并自动填入」</b>（自动读 Gmail 最新验证码、填入并提交），或切到 <b>Gmail 标签</b>手动复制。</p>

<h3>④ API Key 接入（自动捕获）</h3>
<p>下拉选「API Key 接入」→ 点「申请」→ 右侧 Key 标签打开官网 → 登录并创建 key（创建后只显示一次也没关系）→ <b>软件 15 分钟内自动捕获并填入</b>，模型立即可用。也可手动复制粘贴。已配：groq / openrouter / github / siliconflow。</p>

<h3>⑤ 代理</h3>
<p>默认国内通道直连（DeepSeek / LongCat / 智谱 / 豆包 / 即梦 / 硅基流动），海外通道走代理（ChatGPT / Gemini / Gmail / GitHub / Groq / OpenRouter）。代理地址留空跟随系统代理。开关保存后 API 档立即生效；右侧浏览器标签需重启桌面壳生效。代理卡显示出口位置（国家/城市/IP）。</p>

<h3>⑥ 体检与测试</h3>
<p>「全部模型」点<b>「检测可用性」</b>逐通道体检（API 档真实验证 key/额度）；「功能测试」逐模型真实调用，失败带具体原因。生图/生视频测试会消耗对应平台额度。</p>

<h3>⑦ 额度备忘</h3>
<p>豆包图/视频：7 天滚动池（上次耗尽 11-28 02:23 恢复）；LongCat：每日次数；OpenRouter：50 次/天（充 $10 一次 → 永久 1000/天）；Groq：约 1000 次/天；智谱 Flash：官方免费；即梦：积分池与豆包独立；Gemini：网页宽松；OpenMusic：新账号 25 免费积分、一次生歌扣 5（出 2 首，约 5 次，实测已耗尽；换账号可续；每日签到可补）（<code>openmusic-music</code>），官方 API 另算钱（$0.10/首，新用户绑卡送 $0.50）；SunoApi：自建免费账号池（<code>sunoapi-music</code>，设环境变量 SUNOAPI_BASE 指向自建实例），⚠️ 后果自付——免费档产物不可商用、账号池随时可能被风控。</p>

<h3>⑧ 提醒</h3>
<p>不要关桌面窗口（凭证和登录态都在里面）；管理密钥别外传；即梦生成的视频是 HEVC 编码，浏览器内放不了属正常，下载后用 PotPlayer/VLC 播放；豆包图/视频测试额度恢复后再测。</p>

<h3>⑨ 保持账号健康</h3>
<p><b>时不时手动聊一下</b>：在右侧对应标签里亲手聊几句、点点生图/生视频/搜索——长期只有程序调用、没有任何人工使用痕迹，账号画像异常容易被平台风控。顺手动一动，反而更像真实用户，是对账号最好的养护。</p>

<h3>🎁 邀请好友 · LongCat 开放平台</h3>
<p>用下面的链接注册 <b>LongCat AI 开放平台</b>并完成实名认证，<b>你我各得 1000 万 Tokens</b>（叠加平台新人礼包最高可得 2000 万）；首购下单再返实付金额 5%。平台每天赠送 <b>1 分钟视频 + 100 张图片</b> 额度，体验 LongCat 最新模型（编程、推理、Agent 工具调用持续进化）。</p>
<p>邀请链接：<a href="https://longcat.chat/platform/product?inviteCode=DXT9A1JN" style="color:var(--accent)">https://longcat.chat/platform/product?inviteCode=DXT9A1JN</a><br>
邀请码：<code>DXT9A1JN</code>（注册时填入；完成实名后奖励到账——实名需本人身份证/人脸验证，无法代办）</p>
</div></body></html>"""


class OpenUrlIn(BaseModel):
    url: str


@app.post("/admin/openurl")
def openurl(req: OpenUrlIn, _=Depends(auth)):
    """在右侧「Key」标签里打开任意页面（帮助页/厂商官网等）。"""
    url = (req.url or "").strip()
    if not url.startswith("http"):
        raise HTTPException(400, "url 需要以 http 开头")
    web_login.open_url(url)
    return {"ok": True, "url": url}


@app.get("/help", response_class=HTMLResponse)
def help_page():
    return HTMLResponse(HELP_HTML, headers={"Cache-Control": "no-store"})


class VerifyCodeIn(BaseModel):
    target: str = "github.com"
    sender: str = "noreply@github.com"


@app.post("/admin/verifycode/fill")
def verifycode_fill(req: VerifyCodeIn, _=Depends(auth)):
    """Gmail 验证码助手：读最新验证码并自动填入右侧标签的验证表单。"""
    return gmail_code.read_and_fill(req.target, req.sender)


@app.get("/admin/models/health")
def models_health(_=Depends(auth)):
    """模型可用性检测：API 档逐家小请求实测（60s 缓存），网页档查凭据就绪。"""
    out = dict(api_providers.health())
    for chan, loader in WEB_CHANNEL_FILES.items():
        try:
            ok = bool(loader())
            out[chan] = {"ok": ok, "state": "凭据就绪" if ok else "未登录/无凭据"}
        except Exception as exc:  # noqa: BLE001
            out[chan] = {"ok": False, "state": "检测失败：%s" % str(exc)[:40]}
    try:
        out["sunoapi"] = {"ok": True, "state": sunoapi.status_hint() + " ⚠️后果自付"}
    except media.MediaError as exc:
        out["sunoapi"] = {"ok": False, "state": exc.message[:40]}
    except Exception as exc:  # noqa: BLE001
        out["sunoapi"] = {"ok": False, "state": "检测失败：%s" % str(exc)[:40]}
    return out


@app.post("/admin/checkin/run")
def checkin_run(_=Depends(auth)):
    """手动触发一次全站签到（逐标签点签到按钮，30s 左右返回）。"""
    return checkin.run_all(force=True)


@app.get("/admin/checkin/status")
def checkin_status(_=Depends(auth)):
    return checkin.load_status()


@app.get("/admin/reddit/promo")
def reddit_promo(_=Depends(auth)):
    """OpenMusic 社媒推广：从已登录标签抓专属推广链接（供 Reddit 文案生成用）。"""
    return reddit.promo_link()


class OmSongIn(BaseModel):
    id: str


@app.get("/admin/openmusic/songs")
def openmusic_songs(_=Depends(auth)):
    """OpenMusic 账号里已生成的歌（最新在前），供管理页读取/下载。"""
    try:
        return {"ok": True, "songs": openmusic.list_songs()}
    except media.MediaError as exc:
        raise HTTPException(exc.status, exc.message)


@app.post("/admin/openmusic/download")
def openmusic_download(req: OmSongIn, _=Depends(auth)):
    """把某首 OpenMusic 歌的 mp3 存到本地 data/openmusic-mp3/。"""
    try:
        path = openmusic.download_song(req.id)
    except media.MediaError as exc:
        raise HTTPException(exc.status, exc.message)
    return {"ok": True, "path": path}


def _admin_html() -> str:
    path = os.path.join(HERE, "admin.html")
    try:
        with open(path, encoding="utf-8") as f:
            html = f.read()
    except OSError:
        return ("<!doctype html><meta charset=utf-8><title>deepseek2api</title>"
                "<p>管理页面文件 admin.html 缺失。</p>")
    system = proxy_switch.system_proxy()
    return html.replace("__SYSTEM_PROXY__", system or "未检测到")


@app.get("/", response_class=HTMLResponse)
@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store"})


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    accounts = svc.load_accounts()
    usable = [a for a in accounts if a.get("enabled", True) and a.get("token")]
    return {
        "ok": True,
        "accounts": len(accounts),
        "usable": len(usable),
        "chatgpt": len(media.load_accounts(chatgpt.ACCOUNTS)),
        "longcat": len(media.load_accounts(longcat.ACCOUNTS)),
        "chat": True,
    }


# --------------------------------------------------------------------------
# OpenAI 兼容接口
# --------------------------------------------------------------------------

@app.get("/v1/models")
@app.get("/models")
def models(_=Depends(auth)):
    now = int(time.time())
    data = []
    for item in svc.models + api_providers.model_rows():
        row = dict(item)
        row.setdefault("object", "model")
        row.setdefault("created", now)
        data.append(row)
    return {"object": "list", "data": data}


class Message(BaseModel):
    role: str = "user"
    content: Any = ""


class ChatRequest(BaseModel):
    model: str = "deepseek-chat"
    messages: list[Message] = Field(default_factory=list)
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    aspect_ratio: str | None = None
    size: str | None = None
    style: str | None = None
    video_mode: str | None = None
    image: Any = None
    image_url: str | None = None
    reference_image: Any = None
    images: list | None = None
    # 生歌扩展参数（sunoapi-music 用；对其它通道无副作用）
    title: str | None = None
    lyrics: str | None = None
    instrumental: bool | None = None


class ImageRequest(BaseModel):
    prompt: str = ""
    model: str = "longcat-image"
    n: int = 1
    aspect_ratio: str | None = "16:9"
    size: str | None = None
    style: str | None = "default"
    image: Any = None
    image_url: str | None = None
    reference_image: Any = None
    images: list | None = None


class VideoRequest(BaseModel):
    prompt: str = ""
    model: str = "longcat-video"
    aspect_ratio: str | None = "16:9"
    size: str | None = None
    video_mode: str | None = "single"
    image: Any = None
    image_url: str | None = None
    reference_image: Any = None
    images: list | None = None
    video: Any = None
    video_url: str | None = None


class AudioRequest(BaseModel):
    prompt: str = ""
    model: str = "openmusic-music"
    n: int = 1
    instrumental: bool | None = None
    duration: int | None = None
    duration_ms: int | None = None
    vocal_gender: str | None = None
    title: str | None = None
    style: str | None = None
    lyrics: str | None = None
    negative_tags: str | None = None


def _raise(exc) -> NoReturn:
    """把上游异常翻成 HTTP 错误；标了 NoReturn，调用点后面的变量就算已经赋值。"""
    status = getattr(exc, "status", 502)
    message = getattr(exc, "message", str(exc))
    raise HTTPException(status, message)


def _which(model):
    name = (model or "").lower().strip()
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    if name.startswith("gpt") or name.startswith("chatgpt") or name == "o1":
        return "chatgpt"
    if name.startswith("gemini"):
        if "image" in name or "画图" in name:
            return "gemini-image"
        return "gemini-chat"
    if name.startswith("reddit"):
        return "reddit-post"
    if name.startswith("jimeng"):
        if "video" in name:
            return "jimeng-video"
        return "jimeng-image"
    if name.startswith("doubao"):
        if "video" in name:
            return "doubao-video"
        if "image" in name or "画图" in name:
            return "doubao-image"
        return "doubao-chat"
    if name.startswith("zhipu") or name.startswith("glm") or "chatglm" in name:
        if "image" in name or "画图" in name:
            return "zhipu-image"
        return "zhipu-chat"
    if name.startswith("longcat"):
        if "image" in name:
            return "longcat-image"
        if "video" in name:
            return "longcat-video"
        if "research" in name or "deep" in name:
            return "longcat-research"
        return "longcat-chat"
    if name.startswith("sunoapi"):
        return "sunoapi-music"
    if name.startswith("openmusic"):
        return "openmusic-music"
    if name.startswith("mureka"):
        return "mureka-music"
    if name in ("music-auto", "auto-music", "music", "song"):
        return "music-auto"
    if "reasoner" in name:
        return "deepseek-reasoner"
    return "deepseek-chat"


def _openai_text(model, text, reasoning=""):
    message = {"role": "assistant", "content": text or ""}
    if reasoning:
        message["reasoning_content"] = reasoning
    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:16],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _pieces(text, size=400):
    text = text or ""
    if not text:
        return
    for start in range(0, len(text), size):
        yield text[start:start + size]


def _stream_text(model, text, reasoning=""):
    created = int(time.time())

    def gen():
        first = True
        for piece in _pieces(reasoning):
            delta = {"reasoning_content": piece}
            if first:
                delta["role"] = "assistant"
                first = False
            yield openai_sse.chunk(model, delta, created=created)
        for piece in _pieces(text):
            delta = {"content": piece}
            if first:
                delta["role"] = "assistant"
                first = False
            yield openai_sse.chunk(model, delta, created=created)
        if first:
            yield openai_sse.chunk(model, {"role": "assistant", "content": ""}, created=created)
        yield openai_sse.chunk(model, {}, finish_reason="stop", created=created)
        yield openai_sse.done()

    return StreamingResponse(gen(), media_type="text/event-stream")


def _deepseek(req, prompt, files):
    accounts = [a for a in svc.load_accounts()
                if a.get("enabled", True) and a.get("token")]
    if not accounts:
        raise HTTPException(503, "DeepSeek 账号池里没有可用会话，请先打开登录窗口")
    media.throttle("deepseek")
    # 用量记进服务和工作区两份 accounts.json，管理页账号池才显示得出使用情况。
    for path in (svc.accounts_file, os.path.join(media.WORKSPACE_DATA, "accounts.json")):
        media.mark_use(path, accounts[0])
    thinking = _which(req.model) == "deepseek-reasoner"
    text = ""
    reasoning = ""
    try:
        resp, session_id, http, headers = upstream.open_completion(
            accounts[0], prompt, thinking, files)
        try:
            if req.stream:
                def gen():
                    created = int(time.time())
                    yield openai_sse.chunk(req.model, {"role": "assistant"}, created=created)
                    try:
                        for kind, text in upstream.iter_deltas(resp):
                            field = "reasoning_content" if kind == "reasoning" else "content"
                            for piece in _pieces(text):
                                yield openai_sse.chunk(req.model, {field: piece}, created=created)
                    finally:
                        resp.close()
                        upstream._delete_session(http, headers, session_id)
                    yield openai_sse.chunk(req.model, {}, finish_reason="stop", created=created)
                    yield openai_sse.done()
                return StreamingResponse(gen(), media_type="text/event-stream")
            text, reasoning = upstream.collect(resp)
            text = media.markdown_breaks(text)
        finally:
            if not req.stream:
                resp.close()
                upstream._delete_session(http, headers, session_id)
    except upstream.UpstreamError as exc:
        _raise(exc)
    if req.stream:
        return _stream_text(req.model, text, reasoning)
    return _openai_text(req.model, text, reasoning)


def _refs(req):
    return media.extra_refs(req.image, req.image_url, req.reference_image, req.images)


def _image_alt(prompt):
    text = " ".join((prompt or "").split()).replace("[", " ").replace("]", " ")
    return text[:80] or "生成的图片"


def _host_image(url, base):
    if not isinstance(url, str) or not url.startswith("data:image/"):
        return url
    header, _, payload = url.partition(",")
    if ";base64" not in header or not payload:
        return url
    try:
        raw = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError):
        return url
    name = uuid.uuid4().hex[:16] + ".jpg"
    os.makedirs(MEDIA_DIR, exist_ok=True)
    with open(os.path.join(MEDIA_DIR, name), "wb") as handle:
        handle.write(raw)
    return base.rstrip("/") + "/v1/media/" + name


def _host_video(url, base):
    """data:video/* 落盘成 /v1/media/*.mp4；https 直链原样返回。"""
    if not isinstance(url, str) or not url.startswith("data:video"):
        return url
    header, _, payload = url.partition(",")
    if ";base64" not in header or not payload:
        return url
    try:
        raw = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError):
        return url
    name = uuid.uuid4().hex[:16] + ".mp4"
    os.makedirs(MEDIA_DIR, exist_ok=True)
    with open(os.path.join(MEDIA_DIR, name), "wb") as handle:
        handle.write(raw)
    return base.rstrip("/") + "/v1/media/" + name


_AUDIO_EXT = {"mpeg": ".mp3", "mp3": ".mp3", "wav": ".wav", "x-wav": ".wav",
              "ogg": ".ogg", "flac": ".flac", "aac": ".aac", "m4a": ".m4a",
              "mp4": ".m4a", "webm": ".webm"}


def _host_audio(url, base):
    """data:audio/* 落盘成 /v1/media/*.mp3 等；https 直链原样返回。"""
    if not isinstance(url, str) or not url.startswith("data:audio"):
        return url
    header, _, payload = url.partition(",")
    if ";base64" not in header or not payload:
        return url
    try:
        raw = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError):
        return url
    subtype = (header.split(":", 1)[-1].split(";", 1)[0] or "audio/mpeg").split("/", 1)[-1]
    ext = _AUDIO_EXT.get(subtype.lower(), ".mp3")
    name = uuid.uuid4().hex[:16] + ext
    os.makedirs(MEDIA_DIR, exist_ok=True)
    with open(os.path.join(MEDIA_DIR, name), "wb") as handle:
        handle.write(raw)
    return base.rstrip("/") + "/v1/media/" + name


def _audio_lines(urls, base):
    lines = []
    for url in urls or []:
        if not isinstance(url, str) or not url:
            continue
        lines.append(_host_audio(url, base))
    return lines


def _image_lines(urls, prompt, base):
    alt = _image_alt(prompt)
    lines = []
    for url in urls or []:
        if not isinstance(url, str) or not url:
            continue
        lines.append("![%s](%s)" % (alt, _host_image(url, base)))
    return lines


@app.get("/v1/media/{name}")
def media_file(name: str):
    if not re.fullmatch(r"[0-9a-f]{16}\.(jpg|mp4|mp3|wav|ogg|flac|aac|m4a|webm)", name):
        raise HTTPException(404, "没有这个文件")
    path = os.path.join(MEDIA_DIR, name)
    if not os.path.isfile(path):
        raise HTTPException(404, "没有这个文件")
    ext = name.rsplit(".", 1)[-1]
    media_type = {
        "jpg": "image/jpeg", "mp4": "video/mp4", "mp3": "audio/mpeg",
        "wav": "audio/wav", "ogg": "audio/ogg", "flac": "audio/flac",
        "aac": "audio/aac", "m4a": "audio/mp4", "webm": "audio/webm",
    }.get(ext, "application/octet-stream")
    return FileResponse(path, media_type=media_type)


@app.get("/v1/longcat/options")
def longcat_options(_=Depends(auth)):
    body = longcat.options()
    try:
        body["quota"] = longcat.quota()
    except media.MediaError as exc:
        body["quota"] = {"error": exc.message}
    return body


def _api_forward(provider, upstream_model, req):
    """API Key 模式：官方免费档（Groq/OpenRouter/GitHub/智谱/硅基流动）的转发。"""
    payload = {
        "model": upstream_model,
        "messages": [m.model_dump(exclude_none=True) for m in req.messages],
        "stream": req.stream,
    }
    if req.temperature is not None:
        payload["temperature"] = req.temperature
    if req.max_tokens is not None:
        payload["max_tokens"] = req.max_tokens
    result: Any = None
    try:
        result = api_providers.chat(provider, payload)
    except api_providers.ProviderError as exc:
        _raise(exc)
    if result is None:
        raise HTTPException(502, "上游没有返回结果")
    if req.stream:
        def gen():
            try:
                for chunk in result.iter_content(chunk_size=None):
                    if chunk:
                        yield chunk
            finally:
                result.close()
        return StreamingResponse(gen(), media_type="text/event-stream")
    result["model"] = req.model
    return result


def _api_music(req, upstream_model, base):
    """openmusic 官方 API（付费生歌）：提交任务并轮询到完成。"""
    try:
        prompt, _files = media.collect_messages(req.messages)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    prompt = (prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "请提供歌曲描述")
    instrumental = bool(re.search(r"纯音乐|无人声|instrumental|no vocals?", prompt, re.I))
    payload = api_providers.music_payload(
        upstream_model, prompt,
        instrumental=instrumental,
        style=(req.style or "").strip() or None)
    try:
        result = api_providers.music_generate("openmusic", payload)
    except api_providers.ProviderError as exc:
        _raise(exc)
    lines = []
    for song in result.get("songs") or []:
        title = (song.get("title") or "").strip() or "song"
        url = _host_audio(song.get("url"), base)
        lines.append("[%s](%s)" % (title, url))
    text = "\n".join(lines)
    lyrics = (result.get("lyrics") or "").strip()
    if lyrics:
        text = (text + "\n\n歌词：\n" + lyrics).strip()
    if not text:
        raise HTTPException(502, "OpenMusic API 没有返回歌曲地址")
    if req.stream:
        return _stream_text(req.model, text)
    return _openai_text(req.model, text)


def _looks_chinese_song(prompt):
    """中文歌检测：明确的中文歌关键词，或提示词以中文为主。"""
    if re.search(r"中文歌|中文歌曲|国语|华语|普通话|粤语|mandarin|cantonese|chinese (song|lyrics|vocal)",
                 prompt or "", re.I):
        return True
    cn = len(re.findall(r"[\u4e00-\u9fff]", prompt or ""))
    return cn >= 8 and cn * 10 >= len(re.sub(r"\s", "", prompt or ""))


def _run_one_music_channel(channel, prompt, req):
    """按通道名跑一次生歌，统一返回 {"text", "audios"}。失败抛 MediaError/ProviderError。"""
    title = (getattr(req, "title", None) or "").strip() or None
    style = (getattr(req, "style", None) or "").strip() or None
    lyrics = (getattr(req, "lyrics", None) or "").strip() or None
    instrumental = getattr(req, "instrumental", None)
    if channel == "sunoapi-music":
        # ⚠️ 后果自付：自建免费账号池，产物不可商用
        return sunoapi.generate_music(prompt, title=title, style=style,
                                      lyrics=lyrics, instrumental=instrumental)
    if channel == "openmusic-music":
        return openmusic.generate_music(prompt)
    if channel == "mureka-music":
        return mureka.generate_music(prompt)
    if channel.startswith("sunoapiorg/"):
        result = api_providers.sunoapiorg_generate(
            "sunoapiorg", prompt, instrumental=instrumental, title=title,
            style=style, lyrics=lyrics,
            negative_tags=(getattr(req, "negative_tags", None) or "").strip() or None,
            model=channel.split("/", 1)[1])
        songs = result.get("songs") or []
        text = "\n".join("《%s》" % (s.get("title") or "song") for s in songs if s.get("title"))
        return {"text": text, "audios": [s.get("url") for s in songs if s.get("url")]}
    raise media.MediaError(400, "未知音乐通道 %s" % channel)


def _music_auto_route(prompt, req):
    """按采购策略链逐通道尝试。返回 (实际通道, {"text","audios"})；全链失败抛 HTTPException。

    中文歌优先 Mureka（中文特化）；默认 Suno 主干 → OpenMusic 热备 → Mureka → 应急；
    demo/试听类请求走零成本免费档优先（Mureka/OpenMusic 免费额度，不烧钱）。
    """
    if _looks_chinese_song(prompt):
        chain = ["mureka-music", "sunoapi-music", "openmusic-music", "sunoapiorg/V6"]
    elif re.search(r"\bdemo\b|试听|试一下|样板|宣传素材|非商用|不商用", prompt or "", re.I):
        chain = ["mureka-music", "openmusic-music", "sunoapi-music", "sunoapiorg/V6"]
    else:
        chain = ["sunoapi-music", "openmusic-music", "mureka-music", "sunoapiorg/V6"]
    errors = []
    for channel in chain:
        try:
            result = _run_one_music_channel(channel, prompt, req)
        except (media.MediaError, api_providers.ProviderError) as exc:
            errors.append("%s：%s" % (channel, getattr(exc, "message", str(exc))[:90]))
            continue
        audios = [u for u in (result.get("audios") or []) if u]
        if not audios:
            errors.append("%s：没有返回音频" % channel)
            continue
        return channel, result
    raise HTTPException(502, "music-auto 全链失败（%s）：%s"
                        % (" → ".join(chain), "；".join(errors)))


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
def chat_completions(req: ChatRequest, request: Request, _=Depends(auth)):
    # API Key 模式的模型带 provider 前缀（groq/xxx），要在 _which 之前拦截。
    provider, upstream_model = api_providers.parse_model(req.model)
    if provider == "openmusic":
        return _api_music(req, upstream_model, str(request.base_url).rstrip("/"))
    if provider:
        return _api_forward(provider, upstream_model, req)
    try:
        prompt, files = media.collect_messages(req.messages)
        files.extend(_refs(req))
    except ValueError as exc:
        # 请求内容不合法（比如图片不是合法 base64）：干净地回 400，别漏成 500
        raise HTTPException(400, str(exc))
    base = str(request.base_url).rstrip("/")
    if media.media_was_omitted(prompt):
        have = {item.get("name") for item in files}
        for item in media.recover_local_files(prompt):
            if item["name"] not in have:
                files.append(item)
                have.add(item["name"])
        if any(item.get("data") for item in files):
            prompt = media.strip_omitted_media(prompt)
    target = _which(req.model)
    if not prompt.strip() and not files and not target.endswith("image") and not target.endswith("video"):
        # 编程工具的 checkpoint / system-reminder 剥完后为空：不打网页
        if media.is_web_meta_noise(media.last_user_text(req.messages)):
            text = media.WEB_META_SKIP
            if req.stream:
                return _stream_text(req.model, text)
            return _openai_text(req.model, text)
        raise HTTPException(400, "请提供对话内容、图片或语音")
    if target.startswith("deepseek"):
        return _deepseek(req, prompt, files)
    if target == "doubao-chat":
        try:
            result = doubao.chat(prompt, files)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = _image_lines(result.get("images"), prompt, base)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "doubao-image":
        if not prompt.strip():
            raise HTTPException(400, "请提供画面描述")
        try:
            result = doubao.generate_image(prompt)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = _image_lines(result.get("images"), prompt, base)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "doubao-video":
        if not prompt.strip():
            raise HTTPException(400, "请提供视频描述")
        try:
            result = doubao.generate_video(prompt)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = []
        for url in result.get("videos") or []:
            extras.append(_host_video(url, base) if isinstance(url, str) and url.startswith("data:video") else url)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "zhipu-chat":
        try:
            result = media.pick_account(
                zhipu.ACCOUNTS, lambda acc: zhipu.chat(acc, prompt))
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "zhipu-image":
        if not prompt.strip():
            raise HTTPException(400, "请提供画面描述")
        try:
            result = media.pick_account(
                zhipu.ACCOUNTS, lambda acc: zhipu.generate_image(acc, prompt))
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = _image_lines(result.get("images"), prompt, base)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "jimeng-image":
        if not prompt.strip():
            raise HTTPException(400, "请提供画面描述")
        try:
            result = jimeng.generate_image(prompt)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = _image_lines(result.get("images"), prompt, base)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "jimeng-video":
        if not prompt.strip():
            raise HTTPException(400, "请提供视频描述")
        try:
            result = jimeng.generate_video(prompt)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = []
        for url in result.get("videos") or []:
            extras.append(_host_video(url, base) if isinstance(url, str) and url.startswith("data:video") else url)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "openmusic-music":
        if not prompt.strip():
            raise HTTPException(400, "请提供歌曲描述")
        try:
            result = openmusic.generate_music(prompt)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = _audio_lines(result.get("audios"), base)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "music-auto":
        if not prompt.strip():
            raise HTTPException(400, "请提供歌曲描述")
        channel, result = _music_auto_route(prompt, req)
        text = "【经 %s】" % channel
        body = (result.get("text") or "").strip()
        if body:
            text += "\n" + body
        extras = _audio_lines(result.get("audios"), base)
        if extras:
            text += "\n\n" + "\n".join(extras)
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "mureka-music":
        if not prompt.strip():
            raise HTTPException(400, "请提供歌曲描述")
        try:
            result = mureka.generate_music(prompt)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = _audio_lines(result.get("audios"), base)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "sunoapi-music":
        # ⚠️ 后果自付：自建免费账号池，产物不可商用
        if not prompt.strip():
            raise HTTPException(400, "请提供歌曲描述")
        try:
            result = sunoapi.generate_music(
                prompt, title=req.title, style=req.style,
                lyrics=req.lyrics, instrumental=req.instrumental)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = _audio_lines(result.get("audios"), base)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "reddit-post":
        try:
            result = reddit_post.post(prompt)
        except media.MediaError as exc:
            _raise(exc)
        return _openai_text(req.model, result.get("text") or "")
    if target == "gemini-chat":
        try:
            result = gemini.chat(prompt, files)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "gemini-image":
        if not prompt.strip():
            raise HTTPException(400, "请提供画面描述")
        try:
            result = gemini.generate_image(prompt)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = _image_lines(result.get("images"), prompt, base)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    if target == "chatgpt":
        try:
            result = chatgpt.chat(prompt, files)
        except media.MediaError as exc:
            _raise(exc)
        text = result.get("text") or ""
        extras = _image_lines(result.get("images"), prompt, base)
        if extras:
            text = (text + "\n\n" + "\n".join(extras)).strip()
        if req.stream:
            return _stream_text(req.model, text)
        return _openai_text(req.model, text)
    try:
        def _longcat_call(account):
            if target == "longcat-image":
                return longcat.generate_image(
                    account, prompt,
                    size=req.aspect_ratio or req.size or "16:9",
                    style=req.style or "default",
                    files=files)
            if target == "longcat-video":
                return longcat.generate_video(
                    account, prompt,
                    size=req.aspect_ratio or req.size or "16:9",
                    mode=req.video_mode or "single",
                    files=files)
            if target == "longcat-research":
                return longcat.research(account, prompt, files)
            return longcat.chat(account, prompt, files, thinking=False)
        # 账号池里一个会话掉线不该堵死整条通道：挨个试到成功为止
        result = media.pick_account(longcat.ACCOUNTS, _longcat_call)
    except media.MediaError as exc:
        _raise(exc)
    text = result.get("text") or ""
    extras = _image_lines(result.get("images"), prompt, base)
    for url in result.get("videos") or []:
        extras.append(url)
    if extras:
        text = (text + "\n\n" + "\n".join(extras)).strip()
    if req.stream:
        return _stream_text(req.model, text)
    return _openai_text(req.model, text)


@app.post("/v1/images/generations")
@app.post("/v1/images/edits")
def create_image(req: ImageRequest, request: Request, _=Depends(auth)):
    try:
        files = media.extra_refs(req.image, req.image_url, req.reference_image, req.images)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not (req.prompt or "").strip() and not files:
        raise HTTPException(400, "请提供提示词或参考图")
    base = str(request.base_url).rstrip("/")
    model = (req.model or "longcat-image").strip()
    # 按模型分发到对应网页档；data: 图转成 /v1/media 落盘直链
    runner = {
        "doubao-image": lambda: doubao.generate_image(req.prompt),
        "gemini-image": lambda: gemini.generate_image(req.prompt),
        "zhipu-image": lambda: media.pick_account(
            zhipu.ACCOUNTS, lambda acc: zhipu.generate_image(acc, req.prompt)),
        "jimeng-image": lambda: jimeng.generate_image(req.prompt),
    }
    if model in runner:
        try:
            result = runner[model]()
        except media.MediaError as exc:
            _raise(exc)
        urls = [u for u in (_host_image(u, base) for u in result.get("images") or []) if u]
        if not urls:
            raise HTTPException(502, "%s 没有返回图片地址" % model)
        return {"created": int(time.time()), "data": [{"url": u} for u in urls]}
    # 默认 LongCat（带参考图/比例/风格）
    try:
        result = media.pick_account(
            longcat.ACCOUNTS,
            lambda acc: longcat.generate_image(
                acc,
                req.prompt,
                size=req.aspect_ratio or req.size or "16:9",
                style=req.style or "default",
                files=files))
    except media.MediaError as exc:
        _raise(exc)
    urls = result.get("images") or []
    if not urls:
        raise HTTPException(502, "LongCat 没有返回图片地址")
    return {
        "created": int(time.time()),
        "data": [{"url": url} for url in urls],
        "size": result.get("size"),
        "style": result.get("style"),
    }


@app.post("/v1/videos")
@app.post("/v1/videos/generations")
def create_video(req: VideoRequest, _=Depends(auth)):
    try:
        files = media.extra_refs(req.image, req.image_url, req.reference_image, req.images)
        if req.video or req.video_url:
            files.extend(media.extra_refs(req.video, req.video_url))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if req.video or req.video_url:
        for item in files[-2:]:
            item["kind"] = "video"
    if not (req.prompt or "").strip() and not files:
        raise HTTPException(400, "请提供提示词，视频续写还要带原视频")
    try:
        result = media.pick_account(
            longcat.ACCOUNTS,
            lambda acc: longcat.generate_video(
                acc,
                req.prompt,
                size=req.aspect_ratio or req.size or "16:9",
                mode=req.video_mode or "single",
                files=files))
    except media.MediaError as exc:
        _raise(exc)
    urls = result.get("videos") or result.get("images") or []
    if not urls:
        raise HTTPException(502, "LongCat 没有返回视频地址。" + (result.get("text") or ""))
    return {
        "created": int(time.time()),
        "data": [{"url": url} for url in urls],
        "size": result.get("size"),
        "video_mode": result.get("video_mode"),
    }


@app.post("/v1/audio/generations")
def create_audio(req: AudioRequest, request: Request, _=Depends(auth)):
    """AI 生歌：openmusic-music（网页免费档）、sunoapi-music（自建账号池，⚠️后果自付）或 openmusic/V2_5 等（官方付费 API）。"""
    base = str(request.base_url).rstrip("/")
    prompt = (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "请提供歌曲描述")
    provider, upstream_model = api_providers.parse_model(req.model)
    if provider == "openmusic":
        payload = api_providers.music_payload(
            upstream_model, prompt,
            instrumental=req.instrumental, n=req.n, duration=req.duration,
            duration_ms=req.duration_ms, vocal_gender=req.vocal_gender,
            title=req.title, style=req.style, lyrics=req.lyrics,
            negative_tags=req.negative_tags)
        try:
            result = api_providers.music_generate("openmusic", payload)
        except api_providers.ProviderError as exc:
            _raise(exc)
        songs = result.get("songs") or []
        if not songs:
            raise HTTPException(502, "OpenMusic API 没有返回歌曲地址")
        return {
            "created": int(time.time()),
            "data": [{"url": _host_audio(s.get("url"), base),
                      "title": s.get("title") or ""} for s in songs],
            "lyrics": (result.get("lyrics") or "").strip(),
        }
    if _which(req.model) == "sunoapi-music":
        # ⚠️ 后果自付：自建免费账号池，产物不可商用
        try:
            result = sunoapi.generate_music(
                prompt, title=req.title, style=req.style, lyrics=req.lyrics,
                instrumental=req.instrumental)
        except media.MediaError as exc:
            _raise(exc)
        urls = [_host_audio(u, base) or u for u in result.get("audios") or []]
        if not urls:
            raise HTTPException(502, "SunoApi 没有返回音频地址。" + (result.get("text") or "")[:120])
        return {"created": int(time.time()), "data": [{"url": url} for url in urls]}
    if provider == "sunoapiorg":
        try:
            result = api_providers.sunoapiorg_generate(
                "sunoapiorg", prompt,
                instrumental=req.instrumental, title=req.title, style=req.style,
                lyrics=req.lyrics, negative_tags=req.negative_tags,
                model=upstream_model or "V6")
        except api_providers.ProviderError as exc:
            _raise(exc)
        songs = result.get("songs") or []
        if not songs:
            raise HTTPException(502, "SunoAPI.org 没有返回歌曲地址")
        return {
            "created": int(time.time()),
            "data": [{"url": _host_audio(s.get("url"), base),
                      "title": s.get("title") or ""} for s in songs],
            "lyrics": (result.get("lyrics") or "").strip(),
        }
    target = _which(req.model)
    if target == "music-auto":
        channel, result = _music_auto_route(prompt, req)
        urls = [_host_audio(u, base) or u for u in result.get("audios") or []]
        if not urls:
            raise HTTPException(502, "music-auto 没有返回音频地址")
        return {
            "created": int(time.time()),
            "channel": channel,
            "data": [{"url": url} for url in urls],
            "text": (result.get("text") or "").strip(),
        }
    if target == "mureka-music":
        try:
            result = mureka.generate_music(prompt)
        except media.MediaError as exc:
            _raise(exc)
        urls = [_host_audio(u, base) or u for u in result.get("audios") or []]
        if not urls:
            raise HTTPException(502, "Mureka 没有返回音频地址。" + (result.get("text") or "")[:120])
        return {"created": int(time.time()), "data": [{"url": url} for url in urls]}
    if target != "openmusic-music":
        raise HTTPException(400, "音乐生成只支持 music-auto、openmusic-music、mureka-music、"
                                 "sunoapi-music（自建池）、openmusic/模型 或 sunoapiorg/模型（API 档）")
    try:
        result = openmusic.generate_music(prompt)
    except media.MediaError as exc:
        _raise(exc)
    urls = []
    for url in result.get("audios") or []:
        hosted = _host_audio(url, base)
        if hosted:
            urls.append(hosted)
    if not urls:
        raise HTTPException(502, "OpenMusic 没有返回音频地址。" + (result.get("text") or "")[:120])
    return {"created": int(time.time()), "data": [{"url": url} for url in urls]}


@app.post("/v1/audio/transcriptions")
async def transcribe(file: UploadFile = File(...), model: str = Form("chatgpt"),
                     _=Depends(auth)):
    payload = await file.read()
    name = file.filename or "audio.wav"
    mime = file.content_type or "audio/wav"
    prompt = "请把这段语音转成文字，只输出转写结果。"
    audio = [{"kind": "audio", "data": payload, "mime": mime, "name": name, "url": ""}]
    target = _which(model)
    try:
        if target == "chatgpt":
            result = chatgpt.chat(prompt, audio)
            text = result.get("text") or ""
        elif target.startswith("longcat"):
            result = media.pick_account(
                longcat.ACCOUNTS, lambda acc: longcat.chat(acc, prompt, audio))
            text = result.get("text") or ""
        else:
            result_prompt, _ = media.collect_messages([])
            accounts = [a for a in svc.load_accounts() if a.get("enabled", True) and a.get("token")]
            if not accounts:
                raise HTTPException(503, "DeepSeek 账号池里没有可用会话")
            media.throttle("deepseek")
            media.mark_use(svc.accounts_file, accounts[0])
            resp, session_id, http, headers = upstream.open_completion(
                accounts[0], prompt, False, audio)
            try:
                text, _reasoning = upstream.collect(resp)
                text = media.markdown_breaks(text)
            finally:
                resp.close()
                upstream._delete_session(http, headers, session_id)
    except media.MediaError as exc:
        _raise(exc)
    return {"text": text}


@app.post("/v1/audio/speech")
def speech(req: dict, _=Depends(auth)):
    raise HTTPException(
        501,
        "语音合成还没接到网页。DeepSeek 网页 TTS 走 websocket；"
        "LongCat 和 ChatGPT 目前是朗读回复，不是任意文本转语音。")


web_login.start_watcher()
api_providers.start_capture_watcher()
if os.environ.get("WEB_LOGIN_OPEN") == "1":
    import threading
    threading.Thread(target=web_login.open_all, name="web-login-open", daemon=True).start()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "18612")))
