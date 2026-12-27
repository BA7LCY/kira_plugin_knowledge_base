# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
from pathlib import Path

from sqlalchemy.exc import IntegrityError  # type: ignore

from ..ports import logger
from ..ports import translate
from ..ports import ProviderManager

# from .chunking.fixed_size import FixedSizeChunker
from .chunking.base import validate_chunk_geometry
from .chunking.recursive import RecursiveCharacterChunker
from .kb_db_sqlite import KBSQLiteDatabase
from ..concurrency import finish_write
from .index_identity import pausable_write, serialized_write
from .kb_helper import KBHelper
from .models import KBDocument, KnowledgeBase
from .retrieval.manager import RetrievalManager, RetrievalResult
from .retrieval.rank_fusion import RankFusion
from .retrieval.sparse_retriever import SparseRetriever

CHUNKER = RecursiveCharacterChunker()


class _Unchanged:
    """区分未提供重排模型和显式清空模型。"""


_UNCHANGED = _Unchanged()


class KnowledgeBaseManager:
    kb_db: KBSQLiteDatabase
    retrieval_manager: RetrievalManager

    def __init__(
        self,
        provider_manager: ProviderManager,
        data_dir: Path,
    ) -> None:
        self.root = Path(data_dir).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "kb.db"
        self.provider_manager = provider_manager
        self._session_deleted_callback_registered = False
        self.versions = None

        self.kb_insts: dict[str, KBHelper] = {}

    async def initialize(self) -> None:
        """初始化知识库模块"""
        try:
            # 初始化数据库
            await self._init_kb_database()

            # 初始化检索管理器
            sparse_retriever = SparseRetriever(self.kb_db)
            rank_fusion = RankFusion(self.kb_db)
            self.retrieval_manager = RetrievalManager(
                sparse_retriever=sparse_retriever,
                rank_fusion=rank_fusion,
                kb_db=self.kb_db,
            )
            await self.load_kbs()

        except ImportError as e:
            logger.error(f"知识库模块导入失败: {e}")
            raise
        except Exception as e:
            logger.error(f"知识库模块初始化失败: {e}", exc_info=True)
            raise

    async def _init_kb_database(self) -> None:
        self.kb_db = KBSQLiteDatabase(self.db_path.as_posix())
        await self.kb_db.initialize()
        await self.kb_db.migrate_to_v1()
        logger.info(f"KnowledgeBase database initialized: {self.db_path}")

    async def load_kbs(self) -> None:
        """加载所有知识库实例"""
        kb_records = await self.kb_db.list_kbs(limit=None)
        for record in kb_records:
            kb_helper = KBHelper(
                kb_db=self.kb_db,
                kb=record,
                provider_manager=self.provider_manager,
                kb_root_dir=str(self.root),
                chunker=CHUNKER,
            )
            try:
                adopt = not record.vector_fingerprint
                await kb_helper.initialize()
                if adopt:
                    async with self.kb_db.get_db() as session:
                        session.add(record)
                        await session.commit()
            except Exception as e:
                kb_helper.init_error = str(e)
                logger.error(
                    f"知识库 {record.kb_name}({record.kb_id}) 初始化失败: {e}",
                    exc_info=True,
                )
            self.kb_insts[record.kb_id] = kb_helper

    @pausable_write
    async def create_kb(
        self,
        kb_name: str,
        description: str | None = None,
        emoji: str | None = None,
        embedding_provider_id: str | None = None,
        rerank_provider_id: str | None = None,
        chunk_size: int | None = None,
        chunk_overlap: int | None = None,
        top_k_dense: int | None = None,
        top_k_sparse: int | None = None,
        top_m_final: int | None = None,
    ) -> KBHelper:
        """创建新的知识库实例"""
        if embedding_provider_id is None:
            raise ValueError("创建知识库时必须提供embedding_provider_id")
        # 预先检查名称是否已存在，避免依赖异常字符串匹配
        existing = await self.kb_db.get_kb_by_name(kb_name)
        if existing:
            raise ValueError(f"知识库名称 '{kb_name}' 已存在")

        kb = KnowledgeBase(
            kb_name=kb_name,
            description=description,
            emoji=emoji or "📚",
            embedding_provider_id=embedding_provider_id,
            rerank_provider_id=rerank_provider_id,
            chunk_size=chunk_size if chunk_size is not None else 512,
            chunk_overlap=chunk_overlap if chunk_overlap is not None else 50,
            top_k_dense=top_k_dense if top_k_dense is not None else 50,
            top_k_sparse=top_k_sparse if top_k_sparse is not None else 50,
            top_m_final=top_m_final if top_m_final is not None else 5,
        )
        validate_chunk_geometry(kb.chunk_size, kb.chunk_overlap)
        try:
            async with self.kb_db.get_db() as session:
                session.add(kb)
                await session.flush()

                kb_helper = KBHelper(
                    kb_db=self.kb_db,
                    kb=kb,
                    provider_manager=self.provider_manager,
                    kb_root_dir=str(self.root),
                    chunker=CHUNKER,
                )
                await kb_helper.initialize()
                await session.commit()
                self.kb_insts[kb.kb_id] = kb_helper
                return kb_helper
        except IntegrityError as e:
            logger.exception("创建知识库失败：唯一约束冲突")
            raise ValueError(f"知识库名称 '{kb_name}' 已存在") from e
        except Exception:
            logger.exception("创建知识库失败")
            raise

    async def get_kb(self, kb_id: str) -> KBHelper | None:
        """获取知识库实例"""
        if kb_id in self.kb_insts:
            return self.kb_insts[kb_id]

    async def get_kb_by_name(self, kb_name: str) -> KBHelper | None:
        """通过名称获取知识库实例

        Args:
            kb_name: 知识库名称或 UUID

        Returns:
            KBHelper | None: 知识库实例，未找到返回 None
        """
        # 首先按名称匹配
        for kb_helper in self.kb_insts.values():
            if kb_helper.kb.kb_name == kb_name:
                return kb_helper

        # 如果没找到，尝试按 UUID 匹配（兼容旧配置）
        if kb_name in self.kb_insts:
            return self.kb_insts[kb_name]

        return None

    @serialized_write
    async def delete_kb(self, kb_id: str) -> bool:
        """删除知识库实例"""
        kb_helper = await self.get_kb(kb_id)
        if not kb_helper:
            return False

        await kb_helper.delete_vec_db()
        async with self.kb_db.get_db() as session:
            await session.delete(kb_helper.kb)
            await session.commit()

        self.kb_insts.pop(kb_id, None)
        return True

    async def list_kbs(self) -> list[KnowledgeBase]:
        """列出所有知识库实例"""
        kbs = [kb_helper.kb for kb_helper in self.kb_insts.values()]
        return kbs

    @serialized_write
    async def update_kb(
        self,
        kb_id: str,
        kb_name: str | None = None,
        description: str | None = None,
        emoji: str | None = None,
        embedding_provider_id: str | None = None,
        rerank_provider_id: str | None | _Unchanged = _UNCHANGED,
        chunk_size: int | None = None,
        chunk_overlap: int | None = None,
        top_k_dense: int | None = None,
        top_k_sparse: int | None = None,
        top_m_final: int | None = None,
    ) -> KBHelper | None:
        """在同库写锁内提交局部设置；不替换任务已经选中的索引连接。"""
        helper = await self.get_kb(kb_id)
        if helper is None:
            return None
        current = helper.kb
        if embedding_provider_id is not None and embedding_provider_id != current.embedding_provider_id:
            raise ValueError("更换嵌入模型请新建库并重新上传资料。")
        if kb_name is not None and (not isinstance(kb_name, str) or not kb_name.strip()):
            raise ValueError("知识库名称不能为空")

        changes = {
            key: value for key, value in {
                "kb_name": kb_name, "description": description, "emoji": emoji,
                "chunk_size": chunk_size, "chunk_overlap": chunk_overlap,
                "top_k_dense": top_k_dense, "top_k_sparse": top_k_sparse,
                "top_m_final": top_m_final,
            }.items() if value is not None
        }
        if not isinstance(rerank_provider_id, _Unchanged):
            changes["rerank_provider_id"] = rerank_provider_id
        for field in ("description", "emoji", "rerank_provider_id"):
            if changes.get(field) is not None and not isinstance(changes[field], str):
                raise ValueError(f"{field} 需要填写文本。")
        if chunk_size is not None or chunk_overlap is not None:
            base_size = 512 if current.chunk_size is None else current.chunk_size
            base_overlap = 50 if current.chunk_overlap is None else current.chunk_overlap
            validate_chunk_geometry(changes.get("chunk_size", base_size), changes.get("chunk_overlap", base_overlap))
        if not changes:
            return helper

        async def persist():
            async with self.kb_db.get_db() as session:
                # 失败事务只会使这份局部对象失效，不会污染共享实例。
                candidate = await session.get(KnowledgeBase, current.id)
                if candidate is None:
                    raise ValueError("知识库不存在")
                for key, value in changes.items():
                    setattr(candidate, key, value)
                await session.flush()
                await session.refresh(candidate)
                await session.commit()
                helper.kb = candidate

        try:
            await finish_write(persist())
        except IntegrityError as exc:
            raise ValueError("知识库名称已存在，原设置未改变。") from exc
        return helper

    async def _verify_connection(self, kb_helper: KBHelper) -> None:
        """Verify a changed embedding connection before the first retrieval."""
        if not kb_helper.connection_pending:
            return
        if kb_helper.connection_blocked:
            raise ValueError(
                kb_helper.connection_error
                or "嵌入连接配置已变化，抽样验证未通过，请手动验证或重建候选索引。"
            )
        versions = getattr(self, "versions", None)
        if versions is None:
            raise ValueError(
                "嵌入连接配置已变化，但索引版本管理尚未就绪，请重启插件或手动重建候选索引。"
            )
        kb = kb_helper.kb
        try:
            report = await versions.verify(
                kb.kb_id,
                kb.vector_generation,
                kb.embedding_provider_id,
                confirm=False,
                force=True,
            )
        except Exception as exc:
            kb_helper.connection_error = (
                f"嵌入连接变化后的抽样验证暂时失败：{exc} 将在下次检索时重试。"
            )
            raise ValueError(kb_helper.connection_error) from exc
        if report.get("passed") and report.get("already"):
            if kb_helper.connection_pending:
                target = report.get("target") or {}
                await kb_helper.confirm_connection(target.get("connection"))
            return
        reason = report.get("reason") or "兼容性抽样未通过。"
        failed = [
            check for check in report.get("checks", []) if not check.get("passed")
        ]
        if any(check.get("key") != "model" for check in failed):
            kb_helper.connection_blocked = True
            kb_helper.connection_error = (
                "嵌入连接变化后的向量抽样验证未通过："
                f"{reason} 请在知识库设置的索引版本中手动验证、重建或切换候选索引。"
            )
        else:
            kb_helper.connection_error = (
                f"嵌入连接变化后的抽样验证暂时失败：{reason} 将在下次检索时重试。"
            )
        raise ValueError(kb_helper.connection_error)

    async def retrieve(
        self,
        query: str,
        kb_names: list[str],
        top_k_fusion: int = 20,
        top_m_final: int = 5,
        locale: str | None = None,
        dense_weight: float | None = None,
    ) -> dict | None:
        """从指定知识库中检索相关内容"""
        kb_ids = []
        kb_id_helper_map = {}
        unavailable_kbs = []
        for kb_name in kb_names:
            if kb_helper := await self.get_kb_by_name(kb_name):
                try:
                    await kb_helper._ensure_vec_db(allow_pending=True)
                    if kb_helper.connection_pending:
                        await self._verify_connection(kb_helper)
                except Exception as exc:
                    kb_helper.init_error = str(exc)
                if kb_helper.init_error:
                    unavailable_kbs.append((kb_name, kb_helper.init_error))
                    logger.warning(f"知识库 {kb_name} 不可用: {kb_helper.init_error}")
                    continue
                kb_ids.append(kb_helper.kb.kb_id)
                kb_id_helper_map[kb_helper.kb.kb_id] = kb_helper

        # all requested KBs are unavailable
        if not kb_ids and unavailable_kbs:
            errors = "; ".join(f"{n}: {e}" for n, e in unavailable_kbs)
            raise ValueError(f"所有请求的知识库均不可用: {errors}")

        if not kb_ids:
            return {}

        results = await self.retrieval_manager.retrieve(
            query=query,
            kb_ids=kb_ids,
            kb_id_helper_map=kb_id_helper_map,
            top_k_fusion=top_k_fusion,
            top_m_final=top_m_final,
            dense_weight=dense_weight,
        )
        if not results:
            return None

        context_text = self._format_context(results, locale=locale)

        results_dict = [
            {
                "chunk_id": r.chunk_id,
                "doc_id": r.doc_id,
                "kb_id": r.kb_id,
                "kb_name": r.kb_name,
                "doc_name": r.doc_name,
                "chunk_index": r.metadata.get("chunk_index", 0),
                "content": r.content,
                "score": r.score,
                "char_count": r.metadata.get("char_count", 0),
            }
            for r in results
        ]

        return {
            "context_text": context_text,
            "results": results_dict,
        }

    def _format_context(
        self,
        results: list[RetrievalResult],
        locale: str | None = None,
    ) -> str:
        """格式化知识上下文

        Args:
            results: 检索结果列表
            locale: 可选语言代码

        Returns:
            str: 格式化的上下文文本

        """
        resolved_locale = (
            locale if locale is not None else "zh-CN"
        )
        lines = [translate("kb_context_header", locale=resolved_locale)]

        for i, result in enumerate(results, 1):
            lines.append(
                translate(
                    "kb_context_item",
                    locale=resolved_locale,
                    index=i,
                    kb_name=result.kb_name,
                    doc_name=result.doc_name,
                    content=result.content,
                    score=result.score,
                )
            )

        return "\n".join(lines)

    async def terminate(self) -> None:
        """终止所有知识库实例,关闭数据库连接"""
        for kb_id, kb_helper in self.kb_insts.items():
            try:
                await kb_helper.terminate()
            except Exception as e:
                logger.error(f"关闭知识库 {kb_id} 失败: {e}")

        self.kb_insts.clear()

        # 关闭元数据数据库
        if hasattr(self, "kb_db") and self.kb_db:
            try:
                await self.kb_db.close()
            except Exception as e:
                logger.error(f"关闭知识库元数据数据库失败: {e}")

    async def upload_from_url(
        self,
        kb_id: str,
        url: str,
        chunk_size: int = 512,
        chunk_overlap: int = 50,
        batch_size: int = 32,
        tasks_limit: int = 3,
        max_retries: int = 3,
        progress_callback=None,
    ) -> KBDocument:
        """从 URL 上传文档到指定的知识库

        Args:
            kb_id: 知识库 ID
            url: 要提取内容的网页 URL
            chunk_size: 文本块大小
            chunk_overlap: 文本块重叠大小
            batch_size: 批处理大小
            tasks_limit: 并发任务限制
            max_retries: 最大重试次数
            progress_callback: 进度回调函数

        Returns:
            KBDocument: 上传的文档对象

        Raises:
            ValueError: 如果知识库不存在或 URL 为空
            IOError: 如果网络请求失败
        """
        kb_helper = await self.get_kb(kb_id)
        if not kb_helper:
            raise ValueError(f"Knowledge base with id {kb_id} not found.")

        return await kb_helper.upload_from_url(
            url=url,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            batch_size=batch_size,
            tasks_limit=tasks_limit,
            max_retries=max_retries,
            progress_callback=progress_callback,
        )
