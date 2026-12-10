import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from ..application import index_versions
from ..application.index_versions import IndexVersions
from ..engine.knowledge_base.index_identity import index_path
from ..engine.knowledge_base.kb_mgr import KnowledgeBaseManager
from .offline import OfflineEmbedding, Providers


class AltEmbedding(OfflineEmbedding):
    def get_dim(self):
        return 64

    def __init__(self):
        self.calls = 0
        self.fail = False
        self.gate = None
        self.enter = asyncio.Event()
        self.client = SimpleNamespace(
            model=SimpleNamespace(model_name="candidate-1", model_config={})
        )

    async def get_embeddings(self, texts):
        self.calls += 1
        if self.fail:
            raise ValueError("离线故障")
        if self.gate:
            self.enter.set()
            await self.gate.wait()
        return await super().get_embeddings(texts)


class Models(Providers):
    def __init__(self):
        super().__init__()
        self.alt = AltEmbedding()

    async def get_provider_by_id(self, ref):
        return (
            self.alt if ref == "alternative" else await super().get_provider_by_id(ref)
        )


async def test_versions_reuse_switch_restart_stale_delete(tmp_path):
    models = Models()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("资料", embedding_provider_id="dense")
        kid = h.kb.kb_id
        doc = await h.upload_document(
            "input.md", None, "md", pre_chunked_text=["alpha one", "beta two"]
        )
        old = await h.get_chunks_by_doc_id(doc.doc_id)
        storage = h.vec_db.document_storage
        storage.fts5_available = False
        sparse = m.retrieval_manager.sparse_retriever
        sparse_before = await sparse.retrieve("alpha", [kid], {kid: {"vec_db": h.vec_db}})
        assert sparse_before
        cached_corpus = next(iter(sparse._bm25_cache.values()))
        models.alt.gate = asyncio.Event()
        build = await v.create(kid, "alternative")
        j = build["id"]
        await models.alt.enter.wait()
        assert (await m.retrieve("alpha", ["资料"]))["results"]
        assert await v.create(kid, "alternative") == {"id": j, "reused": True}
        models.alt.gate.set()
        await v.jobs[kid, j]
        models.alt.gate = None
        assert next(x for x in await v.listing(kid) if x["id"] == j)["dimension"] == 64
        with pytest.raises(ValueError, match="试搜"):
            await v.activate(kid, j)
        hits = await v.trial(kid, j, "alpha")
        assert set(x["chunk_id"] for x in hits) == set(x["chunk_id"] for x in old)
        n = models.alt.calls
        assert (await v.create(kid, "alternative"))["reused"] and models.alt.calls == n
        await v.activate(kid, j)
        assert h.kb.embedding_provider_id == "alternative"
        assert h.kb.vector_generation == j
        # 仅替换向量文件时仍共享正文库，原有稀疏语料和分数可继续使用。
        assert h.vec_db.document_storage is storage
        assert await sparse.retrieve("alpha", [kid], {kid: {"vec_db": h.vec_db}}) == sparse_before
        assert next(iter(sparse._bm25_cache.values())) is cached_corpus
        assert (await m.retrieve("alpha", ["资料"]))["results"]
        assert await h.get_chunks_by_doc_id(doc.doc_id) == old
        with pytest.raises(ValueError, match="正在使用"):
            await v.delete(kid, j, j)
        await m.terminate()
        m = KnowledgeBaseManager(models, tmp_path)
        await m.initialize()
        v = IndexVersions(m)
        h = await m.get_kb(kid)
        assert (
            h.kb.vector_generation == j
            and (await m.retrieve("alpha", ["资料"]))["results"]
        )
        assert (await v.create(kid, "dense"))["id"] == "legacy"
        await v.trial(kid, "legacy", "beta")
        await v.activate(kid, "legacy")
        assert h.kb.embedding_provider_id == "dense"
        await h.upload_document(
            "second.md", None, "md", pre_chunked_text=["another fact"]
        )
        assert next(x for x in await v.listing(kid) if x["id"] == j)["stale"]
        with pytest.raises(ValueError, match="资料已变化"):
            await v.activate(kid, j)
        with pytest.raises(ValueError, match="确认"):
            await v.delete(kid, j, "wrong")
        await v.delete(kid, j, j)
        assert not index_path(h.kb_dir, j).exists()
        assert len(await h.get_chunks_by_doc_id(doc.doc_id)) == 2
    finally:
        await v.close()
        await m.terminate()


async def test_broken_same_model_candidate_is_rebuilt(tmp_path):
    models = Models()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("文档", embedding_provider_id="dense")
        k = h.kb.kb_id
        await h.upload_document("sample.md", None, "md", pre_chunked_text=["alpha"])
        j = (await v.create(k, "alternative"))["id"]
        await v.jobs[k, j]
        index_path(h.kb_dir, j).write_bytes(b"test-incomplete-index")
        new = await v.create(k, "alternative")
        assert not new["reused"] and new["id"] != j
        await v.jobs[k, new["id"]]
        assert await v.trial(k, new["id"], "alpha")
        assert h.kb.vector_generation == "legacy"
        assert (await m.retrieve("alpha", ["文档"]))["results"]
    finally:
        await v.close()
        await m.terminate()


async def test_failure_cancel_same_dim_fingerprint(tmp_path):
    models = Models()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("manual", embedding_provider_id="dense")
        k = h.kb.kb_id
        await h.upload_document("doc.md", None, "md", pre_chunked_text=["test fact"])
        models.alt.fail = True
        j = (await v.create(k, "alternative"))["id"]
        await v.jobs[k, j]
        assert next(x for x in await v.listing(k) if x["id"] == j)["state"] == "failed"
        models.alt.fail = False
        models.alt.gate = asyncio.Event()
        j = (await v.create(k, "alternative"))["id"]
        await models.alt.enter.wait()
        await v.cancel(k, j)
        assert (
            next(x for x in await v.listing(k) if x["id"] == j)["state"] == "cancelled"
        )
        models.alt.gate = None
        j = (await v.create(k, "alternative"))["id"]
        await v.jobs[k, j]
        await v.trial(k, j, "test")
        models.alt.client.model.model_name = "candidate-2"
        with pytest.raises(ValueError, match="指纹"):
            await v.activate(k, j)
        assert (
            h.kb.vector_generation == "legacy"
            and (await m.retrieve("test", ["manual"]))["results"]
        )
    finally:
        await v.close()
        await m.terminate()


async def test_delete_version_preserves_file_on_catalog_failure(tmp_path, monkeypatch):
    m = KnowledgeBaseManager(Models(), tmp_path)
    await m.initialize()
    versions = IndexVersions(m)
    try:
        helper = await m.create_kb("资料", embedding_provider_id="dense")
        kid = helper.kb.kb_id
        await helper.upload_document("a.md", None, "md", pre_chunked_text=["alpha"])
        ident = (await versions.create(kid, "alternative"))["id"]
        await versions.jobs[kid, ident]
        candidate = index_path(helper.kb_dir, ident)
        before = candidate.read_bytes()
        active = index_path(helper.kb_dir, "legacy").read_bytes()

        def fail_catalog(*_args):
            raise OSError("离线目录写入失败")

        with monkeypatch.context() as isolated:
            isolated.setattr(index_versions, "_save", fail_catalog)
            with pytest.raises(ValueError, match="文件未改动"):
                await versions.delete(kid, ident, ident)
        assert candidate.read_bytes() == before
        assert any(row["id"] == ident for row in await versions.listing(kid))

        unlink = Path.unlink

        def fail_candidate(path, *args, **kwargs):
            if path == candidate:
                raise OSError("离线索引清理失败")
            return unlink(path, *args, **kwargs)

        with monkeypatch.context() as isolated:
            isolated.setattr(Path, "unlink", fail_candidate)
            with pytest.raises(ValueError, match="版本记录已恢复"):
                await versions.delete(kid, ident, ident)
        assert candidate.read_bytes() == before
        assert any(row["id"] == ident for row in await versions.listing(kid))

        await versions.delete(kid, ident, ident)
        assert not candidate.exists()
        assert all(row["id"] != ident for row in await versions.listing(kid))
        assert index_path(helper.kb_dir, "legacy").read_bytes() == active
        assert (await m.retrieve("alpha", ["资料"]))["results"]
    finally:
        await versions.close()
        await m.terminate()


async def test_no_new_version_build_can_escape_close(tmp_path, monkeypatch):
    manager = KnowledgeBaseManager(Models(), tmp_path)
    await manager.initialize()
    versions = IndexVersions(manager)
    release, entered = asyncio.Event(), asyncio.Event()
    pending = None
    try:
        helper = await manager.create_kb("资料", embedding_provider_id="dense")
        kid = helper.kb.kb_id
        await helper.upload_document("a.md", None, "md", pre_chunked_text=["alpha"])
        before = await versions.listing(kid)
        path = index_path(helper.kb_dir, "legacy")
        original = path.read_bytes()
        real_model = versions._model

        async def waiting_model(ref):
            entered.set()
            await release.wait()
            return await real_model(ref)

        monkeypatch.setattr(versions, "_model", waiting_model)
        pending = asyncio.create_task(versions.create(kid, "alternative"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        await versions.close()
        release.set()
        with pytest.raises(ValueError, match="停止"):
            await asyncio.wait_for(pending, timeout=5)
        with pytest.raises(ValueError, match="停止"):
            await versions.create(kid, "alternative")
        assert not versions.jobs
        assert await versions.listing(kid) == before
        assert path.read_bytes() == original
    finally:
        release.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)
        await versions.close()
        await manager.terminate()
