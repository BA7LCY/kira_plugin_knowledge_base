"""对照 AstrBot 同版输入边界，并核证插件新增的资源预算。"""
import asyncio
import io
import threading
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from starlette import formparsers

from ..application import dashboard, import_body
from ..engine.knowledge_base import import_budget, kb_helper
from ..engine.knowledge_base.chunking.markdown import MarkdownChunker
from ..engine.knowledge_base.chunking.recursive import RecursiveCharacterChunker
from ..engine.knowledge_base.parsers import markitdown_parser, pdf_parser
from ..engine.knowledge_base.parsers.base import ParseResult
from .host_fixture import make_app
from .test_pipeline import DISK
from .test_upload_jobs import PREFIX, _api, _library, _upload


def _request(blocks, **headers):
    received = []

    async def receive():
        index = len(received)
        if index >= len(blocks):
            pytest.fail("未接纳的请求不应读取正文")
        received.append(index)
        return {"type": "http.request", "body": blocks[index], "more_body": index + 1 < len(blocks)}

    scope = {
        "type": "http", "method": "POST", "path": "/",
        "headers": [(k.replace("_", "-").encode(), str(v).encode()) for k, v in headers.items()],
    }
    return Request(scope, receive=receive), received


@pytest.fixture
def direct_service(tmp_path):
    plugin = make_app(tmp_path).state.plugin
    service = dashboard.KnowledgeBaseService(SimpleNamespace(), tmp_path)
    plugin.service = service
    return plugin, service


def test_original_multipart_allowance():
    assert import_budget.MAX_UPLOAD_BYTES == 512 * (1 << 20)
    assert import_budget.MAX_MULTIPART_BYTES == 513 * (1 << 20)


@pytest.mark.parametrize("length,status", [(None, 411), (513 * (1 << 20) + 1, 413)])
async def test_multipart_preflight_does_not_read_body(direct_service, length, status):
    plugin, service = direct_service
    headers = {"content_type": "multipart/form-data; boundary=fixture"}
    if length is not None:
        headers["content_length"] = length
    req, calls = _request([], **headers)
    with pytest.raises(HTTPException) as err:
        await plugin.upload("lib", req)
    assert err.value.status_code == status
    assert not calls and not service.running and not service._incoming


async def test_measured_multipart_limit_closes_spooled_handles(direct_service, monkeypatch):
    plugin, service = direct_service
    first = b'--fixture\r\nContent-Disposition: form-data; name="file"; filename="small.md"\r\n\r\nabc'
    last = b'def\r\n--fixture--\r\n'
    monkeypatch.setattr(import_body, "MAX_MULTIPART_BYTES", len(first + last) - 1)
    created = []
    real = formparsers.SpooledTemporaryFile

    def tracked(*args, **kwargs):
        result = real(*args, **kwargs)
        created.append(result)
        return result

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", tracked)
    req, calls = _request([first, last], content_type="multipart/form-data; boundary=fixture", content_length=1)
    with pytest.raises(HTTPException) as err:
        await plugin.upload("lib", req)
    assert err.value.status_code == 413 and calls == [0, 1]
    assert created and all(handle.closed for handle in created)
    assert not service.upload_tasks and not service._incoming


async def test_actual_json_body_limit_even_without_declared_length(direct_service, monkeypatch):
    from .. import main

    plugin, service = direct_service
    monkeypatch.setattr(main, "MAX_IMPORT_JSON_BYTES", 12)
    request, calls = _request([b'{"documents":', b'[]}'], content_type="application/json")
    with pytest.raises(HTTPException) as err:
        await plugin.import_chunks("lib", request)
    assert err.value.status_code == 413
    assert not service.upload_tasks and not service._incoming


async def test_global_slot_covers_all_three_endpoints_before_body_read(direct_service):
    plugin, service = direct_service
    active = [asyncio.Event() for _ in range(3)]
    release = asyncio.Event()

    async def hold(entered):
        with service.import_slot():
            entered.set()
            await release.wait()

    holders = [asyncio.create_task(hold(e)) for e in active]
    try:
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in active)), 5)
        for endpoint in (plugin.upload, plugin.import_chunks, plugin.import_url):
            req, calls = _request([])
            with pytest.raises(HTTPException) as err:
                await endpoint("another-library", req)
            assert err.value.status_code == 429 and err.value.headers["Retry-After"] == "1"
            assert not calls
        assert len(service._incoming) == 3
    finally:
        release.set()
        await asyncio.gather(*holders)
    assert not service._incoming and not service.running


async def test_cancel_before_task_first_runs_cleans_staging(direct_service, tmp_path):
    _, service = direct_service
    staging = tmp_path / "owned-staging"
    staging.mkdir()
    (staging / "file").write_bytes(b"small offline fixture")

    async def should_not_start():
        pytest.fail("协程取消前未开始")

    with service.import_slot():
        service.spawn("pending", should_not_start(), staging_dir=staging)
        task, = service.running
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not staging.exists() and not service.running
    assert service.get_upload_progress("pending") == {
        "task_id": "pending", "status": "failed", "error": "导入任务已取消。",
    }


def test_terminal_retention_uses_completion_order_and_never_expires_active(direct_service, monkeypatch):
    _, service = direct_service
    time = [100]
    monkeypatch.setattr(dashboard, "monotonic", lambda: time[0])
    monkeypatch.setattr(dashboard, "MAX_TERMINAL_TASKS", 2)
    monkeypatch.setattr(dashboard, "TERMINAL_TASK_SECONDS", 10)
    for ident in ("first-submit", "first-finish", "third", "active"):
        service.init_task(ident)
    service.upload_progress["first-finish"] = {"stage": "parsing"}
    service.set_task_result("first-finish", "completed", result={"success_count": 1})
    assert "first-finish" not in service.upload_progress
    assert service.get_upload_progress("first-finish")["result"]["success_count"] == 1
    time[0] += 1
    service.set_task_result("first-submit", "failed", error="fixture")
    service.set_task_result("third", "completed", result={})
    with pytest.raises(dashboard.KnowledgeBaseServiceError, match="找不到该任务"):
        service.get_upload_progress("first-finish")
    time[0] = 110
    assert service.get_upload_progress("first-submit")["error"] == "fixture"
    time[0] = 111
    for ident in ("first-submit", "third"):
        with pytest.raises(dashboard.KnowledgeBaseServiceError, match="找不到该任务"):
            service.get_upload_progress(ident)
    assert service.get_upload_progress("active")["status"] == "pending"
    assert not service._finished_at


def test_file_budget_allows_boundary_and_rejects_aggregate(tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "MAX_UPLOAD_BYTES", 16)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _, path = _library(client)
        ident = _upload(client, path, [("small.md", "0123456789abcdef")])
        client.portal.call(app.state.plugin.service.wait_for_idle)
        assert _api(client, "GET", f"/knowledge-bases/tasks/{ident}")["result"]["success_count"] == 1
        resp = client.post(PREFIX + path + "/documents", files=[
            ("file", ("alpha.md", b"123456789")), ("file", ("beta.md", b"abcdefgh")),
        ])
        assert resp.status_code == 413, resp.text
        assert list(app.state.plugin.service.upload_tasks) == [ident]
        assert _api(client, "GET", path + "/documents")["total"] == 1


def test_structured_budget_counts_unicode_and_chunk_count_before_publishing(tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "MAX_CHUNKS", 2)
    monkeypatch.setattr(dashboard, "MAX_CHUNK_BYTES", 7)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _, path = _library(client)
        route = path + "/documents/import"
        data = {"documents": [{"file_name": "chunked.md", "chunks": ["甲", "abcd"]}]}
        ident = _api(client, "POST", route, json=data)["task_id"]
        client.portal.call(app.state.plugin.service.wait_for_idle)
        job = _api(client, "GET", f"/knowledge-bases/tasks/{ident}")
        assert job["status"] == "completed" and job["result"]["success_count"] == 1
        for chunks in (["甲", "abcde"], ["a", "b", "c"]):
            data["documents"][0]["chunks"] = chunks
            response = client.post(PREFIX + route, json=data)
            assert response.status_code == 413, response.text
        for file_name, file_type, expected in (("x" * 256, "txt", 413), ("x.md", "x" * 21, 413), (123, None, 400)):
            response = client.post(PREFIX + route, json={"documents": [{
                "file_name": file_name, "file_type": file_type, "chunks": ["regular"],
            }]})
            assert response.status_code == expected, response.text
        assert list(app.state.plugin.service.upload_tasks) == [ident]


def test_parse_budget_failure_leaves_other_batch_document_intact(tmp_path, monkeypatch):
    monkeypatch.setattr(import_budget, "MAX_TEXT_BYTES", 16)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _, path = _library(client)
        ident = _upload(client, path, [("over.md", "12345678901234567"), ("ok.md", "regular text")])
        client.portal.call(app.state.plugin.service.wait_for_idle)
        outcome = _api(client, "GET", f"/knowledge-bases/tasks/{ident}")
        assert outcome["status"] == "completed"
        assert outcome["result"]["success_count"] == outcome["result"]["failed_count"] == 1
        failed, = outcome["result"]["failed"]
        assert failed["code"] == "import_limit" and failed["file_name"] == "over.md"
        assert "拆分" in failed["error"]
        assert [doc["doc_name"] for doc in _api(client, "GET", path + "/documents")["items"]] == ["ok.md"]
        rejected = client.post(PREFIX + path + "/documents", files=[("file", ("x" * 254 + ".md", b"regular"))])
        assert rejected.status_code == 413, rejected.text
        assert list(app.state.plugin.service.upload_tasks) == [ident]


def test_paused_parser_keeps_slot_and_file_until_exit_but_old_library_reads(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        _, path = _library(client)
        plugin = app.state.plugin
        _upload(client, path, [("disk.md", DISK)])
        client.portal.call(plugin.service.wait_for_idle)
        event_loop_thread = client.portal.call(threading.get_ident)
        entered, unblock = threading.Event(), threading.Event()
        captured = {}

        class Parser:
            async def parse(self, source, name):
                captured.update(source=source, name=name, thread=threading.get_ident())
                entered.set()
                assert unblock.wait(8)
                return ParseResult(text="normal words for offline test", media=[])

        async def select(ext):
            assert ext == ".md"
            return Parser()

        async def cancel_while_working():
            task, = plugin.service.running
            task.cancel()
            await asyncio.sleep(0)
            return task.done()

        monkeypatch.setattr(kb_helper, "select_parser", select)
        ident = _upload(client, path, [("pending.md", "new doc")])
        try:
            assert entered.wait(5)
            source = captured["source"]
            assert isinstance(source, Path) and source.suffix == "" and captured["name"] == "pending.md"
            assert captured["thread"] != event_loop_thread and source.exists()
            assert not client.portal.call(cancel_while_working)
            assert source.exists()
            result = _api(client, "POST", path + "/retrieve", json={"query": "ST500DM002", "top_k": 5})
            assert any(row["doc_name"] == "disk.md" for row in result["results"])
        finally:
            unblock.set()
        client.portal.call(plugin.service.wait_for_idle)
        assert not source.exists()
        assert _api(client, "GET", f"/knowledge-bases/tasks/{ident}")["status"] == "failed"
        assert _api(client, "GET", path + "/documents")["total"] == 1


@pytest.mark.parametrize("attribute,limit", [("MAX_ARCHIVE_ENTRIES", 1), ("MAX_ARCHIVE_EXPANDED_BYTES", 2)])
async def test_archive_budget_checks_metadata_before_conversion(monkeypatch, attribute, limit):
    demo = io.BytesIO()
    with ZipFile(demo, "w") as archive:
        archive.writestr("one.txt", b"ab")
        archive.writestr("two.txt", b"cd")
    monkeypatch.setattr(markitdown_parser, attribute, limit)
    monkeypatch.setattr(markitdown_parser, "MarkItDown", lambda **_: pytest.fail("超限文档不应进入转换器"))
    with pytest.raises(import_budget.ImportLimitError, match="文档包"):
        await markitdown_parser.MarkitdownParser().parse(demo.getvalue(), "fixture.docx")


async def test_pdf_page_limit_before_text_extraction(tmp_path, monkeypatch):
    source = tmp_path / "no-extension"
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(width=100, height=100)
    with source.open("wb") as stream:
        writer.write(stream)
    monkeypatch.setattr(pdf_parser, "MAX_PDF_PAGES", 2)
    assert (await pdf_parser.PDFParser().parse(source, "fixture.pdf")).text == ""
    monkeypatch.setattr(pdf_parser, "MAX_PDF_PAGES", 1)
    with pytest.raises(import_budget.ImportLimitError, match="PDF 超过"):
        await pdf_parser.PDFParser().parse(source, "fixture.pdf")


@pytest.mark.parametrize("name,value,will_decode", [("MAX_IMAGE_PIXELS", 3, False), ("MAX_MEDIA_BYTES", 2, True)])
def test_pdf_media_quota_not_swallowed(monkeypatch, name, value, will_decode):
    class Image(dict):
        def get_data(self):
            assert will_decode
            return b"abc"

    class XObjects(dict):
        def get_object(self):
            return self

    class Page(dict):
        def extract_text(self):
            return "small page"

    image = Image({"/Subtype": "/Image", "/Filter": "/DCTDecode", "/Width": 2, "/Height": 2})
    page = Page({"/Resources": {"/XObject": XObjects({"/Fixture": image})}})
    monkeypatch.setattr(pdf_parser, name, value)
    with pytest.raises(import_budget.ImportLimitError, match="PDF"):
        pdf_parser.PDFParser()._extract(SimpleNamespace(pages=[page]))


async def test_chunk_budgets_fail_during_generation_and_preserve_normal_order(monkeypatch):
    recursive = RecursiveCharacterChunker(chunk_size=2, chunk_overlap=0, separators=[""])
    monkeypatch.setattr(import_budget, "MAX_CHUNKS", 2)
    assert await recursive.chunk("abcd", budget=import_budget.ChunkBudget()) == ["ab", "cd"]
    with pytest.raises(import_budget.ImportLimitError, match="分块数"):
        await recursive.chunk("abcde", budget=import_budget.ChunkBudget())
    markdown = MarkdownChunker(chunk_size=256, chunk_overlap=10)
    text = "# A\n\nabc\n\n~~~\n# Not a heading\n~~~\n\n# B\n\ndef"
    assert await markdown.chunk(text, budget=import_budget.ChunkBudget()) == await markdown.chunk(text)
