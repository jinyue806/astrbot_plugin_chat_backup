"""
供 Agent 主动调用的聊天记录检索工具

提供语义检索聊天记录的能力,供 AstrBot Agent 在需要回忆历史对话时调用。

移植自 astrbot_plugin_livingmemory (core/tools/memory_search_tool.py)
"""

import json
from dataclasses import field
from typing import Any

from astrbot.api import logger
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from pydantic.dataclasses import dataclass


def _json_result(data: dict[str, Any]) -> str:
    """将工具结果稳定序列化为 JSON 文本。"""
    return json.dumps(data, ensure_ascii=False, default=str)


@dataclass
class SearchChatBackupTool(FunctionTool[AstrAgentContext]):
    """聊天记录主动回忆工具。"""

    __pydantic_config__ = {"arbitrary_types_allowed": True}

    context: Any = None
    engine: Any = None

    name: str = "search_chat_backup"
    description: str = (
        "Search chat history backups with hybrid retrieval (BM25 + vector). "
        "Use this when the user asks about past conversations, previous messages, "
        "or when you need to recall what was said earlier. "
        "Provide concise keywords instead of copying the full user message. "
        "If the first search is not enough, refine the keywords and search again."
    )
    parameters: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keywords for chat history. Prefer key entities, topics, or past events.",
                },
                "k": {
                    "type": "integer",
                    "description": "Maximum number of results to return.",
                    "default": 5,
                },
            },
            "required": ["query"],
        }
    )

    async def call(
        self,
        context: AstrAgentContext,
        query: str,
        k: int = 5,
    ) -> ToolExecResult:
        """执行聊天记录检索。"""
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            return _json_result(
                {"query": "", "count": 0, "results": [], "error": "query is empty"}
            )

        if self.engine is None:
            return _json_result(
                {
                    "query": cleaned_query,
                    "count": 0,
                    "results": [],
                    "error": "search_chat_backup tool is not initialized",
                }
            )

        try:
            try:
                requested_k = int(k)
            except (TypeError, ValueError):
                requested_k = 5
            limited_k = max(1, min(requested_k, 20))

            results = await self.engine.search(
                query=cleaned_query,
                k=limited_k,
            )

            serialized_results = []
            for item in results:
                metadata = item.metadata if isinstance(item.metadata, dict) else {}
                serialized_results.append(
                    {
                        "id": item.doc_id,
                        "content": item.content,
                        "score": round(item.final_score, 4),
                        "role": metadata.get("role"),
                        "chat_id": metadata.get("chat_id"),
                        "is_group": metadata.get("is_group"),
                        "sender_name": metadata.get("sender_name"),
                        "timestamp": metadata.get("timestamp"),
                    }
                )

            return _json_result(
                {
                    "query": cleaned_query,
                    "count": len(serialized_results),
                    "results": serialized_results,
                }
            )
        except Exception as e:
            logger.error(f"聊天记录检索工具失败: {e}", exc_info=True)
            return _json_result(
                {
                    "query": cleaned_query,
                    "count": 0,
                    "results": [],
                    "error": "internal_error",
                }
            )
