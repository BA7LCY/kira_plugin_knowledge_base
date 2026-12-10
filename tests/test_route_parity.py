"""带库 ID 的接口要同时接受上游的 doc_id 叫法，并保持路径参数优先。"""

from fastapi.testclient import TestClient

from .host_fixture import make_app

PREFIX = "/api/plugin/kira_plugin_knowledge_base"
TEXT = "# 型号\n\n## ST500DM002\n\n容量 500 GB。\n"


def _api(client, app):
    def call(method, path, **kw):
        response = client.request(method, PREFIX + path, **kw)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    models = call("GET", "/models")
    kb = call(
        "POST",
        "/knowledge-bases",
        json={
            "kb_name": "别名用例",
            "embedding_provider_id": models["defaults"]["embedding"],
            "rerank_provider_id": None,
        },
    )
    job = call(
        "POST",
        f"/knowledge-bases/{kb['kb_id']}/documents",
        files={"file": ("disk.md", TEXT.encode(), "text/markdown")},
    )
    client.portal.call(app.state.plugin.service.close)
    call("GET", "/knowledge-bases/tasks/" + job["task_id"])
    documents = call("GET", f"/knowledge-bases/{kb['kb_id']}/documents")["items"]
    return call, kb, documents[0]["doc_id"]


def test_chunk_list_accepts_doc_id_alias(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        call, kb, doc_id = _api(client, app)
        by_full = call("GET", f"/knowledge-bases/{kb['kb_id']}/chunks?document_id={doc_id}")
        by_alias = call("GET", f"/knowledge-bases/{kb['kb_id']}/chunks?doc_id={doc_id}")
        assert by_full["items"] and by_alias["items"]
        assert [row["chunk_id"] for row in by_full["items"]] == [
            row["chunk_id"] for row in by_alias["items"]
        ]


def test_chunk_endpoints_require_a_document_id(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        call, kb, _ = _api(client, app)
        missing_list = client.get(PREFIX + f"/knowledge-bases/{kb['kb_id']}/chunks")
        assert missing_list.status_code == 400, missing_list.text
        missing_delete = client.delete(
            PREFIX + f"/knowledge-bases/{kb['kb_id']}/chunks/whatever"
        )
        assert missing_delete.status_code == 400, missing_delete.text


def test_chunk_delete_accepts_doc_id_alias(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        call, kb, doc_id = _api(client, app)
        chunks = call("GET", f"/knowledge-bases/{kb['kb_id']}/chunks?doc_id={doc_id}")["items"]
        assert len(chunks) == 1
        call("DELETE", f"/knowledge-bases/{kb['kb_id']}/chunks/{chunks[0]['chunk_id']}?doc_id={doc_id}")
        assert call("GET", f"/knowledge-bases/{kb['kb_id']}/chunks?doc_id={doc_id}")["items"] == []
