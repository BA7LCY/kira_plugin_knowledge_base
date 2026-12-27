from fastapi.testclient import TestClient
from .host_fixture import make_app
from .test_pipeline import DISK


def test_dashboard_contract(tmp_path):
    app = make_app(tmp_path)
    prefix = "/api/plugin/kira_plugin_knowledge_base"
    with TestClient(app) as c:

        def call(method, path, **kw):
            r = c.request(method, prefix + path, **kw)
            assert r.status_code == 200, r.text
            return r.json()["data"]

        models = call("GET", "/models")
        assert models["defaults"]["embedding"] == "embedding:demo:embedding"
        kb = call(
            "POST",
            "/knowledge-bases",
            json={
                "kb_name": "manuals",
                "embedding_provider_id": models["defaults"]["embedding"],
                "rerank_provider_id": models["defaults"]["rerank"],
            },
        )
        path = "/knowledge-bases/" + kb["kb_id"]
        listed = call("GET", "/knowledge-bases")
        assert listed["total"] == 1
        assert isinstance(listed["items"][0]["size_bytes"], int)
        assert listed["items"][0]["size_bytes"] >= 0
        job = call(
            "POST",
            path + "/documents",
            files={"file": ("disk.md", DISK.encode(), "text/markdown")},
        )
        c.portal.call(app.state.plugin.service.close)
        task = call("GET", "/knowledge-bases/tasks/" + job["task_id"])
        assert task["result"]["success_count"] == 1, task
        hits = call(
            "POST",
            path + "/retrieve",
            json={"query": "ST500DM002", "kb_names": ["manuals"], "top_k": 5},
        )
        assert hits["results"][0]["doc_name"] == "disk.md"
        assert c.post(prefix + path + "/answer", json={"query": "ST500DM002"}).status_code == 404
        docs = call("GET", path + "/documents")
        doc_id = docs["items"][0]["doc_id"]
        chunks = call("GET", path + "/chunks?document_id=" + doc_id)
        assert chunks["total"] == 2
        response = c.put(prefix + path, json={"embedding_provider_id": "wrong"})
        assert response.status_code == 400
        from types import SimpleNamespace as N
        import asyncio

        event = N(sid="chat", messages=[N(message_str="ST500DM002")])
        plugin = app.state.plugin
        txt = c.portal.call(plugin.kira_kb_search, event, "ST500DM002")
        assert "来源: manuals / disk.md" in txt and "相关度:" in txt
        req = N(user_prompt=[],tool_set=None)
        c.portal.call(plugin.attach_reference, event, req)
        assert req.user_prompt[0].content.startswith("[Related Knowledge Base Results]:\n")
        call("DELETE", path + "/documents/" + doc_id)
        assert call("GET", path + "/documents")["total"] == 0
        call("DELETE", path)
        assert call("GET", "/knowledge-bases")["total"] == 0


def test_picker_can_create_without_rerank(tmp_path):
    prefix = "/api/plugin/kira_plugin_knowledge_base"
    with TestClient(make_app(tmp_path)) as client:
        catalog = client.get(prefix + "/models").json()["data"]
        model = catalog["embedding"][0]
        assert model["name"] and model["id"]
        response = client.post(
            prefix + "/knowledge-bases",
            json={"kb_name": "只用嵌入", "embedding_provider_id": model["id"], "rerank_provider_id": None},
        )
        assert response.status_code == 200, response.text
        kb_id = response.json()["data"]["kb_id"]
        saved = client.get(f"{prefix}/knowledge-bases/{kb_id}").json()["data"]
        assert saved["embedding_provider_id"] == model["id"]
        assert not saved["rerank_provider_id"]
