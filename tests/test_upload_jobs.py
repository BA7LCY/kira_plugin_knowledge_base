"""上传结束日志及等待嵌入期间的隔离回归。"""

import asyncio
import logging
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from ..engine.ports import logger as engine_logger
from .host_fixture import make_app
from .test_pipeline import DISK

PREFIX = "/api/plugin/kira_plugin_knowledge_base"


def _api(client, method, path, **kwargs):
    resp = client.request(method, PREFIX + path, **kwargs)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _library(client):
    kb = _api(
        client,
        "POST",
        "/knowledge-bases",
        json={"kb_name": "manuals", "embedding_provider_id": "embedding:demo:embedding"},
    )
    return kb["kb_id"], f"/knowledge-bases/{kb['kb_id']}"


def _upload(client, path, documents):
    return _api(
        client,
        "POST",
        path + "/documents",
        files=[("file", (name, text.encode(), "text/markdown")) for name, text in documents],
    )["task_id"]


@pytest.mark.parametrize("second_valid", [True, False])
def test_upload_has_one_terminal_summary(tmp_path, monkeypatch, second_valid):
    host_info, engine_error = Mock(), Mock()
    monkeypatch.setattr(logging.getLogger("test"), "info", host_info)
    monkeypatch.setattr(engine_logger, "error", engine_error)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _, path = _library(client)
        marker = "upload-body-not-logged"
        files = [("first.md", f"# 手册\n\n{marker}"), ("second.md", "# 补充\n\n有内容" if second_valid else " \n")]
        ident = _upload(client, path, files)
        client.portal.call(app.state.plugin.service.close)
        job = _api(client, "GET", f"/knowledge-bases/tasks/{ident}")

    successes = 2 if second_valid else 1
    assert job["status"] == "completed"
    assert job["result"]["success_count"] == successes
    assert job["result"]["failed_count"] == 2 - successes
    summary, = [
        call.args[0]
        for call in host_info.call_args_list
        if call.args and call.args[0].startswith("[知识库] 上传结束")
    ]
    assert re.fullmatch(
        rf"\[知识库\] 上传结束 \| 任务 {ident[:8]} \| 成功 {successes}/2 \| 耗时 \d+\.\d+s",
        summary,
    )
    assert marker not in summary
    failures = [
        call.args[0]
        for call in engine_error.call_args_list
        if call.args and "上传文档 second.md 失败" in call.args[0]
    ]
    assert len(failures) == 2 - successes


async def _wait_event(event):
    await asyncio.wait_for(event.wait(), timeout=10)


@pytest.mark.parametrize("reload_provider", [False, True])
def test_paused_embedding_allows_chat_and_drains_on_close(tmp_path, monkeypatch, reload_provider):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        plugin = app.state.plugin
        kb_id, path = _library(client)
        _upload(client, path, [("disk.md", DISK)])
        client.portal.call(plugin.service.wait_for_idle)
        marked_text = "UNFINISHED_VECTOR_FIXTURE"

        async def pause_next_embedding():
            helper = await plugin.manager.get_kb(kb_id)
            provider = helper.vec_db.embedding_provider
            original = provider.get_embeddings
            entered, release = asyncio.Event(), asyncio.Event()

            async def wait_if_upload(texts):
                if any(marked_text in text for text in texts):
                    entered.set()
                    await release.wait()
                return await original(texts)

            monkeypatch.setattr(provider, "get_embeddings", wait_if_upload)
            return entered, release, helper.kb_db.index_lock(kb_id), helper, provider

        entered, release, write_lock, helper, original_provider = client.portal.call(pause_next_embedding)
        active_db = helper.vec_db
        ident = _upload(client, path, [("pending.md", f"# 新资料\n\n{marked_text}")])
        close_entered = asyncio.Event()

        async def drain():
            close_entered.set()
            await plugin.service.close()

        async def ordinary_event():
            event = SimpleNamespace(sid="chat", messages=[SimpleNamespace(message_str="ST500DM002")])
            req = SimpleNamespace(user_prompt=[], tool_set=None)
            await asyncio.wait_for(plugin.attach_reference(event, req), timeout=10)
            return req.user_prompt[0].content

        try:
            client.portal.call(_wait_event, entered)
            draining = client.portal.start_task_soon(drain)
            client.portal.call(_wait_event, close_entered)
            assert client.portal.call(write_lock.locked)
            assert not draining.done()
            if reload_provider:
                replacement = object()
                monkeypatch.setattr(plugin.ctx.provider_mgr, "get_all_providers", lambda: {"demo": replacement})
            assert "来源: manuals / disk.md" in client.portal.call(ordinary_event)
            assert helper.vec_db is active_db
            assert (active_db.embedding_provider is not original_provider) is reload_provider
            assert active_db.document_storage.engine is not None
            job = _api(client, "GET", f"/knowledge-bases/tasks/{ident}")
            assert job["status"] == "processing"
            assert _api(client, "GET", path + "/documents")["total"] == 1
            assert not draining.done()
        finally:
            client.portal.call(release.set)

        draining.result(timeout=20)
        job = _api(client, "GET", f"/knowledge-bases/tasks/{ident}")
        assert job["status"] == "completed" and job["result"]["success_count"] == 1
        assert _api(client, "GET", path + "/documents")["total"] == 2
        hits = _api(client, "POST", path + "/retrieve", json={"query": marked_text, "top_k": 5})
        assert any(r["doc_name"] == "pending.md" for r in hits["results"])
