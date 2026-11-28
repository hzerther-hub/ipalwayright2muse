# -*- coding: utf-8 -*-
"""LongCat —— https://longcat.chat/ 的网页版，转成 OpenAI 兼容 API。

网页上不只有聊天。创作框支持：

  图片生成    描述画面，或上传图片再优化
  视频生成    同样的提示词、参考图和画幅
  参考图      可选
  画幅        例如 16:9
  每日体验次数 页面上显示剩余次数（当前看到的是 9）

状态：**脚手架**。服务与上游契约已通，图片、视频和对话都还没接到网页请求上。
登录凭证写到独立项目 deepseek2api/data/longcat-accounts.json。
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "web2api"))
sys.path.insert(0, os.path.join(REPO, "lib"))

from fastapi import Depends, FastAPI, Header, HTTPException  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from web2api.contract import ContractMixin  # noqa: E402


class Longcat2api(ContractMixin):
    service_name = "longcat2api"
    models = [
        {"id": "longcat-image", "object": "model", "owned_by": "longcat-web"},
        {"id": "longcat-video", "object": "model", "owned_by": "longcat-web"},
        {"id": "longcat-chat", "object": "model", "owned_by": "longcat-web"},
    ]
    data_dir = os.path.join(HERE, "data")
    key_env = "LONGCAT2API_KEY"

    @property
    def accounts_file(self):
        # 登录凭证放在独立项目 deepseek2api 里，不留在面板的 services 目录。
        return os.path.abspath(os.path.join(
            HERE, "..", "..", "..", "deepseek2api", "data", "longcat-accounts.json"))


svc = Longcat2api()
app = FastAPI(title="longcat2api", version="0.1.0")


def auth(authorization: str = Header(default=None)):
    token = (authorization or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token or token != svc.api_key():
        raise HTTPException(401, "API Key 无效或缺失")


@app.get("/admin/status")
def status(_=Depends(auth)):
    return svc.contract_status()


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


@app.get("/admin/apikey")
def get_apikey(_=Depends(auth)):
    return {"api_key": svc.api_key(), "base_url": "",
            "models_url": "/v1/models", "media_url": "/v1/media/{name}"}


@app.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(auth)):
    return svc.rotate_key()


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/readyz")
def readyz():
    return {"ok": True, "accounts": len(svc.load_accounts())}


@app.get("/v1/models")
def models(_=Depends(auth)):
    return {"object": "list", "data": svc.models}


class Message(BaseModel):
    role: str = "user"
    content: str = ""


class ChatRequest(BaseModel):
    model: str = "longcat-chat"
    messages: list[Message] = Field(default_factory=list)
    stream: bool = False


class ImageRequest(BaseModel):
    """对齐网页创作框的图片生成：提示词、参考图、画幅。"""
    prompt: str = ""
    model: str = "longcat-image"
    n: int = 1
    aspect_ratio: str | None = "16:9"
    size: str | None = None
    image: str | None = None
    image_url: str | None = None
    reference_image: str | None = None
    images: list | None = None


class VideoRequest(BaseModel):
    """对齐网页创作框：提示词、参考图、画幅。"""
    prompt: str
    model: str = "longcat-video"
    aspect_ratio: str | None = "16:9"
    size: str | None = None
    image: str | None = None
    image_url: str | None = None
    reference_image: str | None = None
    images: list | None = None


@app.post("/v1/chat/completions")
def chat_completions(req: ChatRequest, _=Depends(auth)):
    accounts = [a for a in svc.load_accounts()
                if a.get("enabled", True) and (a.get("token") or a.get("cookies"))]
    if not accounts:
        raise HTTPException(503, "账号池里没有可用会话——先在面板导入 LongCat 的账号")
    raise HTTPException(
        501,
        "LongCat 的对话链路还没接上。用 web2api/capture.py 抓一次真实请求，"
        "按录到的形状写 adapter 即可。")


def _require_session():
    accounts = [a for a in svc.load_accounts()
                if a.get("enabled", True) and (a.get("token") or a.get("cookies"))]
    if not accounts:
        raise HTTPException(503, "账号池里没有可用会话——先登录 https://longcat.chat/ 并写入凭证")
    return accounts


@app.post("/v1/images/generations")
@app.post("/v1/images/edits")
def create_image(req: ImageRequest, _=Depends(auth)):
    """网页「图片生成」：提示词，或上传图片再优化。画幅与每日体验次数和视频同一套。"""
    _require_session()
    if not (req.prompt or "").strip() and not (req.image or req.image_url or req.reference_image or req.images):
        raise HTTPException(400, "请提供提示词或参考图")
    raise HTTPException(
        501,
        "LongCat 图片生成还没接到网页请求。页面上可以描述画面，或上传图片进行优化，"
        "并选择画幅。抓一次真实生成请求后才能提交。")


@app.post("/v1/videos")
@app.post("/v1/videos/generations")
def create_video(req: VideoRequest, _=Depends(auth)):
    """网页「视频生成」：提示词、可选参考图、画幅。每日体验次数由网页账号决定。"""
    _require_session()
    if not (req.prompt or "").strip():
        raise HTTPException(400, "提示词为空")
    raise HTTPException(
        501,
        "LongCat 视频生成还没接到网页请求。页面上有「视频生成」、参考图和画幅"
        "（例如 16:9），并显示每日体验次数。抓一次真实生成请求后才能提交。")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "18620")))
