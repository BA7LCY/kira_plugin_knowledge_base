# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable

import numpy as np

from ....concurrency import finish_write
from ....ports import logger
from ....ports import KnowledgeBaseUploadError
from ....ports import EmbeddingProvider, RerankProvider

from ..base import BaseVecDB, Result
from .chunk_edit import ChunkEditor
from .document_storage import DocumentStorage
from .embedding_storage import EmbeddingStorage


class FaissVecDB(BaseVecDB):
    """A class to represent a vector database."""

    def __init__(
        self,
        doc_store_path: str,
        index_store_path: str,
        embedding_provider: EmbeddingProvider,
        rerank_provider: RerankProvider | None = None,
    ) -> None:
        self.doc_store_path = doc_store_path
        self.index_store_path = index_store_path
        self.embedding_provider = embedding_provider
        self.document_storage = DocumentStorage(doc_store_path)
        self.embedding_storage = EmbeddingStorage(
            embedding_provider.get_dim(),
            index_store_path,
        )
        self.embedding_provider = embedding_provider
        self.rerank_provider = rerank_provider
        self.chunk_editor = ChunkEditor(self.document_storage, self.embedding_storage)

    async def initialize(self, *, recover_pending: bool = True) -> None:
        await self.document_storage.initialize()
        await self.chunk_editor.recover(allow_pending=recover_pending)

    async def insert(
        self,
        content: str,
        metadata: dict | None = None,
        id: str | None = None,
    ) -> int:
        """插入一条文本和其对应向量，自动生成 ID 并保持一致性。"""
        self.chunk_editor.require_ready()
        metadata = metadata or {}
        str_id = id or str(uuid.uuid4())  # 使用 UUID 作为原始 ID

        value = await self.embedding_provider.get_embedding(content)
        with np.errstate(over="ignore", invalid="ignore"):
            vector = np.asarray(value, dtype=np.float32)
        if vector.shape != (self.embedding_storage.dimension,) or not np.isfinite(vector).all():
            raise ValueError("嵌入结果的维度或数值无效，未写入知识库。")

        # 使用 DocumentStorage 的方法插入文档
        int_id = await self.document_storage.insert_document(str_id, content, metadata)

        # 插入向量到 FAISS
        await self.embedding_storage.insert(vector, int_id)
        return int_id

    async def insert_batch(
        self,
        contents: list[str],
        metadatas: list[dict] | None = None,
        ids: list[str] | None = None,
        batch_size: int = 32,
        tasks_limit: int = 3,
        max_retries: int = 3,
        progress_callback=None,
        embedding_contents: list[str] | None = None,
    ) -> list[int]:
        """批量插入文本和其对应向量，自动生成 ID 并保持一致性。

        Args:
            progress_callback: 进度回调函数，接收参数 (current, total)
            embedding_contents: Optional enriched texts used only for embeddings.

        """
        self.chunk_editor.require_ready()
        metadatas = metadatas or [{} for _ in contents]
        ids = ids or [str(uuid.uuid4()) for _ in contents]
        if embedding_contents is None:
            embedding_contents = contents

        if not contents:
            logger.debug(
                "No contents provided for batch insert; skipping embedding generation."
            )
            return []

        content_count = len(contents)
        if len(metadatas) != content_count:
            raise KnowledgeBaseUploadError(
                stage="storage",
                user_message=(
                    f"存储失败：文本分块数量与元数据数量不一致（期望 {content_count}，"
                    f"实际 {len(metadatas)}）。"
                ),
                details={
                    "expected_contents": content_count,
                    "actual_metadatas": len(metadatas),
                },
            )
        if len(ids) != content_count:
            raise KnowledgeBaseUploadError(
                stage="storage",
                user_message=(
                    f"存储失败：文本分块数量与文档 ID 数量不一致（期望 {content_count}，"
                    f"实际 {len(ids)}）。"
                ),
                details={
                    "expected_contents": content_count,
                    "actual_ids": len(ids),
                },
            )
        if len(embedding_contents) != content_count:
            raise KnowledgeBaseUploadError(
                stage="storage",
                user_message=(
                    f"存储失败：文本分块数量与向量化文本数量不一致（期望 {content_count}，"
                    f"实际 {len(embedding_contents)}）。"
                ),
                details={
                    "expected_contents": content_count,
                    "actual_embedding_contents": len(embedding_contents),
                },
            )

        start = time.time()
        logger.debug(f"Generating embeddings for {len(contents)} contents...")
        vectors = await self.embedding_provider.get_embeddings_batch(
            embedding_contents,
            batch_size=batch_size,
            tasks_limit=tasks_limit,
            max_retries=max_retries,
            progress_callback=progress_callback,
        )
        end = time.time()
        logger.debug(
            f"Generated embeddings for {len(contents)} contents in {end - start:.2f} seconds.",
        )
        if len(vectors) != content_count:
            raise KnowledgeBaseUploadError(
                stage="embedding",
                user_message=(
                    "向量化失败：嵌入模型返回的向量数量与文本分块数量不一致"
                    f"（期望 {content_count}，实际 {len(vectors)}）。"
                    "这通常说明当前 Embedding 接口未完整返回批量结果，"
                    "或该服务不兼容当前批量请求格式。"
                ),
                details={
                    "expected_contents": content_count,
                    "actual_vectors": len(vectors),
                },
            )

        # Validate vector format/dimension before any local write so validation
        # failures never leave a half-written document store.
        try:
            with np.errstate(over="ignore", invalid="ignore"):
                vectors_array = np.asarray(vectors, dtype=np.float32)
        except (TypeError, ValueError, OverflowError) as exc:
            raise KnowledgeBaseUploadError(
                stage="embedding",
                user_message=(
                    "向量化失败：嵌入模型返回的向量格式不正确，"
                    "无法转换为统一的浮点向量矩阵。"
                ),
                details={"vector_count": len(vectors)},
            ) from exc
        if vectors_array.ndim != 2:
            raise KnowledgeBaseUploadError(
                stage="embedding",
                user_message=(
                    "向量化失败：嵌入模型返回的向量格式不正确，无法构造成二维向量矩阵。"
                ),
                details={"actual_ndim": int(vectors_array.ndim)},
            )
        if vectors_array.shape[1] != self.embedding_storage.dimension:
            raise KnowledgeBaseUploadError(
                stage="embedding",
                user_message=(
                    "向量化失败：返回向量维度与当前知识库索引维度不一致"
                    f"（期望 {self.embedding_storage.dimension}，"
                    f"实际 {vectors_array.shape[1]}）。"
                ),
                details={
                    "expected_dimension": self.embedding_storage.dimension,
                    "actual_dimension": int(vectors_array.shape[1]),
                },
            )

        if not np.isfinite(vectors_array).all():
            raise KnowledgeBaseUploadError(
                stage="embedding",
                user_message="向量化失败：嵌入结果包含非有限数值，未写入知识库。",
            )

        # DocumentStorage and FAISS cannot share a transaction. If FAISS
        # write fails after documents are committed, compensate by deleting.
        int_ids = await self.document_storage.insert_documents_batch(
            ids,
            contents,
            metadatas,
        )
        try:
            if len(int_ids) != content_count:
                raise KnowledgeBaseUploadError(
                    stage="storage",
                    user_message=(
                        f"存储失败：写入文档索引后返回的内部 ID 数量与文本分块数量不一致"
                        f"（期望 {content_count}，实际 {len(int_ids)}）。"
                    ),
                    details={
                        "expected_contents": content_count,
                        "actual_int_ids": len(int_ids),
                    },
                )
            await self.embedding_storage.insert_batch(vectors_array, int_ids)
        except Exception:
            await self._rollback_partial_insert(ids=ids, int_ids=int_ids)
            raise
        return int_ids

    async def retrieve(
        self,
        query: str,
        top_k: int | None = None,
        fetch_k: int = 20,
        rerank: bool = False,
        metadata_filters: dict | None = None,
        *,
        k: int | None = None,
    ) -> list[Result]:
        """搜索最相似的文档。

        Args:
            query (str): 查询文本
            top_k (int | None): 返回的最相似文档的数量；未指定时使用旧参数 k 或 5。
            fetch_k (int): 在根据 metadata 过滤前从 FAISS 中获取的数量
            rerank (bool): 是否使用重排序。这需要在实例化时提供 rerank_provider, 如果未提供并且 rerank 为 True, 不会抛出异常。
            metadata_filters (dict): 元数据过滤器
            k (int | None): 旧版参数名；与 top_k 只能指定一个。

        Returns:
            List[Result]: 查询结果

        """
        if top_k is None:
            top_k = k if k is not None else 5
        elif k is not None:
            raise TypeError("Specify only one of top_k and k")
        embedding = await self.embedding_provider.get_embedding(query)
        async with self.chunk_editor.lock:
            self.chunk_editor.require_ready()
            scores, indices = await self.embedding_storage.search(
                vector=embedding,
                k=fetch_k if metadata_filters else top_k,
            )
            if len(indices[0]) == 0 or indices[0][0] == -1:
                return []
            # normalize scores
            scores[0] = 1.0 - (scores[0] / 2.0)
            # NOTE: maybe the size is less than k.
            fetched_docs = await self.document_storage.get_documents(
                metadata_filters=metadata_filters or {},
                ids=indices[0],
                # The ids already bound the result set. Without this, the storage
                # default limit silently drops ranked candidates when fetch_k > 100.
                limit=None,
            )
        if not fetched_docs:
            return []
        result_docs: list[Result] = []

        idx_pos = {fetch_doc["id"]: idx for idx, fetch_doc in enumerate(fetched_docs)}
        for i, indice_idx in enumerate(indices[0]):
            pos = idx_pos.get(indice_idx)
            if pos is None:
                continue
            fetch_doc = fetched_docs[pos]
            score = scores[0][i]
            result_docs.append(Result(similarity=float(score), data=fetch_doc))

        top_k_results = result_docs[:top_k]

        if rerank and self.rerank_provider:
            documents = [doc.data["text"] for doc in top_k_results]
            reranked_results = await self.rerank_provider.rerank(query, documents)
            reranked_results = sorted(
                reranked_results,
                key=lambda x: x.relevance_score,
                reverse=True,
            )
            top_k_results = [
                top_k_results[reranked_result.index]
                for reranked_result in reranked_results
            ]

        return top_k_results

    async def _rollback_partial_insert(
        self,
        ids: list[str],
        int_ids: list[int],
    ) -> None:
        """Best-effort cleanup after a partial ``insert_batch`` write.

        DocumentStorage commits independently from FAISS. When FAISS insertion
        fails after documents are written — or after vectors were added in
        memory but not flushed — remove those rows/ids so the two stores do
        not diverge.

        Args:
            ids: Chunk UUID strings written to DocumentStorage.
            int_ids: Internal integer ids returned by DocumentStorage, also
                used as FAISS ids when any vectors may have been added.
        """
        if int_ids:
            try:
                await self.embedding_storage.delete(int_ids)
            except Exception as exc:
                logger.warning(
                    f"Failed to roll back FAISS vectors for partial insert: {exc}",
                )

        for doc_id in ids:
            try:
                await self.document_storage.delete_document_by_doc_id(doc_id)
            except Exception as exc:
                logger.warning(
                    f"Failed to roll back document storage entry {doc_id}: {exc}",
                )

    async def _commit_removal(
        self, remove: Callable[[Callable[[list[int]], None]], Awaitable[bool | None]],
    ) -> bool:
        import faiss

        self.chunk_editor.require_ready()
        store = self.embedding_storage
        original = store.index
        candidate = None
        removed_ids: list[int] = []
        removed = False

        def publish(ids: list[int]) -> None:
            nonlocal candidate, removed_ids
            if not ids:
                return
            updated = faiss.clone_index(original)
            if not updated.remove_ids(np.asarray(ids, dtype=np.int64)):
                return
            if store.path:
                store._write_index(updated, store.path)
            candidate = updated
            removed_ids = ids

        # 会话退出报错不表示 SQLite 已回滚；只有独立读回才能决定是否撤回向量。
        try:
            removed = bool(await remove(publish))
        except BaseException as failure:
            if candidate is None:
                raise
            try:
                remaining = await self.document_storage.count_document_ids(removed_ids)
                if remaining == 0:
                    store.index = candidate
                elif remaining == len(removed_ids):
                    if store.path:
                        store._write_index(original, store.path)
                else:
                    raise ValueError("正文删除结果不完整。")
            except asyncio.CancelledError:
                # 回读子任务自身被取消，不能继续使用本编辑器写入。
                self.chunk_editor.mark_inconsistent()
                raise
            except Exception as error:
                self.chunk_editor.mark_inconsistent()
                logger.error(f"无法核实删除后的存储状态（{type(error).__name__}）。")
                raise OSError("无法确认删除后的正文与索引一致，请检查或重建索引。") from None
            if remaining == 0 and isinstance(failure, Exception):
                logger.warning(f"删除已提交，事务清理出现错误（{type(failure).__name__}）。")
                return True
            raise
        if candidate is not None:
            store.index = candidate
        return removed

    async def delete(self, doc_id: str) -> bool:
        """删除一条文本块和活动向量。

        Returns:
            bool: 删除成功返回 True；文档不存在返回 False。
        """
        async with self.chunk_editor.lock:
            return await finish_write(self._commit_removal(
                lambda publish: self.document_storage.delete_document_by_doc_id(doc_id, publish=publish),
            ))

    async def close(self) -> None:
        await self.document_storage.close()

    async def count_documents(
        self,
        metadata_filter: dict | None = None,
        text_search: str | None = None,
    ) -> int:
        """计算文档数量

        Args:
            metadata_filter (dict | None): 元数据过滤器
            text_search (str | None): 可选的正文关键词过滤。

        """
        count = await self.document_storage.count_documents(
            metadata_filters=metadata_filter or {},
            text_search=text_search,
        )
        return count

    async def delete_documents(self, metadata_filters: dict) -> None:
        """根据元数据过滤器删除文档"""
        async with self.chunk_editor.lock:
            await finish_write(self._commit_removal(
                lambda publish: self.document_storage.delete_documents(metadata_filters, publish=publish),
            ))
