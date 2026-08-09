"""
混合检索器 - 结合BM25和向量检索的混合检索
实现并行检索、RRF融合和智能加权策略

移植自 astrbot_plugin_livingmemory (core/retrieval/hybrid_retriever.py)
"""

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any

from .bm25_retriever import BM25Retriever
from .number_utils import clamp_float, safe_float
from .rrf_fusion import BM25Result, FusedResult, RRFFusion, VectorResult
from .vector_retriever import VectorRetriever

logger = logging.getLogger("astrbot")


@dataclass
class HybridResult:
    """混合检索结果"""

    doc_id: int
    final_score: float  # 加权后的最终分数
    rrf_score: float  # RRF融合分数
    bm25_score: float | None  # BM25分数
    vector_score: float | None  # 向量分数
    content: str
    metadata: dict[str, Any]
    score_breakdown: dict[str, float] | None = None  # 各维度分数明细
    relevance_score: float = 0.0  # 独立查询相关度，不含重要性和新鲜度


class HybridRetriever:
    """
    混合检索器

    结合BM25稀疏检索和向量密集检索,通过RRF融合结果,
    并应用重要性和时间衰减加权策略。

    主要特性:
    1. 并行执行BM25和向量检索(使用asyncio.gather)
    2. 使用RRF算法融合两路结果
    3. 应用重要性加权和时间衰减
    4. 支持退化机制(某一路失败时使用另一路)
    """

    def __init__(
        self,
        bm25_retriever: BM25Retriever,
        vector_retriever: VectorRetriever,
        rrf_fusion: RRFFusion,
        config: dict[str, Any] | None = None,
    ):
        """初始化混合检索器

        Args:
            bm25_retriever: BM25检索器实例
            vector_retriever: 向量检索器实例(可降级)
            rrf_fusion: RRF融合器实例
            config: 配置字典
        """
        self.bm25_retriever = bm25_retriever
        self.vector_retriever = vector_retriever
        self.rrf_fusion = rrf_fusion
        self.config = config or {}

        self.decay_rate = self.config.get("decay_rate", 0.01)
        self.importance_weight = self.config.get("importance_weight", 1.0)
        self.fallback_enabled = self.config.get("fallback_enabled", True)

        # 加权求和各维度权重（可通过配置覆盖）
        self.score_alpha = self.config.get("score_alpha", 0.5)  # 检索相关性
        self.score_beta = self.config.get("score_beta", 0.25)  # 重要性
        self.score_gamma = self.config.get("score_gamma", 0.25)  # 时间新鲜度

        # MMR 多样性参数
        self.mmr_lambda = self.config.get("mmr_lambda", 0.7)

    async def _search_route(
        self, route_name: str, search_coro
    ) -> tuple[list, Exception | None]:
        """运行一路检索,将普通失败转换为路由错误"""
        try:
            return await search_coro, None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"{route_name}检索异常: {e}", exc_info=True)
            return [], e

    async def add_memory(
        self, content: str, metadata: dict[str, Any] | None = None
    ) -> int:
        """添加记录到两个索引"""
        metadata = metadata or {}

        if "importance" not in metadata:
            metadata["importance"] = 0.5
        if "create_time" not in metadata:
            metadata["create_time"] = time.time()
        if "last_access_time" not in metadata:
            metadata["last_access_time"] = time.time()
        if "chat_id" not in metadata:
            metadata["chat_id"] = None
        if "role" not in metadata:
            metadata["role"] = None

        # 先添加到向量库获取doc_id(若可用)
        if self.vector_retriever.available:
            try:
                doc_id = await self.vector_retriever.add_document(content, metadata)
            except Exception as e:
                logger.error(f"向量添加失败,降级为纯BM25: {e}")
                doc_id = None
        else:
            doc_id = None

        # 使用相同的doc_id添加到BM25索引
        if doc_id is None:
            # 通过BM25的自增ID获取doc_id(此时BM25同时负责存储)
            doc_id = await self._bm25_add_with_id(content, metadata)
        else:
            await self.bm25_retriever.add_document(doc_id, content, metadata)

        return doc_id

    async def _bm25_add_with_id(
        self, content: str, metadata: dict[str, Any]
    ) -> int:
        """纯BM25模式下,先写入documents表获取自增ID,再写入FTS索引"""
        import aiosqlite

        # 复用bm25_retriever的连接
        async with self.bm25_retriever._connect() as db:
            cursor = await db.execute(
                "INSERT INTO documents(text, metadata) VALUES (?, ?)",
                (content, json.dumps(metadata, ensure_ascii=False)),
            )
            doc_id = cursor.lastrowid
            await db.commit()

        await self.bm25_retriever.add_document(doc_id, content, metadata)
        return doc_id

    async def search(
        self,
        query: str,
        k: int = 10,
        chat_id: str | None = None,
        role: str | None = None,
    ) -> list[HybridResult]:
        """执行混合检索

        Args:
            query: 查询字符串
            k: 返回的结果数量
            chat_id: 聊天ID过滤(可选)
            role: 消息角色过滤(可选)

        Returns:
            List[HybridResult]: 混合检索结果,按最终分数降序排列
        """
        if not query or not query.strip():
            return []

        # 1. 并行执行两路检索
        (
            (bm25_results, bm25_error),
            (vector_results, vector_error),
        ) = await asyncio.gather(
            self._search_route(
                "BM25", self.bm25_retriever.search(query, k, chat_id, role)
            ),
            self._search_route(
                "向量", self.vector_retriever.search(query, k, chat_id, role)
            ),
        )

        # 2. 处理退化情况
        if bm25_error and vector_error:
            return []

        if bm25_error:
            if self.fallback_enabled and vector_results:
                return self._fallback_vector_only(vector_results, k)
            return []

        if vector_error:
            if self.fallback_enabled and bm25_results:
                return self._fallback_bm25_only(bm25_results, k)
            return []

        # 3. RRF融合
        rrf_bm25_results = [
            BM25Result(
                doc_id=r.doc_id, score=r.score, content=r.content, metadata=r.metadata
            )
            for r in bm25_results
        ]

        rrf_vector_results = [
            VectorResult(
                doc_id=r.doc_id, score=r.score, content=r.content, metadata=r.metadata
            )
            for r in vector_results
        ]

        fused_results = self.rrf_fusion.fuse(
            rrf_bm25_results, rrf_vector_results, top_k=k
        )

        if not fused_results:
            return []

        # 4. 应用加权(卸载CPU密集型操作到线程池)
        current_time = time.time()
        weighted_results = await asyncio.to_thread(
            self._apply_weighting, fused_results, current_time
        )

        # 5. MMR 去重
        if len(weighted_results) > 1:
            weighted_results = await asyncio.to_thread(self._apply_mmr, weighted_results, k)

        return weighted_results

    def _apply_weighting(
        self, fused_results: list[FusedResult], current_time: float
    ) -> list[HybridResult]:
        """应用重要性和时间衰减加权"""
        if not fused_results:
            return []

        max_rrf = max(r.rrf_score for r in fused_results)
        if max_rrf <= 0:
            max_rrf = 1.0

        hybrid_results = []

        for result in fused_results:
            metadata = result.metadata
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except (json.JSONDecodeError, TypeError):
                    metadata = {}
            elif metadata is None:
                metadata = {}
            elif not isinstance(metadata, dict):
                metadata = {}

            importance = clamp_float(metadata.get("importance"), default=0.5)

            create_time = safe_float(metadata.get("create_time"), current_time)
            last_access_time = safe_float(metadata.get("last_access_time"), 0.0)
            reference_time = max(create_time, last_access_time)
            days_old = max(0.0, (current_time - reference_time) / 86400)
            recency_weight = math.exp(-self.decay_rate * days_old)

            rrf_normalized = result.rrf_score / max_rrf

            final_score = (
                self.score_alpha * rrf_normalized
                + self.score_beta * importance
                + self.score_gamma * recency_weight
            )

            relevance_score = clamp_float(
                result.vector_score
                if result.vector_score is not None
                else result.bm25_score,
                default=0.0,
            )
            score_breakdown = {
                "rrf_normalized": round(rrf_normalized, 4),
                "importance": round(importance, 4),
                "recency_weight": round(recency_weight, 4),
                "days_old": round(days_old, 2),
                "relevance_score": round(relevance_score, 4),
                "final_score": round(final_score, 4),
            }

            hybrid_results.append(
                HybridResult(
                    doc_id=result.doc_id,
                    final_score=final_score,
                    rrf_score=result.rrf_score,
                    bm25_score=result.bm25_score,
                    vector_score=result.vector_score,
                    content=result.content,
                    metadata=metadata,
                    score_breakdown=score_breakdown,
                    relevance_score=relevance_score,
                )
            )

        hybrid_results.sort(key=lambda x: x.final_score, reverse=True)
        return hybrid_results

    def _apply_mmr(self, results: list[HybridResult], k: int) -> list[HybridResult]:
        """最大边际相关性(MMR)去重"""
        if len(results) <= k:
            return results

        def _token_set(text: str) -> set[str]:
            tokens = set(text.lower().split())
            return tokens if tokens else {"<empty>"}

        selected: list[HybridResult] = []
        candidates = list(results)

        while candidates and len(selected) < k:
            if not selected:
                selected.append(candidates.pop(0))
                continue

            best_idx = -1
            best_mmr = -1.0
            selected_tokens = [_token_set(s.content) for s in selected]

            for i, cand in enumerate(candidates):
                cand_tokens = _token_set(cand.content)
                max_sim = max(
                    len(cand_tokens & st) / max(len(cand_tokens | st), 1)
                    for st in selected_tokens
                )
                mmr_score = (
                    self.mmr_lambda * cand.final_score - (1 - self.mmr_lambda) * max_sim
                )
                if mmr_score > best_mmr:
                    best_mmr = mmr_score
                    best_idx = i

            if best_idx >= 0:
                selected.append(candidates.pop(best_idx))
            else:
                break

        return selected

    def _fallback_bm25_only(self, bm25_results: list, k: int) -> list[HybridResult]:
        """BM25退化:仅使用BM25结果"""
        fused_results = self.rrf_fusion._convert_bm25_only(bm25_results, k)
        current_time = time.time()
        return self._apply_weighting(fused_results, current_time)

    def _fallback_vector_only(self, vector_results: list, k: int) -> list[HybridResult]:
        """向量退化:仅使用向量结果"""
        fused_results = self.rrf_fusion._convert_vector_only(vector_results, k)
        current_time = time.time()
        return self._apply_weighting(fused_results, current_time)

    async def delete_memory(self, doc_id: int) -> bool:
        """从多个存储层中删除记录"""
        try:
            if self.vector_retriever.available:
                try:
                    vector_deleted = await self.vector_retriever.delete_document(doc_id)
                    if not vector_deleted:
                        logger.warning(f"[删除] 向量库删除失败 (doc_id={doc_id}),继续BM25")
                except Exception as e:
                    logger.error(f"[删除] 向量删除异常 (doc_id={doc_id}): {e}")

            bm25_deleted = await self.bm25_retriever.delete_document(doc_id)
            if not bm25_deleted:
                logger.warning(f"[删除] BM25索引删除失败 (doc_id={doc_id})")
                return False

            # 删除documents表记录
            try:
                async with self.bm25_retriever._connect() as db:
                    await db.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
                    await db.commit()
            except Exception as e:
                logger.warning(f"[删除] documents表删除失败 (doc_id={doc_id}): {e}")

            logger.info(f"[删除] 记录删除成功 (doc_id={doc_id})")
            return True
        except Exception as e:
            logger.error(f"[删除] 删除记录失败 (doc_id={doc_id}): {e}", exc_info=True)
            return False
