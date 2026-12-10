import base64
import importlib.util
import logging

import pytest
from fastapi.testclient import TestClient

from .host_fixture import make_app
from .test_pipeline import DISK

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("matplotlib") is None
    or importlib.util.find_spec("sklearn") is None,
    reason="分布图依赖的可选库未安装",
)


def _create_kb_with_doc(client, app):
    prefix = "/api/plugin/kira_plugin_knowledge_base"

    def call(method, path, **kw):
        response = client.request(method, prefix + path, **kw)
        assert response.status_code == 200, response.text
        return response.json()["data"]

    models = call("GET", "/models")
    kb = call(
        "POST",
        "/knowledge-bases",
        json={
            "kb_name": "分布图用例",
            "embedding_provider_id": models["defaults"]["embedding"],
            "rerank_provider_id": None,
        },
    )
    job = call(
        "POST",
        f"/knowledge-bases/{kb['kb_id']}/documents",
        files={"file": ("disk.md", DISK.encode(), "text/markdown")},
    )
    client.portal.call(app.state.plugin.service.close)
    call("GET", "/knowledge-bases/tasks/" + job["task_id"])
    return kb, call


def test_debug_retrieve_draws_chart_without_missing_glyphs(tmp_path, caplog):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        kb, call = _create_kb_with_doc(client, app)
        caplog.set_level(logging.WARNING)
        data = call(
            "POST",
            f"/knowledge-bases/{kb['kb_id']}/retrieve",
            json={
                "query": "ST500DM002",
                "kb_names": [kb["kb_name"]],
                "top_k": 5,
                "debug": True,
            },
        )
        assert data["results"]
        image = base64.b64decode(data["visualization"])
        assert image.startswith(b"\x89PNG")
        assert len(image) > 20000
        for record in caplog.records:
            text = record.getMessage()
            assert "Glyph" not in text, text
            assert "missing from current font" not in text, text


def test_chart_uses_a_cjk_font_when_the_system_has_one(tmp_path):
    import matplotlib
    from matplotlib import font_manager

    candidates = (
        "Microsoft YaHei",
        "SimHei",
        "PingFang SC",
        "Hiragino Sans GB",
        "Noto Sans CJK SC",
        "Source Han Sans SC",
        "WenQuanYi Zen Hei",
    )
    installed = {item.name for item in font_manager.fontManager.ttflist}
    expected = next((name for name in candidates if name in installed), None)

    app = make_app(tmp_path)
    with TestClient(app) as client:
        kb, call = _create_kb_with_doc(client, app)
        call(
            "POST",
            f"/knowledge-bases/{kb['kb_id']}/retrieve",
            json={
                "query": "ST500DM002",
                "kb_names": [kb["kb_name"]],
                "top_k": 5,
                "debug": True,
            },
        )

    chosen = matplotlib.pyplot.rcParams["font.sans-serif"][0]
    if expected is None:
        # 系统没有中文字体时应当保持默认字体，退化成英文标注
        assert chosen == "DejaVu Sans"
    else:
        assert chosen == expected
