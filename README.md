# 🦊 AstrBot 聊天记录备份插件

实时备份聊天记录，防止对话历史丢失。支持混合检索（BM25 + FAISS）语义搜索，并可作为**全量保真消息中枢**与 LivingMemory（长期记忆）和 Self-Learning（自主学习）两个插件协作。

## ✨ 功能特点

- 📝 **实时备份**：每条消息即时保存，不会丢失；`message_id` 幂等去重 + 异步队列批量落盘，高并发下不丢不重、稳定跑通
- 💬 **完整记录**：同时保存用户消息和机器人回复
- 📁 **分类存储**：按 QQ 号/群号分别保存
- 🎨 **非文本保真**：图片/语音/文件/表情/At/回复等非文本消息的完整元信息一并保存，纯非文本消息也可被检索
- ⚡ **高效写入**：JSONL 追加写入 + SQLite 双通道索引，后台 writer 按批次/间隔批量落盘
- 🚀 **秒级统计**：`/backup stats` 走单条 SQL（O(1)），大库量下从秒级降到毫秒级
- 🔍 **混合检索**：BM25 (FTS5) 全文检索 + FAISS 向量检索，RRF 融合排序
- 🧠 **语义搜索**：/backup search 关键词 返回相关聊天记录
- 🗑️ **记录管理**：/backup delete <id> 删除记录
- 🌐 **双端 WebUI**：独立端口 WebUI + AstrBot Dashboard 内嵌页，现代化仪表盘
- 🤝 **跨插件协作**：自动检测 LivingMemory / Self-Learning，提供历史回填
- 🔧 **灵活配置**：支持白名单、黑名单、协作开关等设置

## 🚀 快速开始

### 安装

```
plugin i https://github.com/Omnitopia/astrbot_plugin_chat_backup
```

或 在 WebUI 的插件市场中搜索「聊天记录备份」。

### 常用命令

```
/backup search <关键词>     # 混合检索聊天记录
/backup delete <id>         # 删除指定记录（ID 来自搜索结果）
/backup stats               # 查看备份位置 / 时间 / 内容统计
/backup files               # 查看备份文件清单
/backup diag                # 运行插件诊断，排查各模块状态
/backup rebuild             # 重建检索索引
/backup export              # 导出对话对（供其他插件回填）
/backup status              # 查看跨插件协作状态
/backup help                # 显示帮助
```

> 💡 **备份到底在哪 / 何时 / 备份了什么？** 直接发 `/backup stats`，会一次性告诉你：
> ①**备份位置**（数据目录完整路径）；②**最近备份时间**（及最近一条消息预览）；③**已备份内容**（消息数、备份文件数、会话数、占用空间）。
> 想逐个看每个备份文件（文件名、消息数、大小、最后更新时间），用 `/backup files`。

### 检索架构

```
用户查询 → BM25(FTS5) ─┐
                       ├→ RRF 融合 → 加权排序 → 结果
         → FAISS(向量) ─┘   (可选，需 Embedding Provider)
```

> 💡 未配置 Embedding Provider 时自动降级为纯 BM25 检索，插件正常加载。

## 🚀 性能与可靠性（实时备份架构）

插件实时备份采用「**消息队列 + 后台批量写**」架构，兼顾实时性与吞吐：

```
每条消息 ─→ message_id 幂等去重 ─→ asyncio.Queue（异步队列）
                                      │
                            ┌─────────┴──────────┐
                            │ 后台 writer 任务      │
                            │ · 攒满 batch 批量落盘  │
                            │ · 或到达间隔强制落盘   │
                            └─────────┬──────────┘
                               JSONL + SQLite 双通道
```

- **幂等去重**：按 `message_id` 全局去重（含异步窗口内 `_pending_message_ids`），同一条消息重复触发也不会重复入库；无 `message_id` 时退化到内容+时间+会话去重。
- **批量落盘**：后台 writer 攒满 `batch_size` 或到达 `batch_interval_seconds` 即批量写入，大幅减少文件开关与数据库事务次数；队列满时自动降级为同步写入，**保证不丢消息**；插件停止时先排空队列再退出，不留僵尸任务。
- **非文本保真**：开启 `save_message_chain` 后，图片/语音/文件/表情/At/回复等非文本消息的完整 `message_chain` 元信息一并入库，纯非文本消息也会生成占位符 content 保证可被搜索索引。
- **秒级统计**：`/backup stats` 的会话/消息数改走单条 SQL（`COUNT` + 条件聚合 + `DISTINCT`），不再逐行读 JSONL（125 个文件 13000+ 行从 6.85s 降到 0.44s）；会话数取 SQLite distinct chat_id 与 JSONL 文件数的最大值，统计更准确。

### 📜 历史消息回填

插件自加载时刻起实时备份，**历史消息不会自动补录**。若要从 AstrBot 主库导入历史对话，在容器内运行仓库脚本 `scripts/backfill_history.py`：

```bash
# 预演（只统计不写入）
docker exec astrbot python3 scripts/backfill_history.py --dry-run
# 实际导入历史消息到 jsonl
docker exec astrbot python3 scripts/backfill_history.py
```

导入完成后在 Dashboard 点「重建索引」即可搜索历史消息。脚本幂等（已存在的 jsonl 自动跳过），仅依赖标准库，无需额外安装。

## 🌐 WebUI 访问

本插件提供两套 WebUI，均可浏览会话、检索消息：

1. **独立 WebUI**（默认端口 8866）—— `http://localhost:8866`
2. **AstrBot Dashboard 内嵌页** —— 在 AstrBot Dashboard 中打开「聊天记录备份」插件页面

> ⚠️ **Dashboard 内嵌页 API 认证**：插件页面调用 `/api/v1/plugins/extensions/...`
> 受 AstrBot Dashboard 认证保护。若报 `Missing API key` / `Invalid API key`，请先登录
> AstrBot Dashboard，或本地开发时设置 `ASTRBOT_DASHBOARD_SKIP_DEFAULT_PASSWORD_AUTH=1`。
> 详见 [`docs/DASHBOARD_AUTH.md`](docs/DASHBOARD_AUTH.md)。

### 独立 WebUI（端口 8866）

**本地部署**
```
http://localhost:8866
```

**Docker 部署**（需端口映射）
```bash
docker run ... -p 8866:8866 ...
```

**云服务器 / VPS**
1. 在安全组/防火墙添加入站规则：协议 TCP、端口 8866、来源 0.0.0.0/0
2. 用公网 IP 访问 `http://公网IP:8866`

> ⚠️ 云服务器部署时 WebUI 暴露在公网，建议设置 `webui_password` 开启密码保护

## 🤝 跨插件协作

本插件定位为「**全量保真消息中枢**」：它与两个互补插件分工而非重复：

| 插件 | 角色 | 本插件提供的支持 |
|------|------|-----------------|
| **LivingMemory** | 长期记忆「档案馆」 | 导出 memory_transfer 格式，供其重建长期记忆 |
| **Self-Learning** | 风格/黑话「学生」 | 导出/回填历史对话对，快速重建学习原料 |

### 自动能力检测

插件启动时自动检测这两个插件是否已加载，并在 `/backup status` 中展示。检测到后，本插件只做**保真备份 + 检索**，把「提炼记忆 / 学习风格」明确委托给它们，避免重复提炼。

### 导出对话对（回填原料）

```
/backup export
```

导出两个文件到 `{astrbot_data}/plugin_data/astrbot_plugin_chat_backup/collab/`：

- `export.jsonl` — 通用 user→bot 对话对
- `livingmemory_transfer.json` — LivingMemory 兼容导入格式

### 回填给 Self-Learning

```
# 直接调用 self_learning 的 Hub API 回填
/backup export backfill=http://127.0.0.1:7833 [limit=500]
```

> 需先启动 Self-Learning 的独立 WebUI（默认端口 7833），并确保 `sync_to_self_learning` 开启。

### 工具注册兼容

Agent 检索工具 `search_chat_backup` 优先通过 `add_llm_tools` 注册（与 LivingMemory 一致），回退到 `register_tool`，确保多插件共存时 Agent 可同时调用多个工具。

## ⚙️ 配置项

| 配置项 | 类型 | 默认值 | 说明 |
|--------|------|--------|------|
| `enable_private` | bool | true | 是否备份私聊消息 |
| `enable_group` | bool | true | 是否备份群聊消息 |
| `group_whitelist` | list | [] | 群聊白名单（为空则全部备份） |
| `group_blacklist` | list | [] | 群聊黑名单 |
| `save_system_info` | bool | true | 是否保存时间戳、昵称等信息 |
| `max_file_size_mb` | int | 10 | 单文件最大大小（MB） |
| `enable_webui` | bool | true | 是否启用 WebUI |
| `webui_port` | int | 8866 | WebUI 端口号 |
| `webui_password` | string | "" | WebUI 访问密码，为空则不启用验证（云服务器部署建议设置，已标记 `_secret`，密文保存）|
| `search_top_k` | int | 10 | `/backup search` 默认返回的检索结果数量 |
| `sync_to_self_learning` | bool | true | 是否导出/回填历史对话对给 Self-Learning |
| `sync_to_livingmemory` | bool | true | 是否导出 LivingMemory 可导入格式 |
| `queue_maxsize` | int | 1000 | 实时备份异步写入队列最大容量，队列满时降级为同步写入当前消息（不丢消息）|
| `batch_size` | int | 20 | 后台写入任务攒满多少条后批量落盘一次，减少文件开关与数据库事务次数 |
| `batch_interval_seconds` | float | 2.0 | 即使批次未攒满，后台任务每过该秒数也会把已入队消息落盘一次，控制最大落盘延迟 |
| `save_message_chain` | bool | true | 是否保存图片/语音/At/文件/表情等非文本消息的完整元信息，关闭则只存纯文本 |

## 📁 数据存储

备份文件保存在 AstrBot 数据目录下：

```
{astrbot_data}/plugin_data/astrbot_plugin_chat_backup/
├── chat_backup.db            # SQLite 索引（BM25 FTS5）
├── chat_backup_docs.db       # FAISS 向量库文档存储（可选）
├── chat_backup.index         # FAISS 向量索引（可选）
├── 123456789_private.jsonl    # 私聊记录
├── 987654321_group.jsonl      # 群聊记录
├── collab/                    # 跨插件协作导出
│   ├── export.jsonl           #   通用 user→bot 对话对
│   └── livingmemory_transfer.json  # LivingMemory 兼容格式
└── ...
```

> 💡 v0.3.0 起采用 **SQLite + JSONL 双通道存储**：JSONL 文件保持可独立读取，SQLite 提供检索索引。未配置 Embedding Provider 时不会生成 FAISS 相关文件。

### 文件格式（JSONL）

每行一条 JSON 记录，便于追加写入和处理：

```jsonl
{"timestamp": "2026-02-09T10:30:00", "role": "user", "content": "你好！", "sender_id": "123456789", "sender_name": "用户A"}
{"timestamp": "2026-02-09T10:30:05", "role": "assistant", "content": "你好呀～有什么可以帮你的吗？"}
```

## 🔄 文件轮转

当单个备份文件超过 `max_file_size_mb` 设置的大小时，会自动创建新文件：

```
123456789_private.jsonl                    # 当前文件
123456789_private_20260209_120000.jsonl    # 历史文件
```

## ❓ 常见问题

### Q: 会影响机器人性能吗？
A: 几乎不会。实时备份采用「异步队列 + 后台批量写」架构：每条消息只做 `message_id` 去重 + 入队（毫秒级），真正的 JSONL 写入与 SQLite 入库交给后台 writer 攒批/按间隔批量执行，不阻塞消息处理线程；队列满时降级为同步写也保证不丢消息。统计查询（`/backup stats`）走单条 SQL，大库量下依然毫秒级返回。

### Q: 备份在哪里 / 什么时候备份 / 备份了什么？
A: 发 `/backup stats` 一次看全：

- **📍 备份位置**：`{astrbot_data}/plugin_data/astrbot_plugin_chat_backup/`（完整路径会显示在输出里）；
- **🕐 备份时间**：插件**实时**备份——收到每条消息（用户或机器人回复）都会立即追加写入，并显示最近一条备份的时间；
- **📄 备份内容**：用户消息 + 机器人回复，含时间戳、发送者、所属会话（私聊/群聊），按 QQ 号/群号分别存为 JSONL 文件，并同步写入 SQLite 索引供检索。

想看每个备份文件（文件名、消息数、大小、最后更新时间），用 `/backup files`。

### Q: 一天大概占用多少空间？
A: 取决于消息量。一般来说，每天 100 条私聊 + 500 条群聊约占用 1-3 MB。

### Q: 历史消息能补录进来吗？
A: 能。插件只从加载时刻起实时备份，历史消息不会自动补录。可在容器内运行 `scripts/backfill_history.py`，从 AstrBot 主库 `data_v4.db` 的 `platform_message_history` 表全量导入历史对话（按 user_id 分组写入 jsonl，自动判断 user/assistant 角色，幂等可重跑），导入后在 Dashboard 点「重建索引」即可搜索。

### Q: 可以导出用于 AI 微调吗？
A: 可以！JSONL 格式非常适合转换为微调数据集。

### Q: Docker 部署后 WebUI 访问不了？
A: 需要在启动容器时添加端口映射 `-p 8866:8866`，详见上方「WebUI 访问」章节。

### Q: 云服务器部署，担心 WebUI 被陌生人访问？
A: 在插件配置中设置 `webui_password`，开启后访问 WebUI 需要输入密码。本地和 Docker 部署不需要设置。

### Q: Dashboard 内嵌插件页面报 `Missing API key` / `Invalid API key`？
A: 这是 AstrBot Dashboard 对插件扩展接口的认证拦截，**不是插件 bug**。请先登录
AstrBot Dashboard（保持会话），或本地开发时设置 `ASTRBOT_DASHBOARD_SKIP_DEFAULT_PASSWORD_AUTH=1`。
详见 [`docs/DASHBOARD_AUTH.md`](docs/DASHBOARD_AUTH.md)。

### Q: 页面全是「-」/ 空壳子，检测不到聊天记录？
A: 先在「概览」页运行底部的「🔬 数据与连接自检」，它会明确告诉你卡在哪一环：

- **页面连接**显示「鉴权失败 / 无法连接」→ 是 Dashboard 认证/Bridge 问题，见上一条 FAQ；
- **数据目录**存在但**备份文件/消息为 0** → 插件还没收到消息，先和机器人发几条消息试试；
  若仍为 0，请检查插件配置 `enable_private` / `enable_group` 是否被关闭，以及白名单/黑名单是否误拦截；
- **数据目录不存在** → 插件尚未写入任何文件，同样先产生对话。

> 数据目录通常位于 `{astrbot_data}/plugin_data/astrbot_plugin_chat_backup/`，可查看自检面板显示的具体路径。

### 📦 工程规范

本插件借鉴了 GitHub 上高星 AstrBot 插件的工程最佳实践：

- **插件市场可发现性**：`metadata.yaml` 补齐 `short_desc` / `tags` / `features` / `keywords` / `license` / `astrbot_version` / `support_platforms` 字段。
- **配置健壮性**：`_conf_schema.json` 为每个配置项补充 `hint`，敏感项（如 `webui_password`）标记 `_secret` 密文保存。
- **变更记录**：维护 `CHANGELOG.md` 记录每个版本的行为变更，方便升级排查。
- **自检可诊断**：Dashboard 自检面板一次展示 Bridge 连接 / 数据目录 / 备份文件数 / 消息数，便于定位「空壳子」问题。

### Q: 插件到底有没有在工作？怎么快速排查？
A: 在聊天中直接发 `/backup diag`，会返回一份诊断报告：引擎状态、数据目录路径及存在性、JSONL 文件数与消息数、SQLite 索引记录数、向量检索开关、WebUI 状态、跨插件协作检测、关键配置概览，并附排查建议。

### Q: WebUI (8866) 打不开？
A: 按以下顺序排查：
1. 确认插件配置 `enable_webui=true`，且 `webui_port` 未被其他程序占用（启动日志会明确提示端口冲突）；
2. 浏览器访问 `http://你的服务器IP:8866`（Docker 部署需先映射 `-p 8866:8866`）；
3. 若设置了 `webui_password`，需先登录；连续输错 5 次会锁定 60 秒；
4. 可通过 `/health` 端点检查插件运行状态（无需登录）。

### Q: 插件加载报「不受支持的配置类型 str」/ 配置不生效？
A: `_conf_schema.json` 中 `webui_password` 曾误用 `"type": "str"`（AstrBot 不支持该类型，应为 `string`），
已修正。若你仍加载旧版本，请更新插件；若自定义过配置，删除 `data/config/astrbot_plugin_chat_backup_config.json`
后重载插件即可按新 Schema 重新生成。

### Q: 为什么之前 Dashboard 自检面板一直是「-」/ 空壳子？
A: 除了鉴权问题外，还有一处接口规范坑：`self_check` 返回的内层数据里带了 `status` 字段，
与 Dashboard bridge 的 `{"status":"ok","data":...}` 解包规则冲突，导致前端取到 `undefined`。
已在 v0.4.4 修复（去掉内层 `status`，并让前端直接消费 bridge 解包后的业务数据）。

### Q: Dashboard 侧边栏/顶部的图标（概览、会话、搜索、协作前面的小图标）怎么没了/显示为空白？
A: 这是**图标渲染兼容性**问题。早期版本侧边栏导航、品牌和顶部按钮用的是纯 emoji（📊💬🔍🤝📚🌓⟳），
在部分系统字体或 AstrBot Dashboard iframe 环境下可能无法渲染成彩色图形（显示为空白/方块）。
已从 **v0.4.6** 起改用**内联 SVG 图标**，无论何种环境都能稳定显示，且会随主题和激活态变色。
更新插件后刷新 Dashboard 页面即可看到图标正常显示。

### 📚 开发文档参考

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — **项目结构与模块职责**（推荐先读），
  说明各文件/目录作用、两条 Web 界面、数据流与文档分类，拉取仓库后不混淆。
- [`docs/DASHBOARD_AUTH.md`](docs/DASHBOARD_AUTH.md) — Dashboard 内嵌页 API 认证排查指南。
- [`docs/ASTRBOT_DEV_REFERENCE.md`](docs/ASTRBOT_DEV_REFERENCE.md) — AstrBot 插件二次开发精简快速参考
  （插件基础、Pages 开发、Web API、认证机制、Bridge API 与常见问题排查）。
- [`docs/astrbot/`](docs/astrbot/README.md) — AstrBot 官方开发文档镜像（只读外部参考），
  覆盖插件 Pages、Web API、存储、配置、发布等。
- [`docs/archive/`](docs/archive/) — 历史 / 一次性任务文档归档。

### 🗂 项目结构

```
astrbot_plugin_chat_backup/
├── main.py                    # 插件主文件：备份引擎 BackupEngine + Star 消息监听
├── metadata.yaml              # 插件元数据
├── _conf_schema.json          # 配置项定义
├── requirements.txt           # 依赖声明
├── .cnb.yml                   # CNB 流水线（知识库同步）
├── retrieval/                 # 检索系统：BM25 + FAISS + RRF 融合
├── tools/                     # Agent 检索工具 SearchChatBackupTool
├── collaboration.py           # 跨插件协作（LivingMemory / Self-Learning）
├── scripts/backfill_history.py# 历史消息回填脚本（从主库 data_v4.db 导入）
├── web_server.py              # 独立 WebUI 服务（端口 8866）
├── static/index.html          # 独立 WebUI 前端
├── page_api.py                # Dashboard 内嵌页 API
├── pages/dashboard/index.html # Dashboard 内嵌页前端
└── docs/                      # 项目文档 + 外部参考（见上）
```

> ⚠️ `main.py` 必须位于插件根目录才能被 AstrBot 加载，且包内采用相对导入，
> **请勿移动/重命名根目录源码**。各模块职责详见 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

## 🦊 关于

由 [OmniTopia](https://github.com/Omnitopia) 开发 - 全一的乌托邦

让每一段对话都不会丢失 💕
