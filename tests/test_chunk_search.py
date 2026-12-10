from fastapi.testclient import TestClient

from .host_fixture import make_app

PREFIX = "/api/plugin/kira_plugin_knowledge_base"


def _document() -> str:
    """构造一份足够长、三个关键词各只出现一次的说明文档。"""
    filler = "本节记录现场测试的读数、环境与结论。" * 24
    parts = []
    for title, keyword in (
        ("第一节 安装", "ALPHAKEY"),
        ("第二节 调谐", "BETAKEY"),
        ("第三节 排错", "GAMMAKEY"),
    ):
        parts.append(f"# {title}\n\n{filler}{keyword}{filler}\n")
    return "\n".join(parts)


def _call(client, method, path, **kw):
    response = client.request(method, PREFIX + path, **kw)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _upload(app, client, name="guide.md", text=None):
    """建库并上传一份文档，返回 (kb_id, doc_id)。"""
    models = _call(client, "GET", "/models")
    kb = _call(
        client,
        "POST",
        "/knowledge-bases",
        json={
            "kb_name": "搜索用例",
            "embedding_provider_id": models["defaults"]["embedding"],
            "rerank_provider_id": None,
        },
    )
    kb_id = kb["kb_id"]
    job = _call(
        client,
        "POST",
        f"/knowledge-bases/{kb_id}/documents",
        files={"file": (name, (text or _document()).encode(), "text/markdown")},
    )
    client.portal.call(app.state.plugin.service.wait_for_idle)
    task = _call(client, "GET", "/knowledge-bases/tasks/" + job["task_id"])
    assert task["result"]["success_count"] == 1, task
    docs = _call(client, "GET", f"/knowledge-bases/{kb_id}/documents")
    return kb_id, docs["items"][0]["doc_id"]


def test_chunk_list_filters_by_keyword(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        kb_id, doc_id = _upload(app, client)
        base = f"/knowledge-bases/{kb_id}/chunks?document_id={doc_id}"

        everything = _call(client, "GET", base + "&page_size=200")
        assert everything["total"] >= 3
        assert everything["search"] is None

        hit = _call(client, "GET", base + "&search=ALPHAKEY")
        assert hit["total"] == 1
        assert len(hit["items"]) == 1
        assert "ALPHAKEY" in hit["items"][0]["content"]
        assert hit["search"] == "ALPHAKEY"

        # 关键词只作用在正文，不影响没写关键词的请求
        assert _call(client, "GET", base + "&search=BETAKEY")["total"] == 1

        miss = _call(client, "GET", base + "&search=NOTHINGHERE")
        assert miss["total"] == 0
        assert miss["items"] == []

        # 空白关键词按未过滤处理
        blank = _call(client, "GET", base + "&search=%20%20")
        assert blank["total"] == everything["total"]


def test_chunk_search_keeps_real_chunk_positions(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        kb_id, doc_id = _upload(app, client)
        base = f"/knowledge-bases/{kb_id}/chunks?document_id={doc_id}"
        everything = _call(client, "GET", base + "&page_size=200")
        indexes = {item["chunk_index"]: item["content"] for item in everything["items"]}
        target = next(index for index, text in indexes.items() if "BETAKEY" in text)

        hit = _call(client, "GET", base + "&search=BETAKEY")
        # 搜索后仍返回原本的块序号，不会因为过滤而重新编号
        assert hit["items"][0]["chunk_index"] == target

        paged = _call(client, "GET", base + "&search=BETAKEY&page=1&page_size=1")
        assert paged["total"] == 1 and len(paged["items"]) == 1

        beyond = _call(client, "GET", base + "&search=BETAKEY&page=2&page_size=1")
        assert beyond["total"] == 1 and beyond["items"] == []


def test_chunk_search_is_scoped_to_one_document(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        kb_id, first_doc = _upload(app, client, name="a.md")
        job = _call(
            client,
            "POST",
            f"/knowledge-bases/{kb_id}/documents",
            files={"file": ("b.md", _document().encode(), "text/markdown")},
        )
        client.portal.call(app.state.plugin.service.wait_for_idle)
        _call(client, "GET", "/knowledge-bases/tasks/" + job["task_id"])
        docs = _call(client, "GET", f"/knowledge-bases/{kb_id}/documents")["items"]
        second_doc = next(item["doc_id"] for item in docs if item["doc_id"] != first_doc)

        first = _call(
            client,
            "GET",
            f"/knowledge-bases/{kb_id}/chunks?document_id={first_doc}&search=ALPHAKEY",
        )
        second = _call(
            client,
            "GET",
            f"/knowledge-bases/{kb_id}/chunks?document_id={second_doc}&search=ALPHAKEY",
        )
        # 两份文档都含该关键词，但各自只统计自己的块
        assert first["total"] == 1 and second["total"] == 1
        assert first["items"][0]["chunk_id"] != second["items"][0]["chunk_id"]
