# Dashboard 内嵌页面 API 认证排查指南

> 适用：`astrbot_plugin_chat_backup` 的 AstrBot Dashboard 内嵌插件页面（`pages/dashboard/index.html`）

## 问题现象

在 Dashboard 中打开「聊天记录备份」插件页面时，统计 / 搜索等接口报：

```
GET /api/v1/plugins/extensions/astrbot_plugin_chat_backup/page/stats
→ {"status":"error","message":"Missing API key"}

使用 API key 后 → {"status":"error","message":"Invalid API key"}
```

## 根因（不是插件 bug）

AstrBot 对插件扩展接口 `/api/v1/plugins/extensions/{plugin_path}` 强制启用了认证
（`astrbot/dashboard/api/plugins.py` 中的 `require_plugin_scope` 依赖，落到
`astrbot/dashboard/api/auth.py` 的 `require_scope()`）：

- 请求**既没有有效的 API key，也没有 Dashboard 登录后的 JWT cookie** → `Missing API key` (401)
- 提供了 **API key 但无效**（不存在 / 已禁用 / scope 不匹配） → `Invalid API key` (401)

按 AstrBot 官方安全约束，插件页面 **不能绕过 bridge 复用 Dashboard 认证**，因此
**插件代码无法、也不应绕过此认证**。这是 AstrBot 侧的部署/会话配置问题。

## 解决方案（三选一）

### 方案 1：先登录 Dashboard（推荐，正常使用）

先正常登录 AstrBot Dashboard（输入用户名 / 密码），使浏览器持有 JWT 会话 cookie。
此时 bridge 转发的请求会自动带上该会话，认证通过，插件页面即可正常加载。

### 方案 2：本地开发跳过默认密码认证

在启动 AstrBot 前设置环境变量：

```bash
export ASTRBOT_DASHBOARD_SKIP_DEFAULT_PASSWORD_AUTH=1
# 然后启动 AstrBot
```

> 该环境变量让 Dashboard 跳过默认密码认证，适合本地开发调试。
> 生产环境请勿开启。

### 方案 3：配置有效的 API key

在 AstrBot Dashboard 的「API 管理」中创建 API key，并确保其 scope 包含
`plugin`（或通配 `*`）。之后请求时通过以下任一方式携带：

```bash
# Authorization header（ApiKey 前缀）
curl -H "Authorization: ApiKey <YOUR_API_KEY>" \
  "http://<host>:<port>/api/v1/plugins/extensions/astrbot_plugin_chat_backup/page/stats"

# 或 X-API-Key header
curl -H "X-API-Key: <YOUR_API_KEY>" "..."

# 或 query 参数
curl "http://<host>:<port>/api/v1/plugins/extensions/astrbot_plugin_chat_backup/page/stats?api_key=<YOUR_API_KEY>"
```

## 如何确认插件侧一切正常

本插件新增了自检接口，可在浏览器 Console 调用（需先满足上述认证条件）：

```js
// 在插件页面的 Console 中执行
const ctx = await window.AstrBotPluginPage.ready();
const d = await window.AstrBotPluginPage.apiGet("page/self_check");
console.log(d);
```

返回内容包含：

- `engine.initialized`：备份引擎是否初始化
- `data_dir.exists` / `data_dir.path`：数据目录是否存在
- `routes[]`：本插件所有路由在服务端是否注册成功
- `collab`：跨插件协作状态

若 `self_check` 能正常返回 `status: "ok"`，说明**插件代码、路由、引擎均正常**，
剩下的只可能是 AstrBot 侧认证配置。

## 参考

- 插件后端：`page_api.py`
- 插件前端：`pages/dashboard/index.html`
- AstrBot 官方文档：`docs/astrbot/plugin-pages.md`（尤其是「安全约束」章节）
- AstrBot 认证源码：`astrbot/dashboard/api/auth.py`、`astrbot/dashboard/api/plugins.py`
