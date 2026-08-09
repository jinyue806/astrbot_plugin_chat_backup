"""
向量检索器 - 基于Faiss的向量密集检索(可选)

封装AstrBot的FaissVecDB(如可用),提供统一的向量相似度检索接口。
当未配置 Embedding Provider 或 FaissVecDB 不可用时,插件自动降级为纯 BM25 检索。

移植自 astrbot_plugin_livingmemory (core/retrieval/vector_retriever.py)
"""

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("astrbot")

_TRUNCATED_CONTENT_MARKER = "\n...[中间内容已截断]...\n"


@dataclass
class VectorResult:
    """向量检索结果"""

    doc_id: int
    score: float
    content: str
    metadata: dict[str, Any]


class VectorRetriever:
    """
    向量密集检索器

    封装AstrBot的FaissVecDB,提供统一的向量相似度检索接口。
    主要特性:
    1. 保持查询文本原样检索，避免额外预处理带来的行为分叉
    2. 相似度分数已归一化到[0,1]区间
    3. 支持通过metadata过滤chat_id和role
    """

    def __init__(
        self,
        faiss_db: Any | None = None,
        config: dict[str, Any] | None = None,
    ):
        """初始化向量检索器

        Args:
            faiss_db: FaissVecDB实例(可为None,此时视为不可用)
            config: 配置字典(可选)
        """
        self.faiss_db = faiss_db
        self.config = config or {}
        self._id_cache: dict[int, str] = {}
        self._cache_max_size = self.config.get("id_cache_size", 1000)

    @property
    def available(self) -> bool:
        """向量检索是否可用"""
        return self.faiss_db is not None

    @staticmethod
    def _fit_content_for_embedding(content: str, max_chars: int) -> str:
        """在字符预算内同时保留开头上下文与结尾结论"""
        if len(content) <= max_chars:
            return content

        if max_chars <= len(_TRUNCATED_CONTENT_MARKER):
            return content[:max_chars]

        available = max_chars - len(_TRUNCATED_CONTENT_MARKER)
        head_chars = available // 2
        tail_chars = available - head_chars
        return content[:head_chars] + _TRUNCATED_CONTENT_MARKER + content[-tail_chars:]

    async def add_document(
        self, content: str, metadata: dict[str, Any] | None = None
    ) -> int:
        """添加文档到向量库

        Returns:
            int: 文档ID
        """
        if not self.available:
            raise RuntimeError("向量检索不可用(未配置Embedding Provider)")

        metadata = metadata or {}
        metadata.setdefault("importance", 0.5)
        if "create_time" not in metadata:
            import time

            metadata["create_time"] = time.time()
        if "last_access_time" not in metadata:
            import time

            metadata["last_access_time"] = time.time()
        metadata.setdefault("chat_id", None)
        metadata.setdefault("role", None)

        _MAX_CONTENT_CHARS = 4000
        insert_content = content
        if len(insert_content) > _MAX_CONTENT_CHARS:
            logger.warning(
                f"[VectorRetriever] 内容过长 ({len(insert_content)} 字符)，"
                f"保留开头和结尾并压缩至 {_MAX_CONTENT_CHARS} 字符"
            )
            insert_content = self._fit_content_for_embedding(
                insert_content, _MAX_CONTENT_CHARS
            )

        doc_id = await self.faiss_db.insert(content=insert_content, metadata=metadata)
        return doc_id

    async def search(
        self,
        query: str,
        k: int = 10,
        chat_id: str | None = None,
        role: str | None = None,
    ) -> list[VectorResult]:
        """执行向量相似度搜索"""
        if not self.available:
            return []
        if not query or not query.strip():
            return []

        processed_query = query

        _MAX_QUERY_CHARS = 2000
        if len(processed_query) > _MAX_QUERY_CHARS:
            logger.warning(
                f"[VectorRetriever] 查询文本过长 ({len(processed_query)} 字符)，"
                f"截断至 {_MAX_QUERY_CHARS} 字符以避免 token 超限"
            )
            processed_query = processed_query[:_MAX_QUERY_CHARS]

        metadata_filters = {}
        if chat_id is not None:
            metadata_filters["chat_id"] = chat_id
        if role is not None:
            metadata_filters["role"] = role

        fetch_k = k * 2 if metadata_filters else k

        try:
            faiss_results = await self.faiss_db.retrieve(
                query=processed_query,
                k=k,
                fetch_k=fetch_k,
                rerank=False,
                metadata_filters=metadata_filters if metadata_filters else None,
            )
        except Exception as e:
            logger.error(f"[VectorRetriever] 向量检索失败: {e}")
            return []

        results = []
        for result in faiss_results:
            doc_data = result.data
            results.append(
                VectorResult(
                    doc_id=doc_data["id"],
                    score=result.similarity,
                    content=doc_data["text"],
                    metadata=doc_data.get("metadata", {}),
                )
            )

        return results

    async def delete_document(self, doc_id: int) -> bool:
        """删除文档(带缓存清理)"""
        if not self.available:
            return False

        try:
            uuid_doc_id = await self._get_uuid_from_id(doc_id)
            if not uuid_doc_id:
                logger.warning(f"[向量删除] 文档不存在或缺少UUID (doc_id={doc_id})")
                return False

            await self.faiss_db.delete(uuid_doc_id)
            self._id_cache.pop(doc_id, None)
            return True
        except Exception as e:
            logger.error(f"[向量删除] 失败 (doc_id={doc_id}): {e}", exc_info=True)
            return False

    async def _get_uuid_from_id(self, doc_id: int) -> str | None:
        """获取文档的UUID(带缓存优化)"""
        if doc_id in self._id_cache:
            return self._id_cache[doc_id]

        try:
            doc_storage = self.faiss_db.document_storage
            docs = await doc_storage.get_documents(
                metadata_filters={}, ids=[doc_id], limit=1
            )
            if not docs or len(docs) == 0:
                return None

            uuid_doc_id = docs[0].get("doc_id")
            if uuid_doc_id and len(self._id_cache) < self._cache_max_size:
                self._id_cache[doc_id] = uuid_doc_id

            return uuid_doc_id
        except Exception as e:
            logger.error(f"[UUID查询] 失败 (doc_id={doc_id}): {e}")
            return None
