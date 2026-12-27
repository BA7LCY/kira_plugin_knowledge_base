# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 适配独立插件的请求、目录与生命周期。
from __future__ import annotations

import asyncio
import os
import shutil
import traceback
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from ..engine.knowledge_base.import_budget import (
    ImportBusyError, ImportLimitError, MAX_CHUNKS, MAX_CHUNK_BYTES, MAX_IMPORT_DOCUMENTS,
    MAX_IMPORT_JOBS, MAX_TERMINAL_TASKS, MAX_UPLOAD_BYTES, TERMINAL_TASK_SECONDS, utf8_size,
)
from ..engine.ports import (
    EmbeddingProvider,
    KnowledgeBaseUploadError,
    RerankProvider,
    logger,
)
from ..engine.knowledge_base.parsers.url_parser import URLImportError, normalize_public_url
from .upload import UploadTooLargeError
from .visualization import generate_tsne_visualization


class KnowledgeBaseServiceError(Exception):
    pass


def _directory_size(root: Path) -> int | None:
    """统计目录内文件总字节，跳过符号链接；无法完整统计时返回 None。"""
    total = 0
    pending = [root]
    try:
        while pending:
            current = pending.pop()
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    is_junction = getattr(entry, "is_junction", None)
                    if is_junction is not None and is_junction():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    else:
                        total += entry.stat(follow_symlinks=False).st_size
    except OSError:
        return None
    return total


def _requires_import_slot(method):
    @wraps(method)
    async def call(self, *args, **kwargs):
        with self.import_slot():
            return await method(self, *args, **kwargs)
    return call


class KnowledgeBaseService:
    def __init__(
        self,
        manager,
        staging_root: Path,
        *,
        log_upload_summary: Callable[[str], None] = logger.info,
    ) -> None:
        self.manager = manager
        self.staging_root = staging_root
        self._log_upload_summary = log_upload_summary
        self.running: set[asyncio.Task] = set()
        self._incoming: dict[asyncio.Task, asyncio.Task | None] = {}
        self._finished_at: dict[str, float] = {}
        self._closing = False
        self.upload_progress: dict[str, dict[str, Any]] = {}
        self.upload_tasks: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _payload(data: object) -> dict[str, Any]:
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _canonical_kb_payload(data: object) -> dict[str, Any]:
        """Normalize knowledge base create/update payloads.

        保留历史字段 name 到 kb_name 的映射。
        """
        raw = KnowledgeBaseService._payload(data)
        if "name" in raw:
            raw = {**raw, "kb_name": raw["name"]}
        return raw

    def get_kb_manager(self):
        return self.manager

    def stop_accepting(self):
        self._closing = True

    def _require_accepting(self):
        if self._closing:
            raise KnowledgeBaseServiceError("知识库插件正在停止，未接纳新任务。")

    @contextmanager
    def import_slot(self):
        """读取或暂存前先占位；返回任务号才算正式接纳。"""
        self._require_accepting()
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError("导入必须在异步任务中执行。")
        if owner in self._incoming:
            yield
            return
        # 交接后同一名额不能重复计数；若后台先结束，仍等前台关闭表单。
        occupied = len(self.running) + sum(job not in self.running for job in self._incoming.values())
        if occupied >= MAX_IMPORT_JOBS:
            raise ImportBusyError(f"已有 {MAX_IMPORT_JOBS} 个知识库导入在途，请稍后再试。")
        self._incoming[owner] = None
        try:
            yield
        finally:
            del self._incoming[owner]

    def spawn(self, task_id, coro, *, staging_dir=None):
        try:
            self._require_accepting()
            owner = asyncio.current_task()
            if owner not in self._incoming or self._incoming[owner] is not None:
                raise RuntimeError("导入任务缺少可交接的名额。")
            self.init_task(task_id)
            task = asyncio.create_task(coro)
        except BaseException:
            coro.close()
            self.upload_tasks.pop(task_id, None)
            raise
        self.running.add(task)
        self._incoming[owner] = task
        task.add_done_callback(lambda done: self._finish_job(task_id, done, staging_dir))

    def _finish_job(self, task_id, task, staging_dir):
        try:
            cancelled = task.cancelled()
            if cancelled and staging_dir is not None:
                # 协程可能未进入就取消，不能只依赖后台 finally。
                self._cleanup_staging_dir(staging_dir)
            error = None if cancelled else task.exception()
            info = self.upload_tasks.get(task_id)
            if info is not None and info["status"] in ("pending", "processing"):
                message = "导入任务已取消。" if cancelled else "导入任务未完成，请查看日志。"
                self.set_task_result(task_id, "failed", error=message)
            if error is not None:
                logger.error(f"知识库导入任务 {task_id[:8]} 异常退出（{type(error).__name__}）。")
        finally:
            self.running.discard(task)

    def _prune_finished_tasks(self):
        now = monotonic()
        while self._finished_at:
            task_id = next(iter(self._finished_at))
            if len(self._finished_at) <= MAX_TERMINAL_TASKS and now - self._finished_at[task_id] < TERMINAL_TASK_SECONDS:
                break
            del self._finished_at[task_id]
            self.upload_tasks.pop(task_id, None)

    async def wait_for_idle(self):
        # 等当前一批任务，不改变接纳状态；用于验证任务终态。
        await asyncio.shield(asyncio.gather(*list(self.running), return_exceptions=True))

    async def close(self):
        self.stop_accepting()
        # 停止接纳后，已开始的索引写入仍应完成。
        await self.wait_for_idle()

    def init_task(self, task_id: str, status: str = "pending") -> None:
        self.upload_tasks[task_id] = {
            "status": status,
            "result": None,
            "error": None,
        }

    def set_task_result(
        self,
        task_id: str,
        status: str,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        self.upload_tasks[task_id] = {
            "status": status,
            "result": result,
            "error": error,
        }
        self.upload_progress.pop(task_id, None)
        self._finished_at.setdefault(task_id, monotonic())
        self._prune_finished_tasks()

    def update_progress(
        self,
        task_id: str,
        *,
        status: str | None = None,
        file_index: int | None = None,
        file_name: str | None = None,
        stage: str | None = None,
        current: int | None = None,
        total: int | None = None,
    ) -> None:
        if task_id not in self.upload_progress:
            return
        progress = self.upload_progress[task_id]
        if status is not None:
            progress["status"] = status
        if file_index is not None:
            progress["file_index"] = file_index
        if file_name is not None:
            progress["file_name"] = file_name
        if stage is not None:
            progress["stage"] = stage
        if current is not None:
            progress["current"] = current
        if total is not None:
            progress["total"] = total

    def make_progress_callback(self, task_id: str, file_idx: int, file_name: str):
        async def _callback(stage: str, current: int, total: int) -> None:
            self.update_progress(
                task_id,
                status="processing",
                file_index=file_idx,
                file_name=file_name,
                stage=stage,
                current=current,
                total=total,
            )

        return _callback

    @staticmethod
    def format_failed_doc_error(file_name: str, error: Exception) -> str:
        message = str(error).strip() or "上传失败：发生未知错误。"
        if message.startswith(file_name):
            return message
        return f"{file_name}: {message}"

    @staticmethod
    def _cleanup_staging_dir(staging_dir: Path) -> None:
        """Remove a knowledge base upload staging directory.

        Args:
            staging_dir: Task-specific system temporary directory to remove.
        """
        try:
            shutil.rmtree(staging_dir)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(f"Failed to clean upload staging directory: {exc}")

    async def background_upload_task(
        self,
        task_id: str,
        kb_helper,
        files_to_upload: list[dict[str, Any]],
        staging_dir: Path,
        chunk_size: int,
        chunk_overlap: int,
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
    ) -> None:
        """Process staged knowledge base files one at a time.

        Args:
            task_id: Identifier used to report upload progress and results.
            kb_helper: Knowledge base helper that parses and stores documents.
            files_to_upload: Metadata and temporary paths for staged files.
            staging_dir: Task-specific system temporary directory.
            chunk_size: Maximum size of each generated document chunk.
            chunk_overlap: Number of overlapping characters between chunks.
            batch_size: Number of chunks sent in each embedding batch.
            tasks_limit: Maximum number of concurrent embedding tasks.
            max_retries: Maximum retries for embedding operations.
        """
        started_at = monotonic()
        try:
            self.init_task(task_id, status="processing")
            self.upload_progress[task_id] = {
                "status": "processing",
                "file_index": 0,
                "file_total": len(files_to_upload),
                "stage": "waiting",
                "current": 0,
                "total": 100,
            }

            uploaded_docs = []
            failed_docs = []

            for file_idx, file_info in enumerate(files_to_upload):
                temp_file_path = Path(file_info["temp_file_path"])
                try:
                    self.update_progress(
                        task_id,
                        status="processing",
                        file_index=file_idx,
                        file_name=file_info["file_name"],
                        stage="parsing",
                        current=0,
                        total=100,
                    )
                    progress_callback = self.make_progress_callback(
                        task_id, file_idx, file_info["file_name"]
                    )
                    doc = await kb_helper.upload_document(
                        file_name=file_info["file_name"],
                        file_content=temp_file_path,
                        file_type=file_info["file_type"],
                        chunk_size=chunk_size,
                        chunk_overlap=chunk_overlap,
                        batch_size=batch_size,
                        tasks_limit=tasks_limit,
                        max_retries=max_retries,
                        progress_callback=progress_callback,
                    )
                    uploaded_docs.append(doc.model_dump())
                except Exception as exc:
                    logger.error(f"上传文档 {file_info['file_name']} 失败: {exc}")
                    failed = {
                        "file_name": file_info["file_name"],
                        "error": self.format_failed_doc_error(file_info["file_name"], exc),
                    }
                    if isinstance(exc, ImportLimitError):
                        failed["code"] = "import_limit"
                    failed_docs.append(failed)
                finally:
                    temp_file_path.unlink(missing_ok=True)

            self.set_task_result(
                task_id,
                "completed",
                result={
                    "task_id": task_id,
                    "uploaded": uploaded_docs,
                    "failed": failed_docs,
                    "total": len(files_to_upload),
                    "success_count": len(uploaded_docs),
                    "failed_count": len(failed_docs),
                },
            )
        except Exception as exc:
            logger.error(f"后台上传任务 {task_id} 失败: {exc}")
            logger.error(traceback.format_exc())
            self.set_task_result(task_id, "failed", error=str(exc))
        else:
            self._log_upload_summary(
                f"[知识库] 上传结束 | 任务 {task_id[:8]} | "
                f"成功 {len(uploaded_docs)}/{len(files_to_upload)} | "
                f"耗时 {monotonic() - started_at:.1f}s"
            )
        finally:
            self._cleanup_staging_dir(staging_dir)

    async def background_import_task(
        self,
        task_id: str,
        kb_helper,
        documents: list[dict[str, Any]],
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
    ) -> None:
        try:
            self.init_task(task_id, status="processing")
            self.upload_progress[task_id] = {
                "status": "processing",
                "file_index": 0,
                "file_total": len(documents),
                "stage": "waiting",
                "current": 0,
                "total": 100,
            }

            uploaded_docs = []
            failed_docs = []

            for file_idx, doc_info in enumerate(documents):
                file_name = doc_info.get("file_name", f"imported_doc_{file_idx}")
                chunks = doc_info.get("chunks", [])

                try:
                    self.update_progress(
                        task_id,
                        status="processing",
                        file_index=file_idx,
                        file_name=file_name,
                        stage="importing",
                        current=0,
                        total=100,
                    )
                    progress_callback = self.make_progress_callback(
                        task_id, file_idx, file_name
                    )
                    doc = await kb_helper.upload_document(
                        file_name=file_name,
                        file_content=None,
                        file_type=doc_info.get("file_type")
                        or (
                            file_name.rsplit(".", 1)[-1].lower()
                            if "." in file_name
                            else "txt"
                        ),
                        batch_size=batch_size,
                        tasks_limit=tasks_limit,
                        max_retries=max_retries,
                        progress_callback=progress_callback,
                        pre_chunked_text=chunks,
                    )
                    uploaded_docs.append(doc.model_dump())
                except Exception as exc:
                    logger.error(f"导入文档 {file_name} 失败: {exc}")
                    failed_docs.append(
                        {
                            "file_name": file_name,
                            "error": self.format_failed_doc_error(file_name, exc),
                        },
                    )

            self.set_task_result(
                task_id,
                "completed",
                result={
                    "task_id": task_id,
                    "uploaded": uploaded_docs,
                    "failed": failed_docs,
                    "total": len(documents),
                    "success_count": len(uploaded_docs),
                    "failed_count": len(failed_docs),
                },
            )
        except Exception as exc:
            logger.error(f"后台导入任务 {task_id} 失败: {exc}")
            logger.error(traceback.format_exc())
            self.set_task_result(task_id, "failed", error=str(exc))

    async def list_kbs(self, *, page: int, page_size: int) -> dict[str, Any]:
        kb_manager = self.get_kb_manager()
        kbs = await kb_manager.list_kbs()
        total = len(kbs)

        # Clamp page and page_size to at least 1 before calculating offsets/slices.
        page = max(page, 1)
        page_size = max(page_size, 1)
        start = (page - 1) * page_size
        end = start + page_size
        paged_kbs = kbs[start:end]

        kb_list = []
        for kb in paged_kbs:
            kb_dict = kb.model_dump()
            kb_helper = await kb_manager.get_kb(kb.kb_id)
            if kb_helper and kb_helper.init_error:
                kb_dict["init_error"] = kb_helper.init_error
            kb_dict["size_bytes"] = None
            if kb_helper is not None:
                kb_dict["size_bytes"] = await asyncio.to_thread(_directory_size, kb_helper.kb_dir)
            kb_list.append(kb_dict)

        return {"items": kb_list, "page": page, "page_size": page_size, "total": total}

    async def list_kbs_from_dashboard_query(self, *, page, page_size) -> dict[str, Any]:
        return await self.list_kbs(
            page=self._to_int(page, 1),
            page_size=self._to_int(page_size, 20),
        )

    async def create_kb(self, data: object) -> tuple[dict[str, Any], str]:
        kb_manager = self.get_kb_manager()
        payload = self._canonical_kb_payload(data)
        kb_name = payload.get("kb_name")
        if not isinstance(kb_name, str) or not kb_name.strip():
            raise KnowledgeBaseServiceError("知识库名称不能为空")

        embedding_provider_id = payload.get("embedding_provider_id")
        rerank_provider_id = payload.get("rerank_provider_id")

        if not embedding_provider_id:
            raise KnowledgeBaseServiceError("缺少参数 embedding_provider_id")
        try:
            provider = await kb_manager.provider_manager.get_provider_by_id(
                embedding_provider_id,
            )
            if isinstance(provider, EmbeddingProvider):
                vec = await provider.get_embedding("astrbot")
                if len(vec) != provider.get_dim():
                    raise ValueError("嵌入向量维度和配置不一致。")
        except Exception as exc:
            logger.warning(f"建库时嵌入模型验证失败：{type(exc).__name__}。")
            raise KnowledgeBaseServiceError(
                "测试嵌入模型失败，请检查 KiraAI 中所选模型的配置和连接。"
            ) from None
        if not isinstance(provider, EmbeddingProvider):
            raise KnowledgeBaseServiceError("嵌入模型不存在或类型错误。")

        if rerank_provider_id:
            try:
                rerank_provider = await kb_manager.provider_manager.get_provider_by_id(
                    rerank_provider_id,
                )
                if isinstance(rerank_provider, RerankProvider):
                    result = await rerank_provider.rerank(
                        query="astrbot",
                        documents=["astrbot knowledge base"],
                    )
                    if not result:
                        raise ValueError("重排序模型未返回结果。")
            except Exception as exc:
                logger.warning(f"建库时重排序模型验证失败：{type(exc).__name__}。")
                raise KnowledgeBaseServiceError(
                    "测试重排序模型失败，请检查 KiraAI 中所选模型的配置和连接。"
                ) from None
            if not isinstance(rerank_provider, RerankProvider):
                raise KnowledgeBaseServiceError("重排序模型不存在")

        kb_helper = await kb_manager.create_kb(
            kb_name=kb_name,
            description=payload.get("description"),
            emoji=payload.get("emoji"),
            embedding_provider_id=embedding_provider_id,
            rerank_provider_id=rerank_provider_id,
            chunk_size=payload.get("chunk_size"),
            chunk_overlap=payload.get("chunk_overlap"),
            top_k_dense=payload.get("top_k_dense"),
            top_k_sparse=payload.get("top_k_sparse"),
            top_m_final=payload.get("top_m_final"),
        )
        return kb_helper.kb.model_dump(), "创建知识库成功"

    async def get_kb(self, kb_id: str | None) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        return kb_helper.kb.model_dump()

    async def get_kb_from_dashboard_query(self, kb_id: str | None) -> dict[str, Any]:
        return await self.get_kb(kb_id)

    async def update_kb(self, data: object) -> tuple[dict[str, Any], str]:
        payload = self._canonical_kb_payload(data)
        kb_id = payload.get("kb_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")

        update_keys = [
            "kb_name",
            "description",
            "emoji",
            "embedding_provider_id",
            "rerank_provider_id",
            "chunk_size",
            "chunk_overlap",
            "top_k_dense",
            "top_k_sparse",
            "top_m_final",
        ]
        provided_updates = {key: payload[key] for key in update_keys if key in payload}
        if not provided_updates:
            raise KnowledgeBaseServiceError("至少需要提供一个更新字段")

        if "embedding_provider_id" in provided_updates and provided_updates["embedding_provider_id"] is None:
            raise KnowledgeBaseServiceError("更换嵌入模型请新建库并重新上传资料。")
        kb_helper = await self.get_kb_manager().update_kb(kb_id=kb_id, **provided_updates)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        return kb_helper.kb.model_dump(), "更新知识库成功"

    async def delete_kb(self, data: object) -> tuple[None, str]:
        payload = self._payload(data)
        kb_id = payload.get("kb_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        success = await self.get_kb_manager().delete_kb(kb_id)
        if not success:
            raise KnowledgeBaseServiceError("知识库不存在")
        return None, "删除知识库成功"

    async def get_kb_stats(self, kb_id: str | None) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        kb = kb_helper.kb
        return {
            "kb_id": kb.kb_id,
            "kb_name": kb.kb_name,
            "doc_count": kb.doc_count,
            "chunk_count": kb.chunk_count,
            "created_at": kb.created_at.isoformat(),
            "updated_at": kb.updated_at.isoformat(),
        }

    async def get_kb_stats_from_dashboard_query(
        self,
        kb_id: str | None,
    ) -> dict[str, Any]:
        return await self.get_kb_stats(kb_id)

    async def list_documents(
        self,
        *,
        kb_id: str | None,
        page: int,
        page_size: int,
        search: str | None = None,
    ) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")

        if search is not None:
            search = search.strip()
            if not search:
                search = None

        page = max(page, 1)
        page_size = max(page_size, 1)
        offset = (page - 1) * page_size
        doc_list = await kb_helper.list_documents(
            offset=offset,
            limit=page_size,
            search=search,
        )
        total = await kb_helper.count_documents(search=search)
        return {
            "items": [doc.model_dump() for doc in doc_list],
            "page": page,
            "page_size": page_size,
            "total": total,
        }

    async def list_documents_from_dashboard_query(
        self,
        *,
        kb_id: str | None,
        page,
        page_size,
        search: str | None = None,
    ) -> dict[str, Any]:
        return await self.list_documents(
            kb_id=kb_id,
            page=self._to_int(page, 1),
            page_size=self._to_int(page_size, 100),
            search=search,
        )

    @_requires_import_slot
    async def upload_document(
        self,
        *,
        content_type: str | None,
        form_data,
        files,
    ) -> dict[str, Any]:
        self._require_accepting()
        if content_type and "multipart/form-data" not in content_type:
            raise KnowledgeBaseServiceError("Content-Type 须为 multipart/form-data")

        kb_id = form_data.get("kb_id")
        chunk_size = int(form_data.get("chunk_size", 512))
        chunk_overlap = int(form_data.get("chunk_overlap", 50))
        batch_size = int(form_data.get("batch_size", 32))
        tasks_limit = int(form_data.get("tasks_limit", 3))
        max_retries = int(form_data.get("max_retries", 3))
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")

        file_list = []
        for key in files.keys():
            if key == "file" or key.startswith("file") or key == "files[]":
                file_list.extend(files.getlist(key))
        if not file_list:
            raise KnowledgeBaseServiceError("缺少文件")

        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        self._require_accepting()
        task_id = str(uuid.uuid4())
        system_temp_root = self.staging_root
        system_temp_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging_dir = system_temp_root / f"kb_upload_{task_id}"
        staging_dir.mkdir(mode=0o700)
        files_to_upload = []
        remaining = MAX_UPLOAD_BYTES
        try:
            for file in file_list:
                file_name = Path(
                    str(file.filename or "document").replace("\\", "/")
                ).name
                if file_name in {"", ".", ".."}:
                    file_name = "document"
                if len(file_name) > 255:
                    raise ImportLimitError("文档名最多 255 个字符，未接纳任务。")
                temp_file_path = staging_dir / uuid.uuid4().hex
                file_type = (
                    file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
                )
                files_to_upload.append(
                    {
                        "file_name": file_name,
                        "temp_file_path": temp_file_path,
                        "file_type": file_type,
                    },
                )
                try:
                    saved = await file.save(temp_file_path, max_bytes=remaining)
                except UploadTooLargeError as exc:
                    raise ImportLimitError("每次上传的文件正文合计最多 512 MiB，未接纳任务。") from exc
                remaining -= saved
                self._require_accepting()
            self.spawn(
                task_id,
                self.background_upload_task(
                    task_id=task_id,
                    kb_helper=kb_helper,
                    files_to_upload=files_to_upload,
                    staging_dir=staging_dir,
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                    batch_size=batch_size,
                    tasks_limit=tasks_limit,
                    max_retries=max_retries,
                ),
                staging_dir=staging_dir,
            )
        except BaseException:
            self._cleanup_staging_dir(staging_dir)
            raise
        return {
            "task_id": task_id,
            "file_count": len(files_to_upload),
            "message": "task created, processing in background",
        }

    @staticmethod
    def validate_import_request(data: dict[str, Any]):
        kb_id = data.get("kb_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")

        documents = data.get("documents")
        if not documents or not isinstance(documents, list):
            raise KnowledgeBaseServiceError("缺少参数 documents 或格式错误")

        if len(documents) > MAX_IMPORT_DOCUMENTS:
            raise ImportLimitError("每次最多导入 1000 份预分块文档，未接纳任务。")
        remaining_chunks, remaining_bytes = MAX_CHUNKS, MAX_CHUNK_BYTES
        for doc in documents:
            if (
                not isinstance(doc, dict)
                or "file_name" not in doc
                or "chunks" not in doc
            ):
                raise KnowledgeBaseServiceError(
                    "文档格式错误，必须包含 file_name 和 chunks"
                )
            file_name, file_type = doc["file_name"], doc.get("file_type")
            if not isinstance(file_name, str) or not file_name:
                raise KnowledgeBaseServiceError("file_name 必须是非空字符串")
            # 文档标题会附在每个嵌入块之前；按文档表字段限制元数据。
            if len(file_name) > 255:
                raise ImportLimitError("文档名最多 255 个字符，未接纳任务。")
            if file_type is not None:
                if not isinstance(file_type, str):
                    raise KnowledgeBaseServiceError("file_type 必须是字符串")
                if len(file_type) > 20:
                    raise ImportLimitError("file_type 最多 20 个字符，未接纳任务。")
            if not isinstance(doc["chunks"], list):
                raise KnowledgeBaseServiceError("chunks 必须是列表")
            remaining_chunks -= len(doc["chunks"])
            if remaining_chunks < 0:
                raise ImportLimitError("预分块请求最多包含 32768 个块，未接纳任务。")
            for chunk in doc["chunks"]:
                if not isinstance(chunk, str) or not chunk.strip():
                    raise KnowledgeBaseServiceError("chunks 必须是非空字符串列表")
                remaining_bytes -= utf8_size(chunk, remaining_bytes, "预分块正文合计超过 64 MiB，未接纳任务。")

        return (
            kb_id,
            documents,
            data.get("batch_size", 32),
            data.get("tasks_limit", 3),
            data.get("max_retries", 3),
        )

    @_requires_import_slot
    async def import_documents(self, data: object) -> dict[str, Any]:
        self._require_accepting()
        payload = self._payload(data)
        kb_id, documents, batch_size, tasks_limit, max_retries = (
            self.validate_import_request(payload)
        )

        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")

        task_id = str(uuid.uuid4())
        self.spawn(
            task_id,
            self.background_import_task(
                task_id=task_id,
                kb_helper=kb_helper,
                documents=documents,
                batch_size=batch_size,
                tasks_limit=tasks_limit,
                max_retries=max_retries,
            ),
        )
        return {
            "task_id": task_id,
            "doc_count": len(documents),
            "message": "import task created, processing in background",
        }

    def get_upload_progress(self, task_id: str | None) -> dict[str, Any]:
        if not task_id:
            raise KnowledgeBaseServiceError("缺少参数 task_id")
        self._prune_finished_tasks()
        if task_id not in self.upload_tasks:
            raise KnowledgeBaseServiceError("找不到该任务")

        task_info = self.upload_tasks[task_id]
        status = task_info["status"]
        response_data = {
            "task_id": task_id,
            "status": status,
        }
        if status == "processing" and task_id in self.upload_progress:
            response_data["progress"] = dict(self.upload_progress[task_id])
        if status == "completed":
            response_data["result"] = task_info["result"]
        if status == "failed":
            response_data["error"] = task_info["error"]
        return response_data

    def get_upload_progress_from_dashboard_query(
        self,
        task_id: str | None,
    ) -> dict[str, Any]:
        return self.get_upload_progress(task_id)

    async def get_document(
        self,
        *,
        kb_id: str | None,
        doc_id: str | None,
    ) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        if not doc_id:
            raise KnowledgeBaseServiceError("缺少参数 doc_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        doc = await kb_helper.get_document(doc_id)
        if not doc:
            raise KnowledgeBaseServiceError("文档不存在")
        return doc.model_dump()

    async def get_document_from_dashboard_query(
        self,
        *,
        kb_id: str | None,
        doc_id: str | None,
    ) -> dict[str, Any]:
        return await self.get_document(kb_id=kb_id, doc_id=doc_id)

    async def delete_document(self, data: object) -> tuple[None, str]:
        payload = self._payload(data)
        kb_id = payload.get("kb_id")
        doc_id = payload.get("doc_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        if not doc_id:
            raise KnowledgeBaseServiceError("缺少参数 doc_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        await kb_helper.delete_document(doc_id)
        return None, "删除文档成功"

    async def delete_chunk(self, data: object) -> tuple[None, str]:
        payload = self._payload(data)
        kb_id = payload.get("kb_id")
        chunk_id = payload.get("chunk_id")
        doc_id = payload.get("doc_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        if not chunk_id:
            raise KnowledgeBaseServiceError("缺少参数 chunk_id")
        if not doc_id:
            raise KnowledgeBaseServiceError("缺少参数 doc_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")
        await kb_helper.delete_chunk(chunk_id, doc_id)
        return None, "删除文本块成功"

    async def list_chunks(
        self,
        *,
        kb_id: str | None,
        doc_id: str | None,
        page: int,
        page_size: int,
        search: str | None = None,
    ) -> dict[str, Any]:
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        if not doc_id:
            raise KnowledgeBaseServiceError("缺少参数 doc_id")
        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")

        if await kb_helper.get_document(doc_id) is None:
            raise KnowledgeBaseServiceError("文档不存在")
        keyword = (search or "").strip() or None
        offset = (page - 1) * page_size
        return {
            "items": await kb_helper.get_chunks_by_doc_id(
                doc_id=doc_id,
                offset=offset,
                limit=page_size,
                search=keyword,
            ),
            "page": page,
            "page_size": page_size,
            "total": await kb_helper.get_chunk_count_by_doc_id(
                doc_id,
                search=keyword,
            ),
            "search": keyword,
        }

    async def list_chunks_from_dashboard_query(
        self,
        *,
        kb_id: str | None,
        doc_id: str | None,
        page,
        page_size,
        search: str | None = None,
    ) -> dict[str, Any]:
        return await self.list_chunks(
            kb_id=kb_id,
            doc_id=doc_id,
            search=search,
            page=self._to_int(page, 1),
            page_size=self._to_int(page_size, 100),
        )

    async def retrieve(self, data: object) -> dict[str, Any]:
        payload = self._payload(data)
        query = payload.get("query")
        kb_names = payload.get("kb_names")
        debug = payload.get("debug", False)

        if not query:
            raise KnowledgeBaseServiceError("缺少参数 query")
        kb_manager = self.get_kb_manager()
        if not kb_names or not isinstance(kb_names, list):
            raise KnowledgeBaseServiceError("缺少参数 kb_names 或格式错误")

        top_k = payload.get("top_k", 5)
        results = await kb_manager.retrieve(
            query=query,
            kb_names=kb_names,
            top_k_fusion=payload.get("top_k_fusion", 20),
            top_m_final=top_k,
            dense_weight=payload.get("dense_weight", 0.9),
        )
        result_list = results["results"] if results else []
        response_data = {
            "results": result_list,
            "total": len(result_list),
            "query": query,
        }

        if debug:
            try:
                img_base64 = await generate_tsne_visualization(
                    query,
                    kb_names,
                    kb_manager,
                )
                if img_base64:
                    response_data["visualization"] = img_base64
            except Exception as exc:
                logger.error(f"生成 t-SNE 可视化失败: {exc}")
                logger.error(traceback.format_exc())
                response_data["visualization_error"] = str(exc)

        return response_data

    @_requires_import_slot
    async def upload_document_from_url(self, data: object) -> dict[str, Any]:
        self._require_accepting()
        payload = self._payload(data)
        kb_id = payload.get("kb_id")
        if not kb_id:
            raise KnowledgeBaseServiceError("缺少参数 kb_id")
        url = normalize_public_url(payload.get("url"))

        kb_helper = await self.get_kb_manager().get_kb(kb_id)
        if not kb_helper:
            raise KnowledgeBaseServiceError("知识库不存在")

        task_id = str(uuid.uuid4())
        self.spawn(
            task_id,
            self.background_upload_from_url_task(
                task_id=task_id,
                kb_helper=kb_helper,
                url=url,
                chunk_size=payload.get("chunk_size", 512),
                chunk_overlap=payload.get("chunk_overlap", 50),
                batch_size=payload.get("batch_size", 32),
                tasks_limit=payload.get("tasks_limit", 3),
                max_retries=payload.get("max_retries", 3),
                enable_cleaning=payload.get("enable_cleaning", False),
                cleaning_provider_id=payload.get("cleaning_provider_id"),
            ),
        )
        return {
            "task_id": task_id,
            "url": urlsplit(url)._replace(query="").geturl(),
            "message": "URL upload task created, processing in background",
        }

    async def background_upload_from_url_task(
        self,
        task_id: str,
        kb_helper,
        url: str,
        chunk_size: int,
        chunk_overlap: int,
        batch_size: int,
        tasks_limit: int,
        max_retries: int,
        enable_cleaning: bool,
        cleaning_provider_id: str | None,
    ) -> None:
        try:
            self.init_task(task_id, status="processing")
            label = "网页导入"
            self.upload_progress[task_id] = {
                "status": "processing",
                "file_index": 0,
                "file_total": 1,
                "file_name": label,
                "stage": "extracting",
                "current": 0,
                "total": 100,
            }
            progress_callback = self.make_progress_callback(task_id, 0, label)
            doc = await kb_helper.upload_from_url(
                url=url,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                batch_size=batch_size,
                tasks_limit=tasks_limit,
                max_retries=max_retries,
                progress_callback=progress_callback,
                enable_cleaning=enable_cleaning,
                cleaning_provider_id=cleaning_provider_id,
            )
            self.set_task_result(
                task_id,
                "completed",
                result={
                    "task_id": task_id,
                    "uploaded": [doc.model_dump()],
                    "failed": [],
                    "total": 1,
                    "success_count": 1,
                    "failed_count": 0,
                },
            )
        except (URLImportError, KnowledgeBaseUploadError) as exc:
            logger.error(f"网页导入任务 {task_id} 失败：{exc}")
            self.set_task_result(task_id, "failed", error=str(exc))
        except Exception as exc:
            # 记录故障类别，但不展开可能含 URL、网页正文或供应商凭据的异常链。
            logger.error(f"网页导入任务 {task_id} 遇到内部错误（{type(exc).__name__}）")
            self.set_task_result(task_id, "failed", error="网页导入处理失败，请查看任务编号对应的日志。")

    @staticmethod
    def _to_int(value, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default


__all__ = ["KnowledgeBaseService", "KnowledgeBaseServiceError"]