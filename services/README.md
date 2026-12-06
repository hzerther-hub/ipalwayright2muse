# services —— 各家网页版 AI 的 *2api 服务

一个仓库，多个服务。每个服务把某个 AI 网站的**网页版免费额度**转成
OpenAI 兼容 API，用来替代按量付费的官方 API。

```
services/
  deepseek2api/     DeepSeek 网页版聊天      —— 完整实现（部署在仓库外，upstreams.json 登记）
  chatgpt2api/      ChatGPT                  —— 脚手架：契约已通，对话链路待抓包接上
  longcat2api/      LongCat                  —— 脚手架：契约已通，图片/视频/对话待接
  mistral2api/      Mistral Le Chat          —— 脚手架：契约已通，对话链路待抓包接上
  perplexity2api/   Perplexity              —— 脚手架：契约已通，对话链路待抓包接上
  grok2api/         Grok                    —— 脚手架：契约已通，对话链路待抓包接上
  qwen2api/         通义千问                —— 脚手架：契约已通，对话链路待抓包接上
  kimi2api/         Kimi                     —— 脚手架：契约已通，对话链路待抓包接上
  doubao2api/       豆包                     —— 脚手架：契约已通，对话链路待抓包接上
pavo2api/           Pavo                     —— 内部接口勘查完成（endpoints.json / pricing.json），服务未实现
web2api/            共用框架（契约 / 抓包 / PoW / SSE 映射）
```

所有脚手架服务的 `chat_completions` 动约定抛「对话链路还没接上」——
上游契约（账号池 / API Key / 服务启停 / 出口保证）面板侧已经全部可用，
缺的只是各家网页接口的抓取与适配。

## 为什么走网页版

省 API 钱。各家的官方 API 都有价格，而网页版聊天本身免费或有免费额度。
代价是要处理会话、限流与风控——这正是 `web2api/` 要一次性解决的部分。

**注意**：这属于对目标服务的非官方调用，使用前请自行确认与目标服务条款
的相容性。

## 共用框架

| 模块 | 作用 |
|---|---|
| `web2api/contract.py` | 上游契约的 FastAPI mixin——实现它，面板就能接管这个服务（账号池、API Key、服务启停、出口保证） |
| `web2api/capture.py` | 内部 API 抓取——**接入新服务的关键工具** |
| `web2api/pow.py` | DeepSeek 的 proof-of-work 求解（跑官方的 wasm） |
| `web2api/sse.py` | 各家 SSE → OpenAI chunk 的映射 |

## 接入一个新服务（实测流程）

静态扒 JS 包往往不够——接口藏在懒加载的 chunk 里，或者被 Cloudflare 挡着。
所以统一走**真实流量捕获**：

```bash
# 1. 装一个已登录的浏览器会话的 cookie
export CAPTURE_PROXY=http://127.0.0.1:7890
export CAPTURE_DOMAIN=chat.deepseek.com

# 2. 抓一次真实交互
python -m web2api.capture --site https://chat.deepseek.com/ \
    --pattern "completion" --out capture_deepseek.json
#    然后在弹出的浏览器里发一条消息，脚本自动录下请求形状
```

捕获结果里会有：URL、方法、关键请求头（会话 token 会脱敏）、请求体、
以及流式响应的前几帧。有了这个形状，写适配器就是机械劳动。

### 各家的已知情况

| 服务 | 页面直取 | 已知内部接口 | 备注 |
|---|---|---|---|
| **Pavo** | ✅ | **73 条** `/v1/*`：`/v1/pixa/short-drama/*`（短剧/分镜/关键帧/角色/场景/道具）、`/v1/aigc/credits/*`（积分）、`/v1/chat/*`（对话）、`/v1/user/*`（登录/邀请码） | **API base 是 `https://api.pavo-ai.cn/api`**（有一层 `/api` 前缀，漏了会 000201）。模型目录与能力规格公开，无需登录；其余要 token |
| **DeepSeek** | ✅ | `/api/v0/chat/completion`、`/api/v0/chat/continue`、`/api/v0/chat/create_pow_challenge`、`/api/v0/auth/ticket` | 需 auth token；每请求前有 PoW |
| **ChatGPT** | ❌ | 未知 | Cloudflare 级防护，必须真浏览器会话。订阅与额度：[定价页](https://chatgpt.com/zh-CN/#pricing) |
| **LongCat** | 页面可见 | 图片/视频生成尚未抓包 | 网页创作框有「图片生成」和「视频生成」，都能写提示词、上传参考图、选画幅（如 16:9），并显示每日体验次数。登录凭证放在 `deepseek2api/data/longcat-accounts.json` |
| Mistral | ❌ 403 | 未知 | Cloudflare 级防护，必须真浏览器会话 |
| Perplexity | ❌ 403 | 未知 | 同上 |
| Grok | ❌ 403 | 未知 | 同上 |
| Qwen | ⚠️ | 未知 | JS 分包懒加载，需浏览器级抓包 |
| Kimi | ⚠️ | 未知 | 同上 |
| 豆包 | ⚠️ | 未知 | 同上 |

（403 与「未知」是 `tools/_probe_upstreams.py` 的实测结果，可复现。）


## Pavo 的积分定价（2026-11-20 实测）

积分单位是**秒**（视频生成秒数）。列表价统一 ¥0.15/秒，批量买有阶梯折扣：

| 档位 | 积分 | 现价 | 原价 | 折扣 | 有效期 | 单价 |
|---|---|---|---|---|---|---|
| 轻量体验 | 600 秒 | ¥39 | ¥90 | 56.7% | 30 天 | ¥0.0650/秒 |
| 日常创作 | 800 秒 | ¥49 | ¥120 | 59.2% | 30 天 | ¥0.0613/秒 |
| 高频创作 | 1,500 秒 | ¥79 | ¥225 | 64.9% | 30 天 | ¥0.0527/秒 |
| 工作储备 | 3,000 秒 | ¥119 | ¥450 | 73.6% | 60 天 | **¥0.0397/秒** |

不限购，但**积分会过期**（30/60 天）——和 Muse 的「从不过期」不同，攒着会浪费。

两点要注意：
- 这是 **Flash 模型专属加速包**（加速通道 = 优先队列）。旗舰模型（Seedance 2.5、
  Seedream 5.5 等）的积分价格在同一页面的其它分区，不在此表内。
- 官方同款模型的按秒单价高于 **¥0.0397/秒** 即为净省。这条线要拿官方定价页核对
  （火山引擎 Seedance / Kling 官方页均为 JS 渲染，脚本抓不到）。

`/v1/aigc/credits/estimate` 可以**生成前先算价**——这是「省钱」包装最有价值的能力：
先算出这次要花多少积分，确认值得再生成。

## 面板接管

每个服务实现了上游契约后，在面板的 `upstreams.json` 里登记即可：

```json
{
  "deepseek2api": {
    "base": "http://127.0.0.1:18612",
    "admin": "/admin",
    "key_env": "DEEPSEEK2API_KEY",
    "cwd": "../ipalwayright2muse/services/deepseek2api",
    "start": ["python", "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "18612"]
  }
}
```

然后面板侧边栏的「上游」选择器就能切过去，出口保证、账号池、API Key、
服务启停全部可用。
