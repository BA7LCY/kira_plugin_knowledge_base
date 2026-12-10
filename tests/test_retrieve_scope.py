"""检索接口尊重请求体里的库名列表，而不是只查路径上的那个库。"""

import importlib.util
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from .host_fixture import make_app

PREFIX = "/api/plugin/kira_plugin_knowledge_base"
RADIO = "# IC-7300\n\n## 启用内置天调\n\n按 TUNER 开启内置天调，屏幕显示 TUNE。\n"


def _seed(client, app, name, text):
    def call(method, path, **kw):
        response = client.request(method, PREFIX + path, **kw)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    models = call("GET", "/models")
    kb = call(
        "POST",
        "/knowledge-bases",
        json={
            "kb_name": name,
            "embedding_provider_id": models["defaults"]["embedding"],
            "rerank_provider_id": None,
        },
    )
    job = call(
        "POST",
        f"/knowledge-bases/{kb['kb_id']}/documents",
        files={"file": (name + ".md", text.encode(), "text/markdown")},
    )
    client.portal.call(app.state.plugin.service.wait_for_idle)
    call("GET", "/knowledge-bases/tasks/" + job["task_id"])
    return kb


def test_retrieve_uses_kb_names_from_body(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        manual = _seed(client, app, "原厂手册", "# 数据手册\n\n## ST500DM002\n\n容量 500 GB。\n")
        radio = _seed(client, app, "无线电笔记", RADIO)

        def retrieve(names):
            response = client.post(
                PREFIX + f"/knowledge-bases/{manual['kb_id']}/retrieve",
                json={"query": "内置天调", "kb_names": names, "top_k": 5},
            )
            assert response.status_code == 200, response.text
            return response.json()["data"]["results"]

        only_radio = retrieve([radio["kb_name"]])
        assert only_radio, "请求体指定无线电笔记时应能搜到内容"
        assert {row["kb_name"] for row in only_radio} == {"无线电笔记"}

        both = retrieve([manual["kb_name"], radio["kb_name"]])
        assert "无线电笔记" in {row["kb_name"] for row in both}


def test_retrieve_falls_back_to_path_kb_when_body_omits_names(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        radio = _seed(client, app, "无线电笔记", RADIO)
        response = client.post(
            PREFIX + f"/knowledge-bases/{radio['kb_id']}/retrieve",
            json={"query": "内置天调", "top_k": 5},
        )
        assert response.status_code == 200, response.text
        rows = response.json()["data"]["results"]
        assert rows and {row["kb_name"] for row in rows} == {"无线电笔记"}


@pytest.mark.skipif(
    importlib.util.find_spec("matplotlib") is None
    or importlib.util.find_spec("sklearn") is None,
    reason="分布图依赖的可选库未安装",
)
def test_chart_title_says_only_first_kb_is_drawn(tmp_path):
    import matplotlib.pyplot as plt

    from ..application.visualization import generate_tsne_visualization

    app = make_app(tmp_path)
    with TestClient(app) as client:
        manual = _seed(client, app, "原厂手册", "# 数据手册\n\n## ST500DM002\n\n容量 500 GB。\n")
        radio = _seed(client, app, "无线电笔记", RADIO)
        manager = app.state.plugin.service.get_kb_manager()
        captured = {}
        original = plt.title

        def spy(text, *args, **kwargs):
            captured["title"] = text
            return original(text, *args, **kwargs)

        with patch.object(plt, "title", spy):
            client.portal.call(
                generate_tsne_visualization,
                "内置天调",
                [manual["kb_name"], radio["kb_name"]],
                manager,
            )

    assert "只画出第一个库" in captured["title"]
