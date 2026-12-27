"""隔离审查断言：只用临时数据库、离线模型替身与故障注入。"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from kira_plugin_knowledge_base.adapters.providers import KiraEmbedding
from kira_plugin_knowledge_base.application.corrections import ChunkCorrections
from kira_plugin_knowledge_base.application.dashboard import KnowledgeBaseService, KnowledgeBaseServiceError
from kira_plugin_knowledge_base.application.index_versions import IndexVersions
from kira_plugin_knowledge_base.application.multipart import MultiDict
from kira_plugin_knowledge_base.engine.db.vec_db.faiss_impl.chunk_edit import _vector_at
from kira_plugin_knowledge_base.engine.knowledge_base.index_identity import index_path
from kira_plugin_knowledge_base.engine.knowledge_base.kb_helper import KBHelper
from kira_plugin_knowledge_base.engine.knowledge_base.kb_mgr import KnowledgeBaseManager
from kira_plugin_knowledge_base.engine.knowledge_base.models import KnowledgeBase
from kira_plugin_knowledge_base.engine.ports import KnowledgeBaseUploadError
from kira_plugin_knowledge_base.tests.host_fixture import make_app
from kira_plugin_knowledge_base.tests.offline import Providers
from kira_plugin_knowledge_base.tests.test_index_versions import Models

PREFIX = "/api/plugin/kira_plugin_knowledge_base"


async def _candidate(manager, versions):
    h = await manager.create_kb("测试资料", embedding_provider_id="dense")
    doc = await h.upload_document("sample.md", None, "md", pre_chunked_text=["alpha one", "beta two"])
    kid = h.kb.kb_id
    version = (await versions.create(kid, "alternative"))["id"]
    await versions.jobs[kid, version]
    await versions.trial(kid, version, "alpha")
    return h, doc, version


@pytest.mark.parametrize("dimension", [64, 256])
async def test_switched_index_applies_corrected_vector_only_to_active_file(tmp_path, monkeypatch, dimension):
    models = Models()
    monkeypatch.setattr(models.alt, "get_dim", lambda: dimension)
    manager = KnowledgeBaseManager(models, tmp_path)
    await manager.initialize()
    versions = IndexVersions(manager)
    try:
        h, doc, version = await _candidate(manager, versions)
        kid = h.kb.kb_id
        old = index_path(h.kb_dir, "legacy")
        old_bytes = old.read_bytes()
        active = index_path(h.kb_dir, version)
        active_bytes = active.read_bytes()
        await versions.activate(kid, version)
        chunk = (await h.get_chunks_by_doc_id(doc.doc_id))[0]["chunk_id"]
        patch = ChunkCorrections(manager)
        info = await patch.get(kid, doc.doc_id, chunk)
        result = await patch.apply(kid, doc.doc_id, chunk, "gamma corrected", info["revision"])
        assert result["content"] == "gamma corrected"
        assert old.read_bytes() == old_bytes, "订正不得改写退役的向量文件"
        assert active.read_bytes() != active_bytes, "当前代向量文件应该被订正"
        db = h.vec_db
        assert db.chunk_editor.embeddings is db.embedding_storage
        row = await db.document_storage.get_document_by_doc_id(chunk)
        persisted = db.embedding_storage._read_index(str(active))
        expected = await models.alt.get_embedding("sample\n\ngamma corrected")
        np.testing.assert_allclose(_vector_at(persisted, row["id"]), expected, rtol=1e-6)
    finally:
        await versions.close()
        await manager.terminate()


async def test_activation_cancel_after_commit_keeps_memory_and_sqlite_on_same_generation(tmp_path, monkeypatch):
    manager = KnowledgeBaseManager(Models(), tmp_path)
    await manager.initialize()
    versions = IndexVersions(manager)
    release, committed = asyncio.Event(), asyncio.Event()
    try:
        h, _, version = await _candidate(manager, versions)
        kid = h.kb.kb_id
        source = manager.kb_db.get_db

        @asynccontextmanager
        async def paused_cleanup():
            async with source() as session:
                yield session
            committed.set()
            await release.wait()

        monkeypatch.setattr(manager.kb_db, "get_db", paused_cleanup)
        task = asyncio.create_task(versions.activate(kid, version))
        try:
            await asyncio.wait_for(committed.wait(), 5)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        monkeypatch.setattr(manager.kb_db, "get_db", source)
        disk = await manager.kb_db.get_kb_by_id(kid)
        assert disk.vector_generation == version
        assert h.kb.vector_generation == disk.vector_generation
        assert h.vec_db.index_store_path == str(index_path(h.kb_dir, version))
    finally:
        release.set()
        await versions.close()
        await manager.terminate()


async def test_boot_keeps_all_previously_created_libraries(tmp_path, monkeypatch):
    manager = KnowledgeBaseManager(Providers(), tmp_path)
    await manager._init_kb_database()

    async def no_model_connect(_):
        return None

    monkeypatch.setattr(KBHelper, "initialize", no_model_connect)
    try:
        async with manager.kb_db.get_db() as session, session.begin():
            session.add_all(KnowledgeBase(kb_name=f"Library {i:03d}", vector_fingerprint="offline") for i in range(101))
        assert await manager.kb_db.count_kbs() == 101
        await manager.load_kbs()
        assert {h.kb.kb_name for h in manager.kb_insts.values()} == {f"Library {i:03d}" for i in range(101)}
    finally:
        await manager.terminate()


def _http_library(c, name, **kwargs):
    out = c.post(PREFIX + "/knowledge-bases", json={"kb_name": name, "embedding_provider_id": "embedding:demo:embedding", **kwargs})
    assert out.status_code == 200, out.text
    return out.json()["data"]


def test_malformed_json_gets_controlled_bad_request(tmp_path):
    with TestClient(make_app(tmp_path), raise_server_exceptions=False) as c:
        bad = c.post(PREFIX + "/knowledge-bases", content="{", headers={"content-type": "application/json"})
        assert bad.status_code == 400, bad.text
        assert c.get(PREFIX + "/knowledge-bases").json()["data"]["total"] == 0


def test_null_optional_library_defaults_do_not_crash(tmp_path):
    with TestClient(make_app(tmp_path), raise_server_exceptions=False) as c:
        kb = _http_library(c, "Optional fields", chunk_size=None, chunk_overlap=None)
        assert (kb["chunk_size"], kb["chunk_overlap"]) == (512, 50)


def test_partial_chunk_settings_use_the_actual_library_defaults(tmp_path):
    with TestClient(make_app(tmp_path), raise_server_exceptions=False) as c:
        kb = _http_library(c, "Short chunks", chunk_size=64, chunk_overlap=8)
        uri = PREFIX + "/knowledge-bases/" + kb["kb_id"]
        bad = c.put(uri, json={"chunk_overlap": 80})
        assert bad.status_code == 400, bad.text
        assert c.get(uri).json()["data"]["chunk_overlap"] == 8


def test_conflicting_rename_leaves_live_helper_unchanged(tmp_path):
    with TestClient(make_app(tmp_path), raise_server_exceptions=False) as c:
        original = _http_library(c, "Original")
        _http_library(c, "Existing")
        uri = PREFIX + "/knowledge-bases/" + original["kb_id"]
        bad = c.put(uri, json={"kb_name": "Existing"})
        assert c.get(uri).json()["data"]["kb_name"] == "Original"
        assert bad.status_code == 400, bad.text


@pytest.mark.parametrize("during_shutdown", [True, False])
async def test_upload_staging_is_cleaned_if_request_cannot_be_admitted(tmp_path, during_shutdown):
    entered, release = asyncio.Event(), asyncio.Event()

    class File:
        filename = "sample.md"

        async def save(self, dest, *, max_bytes):
            saved = Path(dest).write_bytes(b"small offline fixture")
            entered.set()
            await release.wait()
            return saved

    async def should_not_process(*args, **kwargs):
        pytest.fail("未接纳的上传不能进入后台")

    async def get_kb(kb_id):
        return SimpleNamespace(upload_document=should_not_process)

    service = KnowledgeBaseService(SimpleNamespace(get_kb=get_kb), tmp_path)
    task = asyncio.create_task(service.upload_document(content_type="multipart/form-data", form_data={"kb_id": "library"}, files=MultiDict([("file", File())])))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if during_shutdown:
            await service.close()
            release.set()
            with pytest.raises(KnowledgeBaseServiceError):
                await asyncio.wait_for(task, 5)
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        assert not list(tmp_path.iterdir())
        assert not service.upload_tasks
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await service.close()


@pytest.mark.parametrize("vectors", [["12"], [[float("nan"), 1]], [[1e100, 0]]])
async def test_embedding_adapter_rejects_malformed_or_unusable_vectors(vectors):
    async def embed(_):
        return vectors

    with pytest.raises(ValueError):
        await KiraEmbedding(SimpleNamespace(embed=embed), 2).get_embeddings(["probe"])


async def test_invalid_vector_is_rejected_before_any_vector_or_text_mutation(tmp_path, monkeypatch):
    manager = KnowledgeBaseManager(Providers(), tmp_path)
    await manager.initialize()
    try:
        h = await manager.create_kb("Vector limits", embedding_provider_id="dense")
        db = h.vec_db

        async def get_invalid(texts):
            return [[float("inf")] + [0] * (db.embedding_storage.dimension - 1) for _ in texts]

        monkeypatch.setattr(db.embedding_provider, "get_embeddings", get_invalid)
        with pytest.raises(KnowledgeBaseUploadError):
            await db.insert_batch(["positive, deterministic storage fixture"], ids=["chunk"])
        assert await db.count_documents() == 0
        assert db.embedding_storage.index.ntotal == 0
    finally:
        await manager.terminate()


async def test_faiss_retrieve_top_k_compatibility_and_delete_returns_bool(tmp_path):
    manager = KnowledgeBaseManager(Providers(), tmp_path)
    await manager.initialize()
    try:
        h = await manager.create_kb("FAISS interface", embedding_provider_id="dense")
        db = h.vec_db
        ids = await db.insert_batch(["alpha", "bravo"], ids=["alpha-chunk", "bravo-chunk"])
        assert isinstance(ids, list) and len(ids) == 2
        assert all(isinstance(row_id, int) for row_id in ids)

        top = await db.retrieve("alpha", top_k=1)
        legacy = await db.retrieve("alpha", k=1)
        assert len(top) == 1 and len(legacy) == 1
        assert top[0].data["doc_id"] == legacy[0].data["doc_id"]

        with pytest.raises(TypeError, match="Specify only one of top_k and k"):
            await db.retrieve("alpha", top_k=1, k=1)

        assert await db.delete("alpha-chunk") is True
        assert await db.delete("alpha-chunk") is False
        assert await db.delete("missing-chunk") is False
        remaining = await db.retrieve("alpha", top_k=5)
        assert all(result.data["doc_id"] != "alpha-chunk" for result in remaining)
    finally:
        await manager.terminate()


async def test_rank_fusion_dense_weight_override_and_validation():
    import json

    from kira_plugin_knowledge_base.engine.db.vec_db.base import Result
    from kira_plugin_knowledge_base.engine.knowledge_base.retrieval.rank_fusion import RankFusion
    from kira_plugin_knowledge_base.engine.knowledge_base.retrieval.sparse_retriever import SparseResult

    dense = [Result(0.99, {
        "doc_id": "dense-best",
        "text": "dense",
        "metadata": json.dumps({"chunk_index": 0, "kb_doc_id": "doc-dense", "kb_id": "kb"}),
    })]
    sparse = [SparseResult(
        chunk_index=0, chunk_id="sparse-best", doc_id="doc-sparse", kb_id="kb",
        content="sparse", score=10.0, rank=1,
    )]
    fusion = RankFusion(None)
    default = await fusion.fuse(dense, sparse)
    assert [r.chunk_id for r in default] == ["dense-best", "sparse-best"]
    tuned = await fusion.fuse(dense, sparse, dense_weight=0.2)
    assert [r.chunk_id for r in tuned] == ["sparse-best", "dense-best"]
    assert tuned[0].score == pytest.approx(0.8)
    with pytest.raises(ValueError, match="dense_weight"):
        await fusion.fuse(dense, sparse, dense_weight=-0.1)
    with pytest.raises(ValueError, match="dense_weight"):
        await fusion.fuse(dense, sparse, dense_weight=1.1)


@pytest.mark.parametrize("whole_document", [False, True])
async def test_delete_index_io_failure_leaves_text_and_vectors_unchanged(
    tmp_path, monkeypatch, whole_document,
):
    manager = KnowledgeBaseManager(Providers(), tmp_path)
    await manager.initialize()
    try:
        h = await manager.create_kb("Delete consistency", embedding_provider_id="dense")
        doc = await h.upload_document("a.md", None, "md", pre_chunked_text=["alpha", "bravo"])
        ident = (await h.get_chunks_by_doc_id(doc.doc_id))[0]["chunk_id"]
        db = h.vec_db
        count = db.embedding_storage.index.ntotal
        path = Path(db.index_store_path)
        original = path.read_bytes()

        def blocked(*args, **kwargs):
            raise OSError("临时夹具拒绝持久化这个索引")

        monkeypatch.setattr(db.embedding_storage, "_write_index", blocked)
        with pytest.raises(OSError):
            if whole_document:
                await h.delete_document(doc.doc_id)
            else:
                await db.delete(ident)
        assert await h.get_document(doc.doc_id) is not None
        assert await db.document_storage.get_document_by_doc_id(ident)
        assert db.embedding_storage.index.ntotal == count
        assert path.read_bytes() == original
    finally:
        await manager.terminate()


async def test_scoped_documents_and_chunks_preserve_unrelated_documents(tmp_path):
    manager = KnowledgeBaseManager(Providers(), tmp_path)
    await manager.initialize()
    try:
        owner = await manager.create_kb("Owner", embedding_provider_id="dense")
        other = await manager.create_kb("Other", embedding_provider_id="dense")
        a = await owner.upload_document("a.md", None, "md", pre_chunked_text=["alpha"])
        b = await owner.upload_document("b.md", None, "md", pre_chunked_text=["bravo"])
        chunk = (await owner.get_chunks_by_doc_id(a.doc_id))[0]["chunk_id"]
        assert await other.get_document(a.doc_id) is None
        with pytest.raises(ValueError, match="文档不存在"):
            await other.delete_document(a.doc_id)
        with pytest.raises(ValueError, match="找不到此文本块"):
            await owner.delete_chunk(chunk, b.doc_id)
        assert await owner.get_document(a.doc_id) is not None
        assert await owner.get_chunk_count_by_doc_id(a.doc_id) == 1
        assert await owner.get_chunk_count_by_doc_id(b.doc_id) == 1
        await owner.delete_chunk(chunk, a.doc_id)
        assert await owner.get_chunk_count_by_doc_id(a.doc_id) == 0
        assert await owner.get_chunk_count_by_doc_id(b.doc_id) == 1
        await owner.delete_document(b.doc_id)
        assert await owner.get_document(b.doc_id) is None
        assert owner.vec_db.embedding_storage.index.ntotal == 0
    finally:
        await manager.terminate()


async def test_delete_restores_disk_if_flushed_document_transaction_rolls_back(tmp_path, monkeypatch):
    manager = KnowledgeBaseManager(Providers(), tmp_path)
    await manager.initialize()
    try:
        h = await manager.create_kb("Rollback", embedding_provider_id="dense")
        doc = await h.upload_document("a.md", None, "md", pre_chunked_text=["alpha", "bravo"])
        chunk = (await h.get_chunks_by_doc_id(doc.doc_id))[0]
        db = h.vec_db
        path = Path(db.index_store_path)
        original = path.read_bytes()
        transaction = db.document_storage._document_transaction

        @asynccontextmanager
        async def rollback():
            async with transaction() as session:
                yield session
                assert path.read_bytes() != original, "已成功替换候选文件才模拟正文失败"
                raise OSError("离线夹具模拟正文事务撤销")

        monkeypatch.setattr(db.document_storage, "_document_transaction", rollback)
        with pytest.raises(OSError, match="正文事务撤销"):
            await db.delete(chunk["chunk_id"])
        assert path.read_bytes() == original
        assert db.embedding_storage.index.ntotal == 2
        assert (await db.document_storage.get_document_by_doc_id(chunk["chunk_id"]))["text"] == chunk["content"]
    finally:
        await manager.terminate()


@pytest.mark.parametrize("stage", ["lookup", "embedding", "rerank"])
def test_create_probe_uses_controlled_diagnostic(tmp_path, monkeypatch, caplog, stage):
    from unittest.mock import AsyncMock

    app = make_app(tmp_path)
    marker = "offline-private-diagnostic"
    failed = AsyncMock(side_effect=ValueError(marker))
    embedding, rerank = "embedding:demo:embedding", "rerank:demo:rerank"
    with TestClient(app) as client:
        models = app.state.plugin.manager.provider_manager
        if stage == "lookup":
            monkeypatch.setattr(models, "get_provider_by_id", failed)
        else:
            adapter = client.portal.call(models.get_provider_by_id, rerank if stage == "rerank" else embedding)
            monkeypatch.setattr(adapter, "rerank" if stage == "rerank" else "get_embedding", failed)
        result = client.post(PREFIX + "/knowledge-bases", json={
            "kb_name": "不会创建的资料",
            "embedding_provider_id": embedding,
            "rerank_provider_id": rerank if stage == "rerank" else None,
        })
        assert result.status_code == 400
        assert ("测试重排序模型失败" if stage == "rerank" else "测试嵌入模型失败") in result.json()["detail"]
        assert marker not in result.text
        assert all(marker not in repr(vars(record)) for record in caplog.records)
        assert "模型验证失败" in caplog.text
        failed.assert_awaited_once()
        assert client.get(PREFIX + "/knowledge-bases").json()["data"]["total"] == 0


@pytest.mark.parametrize("owns_connection", [False, True])
async def test_trial_never_concludes_pending_edit(tmp_path, owns_connection):
    from ..engine.db.vec_db.faiss_impl.chunk_edit import body_hash
    from ..engine.db.vec_db.faiss_impl.document_storage import PendingChunkEdit

    manager = KnowledgeBaseManager(Models(), tmp_path)
    await manager.initialize()
    versions = IndexVersions(manager)
    try:
        h, doc, version = await _candidate(manager, versions)
        kid = h.kb.kb_id
        await versions.activate(kid, version)
        db = h.vec_db
        path = Path(db.index_store_path)
        previous = path.read_bytes()
        chunk = (await h.get_chunks_by_doc_id(doc.doc_id))[0]
        row = await db.document_storage.get_document_by_doc_id(chunk["chunk_id"])
        vector = _vector_at(db.embedding_storage.index, row["id"])
        async with db.document_storage.get_session() as session, session.begin():
            session.add(PendingChunkEdit(
                row_id=row["id"], chunk_id=row["doc_id"], index_file=path.name,
                text_hash=body_hash(row["text"]), vector=vector.astype("<f4").tobytes(),
            ))
        if owns_connection:
            h.vec_db = None
        try:
            with pytest.raises(ValueError, match="未完成的订正"):
                await versions.trial(kid, version, "alpha")
        finally:
            h.vec_db = db
        async with db.document_storage.get_session() as session:
            assert await session.get(PendingChunkEdit, 1) is not None
        assert path.read_bytes() == previous
    finally:
        await versions.close()
        await manager.terminate()


@pytest.mark.parametrize("read_outcome", ["confirmed", "read_error", "read_cancelled"])
async def test_delete_post_commit_error_does_not_restore_stale_vectors(tmp_path, monkeypatch, read_outcome):
    from unittest.mock import AsyncMock

    manager = KnowledgeBaseManager(Providers(), tmp_path)
    await manager.initialize()
    try:
        h = await manager.create_kb("Commit outcome", embedding_provider_id="dense")
        doc = await h.upload_document("a.md", None, "md", pre_chunked_text=["alpha", "bravo"])
        chunk = (await h.get_chunks_by_doc_id(doc.doc_id))[0]
        db = h.vec_db
        path = Path(db.index_store_path)
        original = path.read_bytes()
        transaction = db.document_storage._document_transaction

        @asynccontextmanager
        async def cleanup_failed():
            async with transaction() as session:
                yield session
            raise OSError("离线夹具模拟提交后清理失败")

        monkeypatch.setattr(db.document_storage, "_document_transaction", cleanup_failed)
        if read_outcome == "confirmed":
            await db.delete(chunk["chunk_id"])
            assert db.embedding_storage.index.ntotal == 1
        else:
            if read_outcome == "read_cancelled":
                async def interrupted_read(_):
                    task = asyncio.current_task()
                    assert task is not None
                    task.cancel()
                    await asyncio.Event().wait()

                monkeypatch.setattr(db.document_storage, "count_document_ids", interrupted_read)
                error = pytest.raises(asyncio.CancelledError)
            else:
                monkeypatch.setattr(db.document_storage, "count_document_ids", AsyncMock(side_effect=OSError))
                error = pytest.raises(OSError, match="无法确认删除后的正文与索引一致")
            with error:
                await db.delete(chunk["chunk_id"])
            with pytest.raises(ValueError, match="请检查或重建索引"):
                db.chunk_editor.require_ready()
            with pytest.raises(ValueError, match="请检查或重建索引"):
                await db.chunk_editor.recover()
        assert await db.document_storage.get_document_by_doc_id(chunk["chunk_id"]) is None
        assert path.read_bytes() != original
        assert db.embedding_storage._read_index(str(path)).ntotal == 1
    finally:
        await manager.terminate()


@pytest.mark.parametrize("kind", ["import", "import-url"])
def test_explicit_null_import_options_use_existing_defaults(tmp_path, monkeypatch, kind):
    from unittest.mock import AsyncMock
    from ..engine.knowledge_base import kb_helper

    monkeypatch.setattr(kb_helper, "extract_text_from_url", AsyncMock(return_value="供离线验证的网页正文。"))
    app = make_app(tmp_path)
    with TestClient(app) as client:
        created = client.post(PREFIX + "/knowledge-bases", json={
            "kb_name": "导入默认参数", "embedding_provider_id": "embedding:demo:embedding",
        })
        assert created.status_code == 200
        path = PREFIX + "/knowledge-bases/" + created.json()["data"]["kb_id"]
        controls = {"batch_size": None, "tasks_limit": None, "max_retries": None}
        if kind == "import-url":
            assert client.put(PREFIX + "/tavily-key", json={"key": "offline-fixture"}).status_code == 200
            data = {"url": "https://example.invalid/article", **controls}
        else:
            data = {"documents": [{"file_name": "a.md", "chunks": ["正常导入这段文字。"]}], **controls}
        submitted = client.post(path + "/documents/" + kind, json=data)
        assert submitted.status_code == 200
        task_id = submitted.json()["data"]["task_id"]
        client.portal.call(app.state.plugin.service.wait_for_idle)
        polled = client.get(PREFIX + "/knowledge-bases/tasks/" + task_id).json()["data"]
        assert polled["task_id"] == task_id
        assert polled["status"] == "completed" and polled["result"]["success_count"] == 1
