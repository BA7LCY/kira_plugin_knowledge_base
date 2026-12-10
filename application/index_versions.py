"""每库一份正文和 FTS，多份独立 FAISS 索引。未启用的版本不参与线上写入。"""

import asyncio
import copy
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path

import numpy as np
from sqlalchemy import update

from ..engine.db.vec_db.faiss_impl.chunk_edit import ChunkEditor
from ..engine.db.vec_db.faiss_impl.embedding_storage import EmbeddingStorage
from ..engine.db.vec_db.faiss_impl.vec_db import FaissVecDB
from ..engine.concurrency import finish_write
from ..engine.knowledge_base.index_identity import index_path, model_identity
from ..engine.knowledge_base.models import KnowledgeBase
from ..engine.ports import EmbeddingProvider


def _snapshot(helper, catalog):
    """读两个既有数据库，不调用旧模型；不从有重叠的分块拼造整篇原稿。"""
    source = helper.kb_dir / "doc.db"
    if not source.is_file():
        raise ValueError("找不到原分块存储，不能创建空索引覆盖原资料。")
    digest = hashlib.sha256()
    rows = []
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("ATTACH DATABASE ? AS catalog", (catalog.as_uri() + "?mode=ro",))
        query = """SELECT d.id,d.doc_id,d.text,d.metadata,k.doc_name FROM documents d
            LEFT JOIN catalog.kb_documents k ON k.doc_id=json_extract(d.metadata,'$.kb_doc_id') AND k.kb_id=? ORDER BY d.id"""
        for rowid, chunk, body, meta, name in conn.execute(query, (helper.kb.kb_id,)):
            if name is None:
                raise ValueError("存在未关联文档的分块，无法生成可信的资料快照。")
            record = json.dumps(
                [rowid, chunk, body, meta, name],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
            digest.update(len(record).to_bytes(8, "big"))
            digest.update(record)
            title = Path(name).stem.strip()
            rows.append((rowid, f"{title}\n\n{body}" if title else body))
    return digest.hexdigest(), rows


def _validated_index(path, dimension, rows):
    """复用与启用共用校验；不完整或损坏的版本不得被选中。"""
    import faiss

    if not path.is_file():
        raise ValueError("版本文件缺失，请重新构建。")
    try:
        store = EmbeddingStorage(dimension, str(path))
        ids = faiss.vector_to_array(store.index.id_map)
    except (RuntimeError, OSError, AttributeError, ValueError) as exc:
        raise ValueError("索引文件与当前模型不匹配或已损坏，请重新构建。") from exc
    if len(ids) != len(rows) or set(ids.tolist()) != {i for i, _ in rows}:
        raise ValueError("索引分块校验未通过。")
    return store


def _catalog_file(h):
    return h.kb_dir / "versions" / "catalog.json"


def _load(h):
    try:
        return json.loads(_catalog_file(h).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save(h, records):
    path = _catalog_file(h)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, mode="w", encoding="utf-8"
    ) as f:
        tmp = Path(f.name)
        try:
            json.dump(records, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class IndexVersions:
    def __init__(self, manager):
        self.manager = manager
        self.jobs = {}
        self.progress = {}
        self._accepting = True

    def stop_accepting(self):
        self._accepting = False

    def _require_accepting(self):
        if not self._accepting:
            raise ValueError("知识库插件正在停止，不能开始新的索引构建。")

    def _helper(self, kb_id):
        h = self.manager.kb_insts.get(kb_id)
        if not h:
            raise ValueError("知识库不存在。")
        return h

    def _lock(self, kb_id):
        return self.manager.kb_db.index_lock(kb_id)

    async def _model(self, ref):
        if not isinstance(ref, str) or not ref:
            raise ValueError("请选择嵌入模型。")
        ep = await self.manager.provider_manager.get_provider_by_id(ref)
        if not isinstance(ep, EmbeddingProvider):
            raise ValueError("所选嵌入模型不可用。")
        return ep, model_identity(ref, ep)

    async def _source(self, h):
        return await asyncio.to_thread(_snapshot, h, self.manager.db_path)

    def _entries(self, h, revision, n):
        entries = _load(h)
        active = h.kb.vector_generation
        vec = getattr(h, "vec_db", None)
        info = (
            model_identity(h.kb.embedding_provider_id, vec.embedding_provider)
            if vec
            else {
                "model": h.kb.embedding_provider_id,
                "label": h.kb.embedding_provider_id,
                "dimension": None,
            }
        )
        entries[active] = {
            **entries.get(active, {}),
            **info,
            "fingerprint": h.kb.vector_fingerprint,
            "id": active,
            "state": "ready",
            "revision": revision,
            "count": n,
        }
        for entry in entries.values():
            if (
                entry["state"] == "building"
                and (h.kb.kb_id, entry["id"]) not in self.jobs
            ):
                entry.update(state="interrupted", error="上次构建中断，可重新构建。")
        return entries

    async def listing(self, kb_id):
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            rev, rows = await self._source(h)
            entries = self._entries(h, rev, len(rows))
            return [
                {
                    **v,
                    "active": v["id"] == h.kb.vector_generation,
                    "stale": v["revision"] != rev,
                    "done": self.progress.get(
                        (kb_id, v["id"]), v["count"] if v["state"] == "ready" else 0
                    ),
                }
                for v in entries.values()
            ]

    async def create(self, kb_id, ref):
        self._require_accepting()
        async with self._lock(kb_id):
            self._require_accepting()
            h = self._helper(kb_id)
            ep, info = await self._model(ref)
            self._require_accepting()
            rev, rows = await self._source(h)
            entries = self._entries(h, rev, len(rows))
            for ident, v in entries.items():
                if (
                    v["state"] in ("ready", "building")
                    and v["revision"] == rev
                    and v.get("fingerprint") == info["fingerprint"]
                ):
                    if v["state"] == "building" or (
                        not rows and ident == h.kb.vector_generation
                    ):
                        return {"id": ident, "reused": True}
                    try:
                        await asyncio.to_thread(
                            _validated_index,
                            index_path(h.kb_dir, ident),
                            ep.get_dim(),
                            rows,
                        )
                    except ValueError:
                        if ident != h.kb.vector_generation:
                            v.update(
                                state="failed", error="索引文件不完整，已跳过复用。"
                            )
                        continue
                    return {"id": ident, "reused": True}
            # 从再次检查到登记新作业没有 await，停用不能插进来。
            self._require_accepting()
            if any(key[0] == kb_id for key in self.jobs):
                raise ValueError("本库已有索引正在构建，请先等待或取消。")
            ident = uuid.uuid4().hex
            entries[ident] = {
                **info,
                "id": ident,
                "state": "building",
                "created": time.time(),
                "count": len(rows),
                "revision": rev,
                "tested": False,
            }
            _save(h, entries)
            key = (kb_id, ident)
            task = asyncio.create_task(self._build(kb_id, ident, rows, rev, ep, info))
            self.jobs[key] = task
            task.add_done_callback(
                lambda _: (self.jobs.pop(key, None), self.progress.pop(key, None))
            )
            return {"id": ident, "reused": False}

    async def _build(self, kb_id, ident, rows, rev, ep, info):
        state = "ready"
        message = ""
        try:
            store = EmbeddingStorage(ep.get_dim())
            for pos in range(0, len(rows), 32):
                batch = rows[pos : pos + 32]
                vectors = np.asarray(
                    await ep.get_embeddings([text for _, text in batch]),
                    dtype=np.float32,
                )
                if (
                    vectors.shape != (len(batch), ep.get_dim())
                    or not np.isfinite(vectors).all()
                ):
                    raise ValueError("向量数量、维度或数值不正确。")
                await store.insert_batch(vectors, [i for i, _ in batch])
                self.progress[(kb_id, ident)] = pos + len(batch)
                await asyncio.sleep(0)
            async with self._lock(kb_id):
                h = self._helper(kb_id)
                latest, _ = await self._source(h)
                _, now = await self._model(info["model"])
                if latest != rev or now["fingerprint"] != info["fingerprint"]:
                    raise ValueError("构建期间资料或模型改变，请重新构建。")
                EmbeddingStorage._write_index(
                    store.index, str(index_path(h.kb_dir, ident))
                )
        except asyncio.CancelledError:
            state = "cancelled"
            message = "已取消，原索引未改变。"
        except Exception as exc:
            state = "failed"
            message = "重建未完成，原索引未改变。请检查模型及资料后重试。"
            if isinstance(exc, ValueError) and str(exc).startswith("构建期间"):
                message = str(exc)
        finally:
            async with self._lock(kb_id):
                h = self.manager.kb_insts.get(kb_id)
                if h:
                    entries = _load(h)
                    if ident in entries and entries[ident]["state"] == "building":
                        entries[ident].update(state=state, error=message)
                        _save(h, entries)

    async def cancel(self, kb_id, ident):
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            task = self.jobs.get((kb_id, ident))
            entries = _load(h)
            if not task or entries.get(ident, {}).get("state") != "building":
                raise ValueError("该版本不在构建中。")
            entries[ident].update(state="cancelled", error="已取消，原索引未改变。")
            _save(h, entries)
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _open(self, h, v, rows, rev):
        if v.get("state") != "ready" or v.get("revision") != rev:
            raise ValueError("版本未就绪或资料已变化，请重新构建。")
        ep, info = await self._model(v["model"])
        if info["fingerprint"] != v.get("fingerprint"):
            raise ValueError("模型指纹已变化，请重新构建。")
        path = index_path(h.kb_dir, v["id"])
        store = await asyncio.to_thread(_validated_index, path, ep.get_dim(), rows)
        current = getattr(h, "vec_db", None)
        if current:
            db = copy.copy(current)
            db.embedding_provider = ep
            db.embedding_storage = store
            db.index_store_path = str(path)
            # 候选编辑器不消费正文库的恢复标记；恢复只能由活动索引处理。
            db.chunk_editor = ChunkEditor(db.document_storage, store)
            await db.chunk_editor.recover(allow_pending=False)
            return db, False
        db = FaissVecDB(str(h.kb_dir / "doc.db"), str(path), ep, None)
        try:
            await db.initialize(recover_pending=False)
        except BaseException:
            await db.close()
            raise
        return db, True

    async def trial(self, kb_id, ident, query):
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ValueError("请填写不超过 2000 字的试搜问题。")
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            rev, rows = await self._source(h)
            entries = self._entries(h, rev, len(rows))
            v = entries.get(ident)
            if not v:
                raise ValueError("版本不存在。")
            db, owns_documents = await self._open(h, v, rows, rev)
            try:
                hits = await db.retrieve(query.strip(), k=5)
                if rows and not hits:
                    raise ValueError("试搜没有返回有效分块，请检查候选索引。")
                v["tested"] = True
                _save(h, entries)
                return [
                    {
                        "content": r.data["text"],
                        "chunk_id": r.data["doc_id"],
                        "score": float(r.similarity),
                    }
                    for r in hits
                ]
            finally:
                if owns_documents:
                    await db.close()

    async def activate(self, kb_id, ident):
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            if ident == h.kb.vector_generation:
                return
            rev, rows = await self._source(h)
            entries = self._entries(h, rev, len(rows))
            v = entries.get(ident)
            if not v or not v.get("tested"):
                raise ValueError("请先在这个版本完成试搜，再确认切换。")
            async with h._vec_db_lock:
                db, owns_documents = await self._open(h, v, rows, rev)
                await finish_write(self._publish_activation(h, db, v, entries, not rows, owns_documents))

    async def _publish_activation(self, h, db, v, entries, empty, owns_documents):
        old = getattr(h, "vec_db", None)
        try:
            if old and empty and not index_path(h.kb_dir, h.kb.vector_generation).exists():
                await old.embedding_storage.save_index()
            # 先保存旧索引快照。SQLite 是活动指针的权威，提交成功后立即发布内存状态。
            _save(h, entries)
            async with self.manager.kb_db.get_db() as session:
                await session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.kb_id == h.kb.kb_id)
                    .values(
                        embedding_provider_id=v["model"],
                        vector_generation=v["id"],
                        vector_fingerprint=v["fingerprint"],
                    )
                )
                await session.commit()
                h.kb.embedding_provider_id = v["model"]
                h.kb.vector_generation = v["id"]
                h.kb.vector_fingerprint = v["fingerprint"]
                h.vec_db = db
                h.init_error = None
        except BaseException:
            if owns_documents and getattr(h, "vec_db", None) is not db:
                await db.close()
            raise

    async def delete(self, kb_id, ident, confirmed):
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            if ident == h.kb.vector_generation:
                raise ValueError("不能删除正在使用的索引。")
            if confirmed != ident:
                raise ValueError("请确认要删除的具体版本。")
            entries = _load(h)
            if ident not in entries or (kb_id, ident) in self.jobs:
                raise ValueError("不存在该版本，或构建尚未结束。")
            path = index_path(h.kb_dir, ident)
            # 目标只可能是服务端生成的单个向量文件；绝不删除正文或库目录。
            if path.is_symlink() or not path.resolve().is_relative_to(
                h.kb_dir.resolve()
            ):
                raise ValueError("版本路径无效。")
            remaining = {key: entry for key, entry in entries.items() if key != ident}
            # 先持久化目录：失败时尚未接触旧索引，硬退出最多留下未引用文件。
            try:
                _save(h, remaining)
            except OSError:
                raise ValueError("未能保存版本目录，索引文件未改动。") from None
            try:
                path.unlink(missing_ok=True)
            except OSError:
                try:
                    _save(h, entries)
                except OSError:
                    raise ValueError("索引文件未能删除，版本目录也未能恢复。请保留数据目录并检查存储权限。") from None
                raise ValueError("索引文件未能删除，版本记录已恢复。") from None

    async def close(self):
        self.stop_accepting()
        jobs = list(self.jobs.values())
        for task in jobs:
            task.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
