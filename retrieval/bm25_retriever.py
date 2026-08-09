"""
BM25检索器 - 基于SQLite FTS5的稀疏检索
实现简洁的BM25检索功能,用于聊天记录混合检索

移植自 astrbot_plugin_livingmemory (core/retrieval/bm25_retriever.py)
"""

import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import aiosqlite

from .text_processor import TextProcessor

logger = logging.getLogger("astrbot")


@dataclass
class BM25Result:
    """BM25检索结果"""

    doc_id: int
    score: float
    content: str
    metadata: dict[str, Any]


class BM25Retriever:
    """
    文档路 BM25 关键词检索器

    使用SQLite FTS5实现BM25算法的全文检索。
    主要特性:
    1. 使用TextProcessor进行中文分词和停用词过滤
    2. 支持通过metadata过滤chat_id和role
    3. BM25分数自动归一化到[0,1]区间
    """

    def __init__(
        self,
        db_path: str,
        text_processor: TextProcessor,
        config: dict[str, Any] | None = None,
    ):
        """初始化BM25检索器

        Args:
            db_path: SQLite数据库路径
            text_processor: 文本处理器实例
            config: 配置字典(可选)
        """
        self.db_path = db_path
        self.text_processor = text_processor
        self.config = config or {}
        self.fts_table = "chat_backup_fts"
        self.doc_table = "documents"

    @asynccontextmanager
    async def _connect(self):
        """创建新的SQLite连接并启用WAL模式和busy_timeout。"""
        db = await aiosqlite.connect(self.db_path)
        try:
            await db.execute("PRAGMA journal_mode = WAL")
            await db.execute("PRAGMA busy_timeout = 10000")
            yield db
        finally:
            await db.close()

    async def initialize(self):
        """初始化FTS5索引"""
        async with self._connect() as db:
            await db.execute(
                f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS {self.fts_table}
                USING fts5(
                    content,
                    doc_id UNINDEXED,
                    tokenize='unicode61'
                )
                """
            )
            await db.commit()

    async def add_document(
        self, doc_id: int, content: str, metadata: dict[str, Any] | None = None
    ):
        """添加文档到BM25索引

        Args:
            doc_id: 文档ID
            content: 文档内容(原始文本)
            metadata: 文档元数据(可选,用于过滤但不索引)
        """
        tokens = await self.text_processor.tokenize_async(
            content, remove_stopwords=True
        )
        processed_content = " ".join(tokens)

        async with self._connect() as db:
            await db.execute(
                f"INSERT INTO {self.fts_table}(doc_id, content) VALUES (?, ?)",
                (doc_id, processed_content),
            )
            await db.commit()

    async def search(
        self,
        query: str,
        limit: int = 50,
        chat_id: str | None = None,
        role: str | None = None,
    ) -> list[BM25Result]:
        """执行BM25搜索

        Args:
            query: 查询字符串
            limit: 返回结果数量
            chat_id: 聊天ID过滤(可选)
            role: 消息角色过滤(可选)

        Returns:
            BM25Result列表,按归一化分数降序排列
        """
        if not query or not query.strip():
            return []

        tokens = await self.text_processor.tokenize_async(query, remove_stopwords=True)
        if not tokens:
            return []

        # 构建FTS5查询: 使用OR连接多个token,提高召回率
        escaped_tokens = []
        for token in tokens:
            escaped = token.replace('"', '""')
            escaped_tokens.append(f'"{escaped}"')

        fts_query = " OR ".join(escaped_tokens)

        has_filters = chat_id is not None or role is not None
        fetch_limit = limit * 10 if has_filters else limit * 2

        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                SELECT doc_id, bm25({self.fts_table}) as score
                FROM {self.fts_table}
                WHERE {self.fts_table} MATCH ?
                ORDER BY score ASC
                LIMIT ?
                """,
                (fts_query, fetch_limit),
            )

            fts_results = await cursor.fetchall()

            if not fts_results:
                return []

            doc_ids = [row[0] for row in fts_results]
            placeholders = ",".join("?" * len(doc_ids))

            cursor = await db.execute(
                f"""
                SELECT id, text, metadata
                FROM {self.doc_table}
                WHERE id IN ({placeholders})
                """,
                doc_ids,
            )

            docs = {}
            async for row in cursor:
                doc_id, text, metadata_json = row
                metadata = json.loads(metadata_json) if metadata_json else {}
                docs[doc_id] = {"text": text, "metadata": metadata}

            results = []
            for doc_id, bm25_score in fts_results:
                if doc_id not in docs:
                    continue

                doc = docs[doc_id]
                metadata = doc["metadata"]

                if chat_id is not None:
                    if metadata.get("chat_id") != chat_id:
                        continue
                if role is not None:
                    if metadata.get("role") != role:
                        continue

                results.append(
                    BM25Result(
                        doc_id=doc_id,
                        score=bm25_score,
                        content=doc["text"],
                        metadata=metadata,
                    )
                )

                if len(results) >= limit:
                    break

            # 归一化分数到[0, 1] (FTS5 bm25分数越小越相关)
            if results:
                scores = [r.score for r in results]
                max_score = max(scores)
                min_score = min(scores)

                if max_score == min_score:
                    for result in results:
                        result.score = 1.0
                else:
                    score_range = max_score - min_score
                    for result in results:
                        result.score = (max_score - result.score) / score_range

            return results

    async def delete_document(self, doc_id: int) -> bool:
        """从BM25索引删除文档"""
        try:
            async with self._connect() as db:
                await db.execute(
                    f"DELETE FROM {self.fts_table} WHERE doc_id = ?", (doc_id,)
                )
                await db.commit()
                return True
        except Exception as e:
            logger.error(f"BM25删除失败 (doc_id={doc_id}): {e}")
            return False

    async def update_document(
        self, doc_id: int, content: str, metadata: dict[str, Any] | None = None
    ) -> bool:
        """更新BM25索引中的文档（重新索引）"""
        try:
            tokens = await self.text_processor.tokenize_async(
                content, remove_stopwords=True
            )
            processed_content = " ".join(tokens)

            async with self._connect() as db:
                await db.execute(
                    f"DELETE FROM {self.fts_table} WHERE doc_id = ?", (doc_id,)
                )
                await db.execute(
                    f"INSERT INTO {self.fts_table}(doc_id, content) VALUES (?, ?)",
                    (doc_id, processed_content),
                )
                await db.commit()
                return True
        except Exception as e:
            logger.error(f"[BM25] 更新文档失败 (doc_id={doc_id}): {e}")
            return False
