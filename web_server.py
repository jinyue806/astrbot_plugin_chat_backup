"""
WebUI 服务：聊天记录浏览与检索
"""

import asyncio
import json
import logging
import secrets
import socket
import time
from pathlib import Path

from aiohttp import web

logger = logging.getLogger("astrbot")

LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="UTF-8">
<title>登录 - 聊天记录 WebUI</title>
<style>
  body { font-family: sans-serif; display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; background: #f5f5f5; }
  .box { background: white; padding: 2rem; border-radius: 8px; box-shadow: 0 2px 8px rgba(0,0,0,0.1); width: 300px; }
  h2 { margin-top: 0; text-align: center; }
  input { width: 100%; padding: 0.5rem; margin: 0.5rem 0 1rem; box-sizing: border-box; border: 1px solid #ddd; border-radius: 4px; }
  button { width: 100%; padding: 0.6rem; background: #4a90e2; color: white; border: none; border-radius: 4px; cursor: pointer; }
  button:hover { background: #357abd; }
  .error { color: red; font-size: 0.9rem; text-align: center; }
  .info { color: #666; font-size: 0.85rem; text-align: center; margin-top: 0.8rem; }
</style>
</head>
<body>
<div class="box">
  <h2>聊天记录 WebUI</h2>
  <form method="post" action="/login">
    <input type="password" name="password" placeholder="请输入密码" autofocus>
    <button type="submit">登录</button>
  </form>
  {error}
  <p class="info">密码验证失败 5 次后将锁定登录 60 秒</p>
</div>
</body>
</html>"""

# 登录安全限制
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 60


class WebServer:
    """聊天记录备份 WebUI 服务器"""

    def __init__(self, plugin, host: str = "0.0.0.0", port: int = 8866, password: str = ""):
        self.plugin = plugin
        self.host = host
        self.port = port
        self.password = password
        # 存储已登录的 session token
        self._tokens: set[str] = set()
        # 登录安全：记录客户端 IP -> [失败次数, 首次失败时间]
        self._login_failures: dict[str, list[int, float]] = {}
        self.app = web.Application()
        self.runner = None
        self.site = None
        # 错误处理中间件
        self.app.middlewares.append(self._error_middleware)
        self._setup_routes()

    # ------------------------------------------------------------------
    # 安全与健壮性辅助
    # ------------------------------------------------------------------

    async def _error_middleware(self, request: web.Request, handler):
        """统一错误处理：确保 API 错误始终返回 JSON，避免 500 HTML 裸错误页。"""
        try:
            return await handler(request)
        except web.HTTPException as ex:
            # 已登录但 URL 路径等导致的 404/405 正常返回
            if request.path.startswith("/api/"):
                return web.json_response(
                    {"error": ex.reason or str(ex.status)}, status=ex.status
                )
            raise
        except Exception as e:
            logger.error(f"[WebUI] 请求处理异常: {request.method} {request.path} -> {e}", exc_info=True)
            if request.path.startswith("/api/"):
                return web.json_response(
                    {"error": "服务器内部错误，请查看日志"}, status=500
                )
            return web.Response(text="<h1>500 - 服务器内部错误</h1><p>请查看插件日志。</p>",
                                content_type="text/html", status=500)

    def _safe_filename(self, filename: str) -> bool:
        """校验文件名是否安全，防止路径穿越攻击。"""
        if not filename or ".." in filename or "/" in filename or "\\" in filename:
            return False
        # 只允许 .jsonl 文件
        if not filename.endswith(".jsonl"):
            return False
        return True

    def _is_login_locked(self, client_ip: str) -> bool:
        """检查客户端 IP 是否处于登录锁定状态。"""
        if client_ip not in self._login_failures:
            return False
        attempts, first_fail_time = self._login_failures[client_ip]
        if attempts >= LOGIN_MAX_ATTEMPTS:
            elapsed = time.time() - first_fail_time
            if elapsed < LOGIN_LOCKOUT_SECONDS:
                return True
            # 锁定时间到，重置
            del self._login_failures[client_ip]
        return False

    def _record_login_failure(self, client_ip: str):
        """记录一次登录失败。"""
        if client_ip in self._login_failures:
            attempts, first_time = self._login_failures[client_ip]
            self._login_failures[client_ip] = [attempts + 1, first_time]
        else:
            self._login_failures[client_ip] = [1, time.time()]
        logger.warning(f"[WebUI] 登录失败 (IP={client_ip}, 累计 {self._login_failures[client_ip][0]} 次)")

    def _reset_login_failures(self, client_ip: str):
        """登录成功后清除失败记录。"""
        self._login_failures.pop(client_ip, None)

    def _client_ip(self, request: web.Request) -> str:
        """获取客户端 IP。"""
        return request.remote or "unknown"

    # ------------------------------------------------------------------
    # 路由注册
    # ------------------------------------------------------------------

    def _setup_routes(self):
        """设置路由"""
        self.app.router.add_get("/", self.handle_index)
        # v0.4.5 新增：健康检查端点
        self.app.router.add_get("/health", self.handle_health)
        self.app.router.add_get("/api/chats", self.handle_list_chats)
        self.app.router.add_get("/api/chat/{filename}", self.handle_get_chat)
        self.app.router.add_get("/api/stats", self.handle_stats)
        # v0.3.0 新增：语义检索
        self.app.router.add_get("/api/search", self.handle_search)
        # v0.3.0 新增：删除记录
        self.app.router.add_delete("/api/message/{doc_id}", self.handle_delete_message)
        # v0.4.5 新增：诊断端点
        self.app.router.add_get("/api/diag", self.handle_diag)
        if self.password:
            self.app.router.add_get("/login", self.handle_login_page)
            self.app.router.add_post("/login", self.handle_login)

    def _check_auth(self, request: web.Request) -> bool:
        """检查请求是否已通过认证"""
        if not self.password:
            return True
        token = request.cookies.get("auth_token")
        return token in self._tokens

    def _auth_redirect(self) -> web.Response:
        return web.HTTPFound("/login")

    # ------------------------------------------------------------------
    # 登录相关
    # ------------------------------------------------------------------

    async def handle_login_page(self, request: web.Request) -> web.Response:
        html = LOGIN_HTML.replace("{error}", "")
        return web.Response(text=html, content_type="text/html")

    async def handle_login(self, request: web.Request) -> web.Response:
        client_ip = self._client_ip(request)
        if self._is_login_locked(client_ip):
            remain = LOGIN_LOCKOUT_SECONDS - int(time.time() - self._login_failures[client_ip][1])
            logger.warning(f"[WebUI] 登录被锁定 (IP={client_ip}, 剩余 {remain}s)")
            html = LOGIN_HTML.replace(
                "{error}",
                f'<p class="error">失败次数过多，请 {remain} 秒后重试</p>',
            )
            return web.Response(text=html, content_type="text/html", status=429)

        data = await request.post()
        if data.get("password") == self.password:
            token = secrets.token_hex(32)
            self._tokens.add(token)
            self._reset_login_failures(client_ip)
            response = web.HTTPFound("/")
            response.set_cookie("auth_token", token, httponly=True, max_age=86400 * 30)
            return response

        self._record_login_failure(client_ip)
        attempts = self._login_failures[client_ip][0]
        remaining = max(0, LOGIN_MAX_ATTEMPTS - attempts)
        html = LOGIN_HTML.replace(
            "{error}",
            f'<p class="error">密码错误，剩余 {remaining} 次尝试</p>',
        )
        return web.Response(text=html, content_type="text/html", status=401)

    # ------------------------------------------------------------------
    # 启动 / 停止
    # ------------------------------------------------------------------

    async def start(self):
        """启动 Web 服务器"""
        # 端口占用预检
        if self._is_port_in_use(self.host, self.port):
            logger.error(
                f"❌ WebUI 启动失败: 端口 {self.host}:{self.port} 已被占用。"
                "请修改配置中的 webui_port，或关闭占用该端口的程序。"
            )
            return False
        try:
            self.runner = web.AppRunner(self.app)
            await self.runner.setup()
            self.site = web.TCPSite(self.runner, self.host, self.port)
            await self.site.start()
            pwd_hint = "（已启用密码保护）" if self.password else "（无密码保护）"
            logger.info(f"📊 聊天记录 WebUI 已启动: http://{self.host}:{self.port} {pwd_hint}")
            return True
        except OSError as e:
            if e.errno in (98, 10048, 10013):  # Address already in use / permission denied
                logger.error(
                    f"❌ WebUI 启动失败: 端口 {self.host}:{self.port} 已被占用或无权绑定。"
                    "请修改 webui_port 配置或检查端口权限。"
                )
            else:
                logger.error(f"❌ WebUI 启动失败: {e}")
            return False
        except Exception as e:
            logger.error(f"❌ WebUI 启动失败: {e}", exc_info=True)
            return False

    async def stop(self):
        """停止 Web 服务器"""
        if self.runner:
            try:
                await self.runner.cleanup()
                logger.info("📊 聊天记录 WebUI 已停止")
            except Exception as e:
                logger.warning(f"WebUI 停止时出现异常（可忽略）: {e}")

    def _is_port_in_use(self, host: str, port: int) -> bool:
        """检查端口是否已被占用。"""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(1)
                result = s.connect_ex((host, port))
                return result == 0
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------

    async def handle_index(self, request):
        """返回首页 HTML"""
        if not self._check_auth(request):
            return self._auth_redirect()

        static_dir = Path(__file__).parent / "static"
        index_file = static_dir / "index.html"

        if index_file.exists():
            html = index_file.read_text(encoding="utf-8")
        else:
            html = "<h1>404 - index.html not found</h1>"

        return web.Response(text=html, content_type="text/html")

    async def handle_health(self, request: web.Request) -> web.Response:
        """健康检查端点（不要求鉴权，方便外部监控）。"""
        engine_ok = getattr(self.plugin, "engine", None) is not None
        data_dir_ok = bool(getattr(self.plugin, "data_dir", None) and self.plugin.data_dir.exists())
        return web.json_response(
            {
                "status": "ok",
                "plugin": "astrbot_plugin_chat_backup",
                "version": "v0.4.5",
                "engine_ready": engine_ok,
                "data_dir_exists": data_dir_ok,
                "timestamp": time.time(),
            }
        )

    # ------------------------------------------------------------------
    # API 处理
    # ------------------------------------------------------------------

    async def handle_diag(self, request: web.Request) -> web.Response:
        """诊断端点：返回插件运行状态详情，供前端自检 / 排障。"""
        if not self._check_auth(request):
            return web.json_response({"error": "Unauthorized"}, status=401)

        data_dir = self.plugin.data_dir
        diag = {
            "plugin_name": "astrbot_plugin_chat_backup",
            "version": "v0.4.5",
            "data_dir": {
                "path": str(data_dir) if data_dir else None,
                "exists": bool(data_dir and data_dir.exists()),
            },
            "engine": {
                "initialized": getattr(self.plugin, "engine", None) is not None,
            },
            "files": {"jsonl_count": 0, "total_messages": 0, "total_size_mb": 0.0},
            "vector": {"enabled": False},
            "timestamp": time.time(),
        }

        if data_dir and data_dir.exists():
            for f in data_dir.glob("*.jsonl"):
                diag["files"]["jsonl_count"] += 1
                diag["files"]["total_size_mb"] += f.stat().st_size / (1024 * 1024)
                try:
                    with open(f, "r", encoding="utf-8") as fp:
                        diag["files"]["total_messages"] += sum(1 for _ in fp)
                except Exception:
                    pass

        engine = getattr(self.plugin, "engine", None)
        if engine is not None:
            try:
                engine_stats = await engine.stats()
                diag["vector"]["enabled"] = engine_stats.get("vector_enabled", False)
                diag["engine"]["sqlite_documents"] = engine_stats.get("total_documents", 0)
            except Exception as e:
                logger.error(f"[WebUI] 诊断统计失败: {e}")
                diag["engine"]["stats_error"] = str(e)

        diag["files"]["total_size_mb"] = round(diag["files"]["total_size_mb"], 2)
        return web.json_response(diag)

    async def handle_list_chats(self, request):
        """获取聊天列表"""
        if not self._check_auth(request):
            return web.json_response({"error": "Unauthorized"}, status=401)

        chats = []
        data_dir = self.plugin.data_dir
        filter_type = request.query.get("type", "all")

        if data_dir and data_dir.exists():
            try:
                for f in data_dir.glob("*.jsonl"):
                    parts = f.stem.rsplit("_", 1)
                    if len(parts) == 2:
                        chat_id, chat_type = parts
                    else:
                        chat_id = f.stem
                        chat_type = "unknown"

                    if filter_type != "all" and chat_type != filter_type:
                        continue

                    msg_count = 0
                    last_msg = None
                    try:
                        with open(f, "r", encoding="utf-8") as fp:
                            lines = fp.readlines()
                            msg_count = len(lines)
                            if lines:
                                last_msg = json.loads(lines[-1])
                    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
                        logger.error(f"[WebUI] 读取 {f.name} 失败: {e}")
                        continue

                    chats.append(
                        {
                            "filename": f.name,
                            "chat_id": chat_id,
                            "type": chat_type,
                            "message_count": msg_count,
                            "size_kb": round(f.stat().st_size / 1024, 1),
                            "last_message": (
                                last_msg.get("content", "")[:50] if last_msg else ""
                            ),
                            "last_time": last_msg.get("timestamp", "") if last_msg else "",
                        }
                    )
            except OSError as e:
                logger.error(f"[WebUI] 扫描数据目录失败: {e}")
                return web.json_response({"error": f"数据目录读取失败: {e}"}, status=500)

        chats.sort(key=lambda x: x["last_time"], reverse=True)
        return web.json_response(chats)

    async def handle_get_chat(self, request):
        """获取单个聊天的消息"""
        if not self._check_auth(request):
            return web.json_response({"error": "Unauthorized"}, status=401)

        filename = request.match_info["filename"]

        # 路径穿越防护
        if not self._safe_filename(filename):
            logger.warning(f"[WebUI] 非法文件名请求被拦截: {filename}")
            return web.json_response({"error": "Invalid filename"}, status=400)

        file_path = self.plugin.data_dir / filename

        if not file_path.exists():
            return web.json_response({"error": "Chat not found"}, status=404)

        try:
            page = int(request.query.get("page", 1))
            page_size = int(request.query.get("size", 50))
            # 参数范围校验
            if page < 1:
                page = 1
            if page_size < 1 or page_size > 200:
                page_size = 50
        except (ValueError, TypeError):
            page = 1
            page_size = 50

        messages = []
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
                total = len(lines)

                start = max(0, total - page * page_size)
                end = total - (page - 1) * page_size

                for line in lines[start:end]:
                    try:
                        messages.append(json.loads(line.strip()))
                    except json.JSONDecodeError:
                        continue

                messages.reverse()

        except (OSError, UnicodeDecodeError) as e:
            logger.error(f"[WebUI] 读取聊天文件 {filename} 失败: {e}")
            return web.json_response({"error": f"读取文件失败: {e}"}, status=500)

        return web.json_response(
            {"messages": messages, "total": total, "page": page, "page_size": page_size}
        )

    async def handle_search(self, request):
        """语义检索聊天记录"""
        if not self._check_auth(request):
            return web.json_response({"error": "Unauthorized"}, status=401)

        query = request.query.get("q", "").strip()
        try:
            k = int(request.query.get("k", 10))
            if k < 1 or k > 100:
                k = 10
        except (ValueError, TypeError):
            k = 10
        chat_id = request.query.get("chat_id")
        role = request.query.get("role")

        if not query:
            return web.json_response({"error": "Missing query parameter 'q'"}, status=400)

        engine = getattr(self.plugin, "engine", None)
        if engine is None:
            logger.warning("[WebUI] 检索失败: 备份引擎未初始化")
            return web.json_response(
                {"error": "Backup engine not initialized"}, status=500
            )

        try:
            results = await engine.search(query=query, k=k, chat_id=chat_id, role=role)
        except Exception as e:
            logger.error(f"[WebUI] 检索失败: {e}", exc_info=True)
            return web.json_response({"error": str(e)}, status=500)

        serialized = []
        for r in results:
            metadata = r.metadata if isinstance(r.metadata, dict) else {}
            serialized.append(
                {
                    "id": r.doc_id,
                    "content": r.content,
                    "score": round(r.final_score, 4),
                    "role": metadata.get("role"),
                    "chat_id": metadata.get("chat_id"),
                    "is_group": metadata.get("is_group"),
                    "sender_name": metadata.get("sender_name"),
                    "sender_id": metadata.get("sender_id"),
                    "timestamp": metadata.get("timestamp"),
                    "score_breakdown": r.score_breakdown,
                }
            )

        return web.json_response(
            {
                "query": query,
                "count": len(serialized),
                "vector_enabled": (
                    engine.vector_retriever.available
                    if hasattr(engine, "vector_retriever")
                    else False
                ),
                "results": serialized,
            }
        )

    async def handle_delete_message(self, request):
        """删除指定记录"""
        if not self._check_auth(request):
            return web.json_response({"error": "Unauthorized"}, status=401)

        try:
            doc_id = int(request.match_info["doc_id"])
        except (ValueError, TypeError):
            return web.json_response({"error": "Invalid doc_id"}, status=400)

        engine = getattr(self.plugin, "engine", None)
        if engine is None:
            return web.json_response(
                {"error": "Backup engine not initialized"}, status=500
            )

        try:
            ok = await engine.delete_message(doc_id)
        except Exception as e:
            logger.error(f"[WebUI] 删除失败: {e}", exc_info=True)
            return web.json_response({"error": str(e)}, status=500)

        if ok:
            return web.json_response({"success": True, "deleted_id": doc_id})
        return web.json_response(
            {"success": False, "error": f"Record {doc_id} not found or delete failed"},
            status=404,
        )

    async def handle_stats(self, request):
        """获取统计信息"""
        if not self._check_auth(request):
            return web.json_response({"error": "Unauthorized"}, status=401)

        data_dir = self.plugin.data_dir
        stats = {
            "total_chats": 0,
            "total_messages": 0,
            "total_size_mb": 0,
            "private_chats": 0,
            "group_chats": 0,
        }

        if data_dir and data_dir.exists():
            try:
                for f in data_dir.glob("*.jsonl"):
                    stats["total_chats"] += 1
                    stats["total_size_mb"] += f.stat().st_size / (1024 * 1024)

                    if "_private" in f.name:
                        stats["private_chats"] += 1
                    elif "_group" in f.name:
                        stats["group_chats"] += 1

                    try:
                        with open(f, "r", encoding="utf-8") as fp:
                            stats["total_messages"] += sum(1 for _ in fp)
                    except (OSError, UnicodeDecodeError):
                        continue
            except OSError as e:
                logger.error(f"[WebUI] 统计时读取数据目录失败: {e}")

        # v0.3.0：追加 SQLite 索引统计
        engine = getattr(self.plugin, "engine", None)
        if engine is not None:
            try:
                engine_stats = await engine.stats()
                stats["sqlite_documents"] = engine_stats["total_documents"]
                stats["vector_enabled"] = engine_stats["vector_enabled"]
            except Exception as e:
                logger.error(f"[WebUI] SQLite 统计失败: {e}")

        stats["total_size_mb"] = round(stats["total_size_mb"], 2)
        return web.json_response(stats)
