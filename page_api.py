"""
官方插件 Page API 适配层。

职责：
1. 为 AstrBot 官方插件页面注册原生 Web API。
2. 支持搜索和统计功能。
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("astrbot")

PLUGIN_NAME = "astrbot_plugin_history"
PAGE_API_PREFIX = f"/{PLUGIN_NAME}/page"


class PluginPageApi:
    """聊天记录备份官方插件页面 API"""

    def __init__(self, plugin) -> None:
        self.plugin = plugin

    def register_routes(self) -> None:
        """注册官方插件页面所需的原生 API"""
        register = self.plugin.context.register_web_api
        register(
            f"{PAGE_API_PREFIX}/stats",
            self.get_stats,
            ["GET"],
            "History plugin page stats",
        )
        register(
            f"{PAGE_API_PREFIX}/search",
            self.search,
            ["GET"],
            "History plugin page search",
        )

    async def get_stats(self):
        """获取统计信息

        BackupEngine 只有 `stats()` 和 `search()` 方法，没有
        `get_total_count()/get_private_count()/get_group_count()`。
        因此：
        - 总记录数取 `engine.stats()["total_documents"]`
        - 私聊/群聊数通过查询 documents 表的 `metadata.is_group` 分类统计
        """
        engine = getattr(self.plugin, "engine", None)
        if engine is None:
            return {"status": "error", "message": "引擎未初始化"}
        try:
            engine_stats = await engine.stats()
            total = engine_stats.get("total_documents", 0)

            private = group = 0
            try:
                async with engine.bm25_retriever._connect() as db:
                    cursor = await db.execute(
                        "SELECT json_extract(metadata, '$.is_group') AS is_group, "
                        "COUNT(*) FROM documents GROUP BY is_group"
                    )
                    async for row in cursor:
                        # is_group 在 metadata 中为 bool，SQLite 存 0/1；NULL 视为私聊
                        if row[0]:
                            group += row[1]
                        else:
                            private += row[1]
            except Exception as e:
                logger.error(f"分类统计失败: {e}")

            return {
                "status": "ok",
                "data": {
                    "total": total,
                    "private_count": private,
                    "group_count": group,
                },
            }
        except Exception as e:
            import traceback
            logger.error(f"获取统计失败: {e}\n{traceback.format_exc()}")
            return {"status": "error", "message": str(e)}

    async def search(self):
        """搜索聊天记录"""
        engine = getattr(self.plugin, "engine", None)
        if engine is None:
            return {"status": "error", "message": "引擎未初始化"}

        try:
            from astrbot.api.web import request

            query = (request.query.get("q", "") or "").strip()

            if not query:
                return {"status": "ok", "data": {"items": [], "total": 0}}

            # 执行搜索 —— 使用 engine.search()，与 WebUI 保持一致
            top_k = 20
            results = await engine.search(query=query, k=top_k)

            items = []
            for r in results:
                meta = r.metadata if isinstance(r.metadata, dict) else {}
                items.append({
                    "id": r.doc_id,
                    "content": r.content,
                    "timestamp": meta.get("timestamp", 0),
                    "chat_id": meta.get("chat_id", ""),
                    "role": meta.get("role", ""),
                    "score": round(r.final_score, 4),
                })

            return {"status": "ok", "data": {"items": items, "total": len(items)}}
        except Exception as e:
            import traceback
            logger.error(f"搜索失败: {e}\n{traceback.format_exc()}")
            return {"status": "error", "message": str(e)}
