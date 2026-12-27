import asyncio
import shutil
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


class CompatibleEmbedding(OfflineEmbedding):
    def __init__(self, name, mode="same"):
        self.calls = 0
        self.mode = mode
        self.fail = False
        self.client = SimpleNamespace(
            model=SimpleNamespace(model_name=name, model_config={})
        )

    async def get_embeddings(self, texts):
        self.calls += 1
        if self.fail:
            raise ValueError("离线故障")
        vectors = await super().get_embeddings(texts)
        if self.mode == "negative":
            return [[-value for value in vector] for vector in vectors]
        if self.mode == "scaled":
            return [[value * 0.5 for value in vector] for vector in vectors]
        return vectors


class VerifyModels(Models):
    def __init__(self):
        super().__init__()
        self.compatible = CompatibleEmbedding("compatible-1")
        self.compatible2 = CompatibleEmbedding("compatible-2")
        self.negative = CompatibleEmbedding("negative-1", "negative")
        self.scaled = CompatibleEmbedding("scaled-1", "scaled")

    async def get_provider_by_id(self, ref):
        if ref == "compatible":
            return self.compatible
        if ref == "compatible2":
            return self.compatible2
        if ref == "negative":
            return self.negative
        if ref == "scaled":
            return self.scaled
        return await super().get_provider_by_id(ref)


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


async def test_verify_reuse_and_persist_report(tmp_path):
    models = VerifyModels()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("资料", embedding_provider_id="dense")
        kid = h.kb.kb_id
        doc = await h.upload_document(
            "input.md", None, "md", pre_chunked_text=["alpha one", "beta two"]
        )
        assert doc.chunk_count == 2
        old_index = index_path(h.kb_dir, "legacy").read_bytes()
        before = await v.listing(kid)

        report = await v.verify(kid, "legacy", "compatible")
        assert report["passed"] and not report["already"]
        assert report["version"] is None and not report["created"]
        assert report["metrics"]["sample_size"] == 2
        assert report["metrics"]["mean_cosine"] > 0.999
        checks = {check["key"]: check for check in report["checks"]}
        assert checks["self_topk"]["passed"]
        assert await v.listing(kid) == before
        assert index_path(h.kb_dir, "legacy").read_bytes() == old_index

        # confirm=True 会重新抽样；模型在确认前改变时不能创建版本。
        models.compatible.mode = "negative"
        failed = await v.verify(kid, "legacy", "compatible", confirm=True)
        assert not failed["passed"] and not failed["created"]
        assert await v.listing(kid) == before
        models.compatible.mode = "same"

        created = await v.verify(kid, "legacy", "compatible", confirm=True)
        assert created["passed"] and created["created"] and not created["existing"]
        new = created["version"]
        assert new["state"] == "ready" and not new["tested"]
        assert new["reused_from"] == "legacy"
        assert new["previous_bindings"][0]["model"] == "dense"
        assert new["previous_bindings"][0]["fingerprint"] == h.kb.vector_fingerprint
        assert new["verification"]["passed"]
        assert new["verification"]["already"] is False
        assert index_path(h.kb_dir, new["id"]).read_bytes() == old_index
        listing = await v.listing(kid)
        assert next(x for x in listing if x["id"] == "legacy")["active"]
        stored = next(x for x in listing if x["id"] == new["id"])
        assert stored["verification"]["metrics"]["sample_size"] == 2
        assert h.kb.embedding_provider_id == "dense"
        assert h.kb.vector_generation == "legacy"

        # 同目标再次确认复用已有版本，不重复创建。
        again = await v.verify(kid, "legacy", "compatible", confirm=True)
        assert again["passed"] and not again["created"] and again["existing"]
        assert again["version"]["id"] == new["id"]

        same = await v.verify(kid, new["id"], "compatible", confirm=True)
        assert same["passed"] and same["already"]
        assert not same["created"] and not same["existing"] and same["version"] is None
        assert await v.listing(kid) == listing

        with pytest.raises(ValueError, match="试搜"):
            await v.activate(kid, new["id"])
        assert await v.trial(kid, new["id"], "alpha")
        await v.activate(kid, new["id"])
        assert h.kb.embedding_provider_id == "compatible"
        assert h.kb.vector_generation == new["id"]
        assert index_path(h.kb_dir, "legacy").read_bytes() == old_index
        assert next(x for x in await v.listing(kid) if x["id"] == "legacy")["state"] == "ready"
        activated = await v.listing(kid)
        active_confirm = await v.verify(kid, new["id"], "compatible", confirm=True)
        assert active_confirm["passed"] and active_confirm["already"]
        assert not active_confirm["created"] and not active_confirm["existing"]
        assert active_confirm["version"] is None
        assert await v.listing(kid) == activated
        already = await v.verify(kid, new["id"], "compatible")
        assert already["passed"] and already["already"]
        assert already["version"] is None
    finally:
        await v.close()
        await m.terminate()


async def test_verify_reuse_preserves_binding_chain(tmp_path):
    models = VerifyModels()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("资料", embedding_provider_id="dense")
        kid = h.kb.kb_id
        await h.upload_document(
            "input.md", None, "md", pre_chunked_text=["alpha one", "beta two"]
        )
        first = await v.verify(kid, "legacy", "compatible", confirm=True)
        assert first["created"]
        first_id = first["version"]["id"]
        second = await v.verify(kid, first_id, "compatible2", confirm=True)
        assert second["created"]
        chain = second["version"]["previous_bindings"]
        assert [item["model"] for item in chain] == ["dense", "compatible"]
        assert chain[0]["version"] == "legacy"
        assert chain[1]["version"] == first_id
        assert chain[1]["fingerprint"] == first["version"]["fingerprint"]
        assert second["version"]["reused_from"] == first_id
        assert second["version"]["verification"]["passed"]
    finally:
        await v.close()
        await m.terminate()


async def test_verify_rejects_dimension_and_vector_mismatch(tmp_path):
    models = VerifyModels()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("资料", embedding_provider_id="dense")
        kid = h.kb.kb_id
        await h.upload_document(
            "input.md", None, "md", pre_chunked_text=["alpha one", "beta two"]
        )
        before = await v.listing(kid)

        dimension = await v.verify(kid, "legacy", "alternative")
        checks = {check["key"]: check for check in dimension["checks"]}
        assert not dimension["passed"] and not checks["dimension"]["passed"]
        assert dimension["reason"].startswith("向量维度不同")
        assert dimension["version"] is None and not dimension["created"]

        negative = await v.verify(kid, "legacy", "negative", confirm=True)
        failed = {check["key"]: check for check in negative["checks"] if not check["passed"]}
        assert not negative["passed"] and not negative["created"]
        assert "mean_cosine" in failed and "min_cosine" in failed
        assert "mean_rel_l2" in failed and "max_rel_l2" in failed
        assert await v.listing(kid) == before

        scaled = await v.verify(kid, "legacy", "scaled")
        scaled_checks = {check["key"]: check for check in scaled["checks"]}
        assert not scaled["passed"]
        assert scaled_checks["mean_cosine"]["passed"]
        assert not scaled_checks["norm_ratio"]["passed"]
        assert not scaled_checks["mean_rel_l2"]["passed"]
        assert await v.listing(kid) == before
    finally:
        await v.close()
        await m.terminate()


async def test_verify_old_provider_unavailable_and_model_failure(tmp_path, monkeypatch):
    models = VerifyModels()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("资料", embedding_provider_id="dense")
        kid = h.kb.kb_id
        await h.upload_document(
            "input.md", None, "md", pre_chunked_text=["alpha one", "beta two"]
        )
        old_db = h.vec_db
        await old_db.close()
        h.vec_db = None
        real_get = models.get_provider_by_id

        async def without_dense(ref):
            if ref == "dense":
                return None
            return await real_get(ref)

        async def old_fail(*args, **kwargs):
            raise AssertionError("旧嵌入模型不应被调用")

        monkeypatch.setattr(models, "get_provider_by_id", without_dense)
        monkeypatch.setattr(models.ep, "get_embeddings", old_fail)

        report = await v.verify(kid, "legacy", "compatible")
        assert report["passed"] and not report["already"]
        created = await v.verify(kid, "legacy", "compatible", confirm=True)
        assert created["created"]
        new_id = created["version"]["id"]
        assert await v.trial(kid, new_id, "alpha")
        await v.activate(kid, new_id)
        assert h.kb.embedding_provider_id == "compatible"
        assert (await m.retrieve("alpha", ["资料"]))["results"]

        models.compatible.fail = True
        failure = await v.verify(kid, "legacy", "compatible")
        assert not failure["passed"] and not failure["created"]
        assert "目标模型计算抽样向量失败" in failure["reason"]
        failure_confirm = await v.verify(kid, "legacy", "compatible", confirm=True)
        assert not failure_confirm["passed"] and not failure_confirm["created"]
    finally:
        await v.close()
        await m.terminate()


async def test_verify_rejects_stale_and_empty(tmp_path):
    models = VerifyModels()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        empty = await m.create_kb("空库", embedding_provider_id="dense")
        empty_id = empty.kb.kb_id
        no_chunks = await v.verify(empty_id, "legacy", "alternative")
        assert not no_chunks["passed"]
        assert "还没有分块" in no_chunks["reason"]
        same = await v.verify(empty_id, "legacy", "dense")
        assert same["passed"] and same["already"]
        same_confirm = await v.verify(empty_id, "legacy", "dense", confirm=True)
        assert same_confirm["passed"] and same_confirm["already"]
        assert not same_confirm["created"] and same_confirm["version"] is None

        built_empty = (await v.create(empty_id, "compatible"))["id"]
        await v.jobs[empty_id, built_empty]
        empty_listing = await v.listing(empty_id)
        empty_same = await v.verify(empty_id, built_empty, "compatible", confirm=True)
        assert empty_same["passed"] and empty_same["already"]
        assert not empty_same["created"] and empty_same["version"] is None
        assert await v.listing(empty_id) == empty_listing

        h = await m.create_kb("资料", embedding_provider_id="dense")
        kid = h.kb.kb_id
        await h.upload_document(
            "input.md", None, "md", pre_chunked_text=["alpha one", "beta two"]
        )
        built = (await v.create(kid, "compatible"))["id"]
        await v.jobs[kid, built]
        await h.upload_document(
            "second.md", None, "md", pre_chunked_text=["gamma three"]
        )
        stale = await v.verify(kid, built, "compatible")
        assert not stale["passed"] and not stale["created"]
        assert "资料已变化" in stale["reason"]
        stale_confirm = await v.verify(kid, built, "compatible", confirm=True)
        assert not stale_confirm["passed"] and not stale_confirm["created"]
    finally:
        await v.close()
        await m.terminate()


async def test_verify_rejects_outside_index_path_before_empty_reuse(tmp_path, monkeypatch):
    models = VerifyModels()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("空库", embedding_provider_id="dense")
        kid = h.kb.kb_id
        built = (await v.create(kid, "compatible"))["id"]
        await v.jobs[kid, built]
        source_path = index_path(h.kb_dir, built)
        outside = tmp_path / "outside.faiss"
        shutil.copy2(source_path, outside)
        real_index_path = index_versions.index_path

        def redirected(folder, version):
            return outside if version == built else real_index_path(folder, version)

        monkeypatch.setattr(index_versions, "index_path", redirected)
        report = await v.verify(kid, built, "compatible")
        assert not report["passed"] and not report["created"]
        assert report["reason"] == "版本路径无效。"
        checks = {check["key"]: check for check in report["checks"]}
        assert not checks["index"]["passed"]
    finally:
        await v.close()
        await m.terminate()


def test_verify_sample_size_tiers():
    cases = {
        0: 0,
        1: 1,
        32: 32,
        33: 32,
        1000: 32,
        1001: 64,
        10000: 64,
        10001: 128,
        100000: 128,
        100001: 256,
    }
    for total, expected in cases.items():
        assert index_versions._verify_sample_size(total) == expected


async def test_verify_dynamic_stratified_sample_and_independent_confirm(tmp_path):
    models = VerifyModels()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("资料", embedding_provider_id="dense")
        kid = h.kb.kb_id
        units = {
            "code.py": ("py", "def sample():\n    return 1\n"),
            "chinese.md": ("md", "这是一个用于测试向量兼容性的中文样本。"),
            "english.txt": ("txt", "This is an English sample for testing vector compatibility. "),
            "mixed.md": ("md", "这是 mixed 文本 sample 用于测试。 "),
        }
        lengths = [80, 100, 120, 140, 300, 500, 700, 900, 1100, 1300, 1500, 1700]
        for name, (file_type, unit) in units.items():
            unit = unit.strip()
            chunks = [
                (unit * (length // len(unit) + 1))[:length].strip()
                for length in lengths
            ]
            doc = await h.upload_document(name, None, file_type, pre_chunked_text=chunks)
            assert doc.chunk_count == 12
        before = await v.listing(kid)
        first = await v.verify(kid, "legacy", "compatible")
        assert first["passed"] and not first["already"]
        assert not first["created"] and first["version"] is None
        assert first["phase"] == "verify"
        assert not first["forced"] and not first["fingerprint_match"]
        assert not first["force_rebuild"]
        assert first["thresholds"]["sample_size"] == 32
        assert first["metrics"]["sample_size"] == 32
        assert first["metrics"]["total_chunks"] == 48
        assert first["metrics"]["documents_total"] == 4
        assert first["metrics"]["documents_sampled"] == 4
        assert first["metrics"]["kinds_total"] == ["code", "en", "mixed", "zh"]
        assert first["metrics"]["kinds_sampled"] == ["code", "en", "mixed", "zh"]
        assert first["metrics"]["lengths_total"] == ["long", "medium", "short"]
        assert first["metrics"]["lengths_sampled"] == ["long", "medium", "short"]
        first_digest = first["metrics"]["sample_digest"]
        assert first_digest
        assert await v.listing(kid) == before

        second = await v.verify(kid, "legacy", "compatible", confirm=True)
        assert second["passed"] and second["created"]
        stored = second["version"]["verification"]
        assert stored["phase"] == "confirm" and not stored["forced"]
        assert stored["metrics"]["sample_digest"] != first_digest
        assert stored["metrics"]["sample_seed"] != first["metrics"]["sample_seed"]
        assert stored["metrics"]["documents_sampled"] == 4
        assert stored["metrics"]["kinds_sampled"] == ["code", "en", "mixed", "zh"]
        assert stored["metrics"]["lengths_sampled"] == ["long", "medium", "short"]
        assert stored["thresholds"]["sample_size"] == 32
        assert second["metrics"]["sample_digest"] == stored["metrics"]["sample_digest"]

        again = await v.verify(kid, "legacy", "compatible")
        assert again["passed"] and again["phase"] == "verify"
        assert again["metrics"]["sample_digest"] == first_digest
    finally:
        await v.close()
        await m.terminate()


async def test_verify_same_fingerprint_force_and_forced_rebuild(tmp_path, monkeypatch):
    models = VerifyModels()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.create_kb("资料", embedding_provider_id="dense")
        kid = h.kb.kb_id
        doc = await h.upload_document(
            "input.md", None, "md", pre_chunked_text=["alpha one", "beta two"]
        )
        before = await v.listing(kid)
        old_index = index_path(h.kb_dir, "legacy").read_bytes()

        normal = await v.verify(kid, "legacy", "dense")
        assert normal["passed"] and normal["already"]
        assert not normal["forced"] and normal["fingerprint_match"]
        assert normal["metrics"]["sample_size"] == 0
        assert normal["thresholds"]["sample_size"] == 2

        forced = await v.verify(kid, "legacy", "dense", force=True)
        assert forced["passed"] and forced["already"] and forced["forced"]
        assert forced["fingerprint_match"] and not forced["force_rebuild"]
        assert forced["metrics"]["sample_size"] == 2
        assert forced["metrics"]["documents_total"] == 1
        assert forced["metrics"]["documents_sampled"] == 1
        assert forced["metrics"]["kinds_sampled"] == ["en"]
        assert forced["metrics"]["lengths_sampled"] == ["short"]
        assert "原版本可继续使用" in forced["reason"]
        assert forced["version"] is None and not forced["created"] and not forced["existing"]
        assert await v.listing(kid) == before
        assert index_path(h.kb_dir, "legacy").read_bytes() == old_index

        forced_confirm = await v.verify(kid, "legacy", "dense", confirm=True, force=True)
        assert forced_confirm["passed"] and forced_confirm["already"]
        assert forced_confirm["forced"] and forced_confirm["phase"] == "confirm"
        assert not forced_confirm["created"] and forced_confirm["version"] is None
        assert await v.listing(kid) == before

        original = models.ep.get_embeddings

        async def flipped(texts):
            return [[-value for value in vector] for vector in await original(texts)]

        with monkeypatch.context() as isolated:
            isolated.setattr(models.ep, "get_embeddings", flipped)
            failed = await v.verify(kid, "legacy", "dense", force=True)
        assert not failed["passed"] and not failed["already"]
        assert failed["forced"] and failed["fingerprint_match"]
        assert failed["force_rebuild"]
        assert failed["metrics"]["sample_size"] == 2
        assert failed["version"] is None and not failed["created"]
        failed_checks = {check["key"]: check for check in failed["checks"]}
        assert failed_checks["fingerprint"]["passed"]
        assert not failed_checks["mean_cosine"]["passed"]
        assert await v.listing(kid) == before
        assert index_path(h.kb_dir, "legacy").read_bytes() == old_index

        async def unavailable(texts):
            raise RuntimeError("model unavailable")

        with monkeypatch.context() as isolated:
            isolated.setattr(models.ep, "get_embeddings", unavailable)
            model_failed = await v.verify(kid, "legacy", "dense", force=True)
        assert not model_failed["passed"] and not model_failed["already"]
        assert model_failed["forced"] and model_failed["fingerprint_match"]
        assert model_failed["force_rebuild"]
        assert model_failed["metrics"]["sample_size"] == 2
        assert await v.listing(kid) == before
        assert index_path(h.kb_dir, "legacy").read_bytes() == old_index

        reused = await v.create(kid, "dense")
        assert reused == {"id": "legacy", "reused": True}

        rebuilt = await v.create(kid, "dense", force=True)
        assert not rebuilt["reused"] and rebuilt["id"] != "legacy"
        await v.jobs[kid, rebuilt["id"]]
        listing = await v.listing(kid)
        candidate = next(item for item in listing if item["id"] == rebuilt["id"])
        assert candidate["state"] == "ready" and candidate["forced_rebuild"]
        assert next(item for item in listing if item["id"] == "legacy")["active"]
        assert h.kb.vector_generation == "legacy"
        assert h.kb.embedding_provider_id == "dense"
        assert index_path(h.kb_dir, "legacy").read_bytes() == old_index
        assert len(await h.get_chunks_by_doc_id(doc.doc_id)) == 2
        assert (await m.retrieve("alpha", ["资料"]))["results"]
    finally:
        await v.close()
        await m.terminate()
