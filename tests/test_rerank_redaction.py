"""Rerank status extraction and credential-safe logging regression tests."""
import logging

from kira_plugin_knowledge_base.engine.knowledge_base.kb_mgr import KnowledgeBaseManager
from kira_plugin_knowledge_base.engine.knowledge_base.retrieval.manager import (
    _extract_http_status,
)
from kira_plugin_knowledge_base.tests.offline import OfflineRank, Providers


def test_extract_http_status_prefers_auth_code_in_cause_chain():
    cause = RuntimeError("upstream HTTP 401 unauthorized")
    wrapper = RuntimeError("gateway HTTP 502")
    wrapper.__cause__ = cause
    assert _extract_http_status(wrapper) == 401
    assert _extract_http_status(RuntimeError("gateway HTTP 502")) == 502
    assert _extract_http_status(RuntimeError("no status")) is None


async def test_rerank_failure_log_does_not_echo_provider_error(tmp_path, caplog):
    class SecretRank(OfflineRank):
        async def rerank(self, query, documents, top_n=None):
            raise RuntimeError(
                "Bearer top-secret-token https://api.example.com?key=secret"
            )

    models = Providers()
    models.rp = SecretRank()
    manager = KnowledgeBaseManager(models, tmp_path)
    await manager.initialize()
    try:
        helper = await manager.create_kb(
            "重排日志", embedding_provider_id="dense", rerank_provider_id="rank"
        )
        await helper.upload_document("a.md", None, "md", pre_chunked_text=["alpha fact"])
        with caplog.at_level(logging.WARNING):
            result = await manager.retrieve("alpha", ["重排日志"])
        assert result["results"]
        assert "top-secret-token" not in caplog.text
        assert "secret" not in caplog.text
        assert "RuntimeError" in caplog.text
    finally:
        await manager.terminate()


async def test_kb_helper_rerank_init_log_does_not_echo_provider_error(
    tmp_path, monkeypatch, caplog
):
    manager = KnowledgeBaseManager(Providers(), tmp_path)
    await manager.initialize()
    try:
        helper = await manager.create_kb(
            "重排初始化", embedding_provider_id="dense", rerank_provider_id="rank"
        )
        await helper.upload_document("a.md", None, "md", pre_chunked_text=["alpha fact"])

        original_get_provider = helper.prov_mgr.get_provider_by_id

        async def broken(ref):
            if ref == "rank":
                raise RuntimeError(
                    "Bearer init-secret-token https://api.example.com?key=init-secret"
                )
            return await original_get_provider(ref)

        monkeypatch.setattr(helper.prov_mgr, "get_provider_by_id", broken)
        with caplog.at_level(logging.WARNING):
            await helper._ensure_vec_db()
        assert "init-secret-token" not in caplog.text
        assert "init-secret" not in caplog.text
        assert "RuntimeError" in caplog.text
    finally:
        await manager.terminate()
