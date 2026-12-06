# 静态出口 IP 面板

muse2api 的本地运维面板。一个**独立进程**的侧边栏页面，专盯一件事：

> **muse2api 到底是不是从你配置的那个静态住宅 IP 出去的？**

外加它依赖的配套能力：出口合规评分、节点目录、跳板状态、服务启停、
账号登录取 cookie、API Key 管理。

面板只监听 `127.0.0.1:18611`。

---

## 它和 muse2api 的关系

**面板是独立项目，不是 muse2api 的一部分。**

muse2api 是上游的开源项目（[czg86389-hub/muse2api](https://github.com/czg86389-hub/muse2api)），
负责把 muse.ai 网页端反代成 OpenAI 兼容 API。面板是它旁边的一套运维工具，
两者通过 HTTP + 共享的部署目录协作：

```
┌─────────────────────────────────────────────────────────┐
│  静态出口 IP 面板（本项目, :18611）                      │
│    独立进程 · 只监听 127.0.0.1 · 与 muse2api 互不依赖     │
└───────────┬──────────────────────────┬──────────────────┘
            │ HTTP /admin/*             │ 读写文件
            ▼                          ▼
┌────────────────────────┐   ┌──────────────────────────────┐
│  muse2api（上游, :18610）│   │  MUSE2API_DIR 指向的部署目录   │
│  app.py / engine.py     │   │   .env        (MUSE2API_KEY)  │
│  admin.html（管理页）    │   │   data/accounts.json（账号池）│
└───────────┬────────────┘   └──────────────────────────────┘
            │ 浏览器流量
            ▼
   链式中继 :17891 ──► 跳板代理 ──► 静态住宅 SOCKS5 ──► muse.ai
                                    ▲ 你配置的节点，出口国家自选
```

面板**必须在 muse2api 挂掉时仍然可用**——否则「重启 muse2api」这个功能
会把自己一起关掉。这也是它独立成进程、独立成项目的原因。

### 为什么面板里不能改 muse2api 的管理页

管理页 `admin.html` 会被「一键在线升级」里的 `git checkout -f <sha> -- .`
强制覆盖，任何改动都会在升级时丢失。面板因此完全不碰上游文件。

### 面板不止管 muse2api：泛化为多上游

面板的「服务控制」与侧栏「上游选择器」按 `upstreams.json` 登记的上游工作，
除 muse2api 外同样可以接管 `deepseek2api`（:18612）等。每个上游一套
独立的出口策略、账号池与 API Key，切换上游时整套跟随。

`services/` 下还有一整套 `*2api` 服务骨架（chatgpt2api / longcat2api /
kimi2api / grok2api / qwen2api / doubao2api / mistral2api /
perplexity2api）——上游契约（账号池 / API Key / 服务启停 / 出口保证）
全部已接通，对话链路等网页接口抓包后按 `web2api/contract.py` 补齐。

---

## 安装与运行

只需要 **Python 3.9+**，面板本身零第三方依赖（`lib/` 里 vendored 的
muse2api 基础件用到 `requests` / `websocket-client`，缺失时相关功能会明确报错）。

```powershell
git clone https://github.com/hzerther-hub/ipalwayright2muse.git
cd ipalwayright2muse

# 写一个 panel.env（见下节配置）
python server.py           # 前台
tools\m2a-panel.cmd start  # 后台 + 健康检查
tools\m2a-panel.cmd stop
tools\m2a-panel.cmd status
tools\m2a-panel.cmd smoke  # 冒烟测试

python tools\_ipdeep_format_test.py  # IPDEEP 凭据格式单元测试（不需要起服务）
python tools\_access_code_test.py    # 访问闸门单元测试（不需要起服务）
```

打开 <http://127.0.0.1:18611>。**面板默认上锁**——第一次启动会生成一个
访问验证码（打印在控制台，也写进 `data/access_code.txt`），在页面上输入
才能用。详见「访问验证码」一节。

### 一键启动全部服务（推荐）

只跑 `server.py` 的话，链式中继、muse2api 和 `services/` 下的各个 *2api 都要
手工拉起。`tools\start_all.py` 是统一入口，一次把全套拉起来：

```powershell
python tools\start_all.py            # 全部启动（按依赖顺序）
python tools\start_all.py status     # 谁在跑、谁没跑、端口与 pid
python tools\start_all.py stop       # 全部停止
python tools\start_all.py restart    # 全部重启
```

按需控制：

```powershell
python tools\start_all.py start panel muse2api      # 只起指定的几个
python tools\start_all.py stop --exclude chain      # 停掉除链子以外的全部
python tools\start_all.py start --host 0.0.0.0     # 开放给局域网（默认只绑 127.0.0.1）
```

服务清单是**发现**出来的，不是写死的：

1. `upstreams.json` 里登记的上游（`deepseek2api` 等，部署可能在本仓库之外）
2. `services/*/app.py` —— 每个目录自动算一个服务，端口从 `app.py` 里的
   `PORT` 默认值读出来。**加一个服务目录就能被接管，不用改启动脚本**
3. 面板自己（:18611）与链式中继（:17891）

启动顺序是 `chain → muse2api → *2api → panel`：链子先跑（muse2api 的出口靠它），
面板排在最后——面板一启动就开始跑看门狗，muse2api 先在位，第一轮核验才有意义。

**幂等**：端口已经在监听就跳过，不会重复拉起。可以反复执行。

当前默认端口：

| 服务 | 端口 | 说明 |
|---|---|---|
| 面板 | 18611 | 控制面，<http://127.0.0.1:18611> |
| muse2api | 18610 | muse.ai 网页版反代（生图/生视频） |
| chain | 17891 | 链式中继：本地 → 跳板 → 静态住宅 SOCKS5 |
| deepseek2api | 18612 | DeepSeek 网页版聊天 |
| mistral2api | 18613 | Mistral 网页版 |
| perplexity2api | 18614 | Perplexity 网页版 |
| grok2api | 18615 | Grok 网页版 |
| qwen2api | 18616 | 通义千问网页版 |
| kimi2api | 18617 | Kimi 网页版 |
| doubao2api | 18618 | 豆包网页版 |
| chatgpt2api | 18619 | ChatGPT 网页版 |
| longcat2api | 18620 | LongCat 网页版 |

日志在 `data/run/<服务名>.log`，pid 在 `data/run/<服务名>.pid`。

---

## 配置

全部通过 `panel.env`（已被 .gitignore 排除）或同名环境变量：

| 键 | 默认 | 说明 |
|---|---|---|
| `MUSE2API_DIR` | 同级目录 `../muse2api` | 面板要管理的那套 muse2api 部署 |
| `REQUIRED_COUNTRY` | 空 | 出口必须落在哪个国家。**留空 = 任意 Muse 开放地区**；填了才强制那一个 |
| `PROXY_VENDOR` | `静态住宅代理` | 上游供应商名称，只用于文案与目录佐证 |
| `PANEL_ACCESS_CODE` | 自动生成 | 访问验证码（详见下一节） |
| `PANEL_ACCESS_CODE_SHA256` | 空 | 只存验证码的 sha256，不存明文 |
| `PANEL_ACCESS_CODE_REQUIRED` | `1` | 设为 `0` 关掉访问闸门 |
| `PANEL_LOCK_MODE` | `runtime` | `runtime` = 运行时锁屏；`startup` = 启动时就必须交出验证码 |
| `PANEL_BIND_HOST` | `127.0.0.1` | 面板启动上游服务时绑定的地址 |

```ini
MUSE2API_DIR=<muse2api 的目录>
# 可选：锁定出口国家（如 JP / US / CA / SG / MX / AU）。留空 = 任意 Muse 开放地区
REQUIRED_COUNTRY=
PROXY_VENDOR=你的供应商名
# 访问验证码（不写就自动生成一个，见下节）
PANEL_ACCESS_CODE=
```

---

## 访问验证码（准入闸门）

面板不是只读的：它能读代理凭据、启停服务、替人登录 muse.ai。
「只监听 127.0.0.1」挡不住同机上的另一个程序，更挡不住
`tools\start_all.py --host 0.0.0.0` 把面板开放到局域网。

**所以面板默认是上锁的：没有正确验证码，所有 `/api/*` 都拒绝。**

### 怎么用

1. 第一次启动时面板会自己生成一个验证码，写进
   `data/access_code.txt`（已 gitignore），并在控制台打印一遍。
2. 浏览器打开 <http://127.0.0.1:18611>，会看到一张锁屏卡片。
3. 输入验证码 → 解锁。会话 cookie 有效期 12 小时，用一次续一次。
4. 不知道验证码？在本机跑 `python access.py --show`。

也可以自己指定（在 `panel.env` 里写，或设同名环境变量）：

```ini
PANEL_ACCESS_CODE=你自己挑的一串
```

不想让明文落盘就只写哈希：

```powershell
python access.py --hash "你自己挑的一串"   # 打印 sha256，填进 PANEL_ACCESS_CODE_SHA256
```

验证码在比较前会**去空白并转成大写**，所以大小写和首尾空格都不影响结果。

### 两种锁定模式

| 模式 | 行为 |
|---|---|
| `runtime`（默认） | 面板照常启动，但所有 API 都锁着，浏览器里先输验证码才能用 |
| `startup` | **进程启动时**就必须拿到验证码，拿不到直接退出，不监听端口 |

`startup` 模式下验证码从三个地方来，优先级从高到低：
命令行 `--code <验证码>`、环境变量 `PANEL_ACCESS_CODE_INPUT`、交互式输入。

> `tools\start_all.py` 会从 `panel.env` / `data\access_code.txt` 取到验证码，
> 用环境变量传给面板子进程（**不进命令行**——命令行参数在任务管理器里
> 谁都看得到）。启动器本身是可信的：能读配置文件的程序本来就拥有全部权限。

### 防爆破

连续输错 5 次进冷却 60 秒，再错翻倍，封顶 10 分钟。冷却按客户端 IP 计。
「锁定面板」按钮可以随时把手上的会话作废。

### 关掉闸门

```ini
PANEL_ACCESS_CODE_REQUIRED=0
```

**不建议**。唯一合理的场景是你确认这台机器只有你一个人用，且永远不
`--host 0.0.0.0`。

---

### 目录布局的保证

面板与 muse2api **平级放置，各自的目录名等于各自的仓库名**：

```
<父目录>\
  ipalwayright2muse\   ← 面板（本仓库）
  muse2api\            ← muse2api 部署
```

这是默认的查找规则，而且**会被校验而不是被假设**——「服务控制」页的
「部署布局」卡片会逐项显示：是否平级、目标目录是否真的是 muse2api 部署、
`.env` 与账号池是否就位。布局不对时立刻能看出来，不会变成
「读不到账号池」这种难查的间接症状。

不在同一父目录时，用 `MUSE2API_DIR` 指过去即可。

---

## 链路工具

面板自带的链式中继（`tools/chain_proxy.py`）把「本地 HTTP 代理」转成
「跳板 → 静态住宅 SOCKS5」的完整链路。很多静态住宅供应商屏蔽境内直连，
必须经跳板接入：

```powershell
python tools\start_chain.py --socks-host <HOST> --socks-port <PORT> `
  --socks-user <USER> --socks-pass <PASS>
python tools\start_chain.py --stop
```

凭据写在 `data/chain.env`（已被 .gitignore 排除，绝不入库）。

### 直接粘 IPDEEP 的节点信息

面板「跳板状态」页有 **IPDEEP 上游凭据** 卡片：从 IPDEEP 账号后台点「切换格式」，
把节点信息原样粘进去即可，**两种格式都认**：

| 供应商给的格式 | 例子 |
|---|---|
| `主机:端口:用户名:密码` | `1.2.3.4:7085:ipdeep-abc:xyz` |
| `用户名:密码@主机:端口` | `ipdeep-abc:xyz@1.2.3.4:7085` |

- 「只识别格式」只解析不落盘，用来核对粘对了没有；
- 「保存并重启链路」写入 `data/chain.env` 并重启链式中继（**中继只在启动时读凭据，
  不重启等于没换**），随后实测上游节点是否还连得通；
- 带 `socks5://` 前缀也接受；密码里含 `:` 或 `@` 不会拆错；
- 面板只回显主机、端口和打码后的用户名，**密码永不回传前端**。

想走命令行也行，两种格式都能直接喂给 `start_chain.py`：

```powershell
python tools\start_chain.py --socks-host 1.2.3.4 --socks-port 7085 `
  --socks-user ipdeep-abc --socks-pass xyz
```

---

## 六个面板

| 面板 | 内容 |
|---|---|
| **出口合规** | 实测当前出口 IP / 国家 / 城市 / ASN / 时区；按 Muse 开放地区判定；ipwho.is + proxycheck.io + ip-api + scamalytics + blocklist.de 五源风险评分；静态性校验；muse2api 安全性判定；支持输入任意 IP 手测 |
| **出口保证** | **硬保证**：muse2api 的浏览器流量必须从你配置的静态住宅节点出去。四步核验 + 常驻看门狗 + 不符即停用账号；开关关闭时整页显示「出口保证已关闭」，不把直连报成故障 |
| **账号登录** | 在面板里登录 muse.ai 并取回 cookie；多账号各自一套；直接导入账号池；**邀请额度**卡：不登 Muse 网页直接读周限额、额外额度、邀请码与推荐链接（`invite.py`，10 分钟缓存） |
| **选点目录** | 供应商静态住宅节点全表，标注 Muse 合规、价格、CIDR，按价格排序 |
| **跳板状态** | 跳板出口与链路三层健康（中继 → 跳板 → 上游节点），给出是否需要切换的建议；**IPDEEP 上游凭据** 卡片：直接粘贴供应商给的节点信息（两种格式都认），一键写入并重启链路；**muse2api 出口开关**：一键让 muse2api 全部启用账号走 IPDEEP 静态住宅（static 策略），或清空代理直连（none 策略） |
| **服务控制** | 全部上游（muse2api 与 `upstreams.json` 登记的各家）的启停、PID、端口、启动时间；部署布局校验；接入信息与 API Key 的读取/生成；各上游的充值与购买入口 |

---

## 出口保证：四步核验

> 出口开关关闭（策略 none）时整页显示「出口保证已关闭」——直连是用户的主动选择，
> 不核对静态住宅出口，也不停用账号。

按顺序核验，任何一步不过，结论就是「不满足条件」，而不是「大概可以」。

| 步骤 | 检查 |
|---|---|
| **第1步 · 跳板运行** | 跳板端口在监听、读得到跳板出口 IP、跳板出口非中国大陆 |
| **第2步 · 代理开关** | 系统代理已开启且指向跳板端口、链式中继在监听、上游节点经跳板可达 |
| **第3步 · 静态住宅 IP** | 国家符合要求（`REQUIRED_COUNTRY`，留空则任意 Muse 开放地区）、出口静态不轮换、出口等于配置的节点、未被标记代理/VPN/Tor、欺诈分 0、proxycheck 风险分 0、未命中黑名单、供应商目录确有该国静态住宅节点 |
| **第4步 · muse2api 可用** | 服务在跑、无头浏览器在跑、账号池非空、**浏览器实际出口等于目标节点**、账号会话校验通过 |

### 第4步为什么必须实测浏览器

muse2api 的生成流量出自 Chromium，而前面所有检查都在 requests/链路层面做。
实测证据：**浏览器不挂代理时会跟随系统代理，从另一个 IP 出去**——
此时 requests 层的检查全绿，但账号已经在用错误的 IP 对接 Muse。

面板因此直接连到 **muse2api 正在运行的那个浏览器**（CDP 端点
`MUSE2API_CDP_PORT`，默认 19210），在它里面开一个用完即弃的隔离上下文：

```
Target.createBrowserContext {
    "proxyServer": <账号代理中继>,
    "proxyBypassList": "<-loopback>",
}
```

这就是 muse2api 自己给每个账号建上下文的方式——**同一个浏览器进程、
同一套启动参数、同一个账号代理配置**。测完立刻
`Target.disposeBrowserContext`，账号正在使用的上下文完全不受影响
（引擎是通过 `self.page.js()` 在自己的页面里读附件，不枚举标签页）。

面板同时测那个浏览器的**默认上下文**作为对照，把「如果不挂代理会用哪个 IP」
直接摆出来。

若 muse2api 的浏览器没起来（CDP 端点不可达），自动回退到另起一个
同配置 Chromium 测量，页面上的「实测对象」会如实标出用的是哪种。

### 处置：停用账号，阻断生成

实测到浏览器出口与目标节点不符时，**立刻把该账号 `enabled=false`**，
muse2api 不会用它出图/对话，直到人工在面板或管理页恢复。

只有**实测出不同的 IP** 才会触发停用。浏览器起不来、页面读不到这类
「测不出来」的情况只是提示，不会把一个正常账号误杀。

### 常驻看门狗

面板进程内每 **3 分钟**自动复检一遍并记录历史，不打开页面也持续生效。
页面「看门狗」卡片显示最近 20 次结论与处置动作。

---

## 账号登录与 cookie

muse.ai 的关键会话 cookie 是 `hatch_sess` / `hatch_vml`，都带 **httpOnly**——
网页里的 `document.cookie` 读不到，必须走浏览器底层（CDP）。

面板的登录流程跑在一个 `--proxy-server=<链式中继>` 的 Chromium 里，
**登录请求从同一个出口发出**，因此 cookie 的登录 IP 与出图时的出口 IP 一致，
不会触发 Muse 的地区/风控策略。这是硬要求，不能省。

- 动作逻辑复用 `tools/muse_login.py`（React 受控输入的填法、提交按钮识别、
  页面状态分类）
- 登录流程由后台线程驱动，UI 轮询状态；验证码直接在面板里输入
- 一个账号一套 cookie，多个账号并行管理；值默认脱敏，可显示完整值/复制
- 「导入账号池」直接推送到 muse2api，不需要复制粘贴
- 密码只在本机内存中使用，不落盘、不写日志

---

## 「住宅 IP」是怎么判定的

公共 IP 质量源**不会**把静态住宅代理标成 `Residential`——它的 IP 段挂在
机房 ASN 下，ip-api 照样标 `hosting=true`，proxycheck.io 标 `Business`。
这是静态住宅代理的常态，面板如实展示这些标签而不假装公共源认了它。

「住宅」由两样东西认定：**供应商产品线**（静态住宅节点目录佐证）
加上**行为证据**（多次采样恒定、专属凭据、单一 IP）。
**风险**那侧则由权威源兜底（欺诈分、风险分、黑名单、代理/VPN/Tor 标记）。

---

## API

```
GET  /api/ping                            探活（不返回任何业务数据，锁着也能探）
GET  /api/session                         闸门状态：是否要验证码、是否已解锁
POST /api/unlock                          {code} 提交访问验证码
POST /api/lock                            作废当前会话（重新上锁）
GET  /api/status                          服务总览
GET  /api/layout                          部署布局校验（平级 / 目录 / .env / 账号池）
GET  /api/exit?ip=<可选>                   单 IP 合规判定与风险评分
GET  /api/muse2api                        muse2api 安全性判定
GET  /api/guarantee                       看门狗最近一次结论 + 历史
POST /api/guarantee/check                 立刻复检四步（会实测浏览器出口，约 20 秒）
GET  /api/login/status                    登录会话状态（含各账号的 cookie）
GET  /api/login/pool                      muse2api 账号池总览
POST /api/login/start                     {email, password, label} 开始登录
POST /api/login/otp                       {code, session_id} 提交验证码
POST /api/login/import                    {session_id, label} 导入账号池
GET  /api/apikey                          读取当前 API Key 与接入地址
POST /api/apikey/rotate                   重新生成 API Key（旧 Key 立即失效）
GET  /api/catalog                         供应商节点目录
GET  /api/hop                             跳板与链路健康
GET  /api/ipdeep                          当前上游节点摘要（凭据打码）
POST /api/ipdeep                          {text, apply} 解析/写入 IPDEEP 节点信息
GET  /api/static-proxy                    muse2api 出口开关状态（策略 + 各账号对齐情况）
POST /api/static-proxy                    {on} 打开=账号走 IPDEEP 静态链路（static），关闭=清空代理直连（none）
GET  /api/upstreams                       上游清单、各上游出口与供应商链接
POST /api/invite/refresh                  强制重读 Muse 邀请额度（默认 10 分钟缓存）
GET  /api/invite                          Muse 周限额 / 额外额度 / 邀请码（邀请码默认打码）
GET  /api/quota                           Muse 两个额度池的当前读数
POST /api/service/{target}/{start|stop|restart}
```

`POST /api/ipdeep` 的 `text` 是供应商给的那一串（`主机:端口:用户名:密码` 或
`用户名:密码@主机:端口`）。`apply=false`（默认）只解析、不落盘；`apply=true`
写入 `data/chain.env` 并重启链式中继，再回传上游是否可达。密码永不出现在响应里。

**多上游的取数方式**：前端每个请求都带 `?upstream=<上游 id>`，后端据此把
数据指到选中的上游（muse2api / deepseek2api / …）。`/api/service/{target}/…`
的 `target` 是 `upstreams.json` 登记的全部上游 id（外加 `chain`）。

**除 `/api/ping`、`/api/session`、`/api/unlock` 外，所有端点都需要先解锁。**
没解锁的请求返回 `401` + `{"locked": true}`。

---

## 安全边界

- 面板只监听 `127.0.0.1`，不对外暴露
- **所有 `/api/` 都要先过访问验证码**（见「访问验证码」一节）。解锁靠的是
  一次性的会话 cookie（HttpOnly + SameSite=Strict，12 小时滑动续期）
- 上游代理凭据（`data/chain.env` 的 SOCKS 用户名/密码）永不回传前端，也不出现在日志里
- 登录密码只在内存中使用，不落盘、不写日志
- cookie 只在内存中，面板默认脱敏显示
- 服务控制是**有副作用**的操作（会启停进程）。这是明确要求的功能，
  按钮即用户动作，不再叠加确认弹窗
- 面板启动上游服务时按 `PANEL_BIND_HOST`（默认 `127.0.0.1`）绑定，
  **不照搬** `upstreams.json` 里写死的 `0.0.0.0`——那会把带管理接口的
  服务开到局域网上

### 提交前凭据闸门

```powershell
python tools\_precommit_gate.py
```

扫描**暂存的 git blob**（不是工作区）里的凭据明文，命中即拒绝提交。
范围包括本仓库的 `data/`、`panel.env`，以及 `MUSE2API_DIR` 下
muse2api 那边的 `.env` / `chain.env` / 账号备注。

---

## 仓库结构

```
server.py            面板 HTTP 服务（stdlib http.server）
access.py            访问验证码闸门：校验、会话、防爆破
core.py              基础能力 + 配置 + 出口检测 + 服务控制
guarantee.py         出口保证四步核验 + 浏览器实流 + 看门狗
login.py             muse.ai 登录（多账号、各自一套 cookie）
invite.py            Muse 邀请额度直读（周限额 / 额外额度 / 邀请码，CDP 页面读数）
upstreams.py         多上游注册表：按 upstreams.json 决定数据指到哪个上游
upstreams.example.json 上游登记的示例（不含本机路径，可入库参照）
static/index.html    前端（单文件，内联 CSS/JS，无构建步骤）
lib/
  cdp.py             Chrome DevTools Protocol 客户端（vendored 自 muse2api）
  proxy.py           账号代理中继（vendored 自 muse2api）
  browser.py         Chromium 探测与 CDP 端口
web2api/             各家网页版 AI 的共用框架（接入新上游的关键）
  contract.py        上游契约 FastAPI mixin——实现它，面板就能接管这个服务
  capture.py         内部 API 抓取工具（真实流量捕获）
  pow.py             DeepSeek PoW 求解（跑官方 wasm）
  sse.py             各家 SSE → OpenAI chunk 映射
services/            *2api 服务家族（各自一个目录，共用 web2api 框架）
  deepseek2api/      DeepSeek 网页版聊天（部署在仓库外，upstreams.json 登记）
  chatgpt2api/       ChatGPT —— 契约已通，对话链路待抓包接上
  longcat2api/       LongCat —— 契约已通，图片/视频/对话待接
  kimi2api/ · grok2api/ · qwen2api/ · doubao2api/ · mistral2api/ · perplexity2api/
                      脚手架状态：契约已通，对话链路待接
tools/
  muse_login.py      muse.ai 登录自动化
  chain_proxy.py     链式中继（本地 → 跳板 → 上游 SOCKS5）
  start_chain.py     链路启动器
  ipdeep_catalog.py  供应商节点目录抓取
  _panel_smoke.py    冒烟测试
  _ipdeep_format_test.py IPDEEP 两种凭据格式的单元测试（不联网、不碰真实配置）
  _access_code_test.py 访问闸门的单元测试（不联网、不碰真实配置）
  _precommit_gate.py 凭据闸门
  ...
data/                面板自身数据（chain.env 等，含明文凭据，已 gitignore）
panel.env            面板配置（已 gitignore）
```

---

## 支持这个项目

这个面板是**独立维护**的：它要持续跟进 muse.ai 的页面变化、代理供应商的
节点目录、IP 质量查询源的接口（这几个源都改过接口或换过域名）。

如果你用得上它，欢迎赞助 **$10** —— 一次性或按月都行：

- **GitHub Sponsors**：<https://github.com/sponsors/hzerther-hub>

赞助用于：

- 跟进 muse.ai / 供应商 / 各类 IP 查询接口的变动，保持功能可用
- 维护节点目录抓取与多源风险评分
- 响应 issue 与新地区的适配需求

不想赞助也完全没关系——项目会继续维护，MIT 协议，欢迎 fork 和提 PR。

---

## 已知限制

**跳板节点无法程序化切换。** 常见的 GUI 客户端（mihomo 内核）在运行的核心
实例上没有开 `external-controller`，节点配置存在加密存储里，GUI 的 IPC 端口
也不是 HTTP API。面板因此只做只读检测与建议，实际切换需在客户端手动操作。

**节点目录的 CIDR 覆盖不全。** 通常只有促销节点带 `IpSection`（CIDR），
常规价节点只有国家/城市码与价格。面板按此如实展示，不臆造 CIDR。

**公共源不认「住宅」。** 见上文判定口径。

---

## 常见问题：面板说「出口与配置的节点不一致」

这是最容易被误导的一个症状，值得单独说。

### 症状

「出口保证」第 3 步报：

```
出口 IP 与配置的节点 203.0.113.45 不一致
```

面板自己测到的出口变成了**跳板（iKuuu）的 IP**，而不是静态住宅节点的 IP。

### 真实原因：跑的是旧版中继

链式中继是一个独立进程。**如果它是从 muse2api 目录里以 `__pycache__` 下的 `.pyc`
启动的（命令行长这样）**：

```
python <muse2api 目录>\tools\__pycache__\chain_proxy.cpython-313.pyc
```

那它就不是本仓库的 `tools/chain_proxy.py`——旧版本不做 SOCKS5 跳板，流量
止步于跳板，出口自然就是跳板 IP。

本仓库的启动器 `tools/start_all.py` 拉起的是**本仓库的** `tools/chain_proxy.py`，
带完整的 `跳板 → SOCKS5` 链路。

### 怎么确认

```powershell
# 看 17891 到底是谁在听
Get-NetTCPConnection -LocalPort 17891 -State Listen |
  Select-Object OwningProcess
Get-CimInstance Win32_Process -Filter "ProcessId=<上面的 PID>" |
  Select-Object CommandLine
```

命令行里出现 `__pycache__` → 就是跑错了；出现 `ipalwayright2muse\tools\chain_proxy.py`
→ 才是对的。

### 怎么修

```powershell
python tools\start_all.py restart chain
```

### 顺带一个测量陷阱

**用 PowerShell 的 `Invoke-WebRequest` + `$env:HTTP_PROXY` 测出来的出口 IP 是
不可信的。** WinINET（系统代理）和 `HTTP_PROXY` 环境变量在 Windows 上是两套
机制，`Invoke-WebRequest` 走哪条不确定——实测会拿到跳板 IP，让人误判中继坏了。

**用 Python 显式指定代理测**，结论可靠：

```powershell
python -c "import urllib.request as u; o=u.build_opener(u.ProxyHandler({'http':'http://127.0.0.1:17891'})); print(o.open('http://ip-api.com/json/?fields=query',timeout=30).read().decode())"
```

- 经中继 `:17891` → 目标静态住宅 IP（本例 `203.0.113.45`）
- 经跳板 `:7890` → 跳板 IP（本例 `198.51.100.7`）

面板自己的 `/api/status` 走的是显式代理，所以它的读数是对的。

### 另外：账号被停用不一定是真坏了

看门狗实测到浏览器出口与目标节点不符时，会把账号 `enabled=false` 阻断生成。
如果那次测的是**旧版中继**的出口，误伤就会发生。修好中继后到
「账号登录」页把账号恢复即可。

---

## 相关链接

- muse2api（上游）：<https://github.com/czg86389-hub/muse2api>
- 节点目录抓取源（本项目内置的目录工具读的就是它）：<https://www.ipdeep.com/static-residence>
  （`ipdeep.cn` 是同一站的中文门面，目录与价格完全一致；账号门户是同一个
  `user.ipdeep.com`，靠 `?language=` 切中英文）
- muse.ai：<https://muse.ai/>

## License

MIT
