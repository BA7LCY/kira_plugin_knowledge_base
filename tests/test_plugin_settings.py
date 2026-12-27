"""插件配置从宿主设置页迁入知识库页，但保留原键和既有会话权限。"""
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from .host_fixture import make_app

ROOT = Path(__file__).resolve().parents[1]
CONFIG = "/api/plugin/kira_plugin_knowledge_base/config"
KEY = "/api/plugin/kira_plugin_knowledge_base/tavily-key"


def test_host_notice_and_documented_settings():
    schema = json.loads((ROOT / "schema.json").read_text(encoding="utf-8"))
    assert list(schema.values()) == [{"type": "info", "name": "设置请到插件页面设置"}]
    fields = json.loads((ROOT / "ui/chatSettings.json").read_text(encoding="utf-8"))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert set(fields) == {"chat_mode", "chat_libraries", "session_libraries", "kb_fusion_top_k", "kb_final_top_k", "kb_dense_weight"}
    for field in fields.values():
        assert f"| {field['name']} | {field['hint']} |" in readme


def test_settings_preserve_old_values_and_reopen(tmp_path):
    path = tmp_path / "fixture-plugin-config.json"
    old = {"chat_libraries": "旧资料,手册", "chat_mode": "normal",
           "session_libraries": '{"a":["手册"],"off":[]}', "untouched": "保留"}
    path.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    app = make_app(tmp_path)
    with TestClient(app) as client:
        before = client.get(CONFIG).json()["data"]
        assert before == {"chat_libraries": ["旧资料", "手册"], "chat_mode": "normal",
                          "session_libraries": {"a": {"kb_names": ["手册"]}, "off": {"kb_names": []}}, "session_rules_invalid": False,
                          "kb_fusion_top_k": 20, "kb_final_top_k": 5, "kb_dense_weight": 0.9,
                          "tavily_configured": False, "tavily_key_count": 0}
        for bad in ({"session_libraries": "{"}, {"session_libraries": "[]"},
                    {"session_libraries": '{"room":"手册"}'}, {"session_libraries": '{"r":[1]}'},
                    {"chat_mode": "other"}, {"chat_libraries": [17]}, {"wrong": "x"},
                    {"kb_fusion_top_k": 0}, {"kb_final_top_k": 1001}, {"kb_final_top_k": True},
                    {"kb_final_top_k": 2.5}, {"kb_dense_weight": -0.1}, {"kb_dense_weight": 1.1},
                    {"kb_dense_weight": True}, {"kb_dense_weight": "0.5"}):
            assert client.put(CONFIG, json=bad).status_code == 400
        assert client.get(CONFIG).json()["data"] == before
        assert json.loads(path.read_text(encoding="utf-8")) == old
        result = client.put(CONFIG, json={"chat_mode": "agent"})
        assert result.status_code == 200 and result.json()["data"]["saved"] == ["chat_mode"]
        assert app.state.plugin.settings["chat_mode"] == "agent"
        assert app.state.plugin.chat_names(SimpleNamespace(sid="off")) == []
        assert json.loads(path.read_text(encoding="utf-8")) == {**old, "chat_mode": "agent"}
        assert client.put(KEY, json={}).status_code == 400
        assert client.put(KEY, json={"key": "example-for-test-only"}).status_code == 200
        assert "example-for-test-only" not in client.get(CONFIG).text
    with TestClient(make_app(tmp_path)) as reopened:
        assert reopened.get(CONFIG).json()["data"] == {**before, "chat_mode": "agent", "tavily_configured": True, "tavily_key_count": 1}


def test_multiple_names_and_legacy_permission_fail_closed(tmp_path):
    path = tmp_path / "fixture-plugin-config.json"
    path.write_text(json.dumps({"chat_libraries": "手册", "session_libraries": "[invalid"}), encoding="utf-8")
    app = make_app(tmp_path)
    event = SimpleNamespace(sid="example")
    with TestClient(app) as client:
        assert client.get(CONFIG).json()["data"]["session_rules_invalid"]
        assert app.state.plugin.chat_names(event) == []
        assert client.put(CONFIG, json={"kb_final_top_k": 9}).status_code == 200
        assert json.loads(path.read_text(encoding="utf-8"))["session_libraries"] == "[invalid"
        patch = {"chat_libraries": ["手册,附录", "无线电"], "session_libraries": {"off": {"kb_names": []}, "a": {"kb_names": ["无线电"]}}}
        assert client.put(CONFIG, json=patch).status_code == 200
        saved=client.get(CONFIG).json()["data"]
        assert {k:saved[k] for k in patch} == patch and not saved["session_rules_invalid"]
        assert app.state.plugin.chat_names(event) == patch["chat_libraries"]
        assert app.state.plugin.chat_names(SimpleNamespace(sid="off")) == []
        assert app.state.plugin.chat_names(SimpleNamespace(sid="a")) == ["无线电"]


def test_effective_engine_limits_and_agentic_switch(tmp_path, monkeypatch):
    from .test_pipeline import DISK
    prefix = CONFIG.removesuffix("/config")
    app = make_app(tmp_path)
    with TestClient(app) as c:
        plugin = app.state.plugin
        kb = c.post(prefix + "/knowledge-bases", json={"kb_name": "manuals", "embedding_provider_id": "embedding:demo:embedding"}).json()["data"]
        upload = c.post(prefix + f"/knowledge-bases/{kb['kb_id']}/documents", files={"file": ("disk.md", DISK.encode(), "text/markdown")})
        assert upload.status_code == 200
        c.portal.call(plugin.service.close)
        calls = []
        real = plugin.manager.retrieval_manager.retrieve
        async def observe(**kwargs):
            calls.append((kwargs["top_k_fusion"], kwargs["top_m_final"], kwargs["dense_weight"]))
            return await real(**kwargs)
        monkeypatch.setattr(plugin.manager.retrieval_manager, "retrieve", observe)
        event = SimpleNamespace(sid="sample", messages=[SimpleNamespace(message_str="ST500DM002")])
        req = SimpleNamespace(user_prompt=[])
        assert c.put(CONFIG, json={"kb_fusion_top_k": 7, "kb_final_top_k": 1, "kb_dense_weight": 0.25}).status_code == 200
        c.portal.call(plugin.attach_reference, event, req)
        assert calls == [(7, 1, 0.25)] and "【知识 1】" in req.user_prompt[0].content and "【知识 2】" not in req.user_prompt[0].content
        assert c.put(CONFIG, json={"chat_mode": "agent", "kb_fusion_top_k": 11, "kb_final_top_k": 2, "kb_dense_weight": 0.4}).status_code == 200
        req.user_prompt.clear()
        c.portal.call(plugin.attach_reference, event, req)
        assert not req.user_prompt and len(calls) == 1
        result = c.portal.call(plugin.kira_kb_search, event, "ST500DM002")
        assert calls == [(7, 1, 0.25), (11, 2, 0.4)] and "【知识 2】" in result
        # 只改会话条数，仍继承全局库和融合数；自动、工具使用同一有效配置。
        assert c.put(CONFIG, json={"session_libraries": {"sample": {"kb_final_top_k": 1}}}).status_code == 200
        assert "【知识 2】" not in c.portal.call(plugin.kira_kb_search, event, "ST500DM002")
        assert calls[-1] == (11, 1, 0.4)
        assert c.put(CONFIG, json={"chat_mode": "normal"}).status_code == 200
        c.portal.call(plugin.attach_reference, event, req)
        assert calls[-1] == (11, 1, 0.4) and "【知识 1】" in req.user_prompt[0].content
        web = c.post(prefix + f"/knowledge-bases/{kb['kb_id']}/retrieve",
                     json={"query": "ST500DM002", "top_k_fusion": 20, "dense_weight": 0.99})
        assert web.status_code == 200 and calls[-1] == (20, 5, 0.4)
        assert c.put(CONFIG, json={"session_libraries": {"sample": {"kb_final_top_k": None}}}).status_code == 200
        assert "【知识 2】" in c.portal.call(plugin.kira_kb_search, event, "ST500DM002")
        assert calls[-1] == (11, 2, 0.4)
