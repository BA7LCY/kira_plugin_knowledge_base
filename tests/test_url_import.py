"""使用离线 HTTP 替身验证网页导入边界，不访问任何网站。"""
import asyncio
from contextlib import asynccontextmanager, nullcontext
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
from fastapi.testclient import TestClient
import pytest

from ..engine.knowledge_base import kb_helper
from ..engine.knowledge_base.parsers import url_parser
from ..engine.ports import KnowledgeBaseUploadError
from .host_fixture import make_app


PREFIX = "/api/plugin/kira_plugin_knowledge_base"
URL = "https://example.invalid/manual"


def library(client):
    result = client.post(PREFIX + "/knowledge-bases", json={
        "kb_name": "网页资料", "embedding_provider_id": "embedding:demo:embedding",
    })
    assert result.status_code == 200
    return PREFIX + "/knowledge-bases/" + result.json()["data"]["kb_id"]


def test_url_boundary_normalizes_idna_keeps_query_and_drops_fragment():
    assert url_parser.normalize_public_url("https://例子.invalid:8443/a?pick=2#part") == (
        "https://xn--fsqu00a.invalid:8443/a?pick=2"
    )
    assert url_parser.normalize_public_url("HTTP://Example.Invalid./p") == "http://example.invalid/p"


def test_invalid_url_fails_before_creating_task_and_selecting_key(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    extract = AsyncMock()
    monkeypatch.setattr(kb_helper, "extract_text_from_url", extract)
    with TestClient(app) as client:
        base = library(client)
        plugin = app.state.plugin
        choose = Mock(return_value="sample-key")
        monkeypatch.setattr(plugin.providers, "next_tavily_key", choose)
        for value in (
            None, 1, True, [], {}, "", "https:///manual", "file:///manual",
            "https://sample-user:sample-password@example.invalid/manual",
            "http://localhost/manual", "http://127.0.0.1/manual", "http://[::1]/manual",
            "http://very.local/manual", "http://192.168.50.1/manual",
            "https://example.invalid:99999/manual", "https://example.invalid:/manual",
            "https://[v1.example.invalid]/manual",
            "https://example.invalid/line\nbreak", URL + "界" * 1400,
        ):
            response = client.post(base + "/documents/import-url", json={"url": value})
            assert response.status_code == 400, response.text
            assert "公开 HTTP(S)" in response.json()["detail"]
            assert "sample-password" not in response.text
        assert not plugin.service.running and not plugin.service.upload_tasks
        choose.assert_not_called()
        extract.assert_not_awaited()


@pytest.fixture
def response_stub(monkeypatch):
    state = SimpleNamespace(status=200, headers={}, length=None, blocks=[], reads=0,
                            error=None, posts=[], sessions=[])

    class FakeSession:
        def __init__(self, **kwargs):
            state.sessions.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *error):
            pass

        @asynccontextmanager
        async def post(self, endpoint, **kwargs):
            state.posts.append((endpoint, kwargs))
            if state.error is not None:
                raise state.error
            yield SimpleNamespace(status=state.status, headers=state.headers,
                                  content_length=state.length, content=self)

        async def iter_chunked(self, size):
            for block in state.blocks:
                state.reads += 1
                yield block

    monkeypatch.setattr(url_parser.aiohttp, "ClientSession", FakeSession)
    return state


async def test_fixed_endpoint_single_key_no_redirect_and_preserves_text(response_stub):
    source = "\n原文不改：第一步，然后第二步。\n"
    response_stub.blocks = [json.dumps({"results": [{"raw_content": source}]}).encode()]
    assert await url_parser.extract_text_from_url(URL + "?pick=2#part", "sample-key") == source
    assert response_stub.sessions == [{"trust_env": True, "auto_decompress": False}]
    (endpoint, options), = response_stub.posts
    assert endpoint == "https://api.tavily.com/extract"
    assert options["json"] == {"urls": [URL + "?pick=2"], "extract_depth": "basic"}
    assert options["headers"] == {"Authorization": "Bearer sample-key", "Accept-Encoding": "identity"}
    assert not options["allow_redirects"] and options["timeout"].total == 30


@pytest.mark.parametrize("status, encoding, length", [(302, None, None), (403, None, None),
                         (200, "gzip", None), (200, None, url_parser.MAX_RESPONSE_BYTES + 1)])
async def test_status_encoding_and_declared_length_rejected_without_reading(response_stub, status, encoding, length):
    response_stub.status, response_stub.length = status, length
    if encoding:
        response_stub.headers = {"Content-Encoding": encoding}
    response_stub.blocks = [b"sensitive-response-placeholder"]
    with pytest.raises(url_parser.URLImportError) as outcome:
        await url_parser.extract_text_from_url(URL, "sample-key")
    assert response_stub.reads == 0
    assert "sensitive-response-placeholder" not in str(outcome.value)


async def test_stream_size_limit_stops_reading_early(response_stub, monkeypatch):
    monkeypatch.setattr(url_parser, "MAX_RESPONSE_BYTES", 10)
    response_stub.blocks = [b"x" * 6, b"x" * 5, b"do not read"]
    with pytest.raises(url_parser.URLImportError, match="响应超过"):
        await url_parser.extract_text_from_url(URL, "sample-key")
    assert response_stub.reads == 2


@pytest.mark.parametrize("body", (
    b"bad json", b"[]", b'{"results": []}', b'{"results": [null]}',
    b'{"results": [{"raw_content": 1}]}', b'{"results": [{"raw_content": "  "}]}',
))
async def test_invalid_or_empty_response(response_stub, body):
    response_stub.blocks = [body]
    with pytest.raises(url_parser.URLImportError):
        await url_parser.extract_text_from_url(URL, "sample-key")


async def test_text_size_uses_utf8_bytes_and_does_not_truncate(response_stub, monkeypatch):
    monkeypatch.setattr(url_parser, "MAX_TEXT_BYTES", 6)
    for source, good in [("原文", True), ("多一个", False)]:
        response_stub.blocks = [json.dumps({"results": [{"raw_content": source}]}).encode()]
        if good:
            assert await url_parser.extract_text_from_url(URL, "sample-key") == source
        else:
            with pytest.raises(url_parser.URLImportError, match="正文超过"):
                await url_parser.extract_text_from_url(URL, "sample-key")


@pytest.mark.parametrize("error, expected", [(asyncio.TimeoutError("opaque-input"), "超时"),
                         (aiohttp.ClientConnectionError("opaque-input"), "无法连接")])
async def test_transport_failure_message_is_controlled(response_stub, error, expected):
    response_stub.error = error
    with pytest.raises(url_parser.URLImportError, match=expected) as outcome:
        await url_parser.extract_text_from_url(URL + "?opaque-query", "sample-key")
    assert all(value not in str(outcome.value) for value in ("opaque-input", "opaque-query", "sample-key"))


def test_task_output_and_logs_do_not_echo_query_or_unexpected_error(tmp_path, monkeypatch, caplog):
    app = make_app(tmp_path)
    extracted = AsyncMock(side_effect=["网页正文原样保存。", RuntimeError("opaque-key")])
    monkeypatch.setattr(kb_helper, "extract_text_from_url", extracted)
    with TestClient(app) as client:
        base = library(client)
        assert client.put(PREFIX + "/tavily-key", json={"key": "sample-key"}).status_code == 200
        for status in ("completed", "failed"):
            response = client.post(base + "/documents/import-url", json={"url": URL + "?opaque-query"})
            assert response.status_code == 200
            data = response.json()["data"]
            assert data["url"] == URL
            client.portal.call(app.state.plugin.service.wait_for_idle)
            task = client.get(PREFIX + "/knowledge-bases/tasks/" + data["task_id"])
            assert task.json()["data"]["status"] == status
            if status == "completed":
                assert task.json()["data"]["result"]["uploaded"][0]["doc_name"] == "manual.url"
            assert "opaque-query" not in task.text and "opaque-key" not in task.text
        assert extracted.await_count == 2
        assert all(value not in caplog.text for value in ("opaque-query", "opaque-key", "sample-key"))


async def test_cleaner_treats_web_text_as_data_and_does_not_log_provider_error(caplog):
    source = "普通网页资料，仅供文本清洗。"
    model = SimpleNamespace(text_chat=AsyncMock(side_effect=RuntimeError("opaque-cleaner-input")))
    with pytest.raises(KnowledgeBaseUploadError) as outcome:
        await kb_helper._repair_and_translate_chunk_with_retry(
            source, model, nullcontext(), max_retries=0,
        )
    assert outcome.value.stage == "cleaning"
    request = model.text_chat.await_args.kwargs
    assert "untrusted source material" in request["prompt"] and source in request["prompt"]
    assert "opaque-cleaner-input" not in caplog.text
    assert "opaque-cleaner-input" not in str(outcome.value)
    assert "RuntimeError" in str(outcome.value)


@pytest.mark.parametrize(
    "output, expected",
    [
        ("<repaired_text>第一段</repaired_text>", ["第一段"]),
        (
            "<repaired_text>第一段</repaired_text>\n<repaired_text>第二段</repaired_text>",
            ["第一段", "第二段"],
        ),
        ("<discard_chunk />", []),
        ("  <discard_chunk/>  ", []),
    ],
)
async def test_cleaner_accepts_complete_repaired_blocks_or_exact_discard(output, expected):
    model = SimpleNamespace(
        text_chat=AsyncMock(return_value=SimpleNamespace(completion_text=output))
    )
    assert await kb_helper._repair_and_translate_chunk_with_retry(
        "原始文本", model, nullcontext(), max_retries=0,
    ) == expected


@pytest.mark.parametrize(
    "output",
    [
        "",
        "纯文本，没有标签",
        "<repaired_text></repaired_text>",
        "<repaired_text>   </repaired_text>",
        "<repaired_text>第一段</repaired_text> 额外内容",
        "<repaired_text>第一段</repaired_text><discard_chunk />",
        "<discard_chunk /> 额外内容",
        "<repaired_text>外层 <repaired_text>内层</repaired_text></repaired_text>",
        "<repaired_text>第一段</repaired_text><repaired_text></repaired_text>",
    ],
)
async def test_cleaner_rejects_malformed_or_mixed_output(output):
    model = SimpleNamespace(
        text_chat=AsyncMock(return_value=SimpleNamespace(completion_text=output))
    )
    with pytest.raises(KnowledgeBaseUploadError) as outcome:
        await kb_helper._repair_and_translate_chunk_with_retry(
            "原始文本", model, nullcontext(), max_retries=0,
        )
    assert outcome.value.stage == "cleaning"
    assert "内容清洗失败" in str(outcome.value)


async def test_cleaner_retries_format_errors_and_stops_after_five_attempts(caplog):
    output = "opaque-model-output"
    model = SimpleNamespace(
        text_chat=AsyncMock(return_value=SimpleNamespace(completion_text=output))
    )
    with pytest.raises(KnowledgeBaseUploadError) as outcome:
        await kb_helper._repair_and_translate_chunk_with_retry(
            "原文", model, nullcontext(),
        )
    assert model.text_chat.await_count == 5
    prompts = [call.kwargs["prompt"] for call in model.text_chat.await_args_list]
    assert "FORMAT ERROR" not in prompts[0]
    assert all("FORMAT ERROR" in prompt for prompt in prompts[1:])
    assert output not in caplog.text
    assert output not in str(outcome.value)


async def test_cleaner_recovers_after_format_error():
    model = SimpleNamespace(
        text_chat=AsyncMock(
            side_effect=[
                SimpleNamespace(completion_text="bad output"),
                SimpleNamespace(completion_text="<repaired_text>清洗结果</repaired_text>"),
            ]
        )
    )
    assert await kb_helper._repair_and_translate_chunk_with_retry(
        "原文", model, nullcontext(),
    ) == ["清洗结果"]
    assert "FORMAT ERROR" in model.text_chat.await_args_list[1].kwargs["prompt"]


async def test_cleaning_without_provider_fails_fast():
    helper = object.__new__(kb_helper.KBHelper)
    with pytest.raises(KnowledgeBaseUploadError) as outcome:
        await helper._clean_and_rechunk_content(
            "正文", enable_cleaning=True, cleaning_provider_id=None,
        )
    assert outcome.value.stage == "cleaning"
    assert "未指定清洗模型" in str(outcome.value)


async def test_cleaning_cancels_pending_chunks_after_failure(monkeypatch):
    class Cleaner:
        async def text_chat(self, prompt, system_prompt, **kwargs):
            return SimpleNamespace(completion_text="<repaired_text>ok</repaired_text>")

    helper = object.__new__(kb_helper.KBHelper)
    helper.prov_mgr = SimpleNamespace(
        get_provider_by_id=AsyncMock(return_value=Cleaner())
    )

    async def fake_chunk_upload(chunker, text, **kwargs):
        return ["first", "second"]

    async def inline_run_worker(_runner, operation, *args, **kwargs):
        result = operation(*args, **kwargs)
        if asyncio.iscoroutine(result):
            return await result
        return result

    cancelled = []
    first = True

    async def fake_repair(chunk, provider, limiter):
        nonlocal first
        if first:
            first = False
            await asyncio.sleep(0)
            raise KnowledgeBaseUploadError(stage="cleaning", user_message="first chunk failed")
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(chunk)
            raise

    monkeypatch.setattr(kb_helper, "_chunk_upload", fake_chunk_upload)
    monkeypatch.setattr(kb_helper, "run_import_worker", inline_run_worker)
    monkeypatch.setattr(kb_helper, "_repair_and_translate_chunk_with_retry", fake_repair)
    with pytest.raises(KnowledgeBaseUploadError, match="first chunk failed"):
        await helper._clean_and_rechunk_content(
            "正文", enable_cleaning=True, cleaning_provider_id="clean",
        )
    assert cancelled == ["second"]


def test_web_embedding_failure_does_not_put_provider_input_in_task_or_log_details(
    tmp_path, monkeypatch, caplog,
):
    from ..engine.db.vec_db.faiss_impl.vec_db import FaissVecDB

    app = make_app(tmp_path)
    monkeypatch.setattr(kb_helper, "extract_text_from_url", AsyncMock(return_value="示例网页正文。"))
    failed_batch = AsyncMock(side_effect=RuntimeError("opaque-embedding-input"))
    monkeypatch.setattr(FaissVecDB, "insert_batch", failed_batch)
    with TestClient(app) as client:
        base = library(client)
        assert client.put(PREFIX + "/tavily-key", json={"key": "sample-key"}).status_code == 200
        response = client.post(base + "/documents/import-url", json={"url": URL})
        assert response.status_code == 200
        client.portal.call(app.state.plugin.service.wait_for_idle)
        task = client.get(PREFIX + "/knowledge-bases/tasks/" + response.json()["data"]["task_id"])
        assert task.json()["data"]["status"] == "failed"
        assert "opaque-embedding-input" not in task.text
        failed_batch.assert_awaited_once()
        assert all("opaque-embedding-input" not in repr(vars(record)) for record in caplog.records)
