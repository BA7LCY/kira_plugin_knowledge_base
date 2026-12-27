"""受维护者确认后，仅订正已定位的当前知识库文本块。"""

import json
from pathlib import Path

from ..engine.concurrency import finish_write
from ..engine.db.vec_db.faiss_impl.chunk_edit import body_hash
from ..engine.knowledge_base.index_identity import pausable_write


class CorrectionConflict(ValueError):
    pass


class ChunkCorrections:
    def __init__(self, manager):
        self.manager = manager

    async def _current(self, kb_id, doc_id, chunk_id):
        helper = self.manager.kb_insts.get(kb_id)
        if helper is None:
            raise LookupError("找不到知识库。")
        doc = await helper.get_document(doc_id)
        if doc is None or doc.kb_id != kb_id:
            raise LookupError("找不到此知识库中的文档。")
        vec = await helper._ensure_vec_db()
        row = await vec.document_storage.get_document_by_doc_id(chunk_id)
        meta = json.loads(row["metadata"] or "{}") if row else {}
        if meta.get("kb_doc_id") != doc_id or meta.get("kb_id") != kb_id:
            raise LookupError("本文件中找不到此文本块。可能已重新分块，请重新定位。")
        info = {
            "kb_id": kb_id, "doc_id": doc_id, "chunk_id": chunk_id,
            "kb_name": helper.kb.kb_name, "doc_name": doc.doc_name,
            "chunk_index": meta.get("chunk_index", 0), "content": row["text"],
            "revision": body_hash(json.dumps([row["id"], chunk_id, row["updated_at"], row["text"]], ensure_ascii=False)),
        }
        return helper, vec, row, info

    async def get(self, kb_id, document_id, chunk_id):
        async with self.manager.kb_db.index_lock(kb_id):
            _, _, _, info = await self._current(kb_id, document_id, chunk_id)
            return info

    @pausable_write
    async def apply(self, kb_id, document_id, chunk_id, text, revision):
        if not isinstance(text, str) or not text.strip() or len(text) > 100000:
            raise ValueError("请填写非空的订正正文，最多 100000 个字符。")
        if not isinstance(revision, str) or not revision:
            raise ValueError("请加载当前文本块后再订正。")
        async with self.manager.kb_db.index_lock(kb_id):
            helper, vec, row, current = await self._current(kb_id, document_id, chunk_id)
            if current["revision"] != revision:
                raise CorrectionConflict("当前正文已变更，请重新核对后保存。")
            if current["content"] == text:
                raise ValueError("正文没有改动。")
            title = Path(current["doc_name"]).stem.strip()
            try:
                vector = await vec.embedding_provider.get_embedding(f"{title}\n\n{text}" if title else text)
            except Exception as exc:
                raise ValueError("无法用当前嵌入模型更新索引，原资料没有改动。请检查模型后重试。") from exc
            if helper.vec_db is not vec:
                raise CorrectionConflict("当前索引已刷新，请重新核对后保存。")
            # 等正文和向量都提交或撤回，再释放此库的写锁。
            await finish_write(vec.chunk_editor.apply(row, text, vector))
            _, _, _, result = await self._current(kb_id, document_id, chunk_id)
            return result
