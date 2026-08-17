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
        # 动态获取插件名，避免硬编码；后续路由用 <plugin_name> 动态匹配
        self.plugin_name = getattr(plugin, "name", "astrbot_plugin_chat_backup")
        self.page_api_prefix = "/<plugin_name>/page"

    def register_routes(self) -> None:
        """注册官方插件页面所需的原生 API

        使用动态路径参数 <plugin_name> 替代硬编码插件名，
        确保 Dashboard bridge 转发时无论用哪个插件名都能匹配。
        """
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
    async def get_stats(self, plugin_name: str = ""):
        """获取统计信息

        容错策略：即使引擎未初始化或 SQLite 不可用，也从 JSONL 文件
        尽量统计，避免 Dashboard 显示"空壳"。
        """
        # 引擎未初始化时，仍尝试从 JSONL 统计（不直接报错）
        engine = getattr(self.plugin, "engine", None)
        data_dir = getattr(self.plugin, "data_dir", None)

        total = 0
        private = 0
        group = 0
        total_chats = 0
        total_size_mb = 0.0
        total_jsonl_files = 0
        last_backup_time = None
        last_backup_message = None
        data_dir_exists = False
        total_documents = 0
        vector_enabled = False

        # 从 JSONL 文件统计
        if data_dir is not None and data_dir.exists():
            data_dir_exists = True
            seen_chat_ids = set()
            for f in data_dir.glob("*.jsonl"):
                # 跳过协作导出文件
                if f.name.startswith("collab_") or "collab" in f.name:
                    continue
                total_jsonl_files += 1
                total_size_mb += f.stat().st_size / (1024 * 1024)
                # 解析文件名以判断聊天类型
                parts = f.stem.rsplit("_", 1)
                chat_type = parts[1] if len(parts) == 2 else "unknown"
                if chat_type not in ("group", "private"):
                    chat_type = "unknown"
                chat_id = parts[0] if len(parts) == 2 else f.stem
                seen_chat_ids.add(chat_id)

                try:
                    with open(f, "r", encoding="utf-8") as fp:
                        count = sum(1 for _ in fp)
                        total += count
                        if chat_type == "group":
                            group += count
                        elif chat_type == "private":
                            private += count
                        else:
                            # 兼容旧格式：按文件名关键词判断
                            if "_group" in f.name:
                                group += count
                            else:
                                private += count
                except (OSError, UnicodeDecodeError):
                    logger.error(f"[page_api] 读取 {f.name} 失败，已跳过")
                    continue

                # 记录最近备份时间
                try:
                    with open(f, "rb") as fp:
                        fp.seek(-2, 2)  # 跳到文件末尾前
                        while fp.read(1) != b"\n":
                            fp.seek(-2, 1)
                        last_line = fp.readline().decode("utf-8", errors="ignore").strip()
                        if last_line:
                            try:
                                record = json.loads(last_line)
                                ts = record.get("timestamp")
                                if ts and (last_backup_time is None or ts > last_backup_time):
                                    last_backup_time = ts
                                    last_backup_message = (record.get("content") or "")[:40]
                            except json.JSONDecodeError:
                                pass
                except Exception:
                    pass

            total_chats = len(seen_chat_ids)

        # 如果引擎存在，用更精确的 SQLite 统计补充/覆盖
        if engine is not None:
            try:
                engine_stats = await engine.stats()
                total_documents = engine_stats.get("total_documents", 0)
                vector_enabled = engine_stats.get("vector_enabled", False)
                if engine_stats.get("total_jsonl_files"):
                    total_jsonl_files = engine_stats["total_jsonl_files"]
                if engine_stats.get("last_backup_time"):
                    last_backup_time = engine_stats.get("last_backup_time")
                if engine_stats.get("last_backup_message"):
                    last_backup_message = engine_stats.get("last_backup_message")
                if engine_stats.get("total_size_mb") is not None:
                    total_size_mb = engine_stats.get("total_size_mb", total_size_mb)
                if engine_stats.get("total_chats"):
                    total_chats = engine_stats["total_chats"]
                data_dir_exists = engine_stats.get("data_dir_exists", data_dir_exists)
                if engine_stats.get("data_dir"):
                    data_dir = Path(engine_stats["data_dir"])
            except Exception as e:
                logger.error(f"[page_api] 引擎统计失败: {e}")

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
                "total_jsonl_files": total_jsonl_files,
                "last_backup_time": last_backup_time,
                "last_backup_message": last_backup_message,
                "data_dir": str(data_dir) if data_dir else None,
                "data_dir_exists": data_dir_exists,
                "vector_enabled": vector_enabled,
                "collab": collab_status,
            },
        }

    # ------------------------------------------------------------------
    # 会话列表
    # ------------------------------------------------------------------
    async def list_chats(self, plugin_name: str = ""):
        """获取聊天会话列表

        容错策略：即使引擎未初始化，也从 JSONL 文件读取会话列表。
        """
        data_dir = getattr(self.plugin, "data_dir", None)
        chats = []
        filter_type = self._query_param("type", "all")

        try:
            if data_dir is not None and data_dir.exists():
                for f in sorted(data_dir.glob("*.jsonl")):
                    # 跳过协作导出文件
                    if f.name.startswith("collab_") or "collab" in f.name:
                        continue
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
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                        logger.error(f"[page_api] 读取 {f.name} 失败，已跳过")
                        continue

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
    async def get_chat(self, plugin_name: str = ""):
        """获取单个会话的消息（分页）

        直接从 JSONL 文件读取，不依赖引擎是否初始化。
        """
        try:
            filename = self._query_param("filename", "")
            if not filename:
                return {"status": "error", "message": "缺少 filename 参数"}

            data_dir = getattr(self.plugin, "data_dir", None)
            if data_dir is None:
                return {"status": "error", "message": "数据目录未初始化"}
            file_path = data_dir / filename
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
    async def search(self, plugin_name: str = ""):
        """搜索聊天记录

        容错策略：引擎可用时走混合检索；引擎不可用但 JSONL 有数据时
        降级为简单关键词过滤，避免搜索完全不可用。
        """
        try:
            query = self._query_param("q", "").strip()
            if not query:
                return {"status": "ok", "data": {"items": [], "total": 0}}

            top_k = self._query_param("k", 20, cast=int)
            top_k = max(1, min(top_k, 50))

            engine = getattr(self.plugin, "engine", None)
            if engine is not None:
                try:
                    results = await engine.search(query=query, k=top_k)
                except Exception as e:
                    logger.error(f"引擎搜索失败，降级为 JSONL 关键词过滤: {e}")
                    results = None
            else:
                results = None

            items = []
            if results:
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
            else:
                # 降级：JSONL 关键词过滤
                data_dir = getattr(self.plugin, "data_dir", None)
                if data_dir is not None and data_dir.exists():
                    query_lower = query.lower()
                    for f in sorted(data_dir.glob("*.jsonl")):
                        if f.name.startswith("collab_") or "collab" in f.name:
                            continue
                        try:
                            with open(f, "r", encoding="utf-8") as fp:
                                for line in fp:
                                    line = line.strip()
                                    if not line:
                                        continue
                                    try:
                                        rec = json.loads(line)
                                    except json.JSONDecodeError:
                                        continue
                                    content = rec.get("content", "") or ""
                                    if query_lower in content.lower():
                                        parts = f.stem.rsplit("_", 1)
                                        chat_id = parts[0] if len(parts) == 2 else f.stem
                                        is_group = len(parts) == 2 and parts[1] == "group"
                                        items.append(
                                            {
                                                "id": 0,
                                                "content": content[:200],
                                                "timestamp": rec.get("timestamp", ""),
                                                "chat_id": chat_id,
                                                "role": rec.get("role", "user"),
                                                "sender_name": rec.get("sender_name", ""),
                                                "is_group": is_group,
                                                "score": 0.5,
                                            }
                                        )
                                        if len(items) >= top_k:
                                            break
                                if len(items) >= top_k:
                                    break
                        except (OSError, UnicodeDecodeError):
                            continue

            return {"status": "ok", "data": {"items": items, "total": len(items)}}
        except Exception as e:
            logger.error(f"搜索失败: {e}\n{traceback.format_exc()}")
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------
    # 自检诊断
    # ------------------------------------------------------------------
    async def self_check(self, plugin_name: str = ""):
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
                    # 使用与注册时相同的动态路径格式检查
                    route = f"/<plugin_name>/page/{ep}"
                    # 也检查旧格式（硬编码插件名）是否已注册
                    legacy_route = f"/{self.plugin_name}/page/{ep}"
                    registered_paths = {r[0].lstrip("/") for r in registered}
                    report["routes"].append(
                        {
                            "endpoint": ep,
                            "route": route,
                            "registered": (
                                route.lstrip("/") in registered_paths
                                or legacy_route.lstrip("/") in registered_paths
                            ),
                        }
                    )
        except Exception as e:
            report["routes_error"] = str(e)

        return {"status": "ok", "data": report}

    # ------------------------------------------------------------------
    # 协作状态
    # ------------------------------------------------------------------
    async def collab_status(self, plugin_name: str = ""):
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
