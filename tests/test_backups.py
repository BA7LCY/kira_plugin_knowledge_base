import asyncio
import hashlib
import json
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from .host_fixture import make_app
from ..application.backups import _snapshot_sqlite

PREFIX = "/api/plugin/kira_plugin_knowledge_base"


def call(client, method, path, **kwargs):
    response = client.request(method, PREFIX + path, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def seed_kb(plugin, name, texts):
    helper = await plugin.manager.create_kb(
        name, embedding_provider_id="embedding:demo:embedding"
    )
    doc = await helper.upload_document(
        name + ".md", None, "md", pre_chunked_text=texts
    )
    return helper, doc


async def add_media(plugin, helper, doc):
    media = await helper._save_media(
        doc.doc_id, "image", "diagram.png", b"PNGDATA", "image/png"
    )
    async with helper.kb_db.get_db() as session:
        async with session.begin():
            session.add(media)
    return media


def add_feedback(plugin):
    store = plugin.feedback.store
    snapshot_id = store.record_snapshot(
        sid="sid-1", speaker_id="user-1", event_id="event-1",
        query="ST500DM002", limit=5, sources=[],
    )
    ticket = store.submit_ticket(
        sid="sid-1", speaker_id="user-1", snapshot_id=snapshot_id,
        feedback="测试反馈", clear=True,
    )
    return snapshot_id, ticket["id"]


def zip_entries(path):
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def write_zip(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)


def update_manifest(entries, mutate):
    manifest = json.loads(entries["manifest.json"])
    mutate(manifest)
    entries["manifest.json"] = json.dumps(
        manifest, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def replace_file(entries, name, data, *, update_hash=True):
    entries[name] = data
    if update_hash:
        manifest = json.loads(entries["manifest.json"])
        for item in manifest["files"]:
            if item["path"] == name:
                item["size"] = len(data)
                item["sha256"] = hashlib.sha256(data).hexdigest()
        entries["manifest.json"] = json.dumps(
            manifest, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")


def edit_sqlite_bytes(data, statements):
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as handle:
        handle.write(data)
        path = Path(handle.name)
    try:
        connection = sqlite3.connect(str(path))
        try:
            for sql, parameters in statements:
                connection.execute(sql, parameters)
            connection.commit()
        finally:
            connection.close()
        return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)


def test_full_backup_restore_roundtrip_preserves_feedback_and_media(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["ST500DM002 硬盘资料。", "第二段内容。"]
        )
        media = client.portal.call(add_media, plugin, helper, doc)
        snapshot_id, ticket_id = add_feedback(plugin)
        kb_id = helper.kb.kb_id

        created = call(client, "POST", "/backups", json={"scope": "full"})
        name = created["name"]
        assert created["scope"] == "full" and created["feedback"] is True
        assert [item["kb_id"] for item in created["libraries"]] == [kb_id]
        assert created["libraries"][0]["documents"] == 1
        assert created["libraries"][0]["chunks"] == 2
        assert created["libraries"][0]["media"] == 1

        archive_path = plugin.root / "backups" / name
        entries = zip_entries(archive_path)
        assert "manifest.json" in entries
        assert "feedback.sqlite3" in entries
        assert "libraries/kb.db" in entries
        assert f"libraries/{kb_id}/doc.db" in entries
        assert f"libraries/{kb_id}/index.faiss" in entries
        assert any(
            entry.startswith(f"libraries/{kb_id}/medias/{kb_id}/")
            for entry in entries
        )
        manifest = json.loads(entries["manifest.json"])
        assert manifest["format"] == "kira-knowledge-base-backup"
        assert manifest["format_version"] == 1
        for item in manifest["files"]:
            data = entries[item["path"]]
            assert item["size"] == len(data)
            assert item["sha256"] == hashlib.sha256(data).hexdigest()

        downloaded = client.get(PREFIX + f"/backups/{name}/download")
        assert downloaded.status_code == 200
        assert downloaded.headers["content-type"] == "application/zip"
        assert downloaded.content == archive_path.read_bytes()

        call(client, "DELETE", f"/knowledge-bases/{kb_id}")
        assert call(client, "GET", "/knowledge-bases")["total"] == 0

        restored = call(
            client, "POST", f"/backups/{name}/restore", json={"mode": "full"}
        )
        assert restored["restored"] is True
        assert restored["plan"]["mode"] == "full"
        assert restored["safety_backup"]["automatic"] is True
        assert restored["safety_backup"]["name"] != name
        assert call(client, "GET", "/knowledge-bases")["total"] == 1

        hits = call(
            client, "POST", f"/knowledge-bases/{kb_id}/retrieve",
            json={"query": "ST500DM002", "kb_names": ["manuals"], "top_k": 5},
        )
        assert hits["results"][0]["doc_name"] == "manuals.md"
        assert "ST500DM002" in hits["results"][0]["content"]

        ticket = call(client, "GET", f"/feedback/{ticket_id}")
        assert ticket["feedback"] == "测试反馈"
        assert ticket["snapshot"]["query"] == "ST500DM002"
        assert ticket["snapshot"]["id"] == snapshot_id

        with closing(sqlite3.connect(plugin.root / "libraries" / "kb.db")) as connection:
            row = connection.execute(
                "SELECT file_path FROM kb_media WHERE media_id=?", (media.media_id,)
            ).fetchone()
        expected = (
            plugin.root / "libraries" / kb_id / "medias" / kb_id
            / doc.doc_id / f"{media.media_id}.png"
        )
        assert row is not None and row[0] == str(expected.resolve())
        assert expected.is_file()

        listing = call(client, "GET", "/backups")["items"]
        assert any(
            item["name"] == restored["safety_backup"]["name"]
            and item["automatic"] is True
            for item in listing
        )
        assert all(not item["name"].startswith(".") for item in listing)

        deleted = call(client, "DELETE", f"/backups/{name}")
        assert deleted["deleted"] is True
        assert all(
            item["name"] != name for item in call(client, "GET", "/backups")["items"]
        )


def test_library_backup_overwrite_new_and_full_backup_single_import(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        alpha, alpha_doc = client.portal.call(
            seed_kb, plugin, "alpha", ["alpha 内容 A", "alpha 内容 B"]
        )
        beta, beta_doc = client.portal.call(
            seed_kb, plugin, "beta", ["beta 内容"]
        )
        alpha_media = client.portal.call(add_media, plugin, alpha, alpha_doc)
        alpha_id, beta_id = alpha.kb.kb_id, beta.kb.kb_id

        created = call(
            client, "POST", "/backups", json={"scope": "library", "kb_id": alpha_id}
        )
        name = created["name"]
        assert created["scope"] == "library" and created["feedback"] is False
        assert [item["kb_id"] for item in created["libraries"]] == [alpha_id]
        entries = zip_entries(plugin.root / "backups" / name)
        assert "feedback.sqlite3" not in entries
        assert f"libraries/{beta_id}" not in "\n".join(entries)

        async def mutate_alpha():
            await alpha.upload_document(
                "extra.md", None, "md", pre_chunked_text=["额外内容"]
            )
        client.portal.call(mutate_alpha)

        restored = call(
            client, "POST", f"/backups/{name}/restore",
            json={"mode": "library", "kb_id": alpha_id, "conflict": "overwrite"},
        )
        assert restored["restored"] is True
        assert restored["plan"]["target_kb_id"] == alpha_id
        assert restored["plan"]["target_kb_name"] == "alpha"
        assert call(client, "GET", "/knowledge-bases")["total"] == 2
        docs = call(client, "GET", f"/knowledge-bases/{alpha_id}/documents")
        assert docs["total"] == 1 and docs["items"][0]["doc_name"] == "alpha.md"
        hits = call(
            client, "POST", f"/knowledge-bases/{alpha_id}/retrieve",
            json={"query": "alpha 内容", "kb_names": ["alpha"], "top_k": 5},
        )
        assert hits["results"]

        restored_new = call(
            client, "POST", f"/backups/{name}/restore",
            json={"mode": "library", "kb_id": alpha_id, "conflict": "new"},
        )
        assert restored_new["restored"] is True
        new_id = restored_new["plan"]["target_kb_id"]
        assert new_id != alpha_id
        assert restored_new["plan"]["target_kb_name"] == "alpha（恢复）"
        assert call(client, "GET", "/knowledge-bases")["total"] == 3
        new_docs = call(client, "GET", f"/knowledge-bases/{new_id}/documents")
        assert new_docs["total"] == 1
        assert new_docs["items"][0]["doc_id"] != alpha_doc.doc_id
        new_hits = call(
            client, "POST", f"/knowledge-bases/{new_id}/retrieve",
            json={"query": "alpha 内容", "kb_names": ["alpha（恢复）"], "top_k": 5},
        )
        assert new_hits["results"]
        with closing(sqlite3.connect(plugin.root / "libraries" / "kb.db")) as connection:
            row = connection.execute(
                "SELECT file_path FROM kb_media WHERE kb_id=?", (new_id,)
            ).fetchone()
        assert row is not None and Path(row[0]).is_file()
        assert new_id in row[0]

        full = call(client, "POST", "/backups", json={"scope": "full"})
        assert full["scope"] == "full"
        imported = call(
            client, "POST", f"/backups/{full['name']}/restore",
            json={"mode": "library", "kb_id": beta_id, "conflict": "new"},
        )
        assert imported["restored"] is True
        assert imported["plan"]["target_kb_name"] == "beta（恢复）"
        assert call(client, "GET", "/knowledge-bases")["total"] == 4

        invalid = call(
            client, "POST", f"/backups/{name}/preflight", json={"mode": "full"}
        )
        assert invalid["valid"] is False
        assert any("单库备份不能用于整库恢复" in item for item in invalid["errors"])


def test_preflight_rejects_tampered_archives_and_does_not_change_data(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["ST500DM002 硬盘资料。"]
        )
        kb_id = helper.kb.kb_id
        created = call(client, "POST", "/backups", json={"scope": "full"})
        name = created["name"]
        original = plugin.root / "backups" / name
        entries = zip_entries(original)
        before = sorted(path.name for path in (plugin.root / "backups").iterdir())

        cases = {}

        bad_hash = dict(entries)
        bad_hash[f"libraries/{kb_id}/doc.db"] = b"not the same bytes"
        cases["bad-hash.zip"] = bad_hash

        unknown = dict(entries)
        update_manifest(unknown, lambda manifest: manifest.update(format_version=99))
        cases["unknown-version.zip"] = unknown

        traversal = dict(entries)
        traversal["../escape.txt"] = b"escape"
        cases["traversal.zip"] = traversal

        missing = dict(entries)
        missing.pop(f"libraries/{kb_id}/doc.db")
        cases["missing-file.zip"] = missing

        corrupt = dict(entries)
        replace_file(
            corrupt, f"libraries/{kb_id}/doc.db", b"this is not a sqlite database"
        )
        cases["corrupt-db.zip"] = corrupt

        duplicate = list(entries.items())
        duplicate.append((f"libraries/{kb_id}/doc.db", entries[f"libraries/{kb_id}/doc.db"]))
        with zipfile.ZipFile(plugin.root / "backups" / "duplicate.zip", "w") as archive:
            for entry_name, data in duplicate:
                archive.writestr(entry_name, data)

        for case_name, case_entries in cases.items():
            path = plugin.root / "backups" / case_name
            write_zip(path, case_entries)
            report = call(
                client, "POST", f"/backups/{case_name}/preflight", json={"mode": "full"}
            )
            assert report["valid"] is False, case_name
            assert report["errors"], case_name
            restore = call(
                client, "POST", f"/backups/{case_name}/restore", json={"mode": "full"}
            )
            assert restore["restored"] is False, case_name
            assert restore["report"]["valid"] is False, case_name

        report = call(
            client, "POST", "/backups/duplicate.zip/preflight", json={"mode": "full"}
        )
        assert report["valid"] is False
        assert any("重复" in item for item in report["errors"])

        assert call(client, "GET", "/knowledge-bases")["total"] == 1
        hits = call(
            client, "POST", f"/knowledge-bases/{kb_id}/retrieve",
            json={"query": "ST500DM002", "kb_names": ["manuals"], "top_k": 5},
        )
        assert hits["results"]
        after = sorted(path.name for path in (plugin.root / "backups").iterdir())
        assert after == sorted(before + list(cases) + ["duplicate.zip"])

        bad_upload = client.post(
            PREFIX + "/backups/upload",
            files={"file": ("bad.zip", (plugin.root / "backups" / "bad-hash.zip").read_bytes(), "application/zip")},
        )
        assert bad_upload.status_code == 400
        assert all(
            not item["name"].startswith(".upload-")
            for item in call(client, "GET", "/backups")["items"]
        )


def test_restore_rolls_back_when_runtime_reopen_fails(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["ST500DM002 硬盘资料。"]
        )
        kb_id = helper.kb.kb_id
        created = call(client, "POST", "/backups", json={"scope": "full"})
        name = created["name"]

        original_open = plugin._open_runtime
        calls = 0

        async def flaky_open():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("simulated reopen failure")
            return await original_open()

        monkeypatch.setattr(plugin, "_open_runtime", flaky_open)

        response = client.post(
            PREFIX + f"/backups/{name}/restore", json={"mode": "full"}
        )
        assert response.status_code == 500, response.text
        assert calls == 2
        assert call(client, "GET", "/knowledge-bases")["total"] == 1
        hits = call(
            client, "POST", f"/knowledge-bases/{kb_id}/retrieve",
            json={"query": "ST500DM002", "kb_names": ["manuals"], "top_k": 5},
        )
        assert hits["results"]

        listing = call(client, "GET", "/backups")
        assert listing["maintenance"] is False
        safety = next(
            item for item in listing["items"] if item["automatic"] is True
        )
        restored = call(
            client, "POST", f"/backups/{safety['name']}/restore", json={"mode": "full"}
        )
        assert restored["restored"] is True
        assert call(client, "GET", "/knowledge-bases")["total"] == 1


def test_backup_and_restore_are_blocked_by_active_import_task(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["ST500DM002 硬盘资料。"]
        )
        created = call(client, "POST", "/backups", json={"scope": "full"})
        name = created["name"]

        async def hold_task():
            event = asyncio.Event()
            task = asyncio.create_task(event.wait())
            plugin.service.running.add(task)
            return task, event

        task, event = client.portal.call(hold_task)
        try:
            blocked_backup = client.post(
                PREFIX + "/backups", json={"scope": "full"}
            )
            assert blocked_backup.status_code == 409, blocked_backup.text
            assert "导入任务" in blocked_backup.json()["detail"]
            blocked_restore = client.post(
                PREFIX + f"/backups/{name}/restore", json={"mode": "full"}
            )
            assert blocked_restore.status_code == 409, blocked_restore.text
            assert "导入任务" in blocked_restore.json()["detail"]
            assert call(client, "GET", "/knowledge-bases")["total"] == 1
        finally:
            async def release():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                plugin.service.running.discard(task)
            client.portal.call(release)
        assert client.post(PREFIX + "/backups", json={"scope": "full"}).status_code == 200


def test_preflight_warns_about_missing_provider_and_fingerprint_mismatch(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["ST500DM002 硬盘资料。"]
        )
        kb_id = helper.kb.kb_id
        created = call(client, "POST", "/backups", json={"scope": "full"})
        name = created["name"]
        entries = zip_entries(plugin.root / "backups" / name)
        kb_db = edit_sqlite_bytes(
            entries["libraries/kb.db"],
            [
                (
                    "UPDATE knowledge_bases SET rerank_provider_id=?, "
                    "vector_fingerprint=? WHERE kb_id=?",
                    ("rerank:missing:model", "deadbeef", kb_id),
                )
            ],
        )
        replace_file(entries, "libraries/kb.db", kb_db)
        write_zip(plugin.root / "backups" / "warnings.zip", entries)

        report = call(
            client, "POST", "/backups/warnings.zip/preflight", json={"mode": "full"}
        )
        assert report["valid"] is True, report["errors"]
        assert any("重排模型" in item and "不可用" in item for item in report["warnings"])
        assert any("指纹" in item and "不一致" in item for item in report["warnings"])

        missing_entries = zip_entries(plugin.root / "backups" / name)
        missing_kb_db = edit_sqlite_bytes(
            missing_entries["libraries/kb.db"],
            [
                (
                    "UPDATE knowledge_bases SET embedding_provider_id=? WHERE kb_id=?",
                    ("embedding:missing:model", kb_id),
                )
            ],
        )
        replace_file(missing_entries, "libraries/kb.db", missing_kb_db)
        write_zip(plugin.root / "backups" / "missing-provider.zip", missing_entries)
        missing_report = call(
            client, "POST", "/backups/missing-provider.zip/preflight",
            json={"mode": "full"},
        )
        assert missing_report["valid"] is True, missing_report["errors"]
        assert any(
            "嵌入模型" in item and "不可用" in item
            for item in missing_report["warnings"]
        )

        restored = call(
            client, "POST", "/backups/warnings.zip/restore", json={"mode": "full"}
        )
        assert restored["restored"] is True
        assert any("重排模型" in item and "不可用" in item for item in restored["warnings"])
        assert any("指纹" in item and "不一致" in item for item in restored["warnings"])
        assert call(client, "GET", "/knowledge-bases")["total"] == 1

def test_preflight_accepts_legacy_fingerprint_and_warns_on_connection_change(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["ST500DM002 硬盘资料。"]
        )
        kb_id = helper.kb.kb_id
        created = call(client, "POST", "/backups", json={"scope": "full"})
        name = created["name"]
        dimension = created["libraries"][0]["dimension"]
        probe = plugin.providers.describe_model(
            "embedding:demo:embedding", dimension
        )
        assert probe["available"] is True
        assert probe["legacy"] and probe["connection"]

        entries = zip_entries(plugin.root / "backups" / name)
        legacy_db = edit_sqlite_bytes(
            entries["libraries/kb.db"],
            [
                (
                    "UPDATE knowledge_bases SET vector_fingerprint=?, "
                    "vector_connection=? WHERE kb_id=?",
                    (probe["legacy"], probe["connection"], kb_id),
                )
            ],
        )
        replace_file(entries, "libraries/kb.db", legacy_db)
        write_zip(plugin.root / "backups" / "legacy.zip", entries)
        report = call(
            client, "POST", "/backups/legacy.zip/preflight", json={"mode": "full"}
        )
        assert report["valid"] is True, report["errors"]
        assert not any("指纹" in item for item in report["warnings"]), report["warnings"]
        assert not any("连接" in item for item in report["warnings"]), report["warnings"]

        entries = zip_entries(plugin.root / "backups" / name)
        moved_db = edit_sqlite_bytes(
            entries["libraries/kb.db"],
            [
                (
                    "UPDATE knowledge_bases SET vector_fingerprint=?, "
                    "vector_connection=? WHERE kb_id=?",
                    (probe["fingerprint"], "other-connection", kb_id),
                )
            ],
        )
        replace_file(entries, "libraries/kb.db", moved_db)
        write_zip(plugin.root / "backups" / "moved.zip", entries)
        moved = call(
            client, "POST", "/backups/moved.zip/preflight", json={"mode": "full"}
        )
        assert moved["valid"] is True, moved["errors"]
        assert any(
            "连接" in item and "自动抽样" in item for item in moved["warnings"]
        ), moved["warnings"]
        assert not any("不一致" in item for item in moved["warnings"]), moved["warnings"]


def test_backup_routes_require_auth_and_uploaded_archive_restores(tmp_path):
    from fastapi import Header, HTTPException

    async def require_token(authorization: str | None = Header(None)):
        if authorization != "Bearer test-token":
            raise HTTPException(
                status_code=401,
                detail="Missing or invalid authorization header",
            )
        return "admin"

    app = make_app(tmp_path, auth_dependency=require_token)
    plugin = app.state.plugin
    headers = {"Authorization": "Bearer test-token"}
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["ST500DM002 硬盘资料。", "第二段内容。"]
        )
        kb_id = helper.kb.kb_id

        assert client.get(PREFIX + "/backups").status_code == 401
        assert client.post(
            PREFIX + "/backups", json={"scope": "full"}
        ).status_code == 401
        created = call(
            client, "POST", "/backups", json={"scope": "full"}, headers=headers
        )
        name = created["name"]
        archive = (plugin.root / "backups" / name).read_bytes()

        wrong = {"Authorization": "Bearer wrong-token"}
        assert client.get(
            PREFIX + f"/backups/{name}/download", headers=wrong
        ).status_code == 401
        assert client.post(
            PREFIX + f"/backups/{name}/preflight",
            json={"mode": "full"},
            headers=wrong,
        ).status_code == 401
        assert client.post(
            PREFIX + f"/backups/{name}/restore",
            json={"mode": "full"},
            headers=wrong,
        ).status_code == 401

        downloaded = client.get(
            PREFIX + f"/backups/{name}/download", headers=headers
        )
        assert downloaded.status_code == 200
        assert downloaded.headers["content-type"] == "application/zip"
        assert downloaded.headers["content-disposition"].endswith(f'filename="{name}"')
        assert downloaded.content == archive

        upload = {
            "files": {
                "file": ("uploaded.zip", archive, "application/zip")
            }
        }
        assert client.post(PREFIX + "/backups/upload", **upload).status_code == 401
        assert client.post(
            PREFIX + "/backups/upload",
            headers={"Authorization": "Bearer wrong-token"},
            **upload,
        ).status_code == 401
        uploaded = call(
            client, "POST", "/backups/upload", headers=headers, **upload
        )
        assert uploaded["uploaded"] is True
        assert uploaded["valid"] is True, uploaded["errors"]
        imported_name = uploaded["backup"]["name"]
        assert imported_name.startswith("knowledge-base-import-")
        assert imported_name != name
        assert (plugin.root / "backups" / imported_name).is_file()

        call(client, "DELETE", f"/knowledge-bases/{kb_id}", headers=headers)
        assert call(client, "GET", "/knowledge-bases", headers=headers)["total"] == 0
        assert client.post(
            PREFIX + f"/backups/{imported_name}/restore", json={"mode": "full"}
        ).status_code == 401
        assert client.post(
            PREFIX + f"/backups/{imported_name}/restore",
            json={"mode": "full"},
            headers={"Authorization": "Bearer wrong-token"},
        ).status_code == 401

        restored = call(
            client,
            "POST",
            f"/backups/{imported_name}/restore",
            json={"mode": "full"},
            headers=headers,
        )
        assert restored["restored"] is True
        assert restored["safety_backup"]["automatic"] is True
        assert call(client, "GET", "/knowledge-bases", headers=headers)["total"] == 1
        hits = call(
            client,
            "POST",
            f"/knowledge-bases/{kb_id}/retrieve",
            json={"query": "ST500DM002", "kb_names": ["manuals"], "top_k": 5},
            headers=headers,
        )
        assert hits["results"][0]["doc_name"] == "manuals.md"
        assert "ST500DM002" in hits["results"][0]["content"]


def test_failed_runtime_reload_enters_maintenance_and_safety_backup_recovers(
    tmp_path, monkeypatch
):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["ST500DM002 原始内容。"]
        )
        kb_id = helper.kb.kb_id
        created = call(client, "POST", "/backups", json={"scope": "full"})
        name = created["name"]

        async def add_extra():
            await helper.upload_document(
                "extra.md", None, "md", pre_chunked_text=["ST500DM002 新增内容。"]
            )

        client.portal.call(add_extra)

        async def fail_open():
            raise RuntimeError("simulated reopen failure")

        monkeypatch.setattr(plugin, "_open_runtime", fail_open)
        response = client.post(
            PREFIX + f"/backups/{name}/restore", json={"mode": "full"}
        )
        assert response.status_code == 503, response.text
        assert "服务未重新加载" in response.json()["detail"]

        listing = call(client, "GET", "/backups")
        assert listing["maintenance"] is True
        assert "服务未重新加载" in listing["maintenance_message"]
        assert plugin.manager is None
        assert plugin.service is None
        assert plugin.versions is None
        assert any(item["automatic"] is True for item in listing["items"])
        assert client.post(
            PREFIX + "/backups", json={"scope": "full"}
        ).status_code == 503
        assert client.post(
            PREFIX + f"/backups/{name}/preflight", json={"mode": "full"}
        ).status_code == 503
        assert client.post(
            PREFIX + f"/backups/{name}/restore", json={"mode": "full"}
        ).status_code == 503

    # Restart the plugin: the rolled-back pre-restore state must be loaded.
    restarted = make_app(tmp_path)
    plugin = restarted.state.plugin
    with TestClient(restarted) as client:
        kbs = call(client, "GET", "/knowledge-bases")
        assert kbs["total"] == 1
        assert kbs["items"][0]["kb_id"] == kb_id
        hits = call(
            client,
            "POST",
            f"/knowledge-bases/{kb_id}/retrieve",
            json={"query": "ST500DM002", "kb_names": ["manuals"], "top_k": 5},
        )
        assert any(item["doc_name"] == "extra.md" for item in hits["results"])

        listing = call(client, "GET", "/backups")
        assert listing["maintenance"] is False
        safety = next(
            item for item in listing["items"] if item["automatic"] is True
        )
        restored = call(
            client,
            "POST",
            f"/backups/{safety['name']}/restore",
            json={"mode": "full"},
        )
        assert restored["restored"] is True
        assert call(client, "GET", "/knowledge-bases")["total"] == 1



def test_sqlite_snapshot_includes_uncheckpointed_wal_rows(tmp_path):
    source = tmp_path / "live.db"
    destination = tmp_path / "snapshot.db"
    writer = sqlite3.connect(source)
    reader = None
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE items(value TEXT)")
        writer.commit()
        writer.execute("INSERT INTO items(value) VALUES ('wal-only')")
        writer.commit()
        wal = Path(str(source) + "-wal")
        assert wal.is_file() and wal.stat().st_size > 0
        reader = sqlite3.connect(source)
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
        _snapshot_sqlite(source, destination)
        with closing(sqlite3.connect(destination)) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert connection.execute("SELECT value FROM items").fetchall() == [
                ("wal-only",)
            ]
    finally:
        if reader is not None:
            reader.close()
        writer.close()


def test_full_backup_preserves_index_versions_and_excludes_private_files(
    tmp_path, monkeypatch
):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["ST500DM002 硬盘资料。"]
        )
        kb_id = helper.kb.kb_id
        manager = plugin.ctx.provider_mgr
        original = manager.get_model_client

        def get_model_client(pid, mid, kind):
            if pid != "demo2":
                return original(pid, mid, kind)
            alternate = original("demo", mid, kind)
            alternate.model = manager.info(kind)
            alternate.model.provider_id = "demo2"
            alternate.model.provider_name = "测试供应商2"
            alternate.model.model_name = "兼容模型"
            alternate.model.provider_config = {"base_url": "https://demo2.invalid"}
            return alternate

        monkeypatch.setattr(manager, "get_model_client", get_model_client)

        async def activate_compatible():
            report = await plugin.versions.verify(
                kb_id, "legacy", "embedding:demo2:embedding", confirm=True
            )
            assert report["passed"] and report["created"]
            ident = report["version"]["id"]
            await plugin.versions.trial(kb_id, ident, "ST500DM002")
            await plugin.versions.activate(kb_id, ident)
            return ident

        version_id = client.portal.call(activate_compatible)
        uploads = plugin.root / "uploads"
        uploads.mkdir(exist_ok=True)
        (uploads / "private.txt").write_text("upload secret", encoding="utf-8")
        config_file = plugin.root / "plugin-settings.json"
        config_file.write_text('{"api_key":"secret"}', encoding="utf-8")

        created = call(client, "POST", "/backups", json={"scope": "full"})
        name = created["name"]
        entries = zip_entries(plugin.root / "backups" / name)
        assert "manifest.json" in entries
        assert not any(
            entry.startswith(("uploads/", "backups/")) for entry in entries
        )
        assert "plugin-settings.json" not in entries
        assert f"libraries/{kb_id}/versions/catalog.json" in entries
        assert any(
            entry.startswith(f"libraries/{kb_id}/versions/")
            and entry.endswith(".faiss")
            for entry in entries
        )
        manifest = json.loads(entries["manifest.json"])
        library = next(
            item for item in manifest["libraries"] if item["kb_id"] == kb_id
        )
        assert library["vector_generation"] == version_id
        assert library["embedding_provider_id"] == "embedding:demo2:embedding"

        call(client, "DELETE", f"/knowledge-bases/{kb_id}")
        restored = call(
            client, "POST", f"/backups/{name}/restore", json={"mode": "full"}
        )
        assert restored["restored"] is True

        async def inspect():
            restored_helper = await plugin.manager.get_kb(kb_id)
            versions = await plugin.versions.listing(kb_id)
            return restored_helper, {item["id"]: item for item in versions}

        restored_helper, versions = client.portal.call(inspect)
        assert restored_helper.kb.embedding_provider_id == "embedding:demo2:embedding"
        assert restored_helper.kb.vector_generation == version_id
        entry = versions[version_id]
        assert entry["active"] is True
        assert entry["tested"] is True
        assert entry["verification"]["passed"] is True
        assert entry["verification"]["already"] is False
        assert "legacy" in versions
        assert (uploads / "private.txt").read_text(encoding="utf-8") == "upload secret"
        assert config_file.read_text(encoding="utf-8") == '{"api_key":"secret"}'

        hits = call(
            client,
            "POST",
            f"/knowledge-bases/{kb_id}/retrieve",
            json={"query": "ST500DM002", "kb_names": ["manuals"], "top_k": 5},
        )
        assert hits["results"]
