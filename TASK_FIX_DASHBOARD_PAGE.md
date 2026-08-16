# 任务：修复 astrbot_plugin_history 插件的 Dashboard 页面功能

## 问题描述

`astrbot_plugin_history` 是 AstrBot 的聊天记录备份插件（v0.3.0），有两套 Web 界面：

1. **独立 WebUI**（端口 8866，aiohttp）—— **工作正常**，不用动
2. **AstrBot Dashboard 内嵌插件页面**（`pages/dashboard/index.html`）—— **功能不可用**，统计不显示、搜索报错

需要修复的是第 2 个。

## 已知架构（必读）

### Dashboard 插件页面通信链路

```
iframe (pages/dashboard/index.html)
  ↓ window.AstrBotPluginPage.apiGet(endpoint, params)
  ↓ postMessage({ channel: "astrbot-plugin-page", kind: "request", action: "api:get", endpoint, params })
  ↓
父窗口 Dashboard Vue 组件 (PluginPagePage)
  ↓ 拦截 message，调用 B(endpoint) 构建完整 URL
  ↓ B(endpoint) = `/api/v1/plugins/extensions/${pluginName}/${endpoint}`
  ↓ axios.get(B(endpoint), { params })
  ↓ 返回 r.data.data ?? r.data 给 iframe
  ↓
服务端 /AstrBot/astrbot/dashboard/api/plugins.py
  ↓ 路由: @router.get("/plugins/extensions/{plugin_path:path}")
  ↓ plugin_path = "{pluginName}/{endpoint}"  (例如 "astrbot_plugin_history/page/stats")
  ↓ _match_registered_web_api(registered_web_apis, plugin_path, method)
  ↓ 在 registered_web_apis 列表中匹配 route
  ↓ 匹配成功后调用 view_handler(**path_values)
```

### 关键点

- **endpoint 不要包含插件名**：父窗口 `B(endpoint)` 已经自动拼了 `{pluginName}/` 前缀。如果 endpoint 再带插件名，会双拼。
- **注册路由包含完整插件名**：`page_api.py` 注册的路由是 `/astrbot_plugin_history/page/stats`，服务端用 `plugin_path`（= `{pluginName}/{endpoint}` = `astrbot_plugin_history/page/stats`）来匹配，所以 endpoint 应该是 `page/stats`。
- **bridge 返回值可能被脱壳**：父窗口对 `api:get` 的处理逻辑是 `r.data.data ?? r.data`。如果后端返回 `{"status":"ok","data":{...}}`，axios 拿到 `r.data` = `{"status":"ok","data":{...}}`，然后 `r.data.data` = `{...}`（脱壳了 status）。前端需要兼容这种情况。
- **request 对象**：AstrBot 插件 Web API 不用 `quart.request`，用 `from astrbot.api.web import request`，然后 `request.query.get("q", "")`。

## 需要修复的文件

### 1. `page_api.py`（后端 API）

**路径**：`/AstrBot/data/plugins/astrbot_plugin_history/page_api.py`

**问题**：
- ~~用了 `from quart import request` + `request.args.get("q")`~~ → 已改为 `from astrbot.api.web import request` + `request.query.get("q")`
- ~~没有 logger~~ → 已加 `import logging` + `logger = logging.getLogger("astrbot")`
- ~~`search()` 方法调用了 `self.plugin.engine.hybrid_retriever.search(query, k=top_k)`，返回 dict 列表~~ → 已改为 `self.plugin.engine.search(query=query, k=top_k)`，返回对象有 `.doc_id / .content / .metadata / .final_score` 属性（与 `web_server.py` 的 `handle_search` 保持一致）
- **待验证**：`get_stats()` 方法返回 `{"status": "ok", "data": {...}}`，但 bridge 可能脱壳。需要确认前端是否正确处理。如果 bridge 脱壳了 `data`，前端拿到的是 `{total, private_count, group_count}` 而不是 `{status, data}`。

### 2. `pages/dashboard/index.html`（前端页面）

**路径**：`/AstrBot/data/plugins/astrbot_plugin_history/pages/dashboard/index.html`

**问题**：
- ~~`buildEndpoint` 加了插件名前缀~~ → 已改回不加（父窗口自动拼）
- ~~`formatTime` 用 `ts * 1000` 假设数字时间戳~~ → 已改为兼容 ISO 字符串
- ~~`loadStats` 和 `doSearch` 直接读 `data.status`~~ → 已加兼容处理 `data.status ? data : {status:"ok", data:data}`
- **待验证**：以上改动是否足够，可能还有其他问题（如 bridge 初始化失败、CORS、sandbox 限制等）

## 参考文件（只读）

| 文件 | 行号 | 作用 |
|------|------|------|
| `/AstrBot/astrbot/api/web.py` | L165-330 | `PluginRequest` 类、`request.query` 属性、`PluginRequestProxy` 代理对象 |
| `/AstrBot/astrbot/core/star/context.py` | L705-730 | `register_web_api(route, handler, methods, desc)` 注册逻辑 |
| `/AstrBot/astrbot/dashboard/api/plugins.py` | L140-230 | `_match_registered_web_api` 路由匹配 + `_call_plugin_extension` 调用链 |
| `/AstrBot/astrbot/dashboard/api/plugins.py` | L379-395 | FastAPI 路由定义 `@router.get("/plugins/extensions/{plugin_path:path}")` |
| `/AstrBot/astrbot/dashboard/plugin_page_bridge.js` | L1-280 | Bridge SDK 完整源码，`apiGet/apiPost` 定义 |
| `/AstrBot/astrbot/dashboard/dist/assets/PluginPagePage-CDQaSehg.js` | L1 | 父窗口 Vue 组件（压缩），`B(endpoint)` URL 构建逻辑 |
| `/AstrBot/astrbot/dashboard/services/plugin_page_service.py` | L1-100 | 插件页面服务，HTML 重写、bridge 注入逻辑 |
| `/AstrBot/data/plugins/astrbot_plugin_history/web_server.py` | L1-344 | 独立 WebUI（**工作正常，作为参考**），`handle_search` 和 `handle_stats` 是正确的 API 调用示例 |
| `/AstrBot/data/plugins/astrbot_plugin_history/static/index.html` | L1-514 | 独立 WebUI 前端（**工作正常，作为参考**） |
| `/AstrBot/data/plugins/astrbot_plugin_history/main.py` | L560-650 | 插件初始化，引擎、WebUI、page_api 注册流程 |

## 调试方法

1. **看后端日志**：重启插件后看 AstrBot 日志有没有 `page_api` 相关错误
2. **curl 测试独立 WebUI**（确认后端引擎正常）：
   ```bash
   curl -s "http://127.0.0.1:8866/api/stats" | python3 -m json.tool
   curl -s "http://127.0.0.1:8866/api/search?q=你好&k=3" | python3 -m json.tool
   ```
3. **浏览器 DevTools**：在 Dashboard 打开插件页面，F12 看 Console 报错和 Network 请求
   - 重点看 `/api/v1/plugins/extensions/astrbot_plugin_history/page/stats` 的请求和响应
4. **检查 registered_web_apis**：确认路由确实注册了
   ```python
   # 在 AstrBot 运行时检查
   from astrbot.core.star.context import Context
   # context.registered_web_apis 应包含 ("/astrbot_plugin_history/page/stats", handler, ["GET"], desc)
   ```

## 已改动的文件（当前状态）

以下文件已被修改过（有备份在 `/root/.irmia/backups/`）：

- `page_api.py` — 已改 request 对象、加 logger、改 search 方法用 engine.search()
- `pages/dashboard/index.html` — 已改 buildEndpoint 去掉插件名、formatTime 兼容 ISO、loadStats/doSearch 兼容脱壳

**但用户反馈仍然不工作**，需要 NPC 深入调研。

## 可能的遗漏问题

1. **bridge SDK 注入**：`pages/dashboard/index.html` 里引用了 `BRIDGE_URL = "/api/plugin/page/bridge-sdk.js"`，但 `plugin_page_service.py` 会自动注入 bridge script（L741-742）。手动引用的路径可能冲突或被覆盖。需要确认 bridge 是否正确加载。
2. **sandbox 限制**：iframe 的 sandbox 属性是 `"allow-scripts allow-forms allow-downloads"`，没有 `allow-same-origin`。postMessage 通信应该不受影响，但需要确认。
3. **响应格式**：AstrBot Dashboard 的 API 标准响应格式是 `{"status": "ok/error", "message": "...", "data": {...}}`。需要确认 bridge 父窗口是否对这种格式有特殊处理（看 `PluginPagePage-CDQaSehg.js` 中的 `le` 函数，它会检查 `r.data.status === "error"` 并抛异常）。
4. **`get_stats` 返回值**：`get_stats` 返回 `{"status":"ok","data":{"total":...}}`。父窗口 `le` 函数逻辑：如果 `r.data.status === "error"` 就抛异常；否则返回 `r.data.data ?? r.data`。所以正常情况返回 `r.data.data` = `{"total":...}`（已脱壳）。前端拿到的是 `{"total":...}` 而不是 `{"status":"ok","data":{...}}`。**前端代码需要适配这一点**。
5. **`engine.search()` 返回值**：参考 `web_server.py` 的 `handle_search`，返回的是对象列表，每个对象有 `.doc_id / .content / .metadata / .final_score / .score_breakdown` 属性。不是 dict。
6. **`get_stats` / `get_total_count` 等 engine 方法**：需要确认 `BackupEngine` 确实有这些方法。参考 `main.py` 中 `/backup stats` 命令的实现。

## 验收标准

1. Dashboard 中打开聊天记录备份插件页面
2. 三个统计数字（总记录数、私聊记录、群聊记录）正确显示
3. 搜索框输入关键词（如"你好"），能返回搜索结果列表
4. 搜索结果显示角色、时间、内容、来源、相关度
5. 独立 WebUI（端口 8866）仍然正常工作（不能改坏）
6. 浏览器 Console 无报错

## 注意事项

- **不要动 `web_server.py` 和 `static/index.html`**，独立 WebUI 是正常的
- 改完 Python 文件后检查语法：`python3 -m py_compile page_api.py`
- 改完后需要在 Dashboard 重载插件才能生效
- 如果需要查看 AstrBot 其他插件怎么做 plugin page 的，可以搜索 `/AstrBot/data/plugins/` 下有没有其他插件有 `pages/` 目录
