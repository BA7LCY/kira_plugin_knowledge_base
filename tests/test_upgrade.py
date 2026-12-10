"""保数据升级：同一数据目录先用旧实例建库上传，关闭后按 0.1.1 代码重新加载并检索。"""

from fastapi.testclient import TestClient

from .host_fixture import make_app
from .test_pipeline import DISK


def test_upgrade_keeps_data(tmp_path):
    prefix = "/api/plugin/kira_plugin_knowledge_base"
    data_root = tmp_path / "keep"

    app = make_app(data_root)
    with TestClient(app) as c:
        kb = c.post(
            prefix + "/knowledge-bases",
            json={
                "kb_name": "old",
                "embedding_provider_id": "embedding:demo:embedding",
                "rerank_provider_id": "rerank:demo:rerank",
            },
        ).json()["data"]
        kb_id = kb["kb_id"]
        r = c.post(
            prefix + f"/knowledge-bases/{kb_id}/documents",
            files={"file": ("old.md", b"# old note\n\nST500DM002 capacity 500 GB", "text/markdown")},
        )
        assert r.status_code == 200, r.text
        job = r.json()["data"]
        c.portal.call(app.state.plugin.service.close)
        task = c.get(prefix + "/knowledge-bases/tasks/" + job["task_id"]).json()["data"]
        assert task["result"]["success_count"] == 1, task
        assert c.get(prefix + "/knowledge-bases").status_code == 200

    # 升级：同一数据目录，重新构建应用（0.1.1 代码）
    app2 = make_app(data_root)
    with TestClient(app2) as c2:
        items = c2.get(prefix + "/knowledge-bases").json()["data"]["items"]
        assert any(i["kb_name"] == "old" for i in items), items
        r = c2.post(
            prefix + f"/knowledge-bases/{kb_id}/retrieve",
            json={"query": "ST500DM002", "top_k": 5},
        )
        assert r.status_code == 200, r.text
        res = r.json()["data"]
        assert res["results"], res
        assert "ST500DM002" in res["results"][0]["content"]
