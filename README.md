# 微博聊天（weibochat）源码说明

> 本文按当前源码整理。  
> 整理时的源码版本：`v1.3.0`（唯一版本来源：`version.py` 的 `APP_VERSION`）；其后尚未打包的改动见 `changelog.txt` 的 `v1.x.x` 段。  
> 目标平台：Windows 桌面端；界面运行在本机 WebView2 中。

## 1. 项目是什么

“微博聊天”是一个本机运行的微博网页版私信 / 群聊客户端，把微博的聊天能力封装成桌面应用。

它主要解决五件事：

1. **登录**：在应用内展示二维码，用微博手机端扫码，登录凭证加密保存在本机。
2. **查看与检索**：读取微博会话和聊天记录，在本地 SQLite 中建立可搜索的消息库。
3. **同步与实时接收**：启动后自动做增量同步；运行中通过微博 CometD 实时接收新消息；同步按会话逐页写入并即时刷新当前群正文。
4. **消息操作**：发送文字和图片、引用回复、撤回消息、查看 / 保存 / 复制图片和文件、管理置顶 / 折叠会话等。
5. **聊天助手（可选）**：使用用户自己的 OpenAI 兼容 API Key，对本地聊天记录做只读分析、总结与群聊日报；只发送所选范围的文本，不发送图片、媒体文件和微博登录凭证。

应用不是微博官方客户端，也不依赖浏览器自动化完成日常运行。默认路径是通过 HTTP 接口直接访问微博网页版聊天服务，只有可选的 CLI 浏览器后端（`py sync.py sync --browser`）使用 Playwright。

## 2. 快速开始

### 2.1 已打包版本

直接运行 `微博聊天.exe`。

程序会：

- 在本机 `127.0.0.1:8765` 启动本地 HTTP 服务；
- 打开 WebView2 桌面窗口（默认 1280×720）；
- 如果本机还没有有效登录态，在界面中显示扫码登录卡片；
- 登录成功后自动同步并连接实时推送。

如果 8765 端口已被本程序占用，启动脚本会提示“已经在运行”，避免重复开实例。

主程序与独立更新器 `updater.exe`（位于安装目录的 `internal/` 下）需要同时存在，才支持自动更新（见第 9 节）。

### 2.2 源码运行

在项目目录执行：

```bash
py app.py
```

或双击 `启动微博聊天.bat`。启动前先安装依赖（版本已固化在 `requirements.txt`）：

```bash
py -3 -m pip install -r requirements.txt
```

主要依赖：

- `requests`、`certifi`：微博 HTTP 接口、TLS 根证书
- `websocket-client`：实时通道的 WebSocket 传输；未安装时会降级为长轮询
- `pywebview`、`pythonnet`：桌面窗口、托盘与 WinForms 集成（Windows）
- `playwright`：可选，仅 `py sync.py sync --browser` 浏览器后端需要；如要用浏览器模式还需另装 Chromium

聊天助手（右侧栏）不需要额外 Python 依赖：通过标准库 `requests` 调用任意 OpenAI 兼容接口。首次使用需在 **设置 → 聊天助手** 选择服务商、填写 API Key 与模型名并测试连接；模型需支持工具调用（tools）。密钥用 Windows DPAPI 加密后保存在 `data/ai_config.dat`。

仅使用命令行同步时：

```bash
py sync.py list
py sync.py sync
py sync.py sync 会话名一 会话名二
py sync.py backfill 会话名 --until 2026-01-01
```

可选浏览器后端（仅当 Cookie 失效、需重新登录时）：

```bash
py sync.py sync --browser
```

该模式额外需要 Playwright 和 Chromium。日常桌面应用不使用这条路径。

### 2.3 冒烟验证

```bash
py app.py --smoke
```

启动约 8 秒后强制关闭窗口，用于验证桌面端能否正常启动，不依赖用户手动关闭。

### 2.4 仅启动本地服务

```bash
py serve.py
```

然后访问：

```text
http://127.0.0.1:8765/
```

这个模式只有网页界面和本地 API，没有桌面窗口、托盘或系统剪贴板桥接中的部分能力。正常使用推荐 `app.py`。

## 3. 整体架构

```text
┌──────────────────────┐
│ 微博聊天.exe / app.py │
│ WebView2 桌面窗口     │
│ 托盘与关闭策略        │
└──────────┬───────────┘
           │ http://127.0.0.1:8765
           ▼
┌─────────────────────────────────────────┐
│ serve.py：本地 HTTP 服务与业务编排      │
│ 会话 / 消息 / 搜索 / 发送 / 同步 / SSE  │
│                                         │
│ ai_agent.py ─ ai_llm.py ─ ai_tools.py   │
│ 聊天助手编排 / LLM 客户端 / 只读工具集   │
└───────┬───────────────┬─────────────────┘
        │               │
        ▼               ▼
┌───────────────┐  ┌────────────────────┐
│ store.py      │  │ sync.py            │
│ SQLite 数据层 │  │ 全量 / 增量 / 补历史│
└───────┬───────┘  └─────────┬──────────┘
        │                    │
        │              ┌─────▼─────────────────┐
        │              │ weibo_api.py          │
        │              │ 微博网页版 HTTP 接口   │
        │              └─────┬─────────────────┘
        │                    │
        │              ┌─────▼─────────────────┐
        │              │ realtime.py           │
        │              │ CometD 实时推送        │
        │              └───────────────────────┘
        │
        ▼
┌─────────────────────────────────────────┐
│ viewer/index.html + emojis.json          │
│ 原生 HTML / CSS / JavaScript 单页界面    │
└─────────────────────────────────────────┘
```

数据流可以概括为：

```text
扫码凭证 → 接口同步 / 实时推送 → SQLite → 本地 API → 页面渲染
页面操作 → 本地 API → 微博接口 → 结果落库 → SSE 广播给页面
聊天助手 → 只读工具查 SQLite → 用户自己的 LLM 服务 → SSE 流式回答与 [编号] 引用
```

## 4. 核心模块职责

### `app.py`：桌面入口与窗口生命周期

负责创建 WebView2 窗口、启动或复用本地服务，以及处理窗口关闭行为。

关键点：

- 默认窗口大小为 1280×720，并设置相同的最小尺寸。
- 首次点击关闭按钮且尚未选择偏好时，取消关闭，由网页弹出“最小化到托盘 / 直接退出”的选择框。
- 用户可以选择记住偏好；偏好保存在 SQLite 的 `meta` 表中。
- 窗口收进托盘后，只有收到他人的新消息才闪烁托盘图标。
- 通过 `window.pywebview.api.close_choice()` 接收网页传回的关闭选择。
- WebView2 缓存放在数据目录的 `data/webview/`，避免写进程序安装目录。

### `serve.py`：本地服务与业务中枢

这是代码量最大的模块，包含：

- `SyncManager`：后台同步任务、进度、停止、结果状态；按会话统计本轮新入库条数（`written`）与当前会话（`current_gid`），供前端边补边刷。
- `Hub`：SSE 订阅者管理与消息广播；后台任一环节判定 `LoginRequired` 时经 `notify_login_expired()` 幂等停掉同步 / 推送 / 对账并广播 `login_expired`，前端自动弹出扫码登录，扫码成功后复位。
- 登录、同步、实时推送、撤回对账、链接预览、发送消息、剪贴板、图片保存 / 复制、登出等业务函数。
- `Handler`：本地 HTTP 路由、静态资源、媒体流、SSE、AI 流式问答与文件操作。

服务只绑定 `127.0.0.1`，不是对外服务。发送、撤回、登出、AI 写入与删除等接口还检查了 JSON 类型和请求来源。前端 `viewer/index.html` 由本地服务以 `no-store` 直接返回；`/api/ui_rev` 下发当前前端文件指纹，方便排查“页面缓存没更新”。

### `store.py`：SQLite 存储层

数据库位置由 `paths.py` 决定，默认是项目目录或 exe 同目录下的 `data/chat.db`，可用 `WB_DATA_DIR` 覆盖。

主要数据表：

| 表                 | 作用                                                     |
| ------------------ | -------------------------------------------------------- |
| `groups`           | 会话快照：名称、类型、成员数、最后消息、置顶、折叠、已读游标等 |
| `messages`         | 消息正文、发送者、时间、类型、媒体信息、引用与撤回标记           |
| `users`            | 微博昵称与备注                                            |
| `group_members`    | 群内昵称                                                 |
| `sync_state`       | 每个会话的同步游标等                                       |
| `media`            | 媒体文件缓存索引（含图片真实宽高比 `ratio`）                  |
| `revoked_local`    | 服务端原地改写为撤回提示的消息记录                             |
| `meta`             | 用户名显示方式、关闭动作、折叠列表、更新检查缓存等偏好            |
| `ai_sessions`      | 聊天助手本机历史会话                                       |
| `ai_turns`         | 聊天助手问答轮次与证据引用映射                                 |
| `ai_summary_cache` | 聊天助手分块摘要缓存                                       |

消息通过 `(group_id, msg_key)` 去重。数据库启动时会检查并补充缺失字段。系统提示由 `NOT_SYS_SQL` 统一排除，左栏预览、未读数、日历热力图与 AI 检索共用同一口径。

显示名支持三种模式：

- `both`：群昵称与微博昵称组合显示；
- `group`：优先群昵称；
- `weibo`：优先微博昵称。

### `sync.py`：同步与历史补齐

负责会话列表、消息翻页、昵称 / 备注 / 群元数据同步。

同步机制：

- 每页 50 条（接口实测支持；早期为对齐微博网页版翻页节奏设为 20 条，现减少翻页请求数）。
- 页面请求之间带随机间隔，避免机械高频请求。
- 会话同时包含群聊和单聊；根据会话 ID 形态区分类型。
- 支持直接 HTTP 后端和 Playwright 页面后端。
- CLI 的 `backfill` 可以指定目标日期，未完成时支持多轮续跑。

同步水位是防漏消息的关键：桌面端使用 `sync_state.last_synced_mid` 作为已确认连续的游标，不直接拿本地最大消息 ID。因为刚连上推送时，本地最大 ID 可能已经越过断档，若再拿它当同步起点，中间消息就会被跳过。

### `weibo_api.py`：微博接口客户端

封装 `requests.Session`，主要负责：

- 读取并应用本机登录 Cookie；
- 设置网页版客户端请求头；
- GET / 表单 POST 与失败重试；
- 请求节流；
- 检测登录失效并抛出 `LoginRequired`；
- 服务端刷新 Cookie 后写回本机凭证；
- 会话列表、文字 / 图片发送、单聊 / 群聊撤回等接口。

### `realtime.py`：实时消息通道

实现微博网页版使用的 CometD 协议：

```text
握手 → 订阅自己的消息通道 → 持续 connect 等待事件
```

传输策略：

1. 优先 WebSocket；
2. 连续握手失败后降级 HTTP 长轮询；
3. 断线后指数退避重连；
4. 看门狗检测通道假死；
5. 登录失效与其他连接错误分开处理。

这里还处理了一个特定 TLS 问题：微博推送域名可能不下发中间证书，项目在 `certs/` 中内置所需证书，并与 certifi 根证书合并，仍然保留证书校验。

### `media.py`：媒体缓存

负责图片缩略图、原图、视频和文件的下载与缓存，避免同一媒体被并发重复下载。

支持：

- 普通图取 600px 缩略图；微博 CDN 会把长宽比夹进 5:12 ~ 12:5 后中心裁剪，因此贴着裁剪边界的超宽 / 超长图改取 `msget` 原图，在本地等比缩到 ≤900×1020 后缓存为 `<fid>.fit.<ext>`，旧裁剪缓存访问时会自动重抓；
- 原图与图片真实宽高比（`media.ratio`，由 `/api/messages` 下发为 `img_ratio` 供页面预占位）；
- 动画表情；
- 视频及封面；
- 文件原始字节；
- 根据文件内容补充或纠正扩展名。

缓存元数据写入 SQLite，实际文件保存在数据目录的 `media/` 下。

### `ai_agent.py` / `ai_llm.py` / `ai_tools.py`：聊天助手

右侧「聊天助手」是 BYOK（自带 API Key）的只读分析 Agent，零新增第三方依赖：

- `ai_llm.py`：OpenAI 兼容 Chat Completions 客户端，预设 DeepSeek / 通义千问 / Kimi / OpenAI / OpenRouter 与自定义地址；统一流式 SSE、工具调用与错误文案；连接测试会探测模型是否支持 tools。`thinking_level` 采用抽象档位 off / low / medium / high，由 `thinking_capability()` 按「接口域名 + 模型名」映射到各平台实际参数（如硅基流动 Qwen3 的 `enable_thinking` + `thinking_budget`、DeepSeek / 智谱 / OpenAI 的 `reasoning_effort` 等），设置页下拉选项也随之动态变化；切换模型时不支持的档位会自动收敛。
- `ai_tools.py`：仅八个白名单只读工具，全部参数化 SQL，复用 `store.NOT_SYS_SQL` 与前端同一套昵称口径，不返回本地文件路径、凭证或同步游标：
  - `query_messages`：按群 / 日期 / 发送者 / 关键词读取原文，支持 `offset` 分页续读；
  - `search_messages`：关键词跨群或群内检索；
  - `get_context`：按消息 mid 或时间定位锚点并读取前后上下文，登记真实可点击 `[编号]`；
  - `message_stats`：SQL 全量精确统计条数与分组，支持按人 / 天 / 月 / 群 / 小时 / 星期、`sender_id` 指定单人及时间升/降序，不受逐条读取上限影响；
  - `list_conversations`：会话目录（名称搜索、群聊/单聊过滤、按活跃/消息数/名称排序）；
  - `list_members`：群内发言人目录（uid、显示名、微博昵称、备注、发言数）；
  - `media_stats`：按群 / 日期 / 发送者统计纯文本、图片、视频、表情、文件、链接卡片与含链接消息占比；
  - `summarize_range`：对范围内全部非系统消息做分块摘要（≤300 条一次，超过按 300 条一段、最多 10 段 = 3000 条），由模型按信息价值自行挑选代表消息并登记为可点击 `[编号]`（每段最多 12 条，未标注时程序保底）。
- `ai_agent.py`：注入本机日期与回答规则，编排多轮工具调用，流式输出 `status` / `tool` / `reasoning` / `delta` / `citations` / `done` / `error` 事件；回答完成后按真实消息核对引用、剔除无依据的 `[编号]` 并重排为连续 `[1]…[N]`；历史问答保存在 `ai_sessions` / `ai_turns`，支持查看、单条删除与清空。

默认安全上限：`max_messages_per_ask=500`、`max_context_chars=24000`、`max_steps=10`、`max_calls_per_min=10`、`temperature=0.3`、`max_tokens=1200`、`thinking_level=off`。客户端单次模型请求读超时 120 秒（连接超时 10 秒，测试连接 20 秒）；这是本机客户端等待响应的时间，不是模型服务返回的固定限制。图片、媒体文件和登录凭据不会发送给 AI。

### `qrlogin.py` / `auth.py` / `secure_store.py`：登录与凭证

职责分离：

- `qrlogin.py`：获取二维码、轮询扫码状态；
- `auth.py`：凭证读写、旧格式迁移、登录状态判断；
- `secure_store.py`：调用 Windows DPAPI 加密和解密（AI 密钥也复用该模块）。

默认凭证文件是 `cookies.dat`，不是明文。旧版 `cookies.json` 会在首次读取时尝试迁移为加密文件。`data/ai_config.dat` 同样为 DPAPI 加密的本地配置。

> DPAPI 与当前 Windows 用户账户绑定。把 `cookies.dat` 或 `ai_config.dat` 复制到另一台机器或另一个 Windows 账户，通常无法解密，需要重新扫码登录 / 重新填写 API Key。

### `paths.py`：路径规则

区分三类位置：

- `app_root()`：源码运行时是项目目录；打包后是 exe 所在目录。
- `data_dir()`：可写数据目录，默认 `data/`，可用环境变量 `WB_DATA_DIR` 覆盖。
- `resource_dir()`：只读资源目录；打包后位于 PyInstaller 解压目录。

登录凭证 `cookies.dat` 放在程序根目录，数据库、AI 配置和缓存放在数据目录。

### `tray.py`：系统托盘

基于 Windows 通知区域图标，提供显示窗口、退出、新消息闪烁等能力。托盘不可用时不会把窗口永久藏起来，而是退回正常关闭逻辑。

### `viewer/index.html`：前端界面

这是一个没有构建步骤的单文件前端，HTML、CSS 和 JavaScript 都放在 `index.html` 中，`emojis.json` 提供微博表情映射。

主要界面能力：

- 会话列表、未读数、群主未读标记、置顶与折叠（含折叠入口汇总气泡）；
- 消息按时间分页加载，向上翻历史；同步进行中按会话增量即时刷新当前群正文，翻历史或搜索时不打断阅读；
- 关键词、发送者、日期范围搜索，日历按天显示消息热力图（5 档热度，跟随聊天配色）；
- 引用解析、引用跳转、查看前后文；支持卡片式与链式两种引用样式；
- 图片、视频、文件、表情、链接预览卡片；图片按真实比例预占位不跳动，超宽 / 超长图不裁剪；
- 大图浮层支持左右切换、缩放、旋转、还原、保存、拖拽平移，并显示发送者、时间、尺寸与序号；气泡图右键可查看大图 / 保存图片 / 复制图片；
- 消息右键菜单、撤回、复制、引用、按用户名搜索发言；输入框 `@` 成员昵称补全；
- 8 类系统提示可按类屏蔽（新微博、撤回、入群 / 退群、诈骗、群标识播报、升级信息、红包提示、其他官方提示），可在设置里勾选或直接在提示行右键屏蔽；
- 右侧聊天助手：范围切换（当前群 / 全部群）、思考过程折叠与 token 统计、群聊日报时间线卡片、`[编号]` 点击跳回原消息、历史对话查看与右键删除单条记录；
- 文字 / 图片发送，支持粘贴和拖放图片；
- 浅色 / 暗色主题与多套聊天配色；
- 设置、扫码登录、同步进度、版本信息 / 检查更新、登出与清理确认。

页面通过 `fetch` 调用本地 API，通过 `EventSource('/api/stream')` 接收服务端 SSE 事件。部分纯展示偏好保存在 `localStorage`，账号相关偏好和业务状态保存在 SQLite。

## 5. 数据与文件布局

仓库中的源码结构：

```text
weibochat/
├── app.py                  # 桌面入口
├── serve.py                # 本地 HTTP 服务与业务编排
├── store.py                # SQLite 数据层
├── sync.py                 # 同步与历史补齐
├── weibo_api.py            # 微博 HTTP 接口客户端
├── realtime.py             # CometD 实时推送
├── media.py                # 媒体下载与缓存
├── ai_agent.py             # 聊天助手编排与历史
├── ai_llm.py               # OpenAI 兼容 LLM 客户端
├── ai_tools.py             # 聊天助手只读工具集
├── qrlogin.py              # 扫码登录
├── auth.py                 # 凭证管理
├── secure_store.py         # Windows DPAPI 加解密
├── paths.py                # 源码 / 打包路径规则
├── tray.py                 # 系统托盘
├── version.py              # 软件名与版本号唯一来源
├── update_check.py         # 检查 GitHub Releases 新版本
├── updater.py              # 独立更新器（等退出→覆盖→重启）
├── requirements.txt        # Python 依赖
├── README.md               # 本说明
├── changelog.txt           # 更新记录
├── viewer/
│   ├── index.html          # 前端单页
│   └── emojis.json         # 微博表情映射
├── certs/                  # TLS 证书资源
├── icon.ico                # 应用图标
├── 微博聊天.spec            # PyInstaller 打包配置（主程序）
├── updater.spec            # PyInstaller 打包配置（独立更新器）
└── 启动微博聊天.bat          # 源码方式启动脚本
```

以下文件由程序在运行时于本机生成，不进入仓库，也不进入分发包：`data/`（含 `chat.db`、`ai_config.dat`、`media/`、`file/`、`webview/`、`ca-bundle.pem`）和 `cookies.dat`（DPAPI 加密登录凭证）。程序会在用户机器上自行初始化这些目录。分发包应排除缓存、备份和日志等本机数据。`temp/` 是本地临时目录（更新下载包、更新器日志、本地测试），同样不进仓库与分发包。

## 6. 本地 API 概览

| 接口                              | 用途                                                     |
| --------------------------------- | -------------------------------------------------------- |
| `GET /api/auth`                   | 本地登录状态                                             |
| `GET /api/login/qr`               | 获取登录二维码                                           |
| `GET /api/login/poll`             | 轮询扫码结果                                             |
| `GET /api/realtime`               | 实时通道状态                                             |
| `GET /api/groups`                 | 会话列表、未读 / 群主未读与实时计算的预览                       |
| `GET /api/pins`                   | 置顶会话列表                                             |
| `GET /api/folded` / `POST /api/folded` | 读取 / 设置折叠会话                                  |
| `GET /api/messages`               | 查询消息（附带图片真实比例 `img_ratio` 等）                    |
| `GET /api/messages/count`         | 按关键词 / mid 范围统计消息数（搜索、未读与定位视图）           |
| `GET /api/message`                | 单条消息                                                 |
| `GET /api/senders`                | 会话发送者列表                                           |
| `GET /api/quote_target`           | 查询引用目标                                             |
| `POST /api/quote_names`           | 批量补全引用作者名                                        |
| `GET /api/calendar/counts`        | 按天非系统消息数（日历热力图）                                 |
| `GET /api/stream`                 | SSE 实时事件                                             |
| `POST /api/sync`                  | 启动同步；带 `groups` 时补指定会话历史                        |
| `GET /api/sync/status`            | 同步进度、按会话写入计数与结果                                 |
| `POST /api/sync/stop`             | 请求停止同步                                             |
| `POST /api/send`                  | 发送文字                                                 |
| `POST /api/send_image`            | 发送图片，请求体为原始字节                                    |
| `POST /api/recall`                | 撤回消息                                                 |
| `POST /api/read`                  | 清除本地未读                                             |
| `GET /api/prefs` / `POST /api/prefs` | 读取 / 保存偏好                                       |
| `POST /api/pin`                   | 置顶会话                                                 |
| `POST /api/owner_alert`           | 群主消息提醒开关                                          |
| `GET /api/media`                  | 媒体内容，支持 Range 请求与缩略图 / 原图 / 表情 / 视频           |
| `GET /api/link_thumb`             | 链接预览缩略图                                           |
| `GET /api/link_preview`           | 链接预览卡片数据                                         |
| `GET /api/save_file`              | 保存附件到 `data/file/`                                |
| `GET /api/save_image`             | 保存图片原图到 `data/file/`，重名自动编号                       |
| `GET /api/clipboard_image`        | 将图片原图写入 Windows 剪贴板                                 |
| `GET /api/open_folder`            | 用资源管理器打开附件目录                                     |
| `GET /api/open_url`               | 用系统默认浏览器打开链接                                     |
| `POST /api/clipboard`             | 写入系统剪贴板                                           |
| `GET /api/ai/config` / `POST /api/ai/config` | 读取 / 保存聊天助手配置（密钥不回传明文）           |
| `POST /api/ai/test`               | 测试 AI 服务连接与工具调用支持                                 |
| `GET /api/ai/estimate`            | 预览 AI 分析范围的消息规模                                   |
| `POST /api/ai/ask`                | 发起聊天助手提问，SSE 流式返回思考、证据与回答                    |
| `POST /api/ai/stop`               | 停止正在进行的分析                                        |
| `GET /api/ai/history`             | 本机 AI 历史会话列表与问答详情                                 |
| `DELETE /api/ai/history`          | 清空本机 AI 历史                                         |
| `DELETE /api/ai/history/<id>`     | 删除单条 AI 历史会话                                      |
| `POST /api/ai/history/clear`      | 清空本机 AI 历史（POST 等价入口）                              |
| `POST /api/logout`                | 登出，保留本地数据                                        |
| `POST /api/logout/wipe`           | 登出并清理本地数据，需要确认标记                                |
| `GET /api/ui_rev`                 | 当前前端文件指纹（排查页面缓存）                                 |
| `GET /api/changelog`              | 当前版本更新内容（读 `changelog.txt` 对应段落）                  |
| `GET /api/update/check`           | 检查 GitHub Releases 新版本（`force=1` 跳过缓存）             |
| `GET /api/update/status`          | 更新包下载进度与状态                                       |
| `POST /api/update/start`          | 下载更新包并启动独立更新器，需 `asset_url`                     |

## 7. 开发注意事项

### 版本号

版本号统一在 `version.py`：

```python
APP_VERSION = "1.3.0"
```

窗口标题、托盘提示、设置页版本号和 `/api/ui_rev` 都从项目标识读取（窗口标题与托盘只显示软件名，不显示版本号）。不要在前端或业务代码中另写硬编码版本号。每次改动记入 `changelog.txt` 顶部的 `v1.x.x` 占位段，真正打包时再确定实际版本号并升版。

### 前端修改

`viewer/index.html` 由本地服务直接返回，并设置 `no-store`。修改后刷新页面即可，不需要前端构建。

### 同步相关改动

修改同步逻辑时重点关注：

- 不能把“本地最大 mid”和“已确认连续游标”混用；
- 推送与增量同步同时写入时，必须保证去重和游标推进正确；
- 新消息通知不能打断用户正在查看历史的位置；
- 同步中增量刷新当前群时，要避开翻历史、搜索筛选与前后文定位视图；
- 登出 / 清理数据库前需要先停止后台任务。

### 聊天助手相关改动

- 模型只能调用 `ai_tools.py` 里的八个白名单只读工具，不接受模型传入任意 SQL；
- 回答中的 `[编号]` 必须能对应真实消息，后端有一层核对、剔除编造与连续重排，前端再把真实编号渲染为可点击引用；
- 群聊日报等需要大范围覆盖的问题可使用 `summarize_range`，并如实说明覆盖范围；
- 本机测试请通过 `WB_DATA_DIR` 指向临时目录，避免污染真实 `data/chat.db` 与 `data/ai_config.dat`。

### 运行日志与回归测试

- 桌面程序以 `console=False` 打包，启动后所有 `print` 输出与关键异常栈写入 `data/app.log`（1MB × 3 轮转，不记聊天正文与凭证）；排查异常先看该文件，更新器日志另在 `temp/updater.log`。
- 核心逻辑配有最小回归测试（仅标准库，无需安装额外依赖）：`python -m unittest discover -s tests -v`。改动系统提示判定、更新检查、更新器或前端提示分类后建议先跑一遍。

### 安全边界

- 本地服务没有用户登录或 API Token，依赖回环地址和同源检查降低风险。
- 这是本机第三方客户端：设置、偏好和本地数据只服务于当前机器，不会同步到微博账号；部分偏好接口未做同源检查属于这一使用场景下的设计取舍，不视为问题。
- 不要把 8765 端口改成对外监听后直接暴露到公网。
- `cookies.dat` 和 `data/ai_config.dat` 是敏感凭证，不能提交到仓库或打入分发包。
- `data/chat.db` 包含聊天内容；聊天助手只把用户所选范围的文本发给用户自己配置的 AI 服务商，不发送图片、媒体文件和微博登录凭证。备份和分享前要注意隐私。

## 8. 当前源码中可见的遗留问题

以下是从源码直接观察到的事项，不代表已经修复：

1. 桌面端使用 Windows DPAPI、WinForms 和 WebView2，当前登录存储与托盘实现不是跨平台方案。
2. 聊天助手依赖模型支持工具调用（function calling / tools），不支持的模型只能在测试连接时被识别并提示更换。

## 9. 打包

主程序的打包配置位于 `微博聊天.spec`，入口为 `app.py`，输出 `dist/微博聊天/`。配置排除了 Playwright、pip、setuptools 和 tkinter 等非桌面运行必需内容。

```bash
pyinstaller 微博聊天.spec
```

打包完成后应检查产物中没有 `data/`、`cookies.dat`、浏览器缓存、聊天数据库或其他本机用户数据。

### 自动更新与独立更新器

自动更新需要两个 exe：安装目录根目录的主程序 `微博聊天.exe`，以及 `internal/` 下的独立更新器 `updater.exe`。后者单独打包（onefile，仅标准库），`updater.spec` 已把输出目录直接设为 `dist/微博聊天/internal/`，无需手动拷贝：

```bash
pyinstaller 微博聊天.spec     # 先打主程序，输出 dist/微博聊天/
pyinstaller updater.spec      # 再打更新器，直接输出 dist/微博聊天/internal/updater.exe
```

顺序不能反：主程序打包用的 `COLLECT` 会重建整个 `dist/微博聊天/`（含 `internal/`），先打更新器会被清掉。

发布新版本时，在 GitHub 上创建 Release，并上传一个 **zip 格式的更新包**（标准库 `zipfile` 才能解压，7z 不行）。zip 内容就是 `dist/微博聊天/` 里的程序文件（可带一层顶层文件夹，也可直接平铺；更新器会自动识别）。建议命名 `weibochat vX.Y.Z.zip`（与 Release tag 对应，如 `weibochat v1.3.2.zip`）。只有 7z 包时，客户端会提示去 Releases 页面手动下载。

更新流程：检查结果缓存 30 分钟，比对 `version.py` 里的版本号；有更新时用户点「立即更新」→ 下载 zip 到 `temp/` → 启动 `internal/updater.exe` → 主程序退出 → 更新器等进程结束，解压覆盖程序文件（**保留 `data/`、`cookies.dat`、`temp/`**，其余包括更新器自身都会被新包覆盖）→ 重新启动 `微博聊天.exe`。聊天记录、AI 配置与登录凭证全程不动。

> 更新器会从系统临时目录的副本运行，以便覆盖安装目录里正在使用的 exe；日志写在 `temp/updater.log`，更新失败时可用于排查。
