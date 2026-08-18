# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格维护变更记录。

## [v0.5.0] - 2026-08-19

> 实时备份架构加固（去重 + 异步队列批量写 + 非文本保真），`/backup stats` 性能从 6.85s 降到 0.44s，新增历史消息回填脚本。

### Added
- **实时备份幂等去重**：按 `message_id` 全局去重（含异步窗口 `_pending_message_ids`），同一条消息重复触发不再重复入库；无 `message_id` 时退化到内容+时间+会话去重。
- **异步队列批量写入**：`asyncio.Queue` + 后台 writer 任务，攒满 `batch_size` 或到达 `batch_interval_seconds` 批量落盘 JSONL + SQLite，大幅减少文件开关与数据库事务次数。
- **非文本消息保真**：开启 `save_message_chain` 后，图片/语音/文件/表情/At/回复等非文本消息的完整 `message_chain` 元信息一并入库，纯非文本消息也会生成占位符 content 保证可被搜索索引。
- **历史消息回填脚本** `scripts/backfill_history.py`：从 AstrBot 主库 `data_v4.db` 的 `platform_message_history` 表全量导入历史对话（按 user_id 分组、自动判断 user/assistant 角色、幂等可重跑、支持 `--dry-run` 预演）。
- 新增配置项：`queue_maxsize`、`batch_size`、`batch_interval_seconds`、`save_message_chain`。

### Changed
- **`/backup stats` 性能优化**：会话/消息数改走单条 SQL（`COUNT` + 条件聚合 + `DISTINCT`），JSONL 只取文件大小 + tail 最后一行，不再逐行遍历；125 个文件 13000+ 行从 **6.85s 降到 0.44s**。
- **会话数统计修正**：取 SQLite distinct chat_id 与 JSONL 文件数的最大值（9 → 125），统计更准确。
- 消息保存流程重构：`save_message` 改为异步队列入队，`_write_single` 仅在队列不可用或满时同步降级写；插件 `stop` 时先排空队列再退出，不留僵尸 writer 任务。

## [v0.4.6] - 2026-08-17

> 新增插件 Logo、Dashboard「检测中…」卡死修复、图标兼容性优化与文档同步更新。

### Added
- **新增插件 Logo**（`logo.png`，256×256，1:1）：修复 AstrBot 插件市场/插件列表卡片图标丢失、显示默认图标的问题。此前仓库缺少 AstrBot 要求的 `logo.png`，导致插件卡片一直用默认占位图标。

### Changed
- **Dashboard 所有 Bridge API 调用增加统一超时兜底（`withTimeout`，8s）**：即使 Bridge SDK 未就绪或后端接口一直不返回，也绝不会让页面永远卡在「检测中…」，而是超时报错并给出可操作提示。
- **Bridge 失败提示更明确**：区分「未在 Dashboard 内嵌环境运行」「Bridge SDK 未注入」「接口请求超时」等情况，引导先登录 Dashboard、确认插件已加载。
- **协作页（LivingMemory / Self-Learning）超时提示**：不再笼统显示「加载失败」，超时时明确提示「接口超时（请确认已登录 Dashboard / 插件已加载）」。

### Fixed
- **Dashboard 侧边栏/顶部图标由 emoji 改为内联 SVG**：在部分系统字体或 AstrBot Dashboard iframe 环境下，纯 emoji（📊💬🔍🤝📚🌓⟳）可能无法渲染成彩色图形（显示为空白/方块）。改用内联 SVG 图标后，无论何种环境都能稳定显示，且随主题/激活态变色。
- 修复 Dashboard 诊断面板在 Bridge 未就绪时无限「检测中…」的问题。

### Docs
- 修正 `docs/ARCHITECTURE.md`、`docs/ASTRBOT_DEV_REFERENCE.md`、`docs/DASHBOARD_AUTH.md` 中残留的旧插件名 `astrbot_plugin_history` → `astrbot_plugin_chat_backup`，与插件实际名称保持一致，避免误导。


## [v0.4.5] - 2026-08-17

> 独立 WebUI (8866) 健壮性与插件日志可观测性打磨。

### Added
- **新增 `/backup diag` 聊天诊断命令**：在聊天中直接检查引擎、数据目录、JSONL 文件、SQLite 索引、向量检索、WebUI、跨插件协作、配置概览，并给出排查建议。
- **WebUI 新增健康检查端点** `/health`：无需鉴权即可从外部监控插件运行状态（引擎就绪、数据目录存在等）。
- **WebUI 新增诊断端点** `/api/diag`：返回插件运行状态详情，供前端自检 / 排障。

### Changed
- **WebUI 启动预检**：启动前先检查端口是否被占用，占用时给出明确错误提示（而非静默失败）。
- **WebUI 统一错误处理**：新增中间件，API 错误统一返回 JSON 而非 HTML 裸错误页。
- **WebUI 登录防暴力破解**：连续失败 5 次后锁定 60 秒，并显示剩余次数与锁定时长。
- **WebUI 路径穿越防护**：对文件名参数校验，禁止 `..`、`/`、`\` 等路径穿越字符。
- **WebUI 数据读取容错**：JSONL 文件损坏时跳过而非崩溃，并记录日志。

### Fixed
- 修复 `web_server.py` 中 `handle_get_chat` 的参数未做范围校验的问题（分页参数越界）。
- 修复 `stop()` 方法在 `runner.cleanup()` 异常时未捕获的问题。

## [v0.4.4] - 2026-08-17

> 借鉴 GitHub 上高星 AstrBot 插件（self-learning、livingmemory、proactive-chat 等）的工程最佳实践，提升插件市场可发现性与配置健壮性。

### Added
- `metadata.yaml` 补齐插件市场字段：`short_desc`、`tags`、`features`、`keywords`、`license`、`astrbot_version`、`support_platforms`，便于插件市场分类与检索。
- 新增根目录 `CHANGELOG.md`，建立版本变更记录规范。
- 新增根目录 `__init__.py`，规范包结构。

### Changed
- `_conf_schema.json` 全面补充 `hint` 说明，并给 `webui_password` 增加 `_secret` 标记（密码以密文保存，不回显明文）。

### Fixed
- **修复 `_conf_schema.json` 中 `webui_password` 的非法配置类型 `str` → `string`**：AstrBot 支持的配置类型里没有 `str`，单行文本应为 `string`。此前会导致插件配置解析报「不受支持的配置类型 str」、插件无法正常加载。
- **修复 Dashboard 自检面板 `self_check` 返回结构重复 `status` 键**：Dashboard bridge 会对 `{"status":"ok","data":value}` 自动解包成 `value`，若 `data` 内部还带 `status`，前端用 `data.status` 判断会误判并取到 `undefined`，导致自检面板一直显示空壳。已移除内层 `status`。

## [v0.4.3] - 2026-08-17

### Fixed
- `_conf_schema.json` 中 `webui_password` 非法类型 `str` → `string`（注：v0.4.4 已合并更全面的修复，此处仅记录历史）。

## [v0.4.2] - 2026-08-16

### Added
- `/backup files`：逐个列出备份文件清单（位置 / 条数 / 大小 / 最近内容预览）。
- `/backup stats` 补充「备份位置 / 最近备份时间 / 已备份内容」展示。
- Dashboard 概览页「数据与连接自检」面板。
- 协作页不再静默吞错，鉴权失败会提示「需登录 Dashboard」。

### Changed
- README 补充 FAQ「备份在哪里 / 什么时候 / 备份了什么」。

## [v0.4.1] - 2026-08-16

### Changed
- Dashboard 页面增强自检与认证排查提示，收录 AstrBot 开发文档。

## [v0.3.0] - 2026-08-16

### Changed
- 使用混合检索（BM25 + FAISS，RRF 融合）重写检索层。
