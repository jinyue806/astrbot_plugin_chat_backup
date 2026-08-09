"""
RRF融合器 - Reciprocal Rank Fusion
实现纯Python的结果融合算法,用于合并BM25和向量检索结果

移植自 astrbot_plugin_livingmemory (core/retrieval/rrf_fusion.py)
"""

from dataclasses import dataclass
from typing import Any


@dataclass
class BM25Result:
    """BM25检索结果"""

    doc_id: int
    score: float
    content: str
    metadata: dict[str, Any]


@dataclass
class VectorResult:
    """向量检索结果"""

    doc_id: int
    score: float
    content: str
    metadata: dict[str, Any]


@dataclass
class FusedResult:
    """融合后的检索结果"""

    doc_id: int
    rrf_score: float  # RRF融合分数
    bm25_score: float | None  # 原始BM25分数
    vector_score: float | None  # 原始向量分数
    content: str
    metadata: dict[str, Any]


class RRFFusion:
    """
    RRF结果融合器

    使用Reciprocal Rank Fusion算法融合多路检索结果
    RRF公式: score(d) = Σ 1/(k + rank_i(d))

    参考文献:
    Cormack, G. V., Clarke, C. L., & Buettcher, S. (2009).
    Reciprocal rank fusion outperforms condorcet and individual rank learning methods.
    """

    def __init__(self, k: int = 60):
        """初始化RRF融合器

        Args:
            k: RRF参数,控制排名衰减速度(默认60,论文推荐值)
        """
        self.k = k

    def fuse(
        self,
        bm25_results: list[BM25Result],
        vector_results: list[VectorResult],
        top_k: int,
    ) -> list[FusedResult]:
        """融合两路检索结果"""
        if not bm25_results and not vector_results:
            return []

        if not bm25_results:
            return self._convert_vector_only(vector_results, top_k)
        if not vector_results:
            return self._convert_bm25_only(bm25_results, top_k)

        all_doc_ids = set()
        for result in bm25_results:
            all_doc_ids.add(result.doc_id)
        for result in vector_results:
            all_doc_ids.add(result.doc_id)

        bm25_rank_map = {
            result.doc_id: rank for rank, result in enumerate(bm25_results)
        }
        vector_rank_map = {
            result.doc_id: rank for rank, result in enumerate(vector_results)
        }

        doc_content_map = {}
        doc_metadata_map = {}
        bm25_score_map = {}
        vector_score_map = {}

        for result in bm25_results:
            doc_content_map[result.doc_id] = result.content
            doc_metadata_map[result.doc_id] = result.metadata
            bm25_score_map[result.doc_id] = result.score

        for result in vector_results:
            if result.doc_id not in doc_content_map:
                doc_content_map[result.doc_id] = result.content
                doc_metadata_map[result.doc_id] = result.metadata
            vector_score_map[result.doc_id] = result.score

        fused_scores = {}
        for doc_id in all_doc_ids:
            rrf_score = 0.0

            if doc_id in bm25_rank_map:
                rank = bm25_rank_map[doc_id]
                rrf_score += 1.0 / (self.k + rank + 1)

            if doc_id in vector_rank_map:
                rank = vector_rank_map[doc_id]
                rrf_score += 1.0 / (self.k + rank + 1)

            fused_scores[doc_id] = rrf_score

        sorted_doc_ids = sorted(
            all_doc_ids, key=lambda doc_id: fused_scores[doc_id], reverse=True
        )

        fused_results = []
        for doc_id in sorted_doc_ids[:top_k]:
            fused_results.append(
                FusedResult(
                    doc_id=doc_id,
                    rrf_score=fused_scores[doc_id],
                    bm25_score=bm25_score_map.get(doc_id),
                    vector_score=vector_score_map.get(doc_id),
                    content=doc_content_map[doc_id],
                    metadata=doc_metadata_map[doc_id],
                )
            )

        return fused_results

    def _convert_bm25_only(
        self, bm25_results: list[BM25Result], top_k: int
    ) -> list[FusedResult]:
        """仅有BM25结果时的转换"""
        return [
            FusedResult(
                doc_id=result.doc_id,
                rrf_score=1.0 / (self.k + rank + 1),
                bm25_score=result.score,
                vector_score=None,
                content=result.content,
                metadata=result.metadata,
            )
            for rank, result in enumerate(bm25_results[:top_k])
        ]

    def _convert_vector_only(
        self, vector_results: list[VectorResult], top_k: int
    ) -> list[FusedResult]:
        """仅有向量结果时的转换"""
        return [
            FusedResult(
                doc_id=result.doc_id,
                rrf_score=1.0 / (self.k + rank + 1),
                bm25_score=None,
                vector_score=result.score,
                content=result.content,
                metadata=result.metadata,
            )
            for rank, result in enumerate(vector_results[:top_k])
        ]
