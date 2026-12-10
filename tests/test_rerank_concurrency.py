import asyncio

import pytest

from ..engine.knowledge_base.kb_mgr import KnowledgeBaseManager
from .offline import OfflineRank, Providers


@pytest.mark.parametrize("reload_provider", [False, True])
@pytest.mark.parametrize("newer_fails", [False, True])
async def test_late_rerank_does_not_overwrite_newer_outcome(tmp_path, reload_provider, newer_fails):
    entered = asyncio.Event()
    release = asyncio.Event()

    class OfflineBillingError(RuntimeError):
        status_code = 402

    class GateRank(OfflineRank):
        def __init__(self):
            self.calls = 0

        async def rerank(self, query, documents, top_n=None):
            self.calls += 1
            if query == "alpha older":
                entered.set()
                await release.wait()
                fails = not newer_fails
            else:
                fails = newer_fails and query == "alpha newer"
            if fails:
                raise OfflineBillingError("离线响应正文，不应进入诊断")
            return await super().rerank(query, documents, top_n)

    models = Providers()
    models.rp = GateRank()
    manager = KnowledgeBaseManager(models, tmp_path)
    await manager.initialize()
    older = None
    try:
        helper = await manager.create_kb("手册", embedding_provider_id="dense", rerank_provider_id="rank")
        await helper.upload_document("a.md", None, "md", pre_chunked_text=["alpha fact"])
        older = asyncio.create_task(manager.retrieve("alpha older", ["手册"]))
        await asyncio.wait_for(entered.wait(), timeout=5)
        if reload_provider:
            models.rp = GateRank()
        assert (await manager.retrieve("alpha newer", ["手册"]))["results"]
        release.set()
        assert (await asyncio.wait_for(older, timeout=5))["results"]
        baseline = models.rp.calls
        assert (await manager.retrieve("alpha next", ["手册"]))["results"]
        assert models.rp.calls == baseline + (0 if newer_fails else 1)
        assert not manager.retrieval_manager._rerank_flights
    finally:
        release.set()
        if older is not None:
            await asyncio.gather(older, return_exceptions=True)
        await manager.terminate()
