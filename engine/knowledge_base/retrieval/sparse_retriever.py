# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
"""稀疏检索器

使用 BM25 算法进行基于关键词的文档检索
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, replace
import json
import os
import unicodedata
from sys import getsizeof
from typing import TYPE_CHECKING

from ..kb_db_sqlite import KBSQLiteDatabase
from .tokenizer import (
    load_stopwords,
    tokenize_text,
)

if TYPE_CHECKING:
    from rank_bm25 import BM25Okapi

    from ...db.vec_db.faiss_impl import FaissVecDB
    from ...db.vec_db.faiss_impl.document_storage import DocumentStorage


_BM25_CACHE_GROUPS = 2
_BM25_CACHE_BYTES = 64 * 1024 * 1024
_BM25Key = tuple[tuple[str, tuple[object, int]], ...]


def _bm25_token(token: str) -> str:
    """Fold case and Latin accents like the FTS5 unicode61 index."""
    if token.isascii():
        return token.lower()
    return "".join(
        unicodedata.normalize("NFD", char)[0]
        if unicodedata.name(char, "").startswith("LATIN ")
        else char
        for char in token
    ).lower()


@dataclass
class SparseResult:
    """稀疏检索结果"""

    chunk_index: int
    chunk_id: str
    doc_id: str
    kb_id: str
    content: str
    score: float
    rank: int | None = None


@dataclass(frozen=True, slots=True)
class _BM25Corpus:
    chunks: tuple[SparseResult, ...]
    index: BM25Okapi | None
    weight: int
    token_sets: tuple[frozenset[str], ...]


class SparseRetriever:
    """BM25 稀疏检索器

    职责:
    - 基于关键词的文档检索
    - 使用 BM25 算法计算相关度
    """

    def __init__(self, kb_db: KBSQLiteDatabase) -> None:
        """初始化稀疏检索器

        Args:
            kb_db: 知识库数据库实例

        """
        self.kb_db = kb_db
        self._bm25_cache: OrderedDict[_BM25Key, _BM25Corpus] = OrderedDict()
        self._bm25_load = asyncio.Lock()

        self.hit_stopwords = load_stopwords(
            os.path.join(os.path.dirname(__file__), "hit_stopwords.txt"),
        )

    async def retrieve(
        self,
        query: str,
        kb_ids: list[str],
        kb_options: dict,
    ) -> list[SparseResult]:
        """执行稀疏检索

        Args:
            query: 查询文本
            kb_ids: 知识库 ID 列表
            kb_options: 每个知识库的检索选项

        Returns:
            List[SparseResult]: 检索结果列表

        """
        fts_results = []
        fallback_kb_ids = []
        query_tokens = tokenize_text(query, self.hit_stopwords)
        for kb_id in kb_ids:
            vec_db: FaissVecDB | None = kb_options.get(kb_id, {}).get("vec_db")
            if not vec_db:
                continue
            top_k_sparse = kb_options.get(kb_id, {}).get("top_k_sparse", 50)
            result = await vec_db.document_storage.search_sparse(
                query_tokens=query_tokens,
                limit=top_k_sparse,
            )
            if result is None:
                fallback_kb_ids.append(kb_id)
                continue

            # BM25 scores from independent FTS5 indexes are not comparable.
            # Preserve each index's local rank for the later RRF stage.
            for rank, doc in enumerate(result, start=1):
                chunk_md = json.loads(doc["metadata"])
                fts_results.append(
                    SparseResult(
                        chunk_id=doc["doc_id"],
                        chunk_index=chunk_md["chunk_index"],
                        doc_id=chunk_md["kb_doc_id"],
                        kb_id=kb_id,
                        content=doc["text"],
                        score=-float(doc["score"]),
                        rank=rank,
                    ),
                )

        fallback_results = []
        if fallback_kb_ids:
            fallback_results = await self._retrieve_with_bm25(
                query=query,
                kb_ids=fallback_kb_ids,
                kb_options=kb_options,
                query_tokens=query_tokens,
            )
        results = fts_results + fallback_results
        results.sort(key=lambda x: x.score, reverse=True)
        return results

    @staticmethod
    def _corpus_key(sources: list[tuple[str, DocumentStorage]]) -> _BM25Key | None:
        key = []
        for kb_id, storage in sources:
            version = getattr(storage, "bm25_cache_key", None)
            if version is None:
                return None
            key.append((kb_id, version))
        return tuple(key)

    def _build_corpus(self, rows: list[tuple[str, dict]]) -> _BM25Corpus:
        if not rows:
            return _BM25Corpus((), None, 0, ())

        from rank_bm25 import BM25Okapi

        chunks = []
        tokenized_corpus = []
        for kb_id, doc in rows:
            chunk_md = json.loads(doc["metadata"])
            chunks.append(SparseResult(
                chunk_id=doc["doc_id"], chunk_index=chunk_md["chunk_index"],
                doc_id=chunk_md["kb_doc_id"], kb_id=kb_id, content=doc["text"], score=0.0,
            ))
            tokenized_corpus.append([
                _bm25_token(token)
                for token in tokenize_text(doc["text"], self.hit_stopwords)
            ])
        if not any(tokenized_corpus):
            # 全是标点或停用词时没有词表，不让 BM25 除以零。
            return _BM25Corpus((), None, 0, ())

        index = BM25Okapi(tokenized_corpus)
        token_sets = tuple(frozenset(tokens) for tokens in tokenized_corpus)
        # 按正文、标识、词典及词频的估计保留大小限容，不按文档数量猜内存。
        weight = sum(512 + sum(map(getsizeof, (c.content, c.chunk_id, c.doc_id))) for c in chunks)
        weight += sum(getsizeof(freq) + sum(map(getsizeof, freq)) for freq in index.doc_freqs)
        weight += getsizeof(index.idf) + sum(map(getsizeof, index.idf.values()))
        weight += sum(getsizeof(tokens) + sum(map(getsizeof, tokens)) for tokens in token_sets)
        return _BM25Corpus(tuple(chunks), index, weight, token_sets)

    async def _retrieve_with_bm25(
        self,
        query: str,
        kb_ids: list[str],
        kb_options: dict,
        query_tokens: list[str] | None = None,
    ) -> list[SparseResult]:
        if query_tokens is None:
            query_tokens = tokenize_text(query, self.hit_stopwords)
        if not query_tokens:
            return []
        query_tokens = [_bm25_token(token) for token in query_tokens]
        query_terms = set(query_tokens)

        sources = []
        top_k_sparse = 0
        for kb_id in kb_ids:
            options = kb_options.get(kb_id, {})
            vec_db: FaissVecDB | None = options.get("vec_db")
            if not vec_db:
                continue
            sources.append((kb_id, vec_db.document_storage))
            top_k_sparse += options.get("top_k_sparse", 50)
        if not sources:
            return []

        # 同一有序库组合合并为一个语料；不同组合不能共用 IDF 或并列顺序。
        async with self._bm25_load:
            key = self._corpus_key(sources)
            corpus = self._bm25_cache.get(key) if key is not None else None
            if corpus is not None:
                self._bm25_cache.move_to_end(key)
            else:
                rows = []
                for kb_id, storage in sources:
                    docs = await storage.get_documents(metadata_filters={}, limit=None, offset=None)
                    rows.extend((kb_id, doc) for doc in docs)
                corpus = await asyncio.to_thread(self._build_corpus, rows)
                # 读取期间发生的写入（含回滚）使此次快照不能进入缓存。
                if key is not None and key == self._corpus_key(sources) and corpus.weight <= _BM25_CACHE_BYTES:
                    while self._bm25_cache and (
                        len(self._bm25_cache) >= _BM25_CACHE_GROUPS
                        or sum(item.weight for item in self._bm25_cache.values()) + corpus.weight > _BM25_CACHE_BYTES
                    ):
                        self._bm25_cache.popitem(last=False)
                    self._bm25_cache[key] = corpus

        if corpus.index is None:
            return []
        matching_indices = [
            i for i, tokens in enumerate(corpus.token_sets)
            if not query_terms.isdisjoint(tokens)
        ]
        if not matching_indices:
            return []
        scores = corpus.index.get_batch_scores(query_tokens, matching_indices)
        order = sorted(
            range(len(matching_indices)),
            key=lambda i: float(scores[i]),
            reverse=True,
        )
        return [
            replace(
                corpus.chunks[matching_indices[i]],
                score=float(scores[i]),
                rank=rank,
            )
            for rank, i in enumerate(order[:top_k_sparse], start=1)
        ]
