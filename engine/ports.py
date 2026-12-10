# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 注入模型与日志。
import asyncio
import logging
from typing import Protocol, runtime_checkable
logger = logging.getLogger(__name__)

class KnowledgeBaseUploadError(Exception):
    """Raised when knowledge base upload fails with a user-facing message."""

    def __init__(
        self,
        *,
        stage: str,
        user_message: str,
        details: dict | None = None,
    ) -> None:
        super().__init__(user_message)
        self.stage = stage
        self.user_message = user_message
        self.details = details or {}

    def __str__(self) -> str:
        return self.user_message

class EmbeddingProvider:
    async def get_embedding(self, text):
        return (await self.get_embeddings([text]))[0]

    def get_dim(self) -> int:
        raise NotImplementedError

    async def get_embeddings(self, texts):
        raise NotImplementedError

    async def get_embeddings_batch(
        self,
        texts: list[str],
        batch_size: int = 16,
        tasks_limit: int = 3,
        max_retries: int = 3,
        progress_callback=None,
    ) -> list[list[float]]:
        """批量获取文本的向量，分批处理以节省内存

        Args:
            texts: 文本列表
            batch_size: 每批处理的文本数量
            tasks_limit: 并发任务数量限制
            max_retries: 失败时的最大重试次数
            progress_callback: 进度回调函数，接收参数 (current, total)

        Returns:
            向量列表

        """
        semaphore = asyncio.Semaphore(tasks_limit)
        batch_results: dict[int, list[list[float]]] = {}
        failed_batches: list[tuple[int, list[str]]] = []
        completed_count = 0
        total_count = len(texts)

        async def process_batch(batch_idx: int, batch_texts: list[str]) -> None:
            nonlocal completed_count
            async with semaphore:
                for attempt in range(max_retries):
                    try:
                        batch_embeddings = await self.get_embeddings(batch_texts)
                        batch_results[batch_idx] = batch_embeddings
                        completed_count += len(batch_texts)
                        if progress_callback:
                            await progress_callback(completed_count, total_count)
                        return
                    except Exception as e:
                        if attempt == max_retries - 1:
                            # 最后一次重试失败，记录失败的批次
                            failed_batches.append((batch_idx, batch_texts))
                            raise Exception(
                                f"批次 {batch_idx} 处理失败，已重试 {max_retries} 次: {e!s}",
                            )
                        # 等待一段时间后重试，使用指数退避
                        await asyncio.sleep(2**attempt)

        tasks = []
        for i in range(0, len(texts), batch_size):
            batch_texts = texts[i : i + batch_size]
            batch_idx = i // batch_size
            tasks.append(process_batch(batch_idx, batch_texts))

        # 收集所有任务的结果，包括失败的任务
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 检查是否有失败的任务
        errors = [r for r in results if isinstance(r, Exception)]
        if errors:
            error_msg = (
                f"有 {len(errors)} 个批次处理失败: {'; '.join(str(e) for e in errors)}"
            )
            raise Exception(error_msg)

        all_embeddings: list[list[float]] = []
        for batch_idx in range(len(tasks)):
            all_embeddings.extend(batch_results[batch_idx])
        return all_embeddings



@runtime_checkable
class RerankProvider(Protocol):
    async def rerank(self, query, documents, top_n=None): ...

@runtime_checkable
class Provider(Protocol):
    async def text_chat(self, prompt, system_prompt, **kwargs): ...

class ProviderManager(Protocol):
    async def get_provider_by_id(self, ref: str): ...
    def next_tavily_key(self) -> str | None: ...

def translate(key: str, locale=None, **item) -> str:
    # 固定上游 astrbot/core/i18n.py 的知识库模板，不添加额外回答指令。
    if locale == 'en-US':
        if key == 'kb_context_header':
            return "Here is the relevant knowledge base content. Please refer to this information when answering the user's question:\n"
        return "[Knowledge {index}]\nSource: {kb_name} / {doc_name}\nContent: {content}\nRelevance: {score:.2f}\n".format(**item)
    if key == 'kb_context_header':
        return "以下是相关的知识库内容,请参考这些信息回答用户的问题:\n"
    return "【知识 {index}】\n来源: {kb_name} / {doc_name}\n内容: {content}\n相关度: {score:.2f}\n".format(**item)
