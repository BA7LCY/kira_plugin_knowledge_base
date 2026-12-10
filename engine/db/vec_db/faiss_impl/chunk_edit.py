"""订正一块正文时，若数据库未提交，使用恢复标记撤回变更的向量。"""

import asyncio
import hashlib
from pathlib import Path

import numpy as np

from .document_storage import Document, PendingChunkEdit


def body_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _row_position(index, row_id):
    import faiss

    positions = np.flatnonzero(faiss.vector_to_array(index.id_map) == row_id)
    if len(positions) != 1:
        raise ValueError("文本块与向量索引对不上，请先检查或重建索引。")
    return int(positions[0])


def _vector_at(index, row_id):
    import faiss

    return faiss.downcast_index(index.index).reconstruct(_row_position(index, row_id))


def _with_vector(index, row_id, vector):
    import faiss

    candidate = faiss.clone_index(index)
    base = faiss.downcast_index(candidate.index)
    if not isinstance(base, faiss.IndexFlat):
        raise ValueError("此类索引不支持直接订正，请先重建活动索引。")
    pos = _row_position(candidate, row_id)
    # 保留向量行的原顺序，避免撤回后并列结果顺序改变。
    values = faiss.rev_swig_ptr(base.get_xb(), base.ntotal * base.d).reshape(base.ntotal, base.d)
    values[pos] = vector
    if hasattr(base, "clear_l2norms"):
        base.clear_l2norms()
    return candidate



class ChunkEditor:
    def __init__(self, documents, embeddings):
        self.documents = documents
        self.embeddings = embeddings
        self.lock = asyncio.Lock()
        self.ready = False
        self._requires_rebuild = False

    def mark_inconsistent(self):
        self.ready = False
        self._requires_rebuild = True

    def require_ready(self):
        if self._requires_rebuild:
            raise ValueError("未能核实正文与向量的一致性，请检查或重建索引。")
        if not self.ready:
            raise ValueError("文本块索引正在恢复，暂不可用。")

    async def recover(self, *, allow_pending: bool = True):
        """只有活动索引可以处理待恢复的订正。"""
        if self._requires_rebuild:
            self.require_ready()
        self.ready = False
        async with self.documents.get_session() as session, session.begin():
            pending = await session.get(PendingChunkEdit, 1)
            if pending is not None:
                if not allow_pending:
                    raise ValueError("当前有未完成的订正，请先恢复活动索引。")
                row = await session.get(Document, pending.row_id)
                path = self.embeddings.path
                if (not path or pending.index_file != Path(path).name or row is None
                        or row.doc_id != pending.chunk_id or body_hash(row.text) != pending.text_hash):
                    raise ValueError("无法确认待恢复文本块和索引的对应关系。")
                old = np.frombuffer(pending.vector, dtype="<f4").astype(np.float32)
                if old.shape != (self.embeddings.dimension,):
                    raise ValueError("待恢复的词条向量维度无效。")
                disk = self.embeddings._read_index(path)
                if not np.array_equal(_vector_at(disk, pending.row_id), old):
                    disk = _with_vector(disk, pending.row_id, old)
                    self.embeddings._write_index(disk, path, durable=True)
                self.embeddings.index = disk
                await session.delete(pending)
        self.ready = True

    async def apply(self, row, new_text, vector):
        async with self.lock:
            if not self.ready:
                await self.recover()
            path = self.embeddings.path
            if not path or not Path(path).is_file():
                raise ValueError("当前向量索引文件不存在，请先检查或重建索引。")
            vec = np.asarray(vector, dtype=np.float32)
            if vec.shape != (self.embeddings.dimension,) or not np.isfinite(vec).all():
                raise ValueError("新向量的维度或数值无效，原资料未改动。")
            index = self.embeddings.index
            row_id = row["id"]
            old = _vector_at(index, row_id)
            candidate = _with_vector(index, row_id, vec)
            async with self.documents.get_session() as session, session.begin():
                session.add(PendingChunkEdit(
                    row_id=row_id, chunk_id=row["doc_id"], index_file=Path(path).name,
                    text_hash=body_hash(row["text"]), vector=old.astype("<f4").tobytes(),
                ))
            self.ready = False
            try:
                await self.documents.publish_chunk_edit(
                    row["doc_id"], row["text"], new_text,
                    lambda: self.embeddings._write_index(candidate, path, durable=True),
                )
            except BaseException:
                await self.recover()
                raise
            self.embeddings.index = candidate
            self.ready = True
