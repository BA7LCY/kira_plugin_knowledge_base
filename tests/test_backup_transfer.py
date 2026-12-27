import json
import os
import subprocess
import sys
import textwrap
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Header, HTTPException, Request
from fastapi.testclient import TestClient

from .host_fixture import make_app
from .test_backups import (
    call,
    replace_file,
    seed_kb,
    update_manifest,
    write_zip,
    zip_entries,
)
from ..application import backups as backups_module
from ..application.backups import (
    BackupError,
    _download_signature,
    _read_index_metadata,
    _upload_display_name,
)

PREFIX = "/api/plugin/kira_plugin_knowledge_base"


async def add_random_media(plugin, helper, doc, size):
    media = await helper._save_media(
        doc.doc_id,
        "image",
        "large.bin",
        os.urandom(size),
        "application/octet-stream",
    )
    async with helper.kb_db.get_db() as session:
        async with session.begin():
            session.add(media)
    return media


async def require_bearer_or_cookie(
    request: Request, authorization: str | None = Header(None)
):
    if authorization == "Bearer test-token":
        return "admin"
    if request.cookies.get("kira_token") == "test-token":
        return "admin"
    raise HTTPException(status_code=401, detail="Missing or invalid authorization")


def test_chunked_upload_resumes_out_of_order_and_fast_validates(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["alpha", "beta"]
        )
        client.portal.call(
            add_random_media, plugin, helper, doc, 9 * 1024 * 1024
        )
        created = call(client, "POST", "/backups", json={"scope": "full"})
        archive_path = Path(created["path"])
        assert archive_path.is_file()
        archive = archive_path.read_bytes()
        assert len(archive) > 8 * 1024 * 1024
        started = call(
            client,
            "POST",
            "/backups/uploads",
            json={
                "name": "uploaded.zip",
                "size": len(archive),
                "fingerprint": "fp-1",
            },
        )
        assert started["reused"] is False
        upload_id = started["id"]
        chunk_size = started["chunk_size"]
        total_chunks = started["total_chunks"]
        assert total_chunks >= 3
        chunks = [
            archive[index * chunk_size : (index + 1) * chunk_size]
            for index in range(total_chunks)
        ]
        last = total_chunks - 1
        response = client.put(
            PREFIX + f"/backups/uploads/{upload_id}/chunks/{last}",
            content=chunks[last],
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["received_chunks"] == 1
        assert response.json()["data"]["next_chunk"] == 0
        for _ in range(2):
            response = client.put(
                PREFIX + f"/backups/uploads/{upload_id}/chunks/0",
                content=chunks[0],
            )
            assert response.status_code == 200, response.text
        status = call(client, "GET", f"/backups/uploads/{upload_id}")
        assert status["received_chunks"] == 2
        assert status["next_chunk"] == 1
        resumed = call(
            client,
            "POST",
            "/backups/uploads",
            json={
                "name": "uploaded.zip",
                "size": len(archive),
                "fingerprint": "fp-1",
            },
        )
        assert resumed["reused"] is True
        assert resumed["id"] == upload_id
        assert resumed["received_chunks"] == 2
        for index in range(1, last):
            response = client.put(
                PREFIX + f"/backups/uploads/{upload_id}/chunks/{index}",
                content=chunks[index],
            )
            assert response.status_code == 200, response.text
        completed = call(
            client, "POST", f"/backups/uploads/{upload_id}/complete"
        )
        assert completed["uploaded"] is True
        assert completed["valid"] is True, completed["errors"]
        assert completed["fast"] is True
        assert any("快速校验" in item for item in completed["warnings"])
        imported_name = completed["backup"]["name"]
        assert imported_name.startswith("knowledge-base-import-")
        assert completed["backup"]["path"] == str(
            plugin.root / "backups" / imported_name
        )
        assert Path(completed["backup"]["path"]).is_file()
        assert not (plugin.root / "backups" / ".uploads" / upload_id).exists()
        listing = call(client, "GET", "/backups")
        assert listing["max_upload_bytes"] is None
        assert listing["backups_dir"] == str(plugin.root / "backups")
        assert listing["upload_chunk_bytes"] == chunk_size
        item = next(
            item for item in listing["items"] if item["name"] == imported_name
        )
        assert item["path"] == completed["backup"]["path"]
        report = call(
            client,
            "POST",
            f"/backups/{imported_name}/preflight",
            json={"mode": "full"},
        )
        assert report["valid"] is True, report["errors"]

        cancel = call(
            client,
            "POST",
            "/backups/uploads",
            json={"name": "cancel.zip", "size": 4, "fingerprint": "fp-2"},
        )
        cancel_id = cancel["id"]
        response = client.put(
            PREFIX + f"/backups/uploads/{cancel_id}/chunks/0",
            content=b"1234",
        )
        assert response.status_code == 200, response.text
        deleted = call(client, "DELETE", f"/backups/uploads/{cancel_id}")
        assert deleted["deleted"] is True
        assert client.get(
            PREFIX + f"/backups/uploads/{cancel_id}"
        ).status_code == 404


def test_chunked_upload_rejects_bad_sizes_and_cleans_expired_sessions(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        client.portal.call(seed_kb, plugin, "manuals", ["alpha"])
        started = call(
            client,
            "POST",
            "/backups/uploads",
            json={"name": "bad.zip", "size": 10, "fingerprint": "fp-bad"},
        )
        upload_id = started["id"]
        response = client.put(
            PREFIX + f"/backups/uploads/{upload_id}/chunks/0",
            content=b"123",
        )
        assert response.status_code == 400
        assert "分块大小不正确" in response.json()["detail"]
        status = call(client, "GET", f"/backups/uploads/{upload_id}")
        assert status["received_chunks"] == 0
        response = client.put(
            PREFIX + f"/backups/uploads/{upload_id}/chunks/0",
            content=b"1234567890",
        )
        assert response.status_code == 200, response.text
        response = client.post(
            PREFIX + f"/backups/uploads/{upload_id}/complete"
        )
        assert response.status_code == 400
        status = call(client, "GET", f"/backups/uploads/{upload_id}")
        assert status["state"] == "uploading"
        assert status["last_error"]
        call(client, "DELETE", f"/backups/uploads/{upload_id}")

        partial = call(
            client,
            "POST",
            "/backups/uploads",
            json={
                "name": "partial.zip",
                "size": 4 * 1024 * 1024 + 1,
                "fingerprint": "fp-partial",
            },
        )
        partial_id = partial["id"]
        assert partial["total_chunks"] == 2
        response = client.put(
            PREFIX + f"/backups/uploads/{partial_id}/chunks/0",
            content=b"a" * (4 * 1024 * 1024),
        )
        assert response.status_code == 200, response.text
        response = client.post(
            PREFIX + f"/backups/uploads/{partial_id}/complete"
        )
        assert response.status_code == 400
        assert "未上传完成" in response.json()["detail"]
        call(client, "DELETE", f"/backups/uploads/{partial_id}")

        session_dir = plugin.root / "backups" / ".uploads" / upload_id
        assert not session_dir.exists()
        expired = call(
            client,
            "POST",
            "/backups/uploads",
            json={"name": "expired.zip", "size": 4, "fingerprint": "fp-exp"},
        )
        expired_id = expired["id"]
        session_dir = plugin.root / "backups" / ".uploads" / expired_id
        meta_path = session_dir / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["expires_at"] = 1
        meta_path.write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )
        call(client, "GET", "/backups")
        assert not session_dir.exists()
        assert client.get(
            PREFIX + f"/backups/uploads/{expired_id}"
        ).status_code == 404


def test_signed_download_supports_head_range_and_checks_ticket(tmp_path):
    app = make_app(tmp_path, auth_dependency=require_bearer_or_cookie)
    plugin = app.state.plugin
    headers = {"Authorization": "Bearer test-token"}
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["alpha"]
        )
        created = call(
            client, "POST", "/backups", json={"scope": "full"}, headers=headers
        )
        name = created["name"]
        archive = Path(created["path"]).read_bytes()
        assert client.post(
            PREFIX + f"/backups/{name}/download-link", json={}
        ).status_code == 401
        response = client.post(
            PREFIX + f"/backups/{name}/download-link",
            json={"ttl_seconds": 0},
            headers=headers,
        )
        assert response.status_code == 400
        response = client.post(
            PREFIX + f"/backups/{name}/download-link",
            json={"ttl_seconds": 86401},
            headers=headers,
        )
        assert response.status_code == 400
        long_ticket = call(
            client,
            "POST",
            f"/backups/{name}/download-link",
            json={"ttl_seconds": 86400},
            headers=headers,
        )
        assert long_ticket["ttl_seconds"] == 86400
        ticket = call(
            client,
            "POST",
            f"/backups/{name}/download-link",
            json={},
            headers=headers,
        )
        assert ticket["path"].startswith(
            f"/backups/{name}/download-signed?exp="
        )
        signed = PREFIX + ticket["path"]
        downloaded = client.get(signed)
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.content == archive
        head = client.head(signed)
        assert head.status_code == 200
        assert head.headers["accept-ranges"] == "bytes"
        ranged = client.get(signed, headers={"Range": "bytes=0-99"})
        assert ranged.status_code == 206
        assert ranged.content == archive[:100]
        assert ranged.headers["content-range"].startswith("bytes 0-99/")
        unsatisfiable = client.get(
            signed, headers={"Range": f"bytes={len(archive)}-"}
        )
        assert unsatisfiable.status_code == 416
        assert unsatisfiable.headers["content-range"] == f"bytes */{len(archive)}"
        assert client.get(signed + "0").status_code == 403
        second = call(
            client, "POST", "/backups", json={"scope": "full"}, headers=headers
        )
        wrong_name = signed.replace(
            f"/backups/{name}/", f"/backups/{second['name']}/"
        )
        assert client.get(wrong_name).status_code == 403
        assert client.get(
            PREFIX + f"/backups/{name}/download"
        ).status_code == 401
        head_auth = client.head(
            PREFIX + f"/backups/{name}/download", headers=headers
        )
        assert head_auth.status_code == 200
        cookie_client = TestClient(app)
        with cookie_client:
            cookie_client.cookies.set("kira_token", "test-token")
            cookie_range = cookie_client.get(
                PREFIX + f"/backups/{name}/download",
                headers={"Range": "bytes=10-19"},
            )
            assert cookie_range.status_code == 206
            assert cookie_range.content == archive[10:20]
        path = plugin.backups.download_path(name)
        expired_exp = int(time.time()) - 1
        expired_sig = _download_signature(
            plugin.backups._download_key(),
            path.name,
            path.stat().st_size,
            path.stat().st_mtime_ns,
            expired_exp,
        )
        with pytest.raises(BackupError, match="已过期"):
            plugin.backups.verify_download_ticket(
                name, expired_exp, expired_sig
            )


def test_fast_upload_accepts_tampered_index_but_full_preflight_rejects(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        client.portal.call(seed_kb, plugin, "manuals", ["alpha"])
        created = call(client, "POST", "/backups", json={"scope": "full"})
        entries = zip_entries(Path(created["path"]))
        index_names = [
            name
            for name in entries
            if name.endswith("index.faiss") and "/versions/" not in name
        ]
        assert index_names
        replace_file(entries, index_names[0], b"not a faiss index")
        tampered = tmp_path / "tampered-index.zip"
        write_zip(tampered, entries)
        uploaded = call(
            client,
            "POST",
            "/backups/upload",
            files={
                "file": (
                    "tampered-index.zip",
                    tampered.read_bytes(),
                    "application/zip",
                )
            },
        )
        assert uploaded["valid"] is True, uploaded["errors"]
        assert uploaded["fast"] is True
        assert any("快速校验" in item for item in uploaded["warnings"])
        report = call(
            client,
            "POST",
            f"/backups/{uploaded['backup']['name']}/preflight",
            json={"mode": "full"},
        )
        assert report["valid"] is False
        assert any("索引" in item for item in report["errors"])


def test_fast_upload_rejects_missing_media(tmp_path):
    app = make_app(tmp_path)
    plugin = app.state.plugin
    with TestClient(app) as client:
        helper, doc = client.portal.call(
            seed_kb, plugin, "manuals", ["alpha"]
        )
        client.portal.call(add_random_media, plugin, helper, doc, 32)
        created = call(client, "POST", "/backups", json={"scope": "full"})
        entries = zip_entries(Path(created["path"]))
        media_names = [
            name for name in entries if "/medias/" in name
        ]
        assert media_names
        for name in media_names:
            entries.pop(name, None)

        def remove_files(manifest):
            manifest["files"] = [
                item
                for item in manifest["files"]
                if item["path"] not in media_names
            ]

        update_manifest(entries, remove_files)
        missing = tmp_path / "missing-media.zip"
        write_zip(missing, entries)
        response = client.post(
            PREFIX + "/backups/upload",
            files={
                "file": (
                    "missing-media.zip",
                    missing.read_bytes(),
                    "application/zip",
                )
            },
        )
        assert response.status_code == 400
        assert "媒体文件缺失" in response.json()["detail"]


def test_index_metadata_uses_header_only_with_unicode_paths(tmp_path):
    faiss = pytest.importorskip("faiss")
    numpy = pytest.importorskip("numpy")
    directory = tmp_path / "知识库 索引"
    directory.mkdir()
    for name, factory in (
        ("idmap.faiss", lambda: faiss.IndexIDMap(faiss.IndexFlatL2(8))),
        ("flat.faiss", lambda: faiss.IndexFlatIP(8)),
    ):
        index = factory()
        if isinstance(index, faiss.IndexIDMap):
            index.add_with_ids(
                numpy.arange(3 * 8, dtype="float32").reshape(3, 8),
                numpy.array([10, 20, 30], dtype="int64"),
            )
        else:
            index.add(
                numpy.arange(3 * 8, dtype="float32").reshape(3, 8)
            )
        path = directory / name
        path.write_bytes(faiss.serialize_index(index).tobytes())
        assert _read_index_metadata(path) == (8, 3)
    unknown = directory / "unknown.faiss"
    unknown.write_bytes(b"not a faiss index")
    with pytest.raises(BackupError, match="索引格式"):
        _read_index_metadata(unknown)


def test_upload_name_handles_posix_and_windows_paths():
    assert _upload_display_name("/home/user/备份.zip") == "备份.zip"
    assert _upload_display_name("C:\\Users\\用户\\备份.zip") == "备份.zip"
    assert _upload_display_name("../../evil.zip") == "evil.zip"
    assert _upload_display_name("  /tmp/space.zip  ") == "space.zip"


def test_index_metadata_uses_read_only_mmap(tmp_path, monkeypatch):
    import mmap as mmap_module

    header = bytearray(16)
    header[0:4] = b"IxMp"
    header[4:8] = (8).to_bytes(4, "little", signed=True)
    header[8:16] = (123).to_bytes(8, "little", signed=True)
    index_path = tmp_path / "索引.faiss"
    index_path.write_bytes(header)
    real = mmap_module.mmap
    calls = []

    def fake(fileno, length, *args, **kwargs):
        calls.append((length, kwargs.get("access")))
        return real(fileno, length, *args, **kwargs)

    monkeypatch.setattr(
        backups_module,
        "mmap",
        SimpleNamespace(mmap=fake, ACCESS_READ=mmap_module.ACCESS_READ),
    )
    assert _read_index_metadata(index_path) == (8, 123)
    assert calls == [(16, mmap_module.ACCESS_READ)]


def test_index_metadata_reads_only_header_in_subprocess(tmp_path):
    header = bytearray(16)
    header[0:4] = b"IxMp"
    header[4:8] = (8).to_bytes(4, "little", signed=True)
    header[8:16] = (123).to_bytes(8, "little", signed=True)
    index_path = tmp_path / "大索引.faiss"
    with open(index_path, "wb") as handle:
        handle.write(header)
        handle.truncate(64 * 1024 * 1024)
    script = textwrap.dedent(
        """
        import sys, tracemalloc
        from kira_plugin_knowledge_base.application.backups import _read_index_metadata
        tracemalloc.start()
        result = _read_index_metadata(sys.argv[1])
        current, peak = tracemalloc.get_traced_memory()
        assert result == (8, 123), result
        assert peak < 4 * 1024 * 1024, peak
        print(f"{result[0]} {result[1]} {peak}")
        """
    )
    completed = subprocess.run(
        [sys.executable, "-c", script, str(index_path)],
        cwd=str(Path(__file__).resolve().parents[2]),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.startswith("8 123 ")


def test_chunked_upload_has_no_fixed_archive_limit(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        monkeypatch.setattr(
            backups_module, "_ensure_free_space", lambda *args, **kwargs: None
        )
        huge = 20 * 1024 * 1024 * 1024 + 123
        started = call(
            client,
            "POST",
            "/backups/uploads",
            json={"name": "huge.zip", "size": huge, "fingerprint": "fp-huge"},
        )
        assert started["size"] == huge
        chunk_size = started["chunk_size"]
        assert started["total_chunks"] == (huge + chunk_size - 1) // chunk_size
        aborted = call(client, "DELETE", f"/backups/uploads/{started['id']}")
        assert aborted["deleted"] is True
