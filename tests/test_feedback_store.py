from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from ..application.feedback_store import FeedbackStore, SNAPSHOT_TTL, TOOL_WINDOW


def sample_sources():
    return [
        {"kb_id": "kb", "doc_id": "doc", "chunk_id": f"s{n}", "kb_name": "资料库",
         "doc_name": "资料.md", "chunk_index": n, "content": f"原文 {n}\n" + "续" * (n * 650), "score": score}
        for n, score in enumerate((0.99, 0.51, 0.29))
    ]


def remember(store, sid="a:gm:g", speaker="u", event="turn", **kwargs):
    return store.record_snapshot(
        sid=sid, speaker_id=speaker, event_id=event, query="查手册", limit=5,
        question="型号是什么？", sources=kwargs.get("sources", sample_sources()),
    )


def submit(store, ident, **kwargs):
    args = dict(sid="a:gm:g", speaker_id="u", snapshot_id=ident, feedback="扫描件型号识别有误", clear=True)
    return store.submit_ticket(**(args | kwargs))


def test_unreported_evidence_expires_but_ticket_evidence_survives_restart(tmp_path):
    clock = SimpleNamespace(now=1000.0)
    path = tmp_path / "feedback.sqlite3"
    store = FeedbackStore(path, clock=lambda: clock.now)
    keep = remember(store, event="keep")
    delete = remember(store, event="delete")
    record = submit(store, keep, source_index=2)
    store.record_sent(sid="a:gm:g", event_id="keep", message_id="delivered-1", text="实际回答一")
    store.record_sent(sid="a:gm:g", event_id="keep", message_id="delivered-2", text="实际回答二")
    store.record_sent(sid="a:gm:g", event_id="keep", message_id="delivered-2", text="重试重复发送回调")
    store.record_sent(sid="a:gm:other", event_id="keep", message_id="wrong", text="不能关联另一会话")
    clock.now += SNAPSHOT_TTL
    assert store.prune_expired() == 1
    assert store.recent_snapshots("a:gm:g", "u", max_age=SNAPSHOT_TTL) == []
    reopened = FeedbackStore(path, clock=lambda: clock.now)
    saved = reopened.get_ticket(record["id"])["snapshot"]
    assert saved["id"] == keep and saved["id"] != delete
    assert saved["limit"] == 5 and saved["sources"] == sample_sources()
    assert saved["answer"] == "实际回答一\n实际回答二"
    assert [m["message_id"] for m in saved["messages"]] == ["delivered-1", "delivered-2"]
    assert "snapshot" not in reopened.list_tickets("pending")["items"][0]


def test_expiry_boundaries_and_identity(tmp_path):
    clock = SimpleNamespace(now=1000.0)
    store = FeedbackStore(tmp_path / "feedback.sqlite3", clock=lambda: clock.now)
    ident = remember(store)
    clock.now += TOOL_WINDOW - 0.01
    assert len(store.recent_snapshots("a:gm:g", "u")) == 1
    assert submit(store, ident)["status"] == "pending"
    assert store.recent_snapshots("a:gm:g", "another") == []
    assert store.recent_snapshots("a:dm:u", "u") == []
    for args in ({"speaker_id": "another"}, {"sid": "a:dm:u"}, {"source_index": 4}, {"source_index": True}):
        with pytest.raises(ValueError):
            submit(store, ident, **args)
    clock.now += 0.01
    assert not store.recent_snapshots("a:gm:g", "u")
    with pytest.raises(ValueError, match="超过十分钟"):
        submit(store, ident)
    with pytest.raises(ValueError, match="超过十分钟"):
        submit(store, None, clear=False, window_id=ident)
    remember(store, event="fresh")
    with pytest.raises(ValueError, match="超过十分钟"):
        submit(store, None, clear=False, window_id=ident)


def test_unmatched_ticket_has_no_made_up_evidence_and_can_be_completed(tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    ident = remember(store)
    weak = submit(store, None, feedback="上次那个不对", clear=False)
    assert weak["status"] == "weak" and weak["snapshot"] is None
    fixed = submit(store, ident, feedback="扫描件的第二段应该用数字零", source_index=2, ticket_id=weak["id"])
    assert fixed["id"] == weak["id"] and fixed["status"] == "pending"
    assert fixed["feedback"] == "上次那个不对" and fixed["supplement"] == "扫描件的第二段应该用数字零"
    edited = store.update_ticket(fixed["id"], status="retest", decision="content_error", note="等新结果复测")
    assert edited["snapshot"]["sources"] == sample_sources()
    assert edited["note"] == "等新结果复测"


def test_concurrent_repeat_submission_does_not_duplicate(tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    ident = remember(store)
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: submit(store, ident, source_index=1)["id"], range(12)))
    assert len(set(ids)) == 1
    assert store.list_tickets("pending")["total"] == 1


def test_empty_real_retrieval_differs_from_missing_evidence(tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    ident = remember(store, sources=[])
    saved = submit(store, ident, feedback="原手册没有被检索到")
    assert saved["snapshot"] is not None and saved["snapshot"]["sources"] == []
    with pytest.raises(ValueError, match="实际返回"):
        submit(store, ident, source_index=1)
