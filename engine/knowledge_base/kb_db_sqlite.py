# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import col, desc

from ..ports import logger
from .models import (
    BaseKBModel,
    KBDocument,
    KBMedia,
    KnowledgeBase,
)

if TYPE_CHECKING:
    from ..db.vec_db.faiss_impl import FaissVecDB


class WriteInProgressError(RuntimeError):
    """Raised when a backup or restore cannot pause writes right now."""


class KBSQLiteDatabase:
    def __init__(self, db_path: str) -> None:
        """初始化知识库数据库

        Args:
            db_path: 数据库文件路径, 默认位于 AstrBot 数据目录下的 knowledge_base/kb.db

        """
        self.db_path = db_path
        self.DATABASE_URL = f"sqlite+aiosqlite:///{db_path}"
        self.inited = False
        self._index_locks = {}
        self._write_condition = asyncio.Condition()
        self._active_writes = 0
        self._writes_paused = False

        # 确保目录存在
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        # 创建异步引擎
        self.engine = create_async_engine(
            self.DATABASE_URL,
            echo=False,
            pool_pre_ping=True,
            pool_recycle=3600,
        )

        @event.listens_for(self.engine.sync_engine, "connect")
        def configure_sqlite_connection(connection, _record):
            """Apply per-connection SQLite durability and bounded memory PRAGMAs."""
            cursor = connection.cursor()
            try:
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA temp_store=MEMORY")
                cursor.execute("PRAGMA cache_size=-4000")
                cursor.execute("PRAGMA mmap_size=0")
            finally:
                cursor.close()

        # 创建会话工厂
        self.async_session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    def index_lock(self, kb_id):
        return self._index_locks.setdefault(kb_id, asyncio.Lock())

    @asynccontextmanager
    async def write_guard(self):
        """Allow ordinary writes while a backup or restore has not paused them."""
        async with self._write_condition:
            while self._writes_paused:
                await self._write_condition.wait()
            self._active_writes += 1
        try:
            yield
        finally:
            async with self._write_condition:
                self._active_writes -= 1
                self._write_condition.notify_all()

    @asynccontextmanager
    async def pause_writes(self):
        """Stop accepting writes for a short snapshot window.

        Existing writes are never interrupted. If one is still active, the
        caller gets WriteInProgressError immediately so it can tell the user to
        retry after the current import or index task finishes.
        """
        async with self._write_condition:
            if self._writes_paused or self._active_writes:
                raise WriteInProgressError("有写入操作正在进行，请稍后重试。")
            self._writes_paused = True
        try:
            yield
        finally:
            async with self._write_condition:
                self._writes_paused = False
                self._write_condition.notify_all()

    @asynccontextmanager
    async def get_db(self):
        """获取数据库会话

        用法:
            async with kb_db.get_db() as session:
                # 执行数据库操作
                result = await session.execute(stmt)
        """
        async with self.async_session() as session:
            yield session

    async def initialize(self) -> None:
        """初始化数据库,创建表并配置 SQLite 参数"""
        async with self.engine.begin() as conn:
            # 创建所有知识库相关表
            await conn.run_sync(BaseKBModel.metadata.create_all)

            columns = {row[1] for row in await conn.execute(text("PRAGMA table_info(knowledge_bases)"))}
            if "vector_generation" not in columns:
                await conn.execute(text("ALTER TABLE knowledge_bases ADD COLUMN vector_generation TEXT NOT NULL DEFAULT 'legacy'"))
            if "vector_fingerprint" not in columns:
                await conn.execute(text("ALTER TABLE knowledge_bases ADD COLUMN vector_fingerprint TEXT"))
            if "vector_connection" not in columns:
                await conn.execute(text("ALTER TABLE knowledge_bases ADD COLUMN vector_connection TEXT"))

            # 配置 SQLite 性能优化参数
            await conn.execute(text("PRAGMA journal_mode=WAL"))
            await conn.execute(text("PRAGMA optimize"))
            await conn.commit()

        self.inited = True

    async def migrate_to_v1(self) -> None:
        """执行知识库数据库 v1 迁移

        创建所有必要的索引以优化查询性能
        """
        async with self.get_db() as session:
            session: AsyncSession
            async with session.begin():
                # 创建知识库表索引
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_kb_kb_id "
                        "ON knowledge_bases(kb_id)",
                    ),
                )
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_kb_name "
                        "ON knowledge_bases(kb_name)",
                    ),
                )
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_kb_created_at "
                        "ON knowledge_bases(created_at)",
                    ),
                )

                # 创建文档表索引
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_doc_doc_id "
                        "ON kb_documents(doc_id)",
                    ),
                )
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_doc_kb_id "
                        "ON kb_documents(kb_id)",
                    ),
                )
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_doc_name "
                        "ON kb_documents(doc_name)",
                    ),
                )
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_doc_type "
                        "ON kb_documents(file_type)",
                    ),
                )
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_doc_created_at "
                        "ON kb_documents(created_at)",
                    ),
                )

                # 创建多媒体表索引
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_media_media_id "
                        "ON kb_media(media_id)",
                    ),
                )
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_media_doc_id "
                        "ON kb_media(doc_id)",
                    ),
                )
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_media_kb_id ON kb_media(kb_id)",
                    ),
                )
                await session.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS idx_media_type "
                        "ON kb_media(media_type)",
                    ),
                )

                await session.commit()

    async def close(self) -> None:
        """关闭数据库连接"""
        await self.engine.dispose()
        logger.info(f"知识库数据库已关闭: {self.db_path}")

    async def get_kb_by_id(self, kb_id: str) -> KnowledgeBase | None:
        """根据 ID 获取知识库"""
        async with self.get_db() as session:
            stmt = select(KnowledgeBase).where(col(KnowledgeBase.kb_id) == kb_id)
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def get_kb_by_name(self, kb_name: str) -> KnowledgeBase | None:
        """根据名称获取知识库"""
        async with self.get_db() as session:
            stmt = select(KnowledgeBase).where(col(KnowledgeBase.kb_name) == kb_name)
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def list_kbs(self, offset: int = 0, limit: int | None = 100) -> list[KnowledgeBase]:
        """列出知识库；启动载入传入 None，避免沿用页面大小。"""
        async with self.get_db() as session:
            stmt = (
                select(KnowledgeBase)
                .offset(offset)
                .limit(limit)
                .order_by(desc(KnowledgeBase.created_at))
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def count_kbs(self) -> int:
        """统计知识库数量"""
        async with self.get_db() as session:
            stmt = select(func.count(col(KnowledgeBase.id)))
            result = await session.execute(stmt)
            return result.scalar() or 0

    # ===== 文档查询 =====

    async def get_document_by_id(self, doc_id: str, *, kb_id: str) -> KBDocument | None:
        """只查所属知识库中的文档。"""
        async with self.get_db() as session:
            stmt = select(KBDocument).where(
                col(KBDocument.doc_id) == doc_id, col(KBDocument.kb_id) == kb_id,
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def list_documents_by_kb(
        self,
        kb_id: str,
        offset: int = 0,
        limit: int = 100,
        search: str | None = None,
    ) -> list[KBDocument]:
        """List documents in a knowledge base.

        Args:
            kb_id: Knowledge base ID.
            offset: Number of documents to skip.
            limit: Maximum number of documents to return.
            search: Optional partial match on document name; disabled when None or empty.

        Returns:
            List of matching KBDocument rows.
        """
        async with self.get_db() as session:
            stmt = select(KBDocument).where(col(KBDocument.kb_id) == kb_id)
            if search:
                stmt = stmt.where(col(KBDocument.doc_name).contains(search))
            stmt = (
                stmt.offset(offset).limit(limit).order_by(desc(KBDocument.created_at))
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def count_documents_by_kb(self, kb_id: str, search: str | None = None) -> int:
        """Count documents in a knowledge base.

        Args:
            kb_id: Knowledge base ID.
            search: Optional partial match on document name; disabled when None or empty.

        Returns:
            Total number of matching documents.
        """
        async with self.get_db() as session:
            stmt = select(func.count(col(KBDocument.id))).where(
                col(KBDocument.kb_id) == kb_id,
            )
            if search:
                stmt = stmt.where(col(KBDocument.doc_name).contains(search))
            result = await session.execute(stmt)
            return result.scalar() or 0

    async def get_document_with_metadata(self, doc_id: str) -> dict | None:
        async with self.get_db() as session:
            stmt = (
                select(KBDocument, KnowledgeBase)
                .join(KnowledgeBase, col(KBDocument.kb_id) == col(KnowledgeBase.kb_id))
                .where(col(KBDocument.doc_id) == doc_id)
            )
            result = await session.execute(stmt)
            row = result.first()

            if not row:
                return None

            return {
                "document": row[0],
                "knowledge_base": row[1],
            }

    async def get_documents_with_metadata_batch(
        self, doc_ids: set[str]
    ) -> dict[str, dict]:
        """批量获取文档及其所属知识库元数据

        Args:
            doc_ids: 文档 ID 集合

        Returns:
            dict: doc_id -> {"document": KBDocument, "knowledge_base": KnowledgeBase}

        """
        if not doc_ids:
            return {}

        metadata_map: dict[str, dict] = {}
        # SQLite 参数上限为 999，分片查询避免超限
        chunk_size = 900
        doc_id_list = list(doc_ids)

        async with self.get_db() as session:
            for i in range(0, len(doc_id_list), chunk_size):
                chunk = doc_id_list[i : i + chunk_size]
                stmt = (
                    select(KBDocument, KnowledgeBase)
                    .join(
                        KnowledgeBase,
                        col(KBDocument.kb_id) == col(KnowledgeBase.kb_id),
                    )
                    .where(col(KBDocument.doc_id).in_(chunk))
                )
                result = await session.execute(stmt)
                for row in result.all():
                    metadata_map[row[0].doc_id] = {
                        "document": row[0],
                        "knowledge_base": row[1],
                    }

        return metadata_map

    async def delete_document_by_id(
        self, doc_id: str, vec_db: "FaissVecDB", *, kb_id: str,
    ) -> None:
        """删除本库文档和媒体记录；分块操作成功后才提交目录。"""
        async with self.get_db() as session, session.begin():
            doc = await session.scalar(select(KBDocument).where(
                col(KBDocument.doc_id) == doc_id, col(KBDocument.kb_id) == kb_id,
            ))
            if doc is None:
                raise ValueError("文档不存在")
            await session.execute(delete(KBMedia).where(
                col(KBMedia.doc_id) == doc_id, col(KBMedia.kb_id) == kb_id,
            ))
            await session.delete(doc)
            await session.flush()
            await vec_db.delete_documents(metadata_filters={"kb_doc_id": doc_id})

    # ===== 多媒体查询 =====

    async def list_media_by_doc(self, doc_id: str) -> list[KBMedia]:
        """列出文档的所有多媒体资源"""
        async with self.get_db() as session:
            stmt = select(KBMedia).where(col(KBMedia.doc_id) == doc_id)
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def get_media_by_id(self, media_id: str) -> KBMedia | None:
        """根据 ID 获取多媒体资源"""
        async with self.get_db() as session:
            stmt = select(KBMedia).where(col(KBMedia.media_id) == media_id)
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def update_vector_identity(
        self, kb_id: str, fingerprint: str | None, connection: str | None
    ) -> None:
        """持久化活动索引的模型身份与连接身份。"""
        async with self.get_db() as session, session.begin():
            await session.execute(
                update(KnowledgeBase)
                .where(col(KnowledgeBase.kb_id) == kb_id)
                .values(vector_fingerprint=fingerprint, vector_connection=connection)
            )

    async def update_kb_stats(self, kb_id: str, vec_db: "FaissVecDB") -> None:
        """更新知识库统计信息"""
        chunk_cnt = await vec_db.count_documents(metadata_filter={"kb_id": kb_id})

        async with self.get_db() as session, session.begin():
            update_stmt = (
                update(KnowledgeBase)
                .where(col(KnowledgeBase.kb_id) == kb_id)
                .values(
                    doc_count=select(func.count(col(KBDocument.id)))
                    .where(col(KBDocument.kb_id) == kb_id)
                    .scalar_subquery(),
                    chunk_count=chunk_cnt,
                )
            )

            await session.execute(update_stmt)
            await session.commit()
