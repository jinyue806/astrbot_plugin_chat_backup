# 项目架构与目录说明

> 本文件说明 `astrbot_plugin_chat_backup` 插件的代码结构、模块职责与文档分类，
> 方便拉取仓库后快速上手、避免混淆。

## 一、模块职责速览

本插件是 **AstrBot 聊天记录备份插件**，核心是「实时备份 + 混合检索」，并作为
「全量保真消息中枢」与 LivingMemory / Self-Learning 两个互补插件协作。

| 文件/目录 | 层级 | 职责 |
|-----------|------|------|
| `main.py` | 入口 | 插件主文件。定义 `BackupEngine`（备份/存储/检索引擎）与 `Main(Star)`（消息监听、`/backup` 命令、组件装配） |
| `metadata.yaml` | 配置 | 插件元数据（名称、描述、版本、帮助、repo） |
| `_conf_schema.json` | 配置 | 插件配置项定义（白名单、开关、端口等） |
| `requirements.txt` | 配置 | Python 依赖声明 |
| `.cnb.yml` | CI | CNB 流水线配置（当前用于知识库同步） |
| `retrieval/` | 子包 | **检索系统**。BM25 (FTS5) 稀疏检索 + FAISS 向量检索 + RRF 融合 + 文本预处理 |
| `tools/` | 子包 | **Agent 工具**。`SearchChatBackupTool` 供 AstrBot Agent 主动检索聊天记录 |
| `collaboration.py` | 模块 | **跨插件协作**。LivingMemory / Self-Learning 能力检测、对话对导出与回填 |
| `web_server.py` | 模块 | **独立 WebUI 服务**（aiohttp，默认端口 8866），浏览与检索聊天记录 |
| `static/` | 静态资源 | 独立 WebUI 前端（`index.html`） |
| `page_api.py` | 模块 | **Dashboard 内嵌页 API**。为 AstrBot 官方插件页面注册原生 Web API |
| `pages/` | 静态资源 | Dashboard 内嵌插件页面前端（`pages/dashboard/index.html`） |
| `docs/` | 文档 | 项目文档与外部参考文档（见下文「文档分类」） |

> ⚠️ **AstrBot 插件约束**：`main.py` 必须位于插件根目录才能被加载，且包内模块使用
> 相对导入（`from .retrieval import ...`）。因此**不建议移动或重命名根目录的
> Python 源码**，否则会破坏插件加载。整理仓库时请保持源码路径不变。

## 二、两条 Web 界面

本插件提供两套功能类似的 Web 界面，容易混淆，特此区分：

| 界面 | 入口 | 后端 | 前端 | 用途 |
|------|------|------|------|------|
| **独立 WebUI** | `http://localhost:8866` | `web_server.py`（aiohttp） | `static/index.html` | 独立端口访问，可设密码 |
| **Dashboard 内嵌页** | AstrBot Dashboard → 插件页 | `page_api.py`（AstrBot Web API） | `pages/dashboard/index.html` | 在 AstrBot 管理后台内嵌，走 bridge 认证 |

- 两者共用同一个 `BackupEngine`，数据一致。
- Dashboard 内嵌页受 AstrBot 认证保护，详见 [`docs/DASHBOARD_AUTH.md`](DASHBOARD_AUTH.md)。

## 三、数据流

### 备份写入
```
AstrBot 消息事件 → Main.on_message / on_bot_response
                → BackupEngine.save_message()
                → JSONL 文件（按 QQ/群号分类）+ SQLite 索引（BM25 FTS5）
```

### 检索查询
```
用户 /backup search 或 WebUI 搜索
  → BackupEngine.search()
  → HybridRetriever（BM25 + FAISS，RRF 融合）→ 排序结果
```

## 四、文档分类

`docs/` 目录按「本项目文档」与「外部参考文档」分门别类，避免混淆：

```
docs/
├── ARCHITECTURE.md          # 本文档：项目结构、模块职责、文档索引
├── DASHBOARD_AUTH.md        # 项目文档：Dashboard 内嵌页认证排查指南
├── ASTRBOT_DEV_REFERENCE.md # 项目文档：AstrBot 插件二次开发精简参考（快速上手）
├── archive/                 # 归档区：历史 / 一次性任务文档
│   └── TASK_FIX_DASHBOARD_PAGE.md
└── astrbot/                 # 外部参考：AstrBot 官方开发文档镜像（只读，勿改）
    ├── README.md
    ├── plugin-pages.md
    ├── plugin-new.md
    └── ...（共 13 篇）
```

- **项目文档**（`docs/` 根下）：与**本插件**直接相关的开发、排障资料。
- **外部参考**（`docs/astrbot/`）：AstrBot **官方平台**的开发文档本地镜像，
  仅作查阅参考，不随本插件业务变更而修改。

## 五、CI / 知识库

- `.cnb.yml`：CNB 流水线，`master` 分支 push 时同步知识库（`knowledge:update`），
  纳入 `README.md`、`metadata.yaml`、`_conf_schema.json`。
- 本仓库的 CNB 知识库供 AI 助手检索，因此**变更这三份文件会自动触发知识库更新**。

## 六、快速导航

- 安装与使用：`README.md`
- 插件二次开发参考：`docs/ASTRBOT_DEV_REFERENCE.md`
- Dashboard 认证排障：`docs/DASHBOARD_AUTH.md`
- 项目结构与模块职责：本文档
- 历史任务记录：`docs/archive/`
