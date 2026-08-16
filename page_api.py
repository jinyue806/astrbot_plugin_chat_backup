"""
官方插件 Page API 适配层。

职责：
1. 为 AstrBot 官方插件页面注册原生 Web API。
2. 支持统计、会话列表、消息浏览和搜索功能。
3. 与独立 WebUI（web_server.py）共用引擎，提供一致的浏览体验。
"""

from __future__ import annotations

import json
import logging
import traceback
from pathlib import Path
from typing import Any

logger = logging.getLogger("astrbot")


class PluginPageApi:
    """聊天记录备份官方插件页面 API"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin
        # 动态获取插件名，避免硬编码
        self.plugin_name = getattr(plugin, "name", "astrbot_plugin_history")
        self.page_api_prefix = f"/{self.plugin_name}/page"

    def register_routes(self) -> None:
        """注册官方插件页面所需的原生 API"""
        register = self.plugin.context.register_web_api
        register(
            f"{self.page_api_prefix}/stats",
            self.get_stats,
            ["GET"],
            "History plugin page stats",
        )
        register(
            f"{self.page_api_prefix}/chats",
            self.list_chats,
            ["GET"],
            "History plugin page chat list",
        )
        register(
            f"{self.page_api_prefix}/chat",
            self.get_chat,
            ["GET"],
            "History plugin page chat messages",
        )
        register(
            f"{self.page_api_prefix}/search",
            self.search,
            ["GET"],
            "History plugin page search",
        )
        register(
            f"{self.page_api_prefix}/collab",
            self.collab_status,
            ["GET"],
            "History plugin page collab status",
        )
        register(
            f"{self.page_api_prefix}/self_check",
            self.self_check,
            ["GET"],
            "History plugin page self diagnostics",
        )

    # ------------------------------------------------------------------
    # 统计
    # ------------------------------------------------------------------
    async def get_stats(self):
        """获取统计信息"""
        if not self.plugin.engine:
            return {"status": "error", "message": "引擎未初始化"}
        try:
            data_dir = self.plugin.data_dir
            total = 0
            private = 0
            group = 0
            total_chats = 0
            total_size_mb = 0.0
            vector_enabled = False
            total_documents = 0

            if data_dir.exists():
                for f in data_dir.glob("*.jsonl"):
                    total_chats += 1
                    total_size_mb += f.stat().st_size / (1024 * 1024)
                    try:
                        with open(f, "r", encoding="utf-8") as fp:
                            count = len(fp.readlines())
                            total += count
                            if "_group" in f.name:
                                group += count
                            else:
                                private += count
                    except Exception:
                        pass

            # 优先使用引擎统计（更精确，含 SQLite 索引）
            engine_stats = await self.plugin.engine.stats()
            total_documents = engine_stats.get("total_documents", 0)
            vector_enabled = engine_stats.get("vector_enabled", False)
            if total_documents:
                # SQLite 更权威时覆盖
                pass
            total_size_mb = round(total_size_mb, 2)

            collab = getattr(self.plugin, "collaboration", None)
            collab_status = collab.status() if collab else {}

            return {
                "status": "ok",
                "data": {
                    "total": total,
                    "total_documents": total_documents,
                    "private_count": private,
                    "group_count": group,
                    "total_chats": total_chats,
                    "total_size_mb": total_size_mb,
                    "total_jsonl_files": engine_stats.get("total_jsonl_files", 0),
                    "last_backup_time": engine_stats.get("last_backup_time"),
                    "last_backup_message": engine_stats.get("last_backup_message"),
                    "data_dir": engine_stats.get("data_dir"),
                    "data_dir_exists": engine_stats.get("data_dir_exists", False),
                    "vector_enabled": vector_enabled,
                    "collab": collab_status,
                },
            }
        except Exception as e:
            logger.error(f"获取统计失败: {e}\n{traceback.format_exc()}")
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------
    # 会话列表
    # ------------------------------------------------------------------
    async def list_chats(self):
        """获取聊天会话列表"""
        if not self.plugin.engine:
            return {"status": "error", "message": "引擎未初始化"}
        try:
            data_dir = self.plugin.data_dir
            chats = []
            filter_type = self._query_param("type", "all")

            if data_dir.exists():
                for f in sorted(data_dir.glob("*.jsonl")):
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
                    except Exception:
                        pass

                    chats.append(
                        {
                            "filename": f.name,
                            "chat_id": chat_id,
                            "type": chat_type,
                            "message_count": msg_count,
                            "size_kb": round(f.stat().st_size / 1024, 1),
                            "last_message": (
                                (last_msg.get("content", "") or "")[:60]
                                if last_msg
                                else ""
                            ),
                            "last_time": last_msg.get("timestamp", 0) if last_msg else 0,
                        }
                    )

            chats.sort(key=lambda x: x.get("last_time") or 0, reverse=True)
            return {"status": "ok", "data": {"items": chats, "total": len(chats)}}
        except Exception as e:
            logger.error(f"获取会话列表失败: {e}\n{traceback.format_exc()}")
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------
    # 单个会话消息
    # ------------------------------------------------------------------
    async def get_chat(self):
        """获取单个会话的消息（分页）"""
        if not self.plugin.engine:
            return {"status": "error", "message": "引擎未初始化"}
        try:
            filename = self._query_param("filename", "")
            if not filename:
                return {"status": "error", "message": "缺少 filename 参数"}

            file_path = self.plugin.data_dir / filename
            if not file_path.exists():
                return {"status": "error", "message": "会话不存在"}

            page = int(self._query_param("page", "1") or 1)
            page_size = int(self._query_param("size", "50") or 50)
            page = max(1, page)
            page_size = max(1, min(page_size, 200))

            messages = []
            total = 0
            with open(file_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
                total = len(lines)
                start = max(0, total - page * page_size)
                end = total - (page - 1) * page_size
                for line in lines[start:end]:
                    try:
                        messages.append(json.loads(line.strip()))
                    except Exception:
                        pass
                messages.reverse()

            return {
                "status": "ok",
                "data": {
                    "messages": messages,
                    "total": total,
                    "page": page,
                    "page_size": page_size,
                },
            }
        except Exception as e:
            logger.error(f"获取会话消息失败: {e}\n{traceback.format_exc()}")
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------
    # 搜索
    # ------------------------------------------------------------------
    async def search(self):
        """搜索聊天记录"""
        if not self.plugin.engine:
            return {"status": "error", "message": "引擎未初始化"}

        try:
            query = self._query_param("q", "").strip()
            if not query:
                return {"status": "ok", "data": {"items": [], "total": 0}}

            top_k = self._query_param("k", 20, cast=int)
            top_k = max(1, min(top_k, 50))

            results = await self.plugin.engine.search(query=query, k=top_k)

            items = []
            for r in results:
                meta = r.metadata if isinstance(r.metadata, dict) else {}
                items.append(
                    {
                        "id": r.doc_id,
                        "content": r.content,
                        "timestamp": meta.get("timestamp", 0),
                        "chat_id": meta.get("chat_id", ""),
                        "role": meta.get("role", ""),
                        "sender_name": meta.get("sender_name", ""),
                        "is_group": bool(meta.get("is_group", False)),
                        "score": round(r.final_score, 4),
                    }
                )

            return {"status": "ok", "data": {"items": items, "total": len(items)}}
        except Exception as e:
            logger.error(f"搜索失败: {e}\n{traceback.format_exc()}")
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------
    # 自检诊断
    # ------------------------------------------------------------------
    async def self_check(self):
        """返回插件运行状态、引擎健康度与路由注册自检，便于排查 Dashboard 页面异常。"""
        # 注意：不要在 report 内再放一个 "status" 键。
        # Dashboard bridge 会对 {"status":"ok","data":value} 自动解包成 value，
        # 若 report 内部还带 status，前端用 data.status 判断会误判并取到 undefined。
        report = {
            "plugin_name": self.plugin_name,
            "engine": {"initialized": False, "reason": None},
            "data_dir": {"exists": False, "path": None},
            "webui": {"running": False, "port": None, "password_protected": False},
            "routes": [],
            "collab": {},
            "bridge_api": True,
            "timestamp": None,
        }
        try:
            import time

            report["timestamp"] = time.time()
        except Exception:
            pass

        # 数据目录
        try:
            data_dir = getattr(self.plugin, "data_dir", None)
            if data_dir is not None:
                report["data_dir"]["path"] = str(data_dir)
                report["data_dir"]["exists"] = Path(data_dir).exists()
        except Exception as e:
            report["data_dir"]["reason"] = str(e)

        # 引擎
        try:
            if getattr(self.plugin, "engine", None) is None:
                report["engine"]["reason"] = "engine 未初始化"
            else:
                report["engine"]["initialized"] = True
                try:
                    stats = await self.plugin.engine.stats()
                    report["engine"]["stats"] = stats
                except Exception as e:
                    report["engine"]["stats_error"] = str(e)
        except Exception as e:
            report["engine"]["reason"] = str(e)

        # WebUI 状态
        try:
            web_server = getattr(self.plugin, "web_server", None)
            if web_server is not None:
                report["webui"]["running"] = True
                report["webui"]["port"] = web_server.port
                report["webui"]["password_protected"] = bool(web_server.password)
        except Exception as e:
            report["webui"]["reason"] = str(e)

        # 协作状态
        try:
            collab = getattr(self.plugin, "collaboration", None)
            if collab is not None:
                report["collab"] = collab.status()
        except Exception as e:
            report["collab"]["error"] = str(e)

        # 路由注册自检：确认服务端能匹配本插件注册的所有路由
        try:
            registered = getattr(
                getattr(self.plugin, "context", None),
                "registered_web_apis",
                None,
            )
            if isinstance(registered, (list, tuple)):
                expected = [
                    "stats",
                    "chats",
                    "chat",
                    "search",
                    "collab",
                    "self_check",
                ]
                for ep in expected:
                    route = f"/{self.plugin_name}/page/{ep}"
                    report["routes"].append(
                        {
                            "endpoint": ep,
                            "route": route,
                            "registered": any(
                                r[0].lstrip("/") == route.lstrip("/") for r in registered
                            ),
                        }
                    )
        except Exception as e:
            report["routes_error"] = str(e)

        return {"status": "ok", "data": report}

    # ------------------------------------------------------------------
    # 协作状态
    # ------------------------------------------------------------------
    async def collab_status(self):
        """获取跨插件协作状态"""
        collab = getattr(self.plugin, "collaboration", None)
        if collab is None:
            return {"status": "ok", "data": {"available": False}}
        try:
            return {"status": "ok", "data": collab.status()}
        except Exception as e:
            logger.error(f"获取协作状态失败: {e}\n{traceback.format_exc()}")
            return {"status": "error", "message": f"获取协作状态失败: {e}"}

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _query_param(
        self,
        key: str,
        default: Any = None,
        cast: callable | None = None,
    ) -> Any:
        """从 astrbot.api.web.request 读取查询参数（兼容不同版本）。

        支持可选的类型转换 cast，转换失败时回退到 default。
        """
        val = default
        try:
            from astrbot.api.web import request

            if hasattr(request, "query") and request.query is not None:
                val = request.query.get(key, default)
        except Exception:
            pass

        if cast is not None and val is not None:
            try:
                val = cast(val)
            except (TypeError, ValueError):
                val = default
        return val
