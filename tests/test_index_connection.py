import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ..application.index_versions import IndexVersions
from ..engine.knowledge_base.index_identity import model_identity
from ..engine.knowledge_base.kb_mgr import KnowledgeBaseManager
from ..engine.knowledge_base.models import KnowledgeBase
from .offline import OfflineEmbedding, Providers


class ConnectionEmbedding(OfflineEmbedding):
    def __init__(self, name="connection-model", base_url="https://a.invalid"):
        self.calls = 0
        self.fail = False
        self.mode = "same"
        self.client = SimpleNamespace(
            model=SimpleNamespace(
                model_name=name,
                model_config={},
                provider_config={"base_url": base_url},
            )
        )

    def set_url(self, url):
        self.client.model.provider_config["base_url"] = url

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


class ConnectionModels(Providers):
    def __init__(self):
        super().__init__()
        self.conn = ConnectionEmbedding()

    async def get_provider_by_id(self, ref):
        if ref == "conn":
            return self.conn
        return await super().get_provider_by_id(ref)


def _identity(ref, url, name="model-a", dimension=8, config=None, api_key="k1"):
    client = SimpleNamespace(
        model=SimpleNamespace(
            model_name=name,
            model_config=config or {"dimensions": dimension},
            provider_config={"base_url": url, "api_key": api_key},
        )
    )
    return model_identity(
        ref, SimpleNamespace(client=client, get_dim=lambda: dimension)
    )


def test_model_identity_separates_model_and_connection():
    base = _identity("embedding:a:model", "https://a.invalid")
    moved = _identity("embedding:b:model", "https://b.invalid", api_key="k2")
    assert base["fingerprint"] == moved["fingerprint"]
    assert base["connection"] != moved["connection"]
    assert base["legacy"] != moved["legacy"]
    assert base["fingerprint"] != base["legacy"]

    renamed = _identity("embedding:a:model", "https://a.invalid", name="model-b")
    resized = _identity("embedding:a:model", "https://a.invalid", dimension=16)
    reconfigured = _identity(
        "embedding:a:model",
        "https://a.invalid",
        config={"dimensions": 8, "input_type": "query"},
    )
    assert base["fingerprint"] not in {
        renamed["fingerprint"],
        resized["fingerprint"],
        reconfigured["fingerprint"],
    }


async def _setup(tmp_path, name="连接"):
    models = ConnectionModels()
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    h = await m.create_kb(name, embedding_provider_id="conn")
    await h.upload_document(
        "doc.md", None, "md", pre_chunked_text=["alpha one", "beta two"]
    )
    return models, m, v, h


async def _close(v, m):
    await v.close()
    await m.terminate()


async def _record(m, kid):
    async with m.kb_db.get_db() as session:
        result = await session.execute(
            select(KnowledgeBase).where(KnowledgeBase.kb_id == kid)
        )
        return result.scalar_one()


async def test_connection_change_auto_verifies_before_retrieval(tmp_path):
    models, m, v, h = await _setup(tmp_path)
    try:
        kid = h.kb.kb_id
        old_connection = h.kb.vector_connection
        old_fingerprint = h.kb.vector_fingerprint
        old_generation = h.kb.vector_generation
        calls = models.conn.calls
        models.conn.set_url("https://b.invalid")

        result = await m.retrieve("alpha", ["连接"])

        assert result and result["results"]
        assert models.conn.calls > calls
        assert h.kb.vector_connection != old_connection
        assert h.kb.vector_fingerprint == old_fingerprint
        assert h.kb.vector_generation == old_generation
        assert h.connection_pending is False
        assert h.connection_blocked is False
        record = await _record(m, kid)
        assert record.vector_connection == h.kb.vector_connection
        assert record.vector_fingerprint == old_fingerprint
        assert [item["id"] for item in await v.listing(kid)] == [old_generation]
    finally:
        await _close(v, m)


async def test_connection_change_blocks_writes_until_retrieval(tmp_path):
    models, m, v, h = await _setup(tmp_path)
    try:
        kid = h.kb.kb_id
        old_connection = h.kb.vector_connection
        models.conn.set_url("https://b.invalid")

        with pytest.raises(ValueError, match="连接配置已变化"):
            await h.upload_document(
                "blocked.md", None, "md", pre_chunked_text=["should not be written"]
            )

        assert h.connection_pending is True
        assert h.kb.vector_connection == old_connection
        pending = (await v.listing(kid))[0]
        assert pending["connection_pending"] is True
        assert pending["connection_blocked"] is False
        assert pending["connection_error"] is None
        docs = await h.list_documents()
        assert len(docs) == 1
        assert (await m.retrieve("alpha", ["连接"]))["results"]
        assert h.connection_pending is False
        assert h.kb.vector_connection != old_connection
        assert h.kb.kb_id == kid
        verified = (await v.listing(kid))[0]
        assert verified["connection_pending"] is False
        assert verified["connection_blocked"] is False
        assert verified["connection"] == h.kb.vector_connection
    finally:
        await _close(v, m)


async def test_connection_change_incompatible_vectors_block_until_manual_verify(tmp_path):
    models, m, v, h = await _setup(tmp_path)
    try:
        kid = h.kb.kb_id
        old_connection = h.kb.vector_connection
        old_generation = h.kb.vector_generation
        models.conn.set_url("https://b.invalid")
        models.conn.mode = "negative"

        with pytest.raises(ValueError, match="所有请求的知识库均不可用"):
            await m.retrieve("alpha", ["连接"])

        assert h.connection_blocked is True
        assert h.connection_pending is True
        assert "抽样验证未通过" in (h.connection_error or "")
        assert h.kb.vector_connection == old_connection
        assert h.kb.vector_generation == old_generation
        blocked = (await v.listing(kid))[0]
        assert blocked["connection_pending"] is True
        assert blocked["connection_blocked"] is True
        assert "抽样验证未通过" in (blocked["connection_error"] or "")
        with pytest.raises(ValueError, match="抽样验证未通过"):
            await h.upload_document(
                "blocked.md", None, "md", pre_chunked_text=["should not be written"]
            )
        assert [item["id"] for item in await v.listing(kid)] == [old_generation]

        models.conn.mode = "same"
        with pytest.raises(ValueError, match="所有请求的知识库均不可用"):
            await m.retrieve("alpha", ["连接"])
        assert h.connection_blocked is True

        report = await v.verify(kid, old_generation, "conn", confirm=False)
        assert report["passed"] is True
        assert report["already"] is True
        assert report["connection_changed"] is True
        assert report["connection_verified"] is True
        assert h.connection_blocked is False
        assert h.connection_pending is False
        assert h.kb.vector_connection == report["target"]["connection"]
        assert (await m.retrieve("alpha", ["连接"]))["results"]
    finally:
        await _close(v, m)


async def test_connection_manual_rebuild_clears_blocked_state(tmp_path):
    models, m, v, h = await _setup(tmp_path)
    try:
        kid = h.kb.kb_id
        old_generation = h.kb.vector_generation
        models.conn.set_url("https://b.invalid")
        models.conn.mode = "negative"
        with pytest.raises(ValueError, match="所有请求的知识库均不可用"):
            await m.retrieve("alpha", ["连接"])
        assert h.connection_blocked is True
        assert h.connection_pending is True

        models.conn.mode = "same"
        new_id = (await v.create(kid, "conn", force=True))["id"]
        assert new_id != old_generation
        await v.jobs[kid, new_id]
        assert await v.trial(kid, new_id, "alpha")
        await v.activate(kid, new_id)

        assert h.kb.vector_generation == new_id
        assert h.connection_pending is False
        assert h.connection_blocked is False
        assert h.connection_error is None
        active = [item for item in await v.listing(kid) if item["active"]][0]
        assert active["connection_pending"] is False
        assert active["connection_blocked"] is False
        assert active["connection_error"] is None
        assert active["connection"] == h.kb.vector_connection
        assert (await m.retrieve("alpha", ["连接"]))["results"]
    finally:
        await _close(v, m)


async def test_connection_verification_retries_after_model_failure(tmp_path):
    models, m, v, h = await _setup(tmp_path)
    try:
        old_connection = h.kb.vector_connection
        models.conn.set_url("https://b.invalid")
        models.conn.fail = True

        with pytest.raises(ValueError, match="所有请求的知识库均不可用"):
            await m.retrieve("alpha", ["连接"])

        assert h.connection_blocked is False
        assert h.connection_pending is True
        assert "暂时失败" in (h.connection_error or "")
        assert h.kb.vector_connection == old_connection

        models.conn.fail = False
        assert (await m.retrieve("alpha", ["连接"]))["results"]
        assert h.connection_pending is False
        assert h.connection_blocked is False
        assert h.kb.vector_connection != old_connection
    finally:
        await _close(v, m)


async def test_legacy_fingerprint_migrates_without_connection_change(tmp_path):
    models, m, v, h = await _setup(tmp_path)
    kid = h.kb.kb_id
    new_fingerprint = h.kb.vector_fingerprint
    new_connection = h.kb.vector_connection
    legacy = model_identity("conn", models.conn)["legacy"]
    try:
        await m.kb_db.update_vector_identity(kid, legacy, None)
    finally:
        await _close(v, m)

    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.get_kb(kid)
        assert h.kb.vector_fingerprint == new_fingerprint
        assert h.kb.vector_connection == new_connection
        assert h.connection_pending is False
        record = await _record(m, kid)
        assert record.vector_fingerprint == new_fingerprint
        assert record.vector_connection == new_connection
        assert (await m.retrieve("alpha", ["连接"]))["results"]
    finally:
        await _close(v, m)


async def test_legacy_changed_connection_auto_verifies_when_catalog_confirms(tmp_path):
    models, m, v, h = await _setup(tmp_path)
    kid = h.kb.kb_id
    generation = h.kb.vector_generation
    identity = model_identity("conn", models.conn)
    legacy = identity["legacy"]
    catalog_path = h.kb_dir / "versions" / "catalog.json"
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_text(
        json.dumps(
            {
                generation: {
                    "id": generation,
                    "label": identity["label"],
                    "dimension": identity["dimension"],
                }
            }
        ),
        encoding="utf-8",
    )
    try:
        await m.kb_db.update_vector_identity(kid, legacy, None)
    finally:
        await _close(v, m)

    models.conn.set_url("https://b.invalid")
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.get_kb(kid)
        target = model_identity("conn", models.conn)
        assert h.kb.vector_fingerprint == target["fingerprint"]
        assert h.kb.vector_connection is None
        assert h.connection_pending is True
        assert (await m.retrieve("alpha", ["连接"]))["results"]
        assert h.connection_pending is False
        assert h.kb.vector_connection == target["connection"]
        assert h.kb.vector_generation == generation
    finally:
        await _close(v, m)


async def test_legacy_changed_connection_without_catalog_keeps_manual_path(tmp_path):
    models, m, v, h = await _setup(tmp_path)
    kid = h.kb.kb_id
    legacy = model_identity("conn", models.conn)["legacy"]
    try:
        await m.kb_db.update_vector_identity(kid, legacy, None)
    finally:
        await _close(v, m)

    models.conn.set_url("https://b.invalid")
    m = KnowledgeBaseManager(models, tmp_path)
    await m.initialize()
    v = IndexVersions(m)
    try:
        h = await m.get_kb(kid)
        assert "指纹已改变" in (h.init_error or "")
        assert h.connection_pending is False
        with pytest.raises(ValueError, match="所有请求的知识库均不可用"):
            await m.retrieve("alpha", ["连接"])
        assert [item["id"] for item in await v.listing(kid)] == ["legacy"]
    finally:
        await _close(v, m)


async def test_model_name_change_still_requires_manual_verification(tmp_path):
    models, m, v, h = await _setup(tmp_path)
    try:
        models.conn.client.model.model_name = "different-model"
        with pytest.raises(ValueError, match="所有请求的知识库均不可用"):
            await m.retrieve("alpha", ["连接"])
        assert "指纹已改变" in (h.init_error or "")
        assert h.connection_pending is False
        assert h.connection_blocked is False
        assert [item["id"] for item in await v.listing(h.kb.kb_id)] == ["legacy"]
    finally:
        await _close(v, m)
