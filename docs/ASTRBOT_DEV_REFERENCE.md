# AstrBot 插件开发参考文档

> 本文件整理了 AstrBot 插件开发的核心知识，特别是与本插件相关的 **Dashboard 插件 Page**、**Web API**、**认证** 等内容。
> 官方文档：https://docs.astrbot.app

## 目录

1. [插件基础](#1-插件基础)
2. [插件 Pages（Dashboard 内嵌页面）](#2-插件-pagesdashboard-内嵌页面)
3. [插件 Web API](#3-插件-web-api)
4. [API 认证](#4-api-认证)
5. [Bridge API](#5-bridge-api)
6. [常见问题与调试](#6-常见问题与调试)

---

## 1. 插件基础

### 1.1 插件结构

```text
astrbot_plugin_chat_backup/
├─ main.py              # 插件主文件（必须）
├─ metadata.yaml        # 插件元数据
├─ requirements.txt     # 依赖声明
├─ _conf_schema.json    # 配置项定义（可选）
├─ pages/               # Dashboard 插件 Pages（可选）
│  └─ dashboard/
│     └─ index.html
└─ ...
```

### 1.2 metadata.yaml

```yaml
name: astrbot_plugin_chat_backup
display_name: 聊天记录备份
desc: 插件描述
version: v0.4.0
author: OmniTopia
repo: https://github.com/jinyue806/astrbot_plugin_chat_backup
```

### 1.3 插件初始化

插件需继承 `Star` 类，实现 `__init__` 和 `initialize` 方法。

```python
from astrbot.api.star import Context, Star

class MyPlugin(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        # 注册配置等

    async def initialize(self):
        """异步初始化：数据库、索引、API 注册等"""
        pass

    async def terminate(self):
        """插件被卸载/停用时调用"""
        pass
```

---

## 2. 插件 Pages（Dashboard 内嵌页面）

### 2.1 目录结构

`pages/` 下的每个一级子目录是一个独立 Page。AstrBot 只扫描 `pages/<page_name>/index.html`。

```text
astrbot_plugin_chat_backup/
└─ pages/
   └─ dashboard/
      └─ index.html
```

### 2.2 开发流程

1. 在插件目录下创建 `pages/<page_name>/index.html`
2. 在 Page 中通过 `window.AstrBotPluginPage` bridge 调用后端能力
3. 在 `main.py` 中使用 `context.register_web_api()` 注册后端 API
4. 后端 handler 使用 `astrbot.api.web` 读取请求并返回响应
5. 新增或删除 Page 目录后重载插件；修改静态资源通常刷新 Page 即可

### 2.3 关键点

- **不需要手动引入 bridge SDK**：AstrBot 返回 HTML 时会自动插入 `/api/plugin/page/bridge-sdk.js`
- **Page 端 bridge endpoint 不包含插件名**：`bridge.apiGet("stats")` 会被转发到 `/api/v1/plugins/extensions/<plugin_name>/stats`
- **Page 不能直接访问 Dashboard cookies、LocalStorage 或父页面 DOM**：必须通过 bridge 通信
- **所有需要 Dashboard 身份的操作都应该走 bridge**：bridge 自动携带认证信息

### 2.4 安全约束

插件 Pages 运行在受限 iframe 中：
```
allow-scripts allow-forms allow-downloads
```

---

## 3. 插件 Web API

### 3.1 路由注册

```python
context.register_web_api(
    f"/{PLUGIN_NAME}/stats",  # 路由需包含插件名前缀
    self.get_stats,           # handler 函数
    ["GET"],                  # HTTP 方法
    "Stats API",              # 描述
)
```

### 3.2 请求对象

推荐使用 `astrbot.api.web` 的 `request` 对象（不是 quart/FastAPI 的 request）：

```python
from astrbot.api.web import json_response, error_response, request

async def page_ping(self):
    limit = request.query.get("limit", 20, type=int)
    return json_response({"message": "pong", "limit": limit})
```

常用字段和方法：

| API | 说明 |
|-----|------|
| `request.method` | HTTP 方法 |
| `request.path` | 当前 Dashboard API 路径 |
| `request.plugin_name` | 从扩展路径解析出的插件名 |
| `request.username` | 当前 Dashboard 用户名，可能为 None |
| `request.query` | query 参数，支持 `get()` 和 `getlist()` |
| `await request.json(default={})` | JSON 请求体 |
| `await request.form()` | 表单字段 |
| `await request.files()` | 上传文件 |

### 3.3 响应对象

推荐从 `astrbot.api.web` 导入响应 helper：

```python
from astrbot.api.web import (
    error_response,
    file_response,
    json_response,
    stream_response,
)
```

- **JSON 响应**：`return json_response({"saved": True})`
- **错误响应**：`return error_response("invalid", status_code=400)`
- **文件下载**：`return file_response(path, filename="export.json")`
- **SSE 流式**：`return stream_response(events())`

### 3.4 路由动态片段

```python
context.register_web_api(
    f"/{PLUGIN_NAME}/items/<item_id>",
    self.get_item,
    ["GET"],
    "Get item",
)

async def get_item(self, item_id: str):
    return json_response({"item_id": item_id})
```

支持的动态片段：
- `<name>`：匹配单个路径片段
- `<path:name>`：匹配后续多级路径

---

## 4. API 认证

### 4.1 Dashboard 认证

AstrBot Dashboard 端口默认 `6185`，配置位于 `data/cmd_config.json`：

```jsonc
"dashboard": {
    "enable": true,
    "username": "astrbot",
    "password": "<your_password_md5>",
    "jwt_secret": "",
    "host": "0.0.0.0",
    "port": 6185
}
```

### 4.2 HTTP API Key

从 v4.18.0 开始，AstrBot 提供基于 API Key 的 HTTP API：

```
Authorization: Bearer abk_xxx
# 或
X-API-Key: abk_xxx
```

### 4.3 插件 Page 的认证

**重要**：插件 Page 不能绕过 bridge 复用 Dashboard auth。所有需要 Dashboard 身份的操作都应该走 `bridge`。bridge 会自动处理认证头，Page 开发者无需手动处理。

---

## 5. Bridge API

### 5.1 初始化

```javascript
const bridge = window.AstrBotPluginPage;
const context = await bridge.ready();
```

`ready()` 返回的 context 通常包含：
```json
{
    "pluginName": "astrbot_plugin_chat_backup",
    "displayName": "聊天记录备份",
    "pageName": "dashboard",
    "pageTitle": "Dashboard",
    "locale": "zh-CN",
    "i18n": {},
    "isDark": false
}
```

### 5.2 API 调用

```javascript
// GET 请求
const stats = await bridge.apiGet("stats", { limit: 20 });

// POST JSON 请求
const result = await bridge.apiPost("settings/save", { enabled: true });

// 文件上传
await bridge.upload("files/import", file);

// 文件下载
await bridge.download("files/export", { format: "json" }, "export.json");

// SSE 订阅
const id = await bridge.subscribeSSE("events", {
    onMessage: (event) => console.log(event.parsed),
}, { topic: "logs" });
```

### 5.3 返回值规则

bridge 对 JSON 类请求的返回值有一个兼容规则：
- 如果后端返回 `{"status": "ok", "data": value}`，Promise resolve 为 `value`
- 如果后端返回普通 JSON，如 `{"message": "pong"}`，Promise resolve 为完整 JSON
- 如果后端返回 `{"status": "error", "message": "..."}`，或 HTTP 请求失败，Promise reject 为 Error

**因此 Page-only API 推荐直接返回业务 JSON**：
```python
return json_response({"message": "pong"})
```

需要表达错误时：
```python
return error_response("missing file", status_code=400)
```

---

## 6. 常见问题与调试

### 6.1 Page 没出现

检查 `pages/<page_name>/index.html` 是否存在、插件是否启用、插件详情页是否已刷新。

### 6.2 bridge 不存在

确认脚本在 bridge SDK 注入之后运行。推荐使用外部 `type="module"` 脚本，或在自己的脚本前显式引入。

### 6.3 API 未匹配

确认注册路由包含插件名前缀，例如 `/{PLUGIN_NAME}/stats`，而 Page 端 endpoint 是 `stats`。

### 6.4 认证失败

- Page 端请使用 `bridge.apiGet()` 而不是直接 `fetch()`，bridge 会自动携带认证
- 不要使用 `new EventSource("/api/v1/...")` 做 SSE，原生 EventSource 不能携带 Authorization header
- 如果独立访问 Dashboard API，需要携带 `Authorization: Bearer <api_key>`

### 6.5 SSE 401

不要在 Page 中直接 `new EventSource()`，请通过 `bridge.subscribeSSE()` 调用。

### 6.6 静态资源路径

正常使用相对路径即可：
```html
<link rel="stylesheet" href="./style.css">
<script type="module" src="./app.js"></script>
<img src="./assets/logo.svg" alt="">
```

AstrBot 会重写相对资源路径并追加短期 `asset_token`。不要手动拼接 `/api/plugin/page/content/...`。

---

## 参考链接

- 插件开发指南：https://docs.astrbot.app/dev/star/plugin-new.html
- 插件 Pages 指南：https://docs.astrbot.app/dev/star/guides/plugin-pages.html
- 插件 API 文档：https://docs.astrbot.app/dev/openapi.html
- AstrBot 配置文件：https://docs.astrbot.app/dev/astrbot-config.html
- GitHub 仓库：https://github.com/AstrBotDevs/AstrBot
