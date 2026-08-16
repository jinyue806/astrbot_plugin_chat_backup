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
        """获取统计信息"""
        if not self.plugin.engine:
            return {"status": "error", "message": "引擎未初始化"}
        try:
            total = await self.plugin.engine.get_total_count()
            private = await self.plugin.engine.get_private_count()
            group = await self.plugin.engine.get_group_count()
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
        if not self.plugin.engine:
            return {"status": "error", "message": "引擎未初始化"}

        try:
            from astrbot.api.web import request

            query = request.query.get("q", "")

            if not query:
                return {"status": "ok", "data": {"items": [], "total": 0}}

            # 执行搜索 —— 使用 engine.search()，与 WebUI 保持一致
            top_k = 20
            results = await self.plugin.engine.search(query=query, k=top_k)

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
