"""密钥均为本地合成样例；不访问真实 Tavily。"""
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from ..adapters.tavily_keys import TavilyKeys
from ..engine.knowledge_base import kb_helper
from .host_fixture import make_app


def test_legacy_append_replace_and_safe_status(tmp_path):
    path = tmp_path / "tavily_key.txt"
    ring = TavilyKeys(path, lambda: "fallback")
    assert ring.status() == {"tavily_configured": True, "tavily_key_count": 0}
    assert ring.next_key() == "fallback"
    path.write_text("sample-A\n", encoding="utf-8")
    assert ring.save("append", ["sample-B","sample-C","sample-B"]) == 3
    for want in ["sample-A","sample-B","sample-C","sample-A"]:
        assert ring.status() == {"tavily_configured": True,"tavily_key_count":3}
        assert ring.next_key() == want
    for invalid in ([], [1], [""], ["sample-A\nsample-D"], ["x"*4097]):
        with pytest.raises(ValueError): ring.save("replace", invalid)
    assert ring.next_key() == "sample-B"
    if os.name != "nt": assert path.stat().st_mode & 0o077 == 0
    assert ring.save("replace", ["replacement"]) == 1
    assert TavilyKeys(path, lambda: None).next_key() == "replacement"


def test_atomic_write_failure_and_total_limit_leave_old_keys(tmp_path, monkeypatch):
    path = tmp_path / "keys"
    ring = TavilyKeys(path, lambda: None)
    ring.save("replace", ["original"])
    with pytest.raises(ValueError):
        ring.save("append", [f"additional-{i}" for i in range(32)])
    def simulate_io_failure(*args):
        raise OSError("模拟写入失败")
    monkeypatch.setattr(os, "replace", simulate_io_failure)
    with pytest.raises(OSError):
        ring.save("replace", ["replacement"])
    assert path.read_text(encoding="utf-8").strip() == "original"
    assert list(tmp_path.iterdir()) == [path]


def test_concurrent_selection_balances_without_losing_keys(tmp_path):
    ring = TavilyKeys(tmp_path / "keys", lambda: None)
    ring.save("replace", ["one", "two", "three"])
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert Counter(pool.map(lambda _: ring.next_key(), range(60))) == {"one":20,"two":20,"three":20}
        list(pool.map(lambda i: ring.save("append", [f"added-{i}"]), range(8)))
    assert ring.status()["tavily_key_count"] == 11


def test_imports_share_rotation_and_do_not_retry_failed_extraction(tmp_path, monkeypatch):
    prefix = "/api/plugin/kira_plugin_knowledge_base"
    app = make_app(tmp_path)
    seen = []
    async def extract(url, key):
        seen.append(key)
        await asyncio.sleep(0)  # 放行其他已经提交的导入任务。
        if url.endswith("fail"):
            raise kb_helper.URLImportError("模拟请求失败")
        return "测试网页原文 " + url.rsplit("/", 1)[1]
    monkeypatch.setattr(kb_helper, "extract_text_from_url", extract)
    with TestClient(app) as c:
        api = prefix + "/tavily-key"
        assert c.put(api, json={"key":"sample-A"}).status_code == 200
        added = c.put(api, json={"keys":["sample-B","sample-C"], "mode":"append"})
        assert added.json()["data"] == {"tavily_configured":True,"tavily_key_count":3}
        assert all(x not in c.get(prefix + "/config").text + added.text for x in ["sample-A","sample-B","sample-C"])
        paths=[]
        for name in ("first","second"):
            kb=c.post(prefix+"/knowledge-bases",json={"kb_name":name,"embedding_provider_id":"embedding:demo:embedding"}).json()["data"]
            paths.append(prefix+"/knowledge-bases/"+kb["kb_id"]+"/documents/import-url")
        # 两个库共用轮换；失败也只发一次请求，并且不消耗下一把重试。
        for i, name in enumerate(("p1", "p2", "fail", "p4")):
            job=c.post(paths[i%2],json={"url":"https://example.invalid/"+name}).json()["data"]
            c.portal.call(app.state.plugin.service.wait_for_idle)
            result=c.get(prefix+"/knowledge-bases/tasks/"+job["task_id"]).json()["data"]
            assert result["status"] == ("failed" if name == "fail" else "completed"), result
            c.get(prefix+"/config")
        assert seen == ["sample-A","sample-B","sample-C","sample-A"]


async def test_overlapping_url_requests_allocate_once_per_request(tmp_path, monkeypatch):
    ring=TavilyKeys(tmp_path/"keys",lambda:None); ring.save("append",["A","B","C"])
    calls=[]; arrived=asyncio.Event()
    async def wait_for_others(url, key):
        calls.append(key)
        if len(calls)==6: arrived.set()
        await asyncio.wait_for(arrived.wait(), 3)
        return "离线网页"
    monkeypatch.setattr(kb_helper,"extract_text_from_url",wait_for_others)
    ports=SimpleNamespace(next_tavily_key=ring.next_key)
    helpers=[SimpleNamespace(prov_mgr=ports,_clean_and_rechunk_content=AsyncMock(return_value=["内容"]),upload_document=AsyncMock()) for _ in range(2)]
    await asyncio.gather(*(kb_helper.KBHelper.upload_from_url(helpers[i%2], f"https://example.invalid/{i}") for i in range(6)))
    assert calls == ["A", "B", "C"] * 2


@pytest.mark.parametrize("raw", [b"\xff", b"two words\n", b"x" * (32 * 4098 + 4)])
def test_unreadable_keys_use_fallback_but_never_append_over_old_file(tmp_path, raw, caplog):
    path = tmp_path / "keys"
    path.write_bytes(raw)
    standby = TavilyKeys(path, lambda: "sample-standby")
    empty = TavilyKeys(path, lambda: None)
    assert standby.status() == {"tavily_configured": True, "tavily_key_count": None}
    assert empty.status() == {"tavily_configured": False, "tavily_key_count": None}
    assert standby.next_key() == "sample-standby"
    assert empty.next_key() is None
    assert "sample-standby" not in caplog.text
    with pytest.raises(ValueError, match="替换"):
        standby.save("append", ["sample-new"])
    assert path.read_bytes() == raw
    assert standby.save("replace", ["sample-new"]) == 1
    assert standby.next_key() == "sample-new"
