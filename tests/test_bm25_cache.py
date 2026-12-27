"""使用真实 SQLite 与旧合并算法，核对回退缓存的等价性和失效。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from rank_bm25 import BM25Okapi

from ..engine.db.vec_db.faiss_impl.document_storage import DocumentStorage, PendingChunkEdit
from ..engine.knowledge_base.retrieval import sparse_retriever as sparse
from ..engine.knowledge_base.retrieval.tokenizer import tokenize_text


@pytest.fixture
async def storages(tmp_path):
    opened = []

    async def make(name, bodies, *, fts=False):
        store = DocumentStorage(str(tmp_path / (name + ".sqlite3")))
        await store.initialize()
        opened.append(store)
        if fts and not store.fts5_available:
            pytest.skip("本机 SQLite 不支持 FTS5")
        store.fts5_available = fts
        if bodies:
            await store.insert_documents_batch(
                [f"{name}-{i}" for i in range(len(bodies))], list(bodies),
                [{"chunk_index": i, "kb_doc_id": name} for i in range(len(bodies))],
            )
        return store

    yield make
    for store in opened:
        await store.close()


def opts(**stores):
    return {name: {"vec_db": SimpleNamespace(document_storage=s), "top_k_sparse": 3}
            for name, s in stores.items()}


async def fallback_oracle(retriever, query, kb_ids, options):
    # 上游回退算法：先按库、行顺序合并语料，只对与查询有共同 token 的块打分。
    query_tokens = tokenize_text(query, retriever.hit_stopwords)
    if not query_tokens:
        return []
    query_tokens = [sparse._bm25_token(token) for token in query_tokens]
    query_terms = set(query_tokens)
    chunks, words = [], []
    for kb in kb_ids:
        store = options[kb]["vec_db"].document_storage
        for doc in await store.get_documents(metadata_filters={}, limit=None, offset=None):
            md = json.loads(doc["metadata"])
            chunks.append(sparse.SparseResult(md["chunk_index"], doc["doc_id"], md["kb_doc_id"], kb, doc["text"], 0.0))
            words.append([
                sparse._bm25_token(token)
                for token in tokenize_text(doc["text"], retriever.hit_stopwords)
            ])
    if not chunks or not any(words):
        return []
    matching = [
        index for index, tokens in enumerate(words)
        if not query_terms.isdisjoint(tokens)
    ]
    if not matching:
        return []
    scores = BM25Okapi(words).get_batch_scores(query_tokens, matching)
    results = []
    for index, score in zip(matching, scores):
        chunks[index].score = float(score)
        results.append(chunks[index])
    results.sort(key=lambda chunk: chunk.score, reverse=True)
    for rank, chunk in enumerate(results, 1):
        chunk.rank = rank
    return results[:sum(options[kb]["top_k_sparse"] for kb in kb_ids)]


async def test_cold_and_warm_equal_old_multilibrary_idf_and_tie_order(storages, monkeypatch):
    a = await storages("a", ("机型 antennaselector", "equal pair", "unique signal", "equal pair"))
    b = await storages("b", ("机型 antennaselector", "equal pair", "signal signal", "voltage"))
    search = sparse.SparseRetriever(None)
    options = opts(a=a, b=b)
    cases = [("机型 signal", ["a", "b"]), ("equal", ["b", "a"]), ("equal", ["a", "b"])]
    expected = [await fallback_oracle(search, query, names, options) for query, names in cases]
    scan_a, scan_b = AsyncMock(wraps=a.get_documents), AsyncMock(wraps=b.get_documents)
    monkeypatch.setattr(a, "get_documents", scan_a)
    monkeypatch.setattr(b, "get_documents", scan_b)
    build = Mock(wraps=search._build_corpus)
    monkeypatch.setattr(search, "_build_corpus", build)
    for (query, names), want in zip(cases, expected):
        result = await search.retrieve(query, names, options)
        assert result == want
        result[0].content = "调用方改了返回对象"
        result[0].rank = 999
        assert await search.retrieve(query, names, options) == want
    assert build.call_count == scan_a.await_count == scan_b.await_count == 2
    assert [d.chunk_id for d in expected[1] if d.score == expected[1][0].score] != [d.chunk_id for d in expected[2] if d.score == expected[2][0].score]


async def test_normal_and_empty_fts_results_never_build_python_corpus(storages, monkeypatch):
    indexed = await storages("fts", ("相位 phasecalibration", "其它对照 reference noise"), fts=True)
    fallback = await storages("tail", ("phasecalibration and gain", "其它正文"))
    search = sparse.SparseRetriever(None)
    no_scan = AsyncMock(side_effect=AssertionError("FTS 不应全库读取"))
    monkeypatch.setattr(indexed, "get_documents", no_scan)
    options = opts(fts=indexed, tail=fallback)
    hits = await search.retrieve("phasecalibration", ["fts"], options)
    assert hits and hits[0].kb_id == "fts" and hits[0].rank == 1
    assert await search.retrieve("wordsnotinthislibrary", ["fts"], options) == []
    assert not search._bm25_cache
    expected = await fallback_oracle(search, "phasecalibration", ["tail"], options)
    combined = await search.retrieve("phasecalibration", ["fts", "tail"], options)
    assert combined == sorted(hits + expected, key=lambda c: c.score, reverse=True)
    no_scan.assert_not_awaited()


async def test_committed_write_and_delete_paths_invalidate_even_same_length(storages):
    a = await storages("a", ("alpha",))
    search = sparse.SparseRetriever(None)
    options = opts(a=a)

    async def bodies(query):
        return {d.content for d in await search.retrieve(query, ["a"], options)}

    assert await bodies("alpha") == {"alpha"}
    await a.update_document_by_doc_id("a-0", "bravo")
    assert await bodies("bravo") == {"bravo"}
    await a.insert_document("new", "charlie", {"kb_doc_id": "new", "chunk_index": 0})
    assert await bodies("charlie") == {"charlie"}
    await a.delete_document_by_doc_id("new")
    assert await bodies("charlie") == set()
    await a.insert_documents_batch(["batch"], ["delta"], [{"kb_doc_id": "batch", "chunk_index": 0}])
    assert await bodies("delta") == {"delta"}
    await a.delete_documents({"kb_doc_id": "batch"})
    assert await bodies("delta") == set()


async def test_chunk_publish_and_rollback_have_correct_cache_visibility(storages):
    a = await storages("a", ("original guidance",))
    search = sparse.SparseRetriever(None)
    options = opts(a=a)

    async def first():
        return (await search.retrieve("guidance", ["a"], options))[0].content

    assert await first() == "original guidance"
    row = await a.get_document_by_doc_id("a-0")
    async with a.get_session() as session, session.begin():
        session.add(PendingChunkEdit(row_id=row["id"], chunk_id="a-0", index_file="index", text_hash="fixture", vector=b"vector"))

    def fail_publish():
        assert a.bm25_cache_key is None
        raise OSError("模拟向量替换失败")

    old_key = a.bm25_cache_key
    with pytest.raises(OSError, match="替换失败"):
        await a.publish_chunk_edit("a-0", "original guidance", "updated guidance", fail_publish)
    assert a.bm25_cache_key != old_key
    assert await first() == "original guidance"
    await a.publish_chunk_edit("a-0", "original guidance", "updated guidance", lambda: None)
    assert await first() == "updated guidance"
    assert (await a.get_document_by_doc_id("a-0"))["id"] == row["id"]


async def test_inflight_read_snapshot_is_not_cached_after_concurrent_write(storages, monkeypatch):
    a = await storages("a", ("old manual",))
    search = sparse.SparseRetriever(None)
    options = opts(a=a)
    scan = a.get_documents
    read, resume = asyncio.Event(), asyncio.Event()

    async def pause_after_snapshot(**kwargs):
        docs = await scan(**kwargs)
        read.set()
        await resume.wait()
        return docs

    spy = AsyncMock(side_effect=pause_after_snapshot)
    monkeypatch.setattr(a, "get_documents", spy)
    earlier = asyncio.create_task(search.retrieve("manual", ["a"], options))
    try:
        await asyncio.wait_for(read.wait(), 5)
        await a.update_document_by_doc_id("a-0", "new manual")
    finally:
        resume.set()
        old_result = await asyncio.wait_for(earlier, 5)
    assert old_result[0].content == "old manual"
    assert not search._bm25_cache
    assert (await search.retrieve("manual", ["a"], options))[0].content == "new manual"
    assert (await search.retrieve("manual", ["a"], options))[0].content == "new manual"
    assert spy.await_count == 2


async def test_concurrent_cold_requests_share_single_scan_and_build(storages, monkeypatch):
    a = await storages("a", ("life cycle manual", "energy sensor"))
    search = sparse.SparseRetriever(None)
    scan = AsyncMock(wraps=a.get_documents)
    build = Mock(wraps=search._build_corpus)
    monkeypatch.setattr(a, "get_documents", scan)
    monkeypatch.setattr(search, "_build_corpus", build)
    results = await asyncio.gather(*(search.retrieve("manual", ["a"], opts(a=a)) for _ in range(5)))
    assert all(r == results[0] for r in results) and results[0]
    assert scan.await_count == build.call_count == 1


async def test_replacement_store_and_same_instance_reopen_never_share_cache(storages):
    old = await storages("old", ("old record",))
    new = await storages("new", ("new record",))
    search = sparse.SparseRetriever(None)
    assert (await search.retrieve("record", ["a"], opts(a=old)))[0].content == "old record"
    assert (await search.retrieve("record", ["a"], opts(a=new)))[0].content == "new record"
    key = new.bm25_cache_key
    await new.close()
    assert new.bm25_cache_key is None
    await new.connect()
    assert new.bm25_cache_key != key
    assert (await search.retrieve("record", ["a"], opts(a=new)))[0].content == "new record"


async def test_cache_limits_group_count_and_size_without_changing_results(storages, monkeypatch):
    stores = {name: await storages(name, (name + " thermal",)) for name in ("a", "b", "c")}
    search = sparse.SparseRetriever(None)
    options = opts(**stores)
    build = Mock(wraps=search._build_corpus)
    monkeypatch.setattr(search, "_build_corpus", build)
    for name in stores:
        assert await search.retrieve("thermal", [name], options)
    assert len(search._bm25_cache) == 2
    want = await search.retrieve("thermal", ["a"], options)
    assert build.call_count == 4
    monkeypatch.setattr(sparse, "_BM25_CACHE_BYTES", 1)
    fresh = sparse.SparseRetriever(None)
    assert await fresh.retrieve("thermal", ["a"], options) == want
    assert await fresh.retrieve("thermal", ["a"], options) == want
    assert len(fresh._bm25_cache) == 0


async def test_all_punctuation_has_no_sparse_hits(storages):
    a = await storages("a", ("...？！",))
    search = sparse.SparseRetriever(None)
    assert await search.retrieve("关键词", ["a"], opts(a=a)) == []


@pytest.mark.parametrize(
    "query, text, expected",
    [
        ("apple", "apple", ["a-1"]),
        ("aPple", "APPLE", ["a-1"]),
        ("e", "É", ["a-1"]),
        ("kiwi", "apple", []),
        ("か", "が", []),
    ],
)
async def test_bm25_fallback_requires_a_token_match_even_when_idf_is_zero(
    storages, query, text, expected,
):
    a = await storages("a", ("orange", text))
    search = sparse.SparseRetriever(None)
    results = await search.retrieve(query, ["a"], opts(a=a))
    assert [result.chunk_id for result in results] == expected


async def test_bm25_fallback_empty_query_does_not_scan_or_build(storages, monkeypatch):
    a = await storages("a", ("alpha",))
    search = sparse.SparseRetriever(None)
    scan = AsyncMock(side_effect=AssertionError("空查询不应全库读取"))
    build = Mock(side_effect=AssertionError("空查询不应构建 BM25"))
    monkeypatch.setattr(a, "get_documents", scan)
    monkeypatch.setattr(search, "_build_corpus", build)
    assert await search.retrieve("？！", ["a"], opts(a=a)) == []
    scan.assert_not_awaited()
    build.assert_not_called()
    assert not search._bm25_cache
