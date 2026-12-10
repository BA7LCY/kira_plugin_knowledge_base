import pytest
from ..application.answers import Citations, evidence
from ..application.dashboard import KnowledgeBaseService
from ..application.validation import checked, KnowledgeBaseServiceError
from ..engine.knowledge_base.kb_mgr import KnowledgeBaseManager
from .offline import Providers

DISK = "# 数据手册\n\n## ST500DM002\n\nSeries: Barracuda. Capacity: 500 GB.\n\n## ST24000NM002H\n\nSeries: Exos. Capacity: 24 TB.\n"
RADIO = "# IC-7300\n\n## 特点\n\n内置自动天调。\n\n## 启用内置天调\n\n按 TUNER 开启内置天调，屏幕显示 TUNE。\n\n## 手动调谐\n\n按住 TUNER 一秒启动手动调谐。"


@pytest.mark.parametrize("rerank", [None, "rank"])
async def test_real_index_lifecycle(tmp_path, rerank):
    manager = KnowledgeBaseManager(Providers(), tmp_path / "资料")
    await manager.initialize()
    try:
        svc = KnowledgeBaseService(manager, tmp_path / "staging")
        meta, _ = await svc.create_kb(
            {
                "kb_name": "manuals",
                "embedding_provider_id": "dense",
                "rerank_provider_id": rerank,
            }
        )
        kb = await manager.get_kb(meta["kb_id"])
        doc = await kb.upload_document(
            file_name="disk.md", file_type="md", file_content=DISK.encode()
        )
        assert doc.chunk_count == 2
        await kb.upload_document(
            file_name="radio.md", file_type="md", file_content=RADIO.encode()
        )
        rows = (
            await svc.retrieve(
                {"kb_names": ["manuals"], "top_k": 5, "query": "ST500DM002"}
            )
        )["results"]
        assert "ST500DM002" in rows[0]["content"]
        assert rows[0]["doc_name"] == "disk.md"
        assert all(r["char_count"] == len(r["content"]) for r in rows)
        await manager.terminate()
        manager = KnowledgeBaseManager(Providers(), tmp_path / "资料")
        await manager.initialize()
        kb = await manager.get_kb(meta["kb_id"])
        assert (await manager.retrieve("ST500DM002", ["manuals"]))["results"][0][
            "content"
        ] == rows[0]["content"]
        chunks = await kb.get_chunks_by_doc_id(doc.doc_id)
        assert len(chunks) == 2
        await kb.delete_document(doc.doc_id)
        assert all(
            r["doc_id"] != doc.doc_id
            for r in (await manager.retrieve("ST500DM002", ["manuals"]))["results"]
        )
    finally:
        await manager.terminate()


@pytest.mark.parametrize(
    "bad",
    [{"tasks_limit": 0}, {"chunk_overlap": 512}, {"query": " "}, {"batch_size": -1}],
)
def test_bad_options(bad):
    with pytest.raises(KnowledgeBaseServiceError):
        checked(bad)


def test_citations_are_session_scoped():
    c = Citations()
    rows = [{"doc_name": "A", "kb_name": "shared", "chunk_index": 1, "content": "原文"}]
    c.remember("a", evidence(rows))
    assert c.get("b", 1, ["shared"]) is None
    assert c.get("a", 1, []) is None
    assert c.get("a", 1, ["shared"])["text"] == "原文"
