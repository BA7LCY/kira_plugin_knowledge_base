"""Knowledge base backup and restore.

The backup archive contains a manifest and a snapshot of the plugin's
knowledge base data. It deliberately excludes uploads, configuration and
provider credentials.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import mmap
import os
import re
import secrets
import shutil
import sqlite3
import stat
import struct
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from starlette.requests import ClientDisconnect

from ..engine.knowledge_base.index_identity import index_path
from ..engine.knowledge_base.kb_db_sqlite import WriteInProgressError
from ..engine.ports import logger


BACKUP_FORMAT = "kira-knowledge-base-backup"
BACKUP_VERSION = 1
MAX_BACKUP_FILES = 200_000
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_ERRORS = 50
UPLOAD_CHUNK_BYTES = 4 * 1024 * 1024
UPLOAD_TTL_SECONDS = 7 * 24 * 60 * 60
DOWNLOAD_TICKET_TTL_SECONDS = 600
MAX_DOWNLOAD_TICKET_TTL_SECONDS = 24 * 60 * 60
DISK_RESERVE_BYTES = 64 * 1024 * 1024
MAX_UPLOAD_FINGERPRINT_CHARS = 512
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_INVALID_PATH_CHARS = set('<>:"|?*\\')


class BackupError(Exception):
    """A user-facing backup or restore error."""


class BackupBusyError(BackupError):
    """Backup or restore cannot run while another operation is active."""


class BackupNotFoundError(BackupError):
    """A requested backup file or upload session does not exist."""


def _add(errors: list[str], message: str) -> None:
    if len(errors) < MAX_ERRORS:
        errors.append(message)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _iso_mtime(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _format_bytes(value: int) -> str:
    raw = max(0, int(value))
    try:
        size = float(raw)
    except OverflowError:
        return f"{raw} B"
    units = ("B", "KB", "MB", "GB", "TB")
    for unit in units:
        if size < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def _disk_free(path: Path) -> int | None:
    target = Path(path)
    while not target.exists():
        parent = target.parent
        if parent == target:
            break
        target = parent
    try:
        return shutil.disk_usage(target).free
    except OSError:
        return None


def _ensure_free_space(path: Path, required: int, action: str) -> None:
    if required <= 0:
        return
    free = _disk_free(path)
    if free is None:
        raise BackupError(f"无法确认可用磁盘空间，未继续{action}。")
    reserve = max(DISK_RESERVE_BYTES, required // 10)
    if free < required + reserve:
        raise BackupError(
            f"{action}需要约 {_format_bytes(required)} 可用空间，"
            f"当前仅剩 {_format_bytes(free)}。"
        )


def _tree_size(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for current, _directories, files in os.walk(root):
        for name in files:
            path = Path(current) / name
            try:
                if path.is_symlink():
                    continue
                total += path.stat().st_size
            except OSError:
                continue
    return total


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


def _upload_id_valid(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(char in "0123456789abcdef" for char in value)
    )


def _upload_session_dir(backups_dir: Path, upload_id: str) -> Path:
    if not _upload_id_valid(upload_id):
        raise BackupNotFoundError("上传会话不存在或已过期。")
    return backups_dir / ".uploads" / upload_id


def _read_upload_meta(session_dir: Path) -> dict | None:
    try:
        with open(session_dir / "meta.json", "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_upload_meta(session_dir: Path, meta: dict) -> None:
    _atomic_write_json(session_dir / "meta.json", meta)


def _upload_expired(meta: dict) -> bool:
    try:
        expires_at = float(meta.get("expires_at", 0))
    except (TypeError, ValueError):
        return True
    return expires_at <= time.time()


def _ensure_upload_bitset(path: Path, total_chunks: int) -> None:
    expected = (total_chunks + 7) // 8
    try:
        if path.stat().st_size == expected:
            return
    except OSError:
        pass
    with open(path, "wb") as handle:
        handle.truncate(expected)
        handle.flush()
        os.fsync(handle.fileno())


def _set_upload_bit(path: Path, index: int, total_chunks: int) -> None:
    _ensure_upload_bitset(path, total_chunks)
    byte_index, bit = divmod(index, 8)
    with open(path, "r+b") as handle:
        handle.seek(byte_index)
        current = handle.read(1)
        value = (current[0] if current else 0) | (1 << bit)
        handle.seek(byte_index)
        handle.write(bytes((value,)))
        handle.flush()
        os.fsync(handle.fileno())


def _upload_bit_is_set(path: Path, index: int, total_chunks: int) -> bool:
    byte_index, bit = divmod(index, 8)
    try:
        with open(path, "rb") as handle:
            handle.seek(byte_index)
            data = handle.read(1)
    except OSError:
        return False
    return bool(data and data[0] & (1 << bit))


def _scan_upload_bitset(
    path: Path, total_chunks: int, chunk_size: int, size: int
) -> tuple[int, int, int]:
    """Return (received chunks, first missing chunk, received bytes) with bounded memory."""
    if total_chunks <= 0:
        return 0, 0, 0
    received = 0
    next_missing = total_chunks
    last_index = total_chunks - 1
    last_set = False
    bit_base = 0
    try:
        handle = open(path, "rb")
    except OSError:
        handle = None
    if handle is not None:
        try:
            while bit_base < total_chunks:
                block = handle.read(1024 * 1024)
                if not block:
                    break
                for offset, raw in enumerate(block):
                    byte_bit_base = bit_base + offset * 8
                    if byte_bit_base >= total_chunks:
                        break
                    valid_bits = min(8, total_chunks - byte_bit_base)
                    mask = (1 << valid_bits) - 1
                    value = raw & mask
                    if value:
                        received += value.bit_count()
                        if (
                            byte_bit_base <= last_index < byte_bit_base + valid_bits
                            and value & (1 << (last_index - byte_bit_base))
                        ):
                            last_set = True
                    if next_missing == total_chunks and value != mask:
                        for bit in range(valid_bits):
                            if not value & (1 << bit):
                                next_missing = byte_bit_base + bit
                                break
                bit_base += len(block) * 8
        finally:
            handle.close()
    if next_missing == total_chunks and received < total_chunks:
        next_missing = min(bit_base, total_chunks)
    full_chunks = total_chunks - 1
    last_size = size - full_chunks * chunk_size
    received_full = received - (1 if last_set else 0)
    received_bytes = received_full * chunk_size + (last_size if last_set else 0)
    return received, next_missing, received_bytes


def _upload_session_info(meta: dict, session_dir: Path) -> dict:
    try:
        size = int(meta["size"])
        chunk_size = int(meta["chunk_size"])
        total_chunks = int(meta["total_chunks"])
    except (KeyError, TypeError, ValueError) as exc:
        raise BackupError("上传会话信息损坏，请取消后重新上传。") from exc
    received, next_missing, received_bytes = _scan_upload_bitset(
        session_dir / "chunks.bin", total_chunks, chunk_size, size
    )
    return {
        "id": meta.get("id"),
        "name": meta.get("name"),
        "size": size,
        "fingerprint": meta.get("fingerprint"),
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "received_chunks": received,
        "received_bytes": received_bytes,
        "next_chunk": next_missing,
        "state": meta.get("state") or "uploading",
        "last_error": meta.get("last_error"),
        "created_at": _iso_mtime(float(meta.get("created_at", 0))),
        "updated_at": _iso_mtime(float(meta.get("updated_at", 0))),
        "expires_at": _iso_mtime(float(meta.get("expires_at", 0))),
    }


def _cleanup_expired_uploads(backups_dir: Path) -> None:
    uploads = backups_dir / ".uploads"
    if not uploads.is_dir():
        return
    now = time.time()
    try:
        children = list(uploads.iterdir())
    except OSError:
        return
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        meta = _read_upload_meta(child)
        try:
            if meta is None:
                if now - child.stat().st_mtime > UPLOAD_TTL_SECONDS:
                    shutil.rmtree(child, ignore_errors=True)
                continue
            if meta.get("state") == "validating":
                try:
                    updated = float(meta.get("updated_at", 0))
                except (TypeError, ValueError):
                    updated = 0
                if now - updated > UPLOAD_TTL_SECONDS:
                    shutil.rmtree(child, ignore_errors=True)
                continue
            if _upload_expired(meta):
                shutil.rmtree(child, ignore_errors=True)
        except OSError:
            continue


def _find_reusable_upload(
    backups_dir: Path, name: str, size: int, fingerprint: str
) -> tuple[Path, dict] | None:
    uploads = backups_dir / ".uploads"
    if not uploads.is_dir():
        return None
    best: tuple[Path, dict] | None = None
    try:
        children = list(uploads.iterdir())
    except OSError:
        return None
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        meta = _read_upload_meta(child)
        if not isinstance(meta, dict):
            continue
        if meta.get("state") != "uploading":
            continue
        if meta.get("name") != name or meta.get("size") != size:
            continue
        if meta.get("fingerprint") != fingerprint:
            continue
        if _upload_expired(meta):
            continue
        if best is None or float(meta.get("updated_at", 0)) > float(
            best[1].get("updated_at", 0)
        ):
            best = (child, meta)
    return best


def _upload_display_name(name: Any) -> str:
    if not isinstance(name, str):
        raise BackupError("备份文件名无效。")
    normalized = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not normalized or "\x00" in normalized:
        raise BackupError("备份文件名无效。")
    return normalized[:255]


def _download_signature(
    key: bytes, name: str, size: int, mtime_ns: int, exp: int
) -> str:
    message = (
        f"kb-backup-download-v1\n{name}\n{size}\n{mtime_ns}\n{exp}"
    ).encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _write_private_text(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


def _read_index_metadata(path: Path) -> tuple[int, int]:
    # Read only the 16-byte FAISS header through a read-only mapping. This keeps
    # memory flat for multi-gigabyte indexes and works with Unicode paths on
    # Windows, Linux and macOS without FAISS opening the whole file.
    try:
        with open(path, "rb") as handle:
            if os.fstat(handle.fileno()).st_size < 16:
                raise BackupError("索引文件过短，无法读取元信息。")
            with mmap.mmap(handle.fileno(), 16, access=mmap.ACCESS_READ) as mapped:
                header = mapped[:16]
    except BackupError:
        raise
    except (OSError, ValueError) as exc:
        raise BackupError("无法读取索引文件。") from exc
    if len(header) < 16:
        raise BackupError("索引文件过短，无法读取元信息。")
    fourcc = header[:4]
    if fourcc not in (b"IxMp", b"IxM2", b"IxF2", b"IxFI"):
        raise BackupError("索引格式不受支持，无法安全读取索引元信息。")
    dimension = struct.unpack_from("<i", header, 4)[0]
    count = struct.unpack_from("<q", header, 8)[0]
    if dimension <= 0 or count < 0:
        raise BackupError("索引元信息无效。")
    return dimension, count




def _safe_component(value: Any) -> bool:
    if not isinstance(value, str) or not value or value in (".", ".."):
        return False
    if len(value) > 255 or value.endswith((" ", ".")):
        return False
    if any(ord(char) < 32 for char in value):
        return False
    if any(char in _INVALID_PATH_CHARS for char in value):
        return False
    if value.split(".")[0].upper() in _WINDOWS_RESERVED:
        return False
    return True


def _safe_zip_name(name: Any) -> str:
    if not isinstance(name, str) or not name:
        raise BackupError("备份中包含无效的文件路径。")
    if "\x00" in name or "\\" in name or name.startswith("/"):
        raise BackupError("备份中包含无效的文件路径。")
    if re.match(r"^[A-Za-z]:", name):
        raise BackupError("备份中包含无效的文件路径。")
    trimmed = name[:-1] if name.endswith("/") else name
    if not trimmed:
        raise BackupError("备份中包含无效的文件路径。")
    parts = trimmed.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise BackupError("备份中包含无效的文件路径。")
        if len(part) > 255 or part.endswith((" ", ".")):
            raise BackupError("备份中包含无效的文件路径。")
        if any(ord(char) < 32 for char in part):
            raise BackupError("备份中包含无效的文件路径。")
        if any(char in _INVALID_PATH_CHARS for char in part):
            raise BackupError("备份中包含无效的文件路径。")
        if part.split(".")[0].upper() in _WINDOWS_RESERVED:
            raise BackupError("备份中包含无效的文件路径。")
    top = parts[0]
    if top not in ("manifest.json", "feedback.sqlite3", "libraries"):
        raise BackupError("备份中包含不支持的顶层条目。")
    if top in ("manifest.json", "feedback.sqlite3") and len(parts) != 1:
        raise BackupError("备份中包含无效的文件路径。")
    return trimmed


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _snapshot_sqlite(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise BackupError(f"缺少数据库文件：{source.name}。")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        src = sqlite3.connect(str(source), timeout=30)
    except sqlite3.Error as exc:
        raise BackupError("无法打开数据库生成一致性快照。") from exc
    try:
        try:
            dst = sqlite3.connect(str(destination))
            try:
                src.backup(dst)
                dst.commit()
                check = dst.execute("PRAGMA integrity_check").fetchone()
                if not check or check[0] != "ok":
                    raise BackupError("数据库快照完整性检查未通过。")
            finally:
                dst.close()
        except sqlite3.Error as exc:
            raise BackupError("无法生成数据库一致性快照。") from exc
    finally:
        src.close()


def _is_known_library_db(relative: Path) -> bool:
    return relative == Path("kb.db") or (
        len(relative.parts) == 2 and relative.parts[1] == "doc.db"
    )


def _copy_tree_with_snapshots(source: Path, destination: Path, known_db) -> None:
    if not source.is_dir():
        raise BackupError("备份数据目录不存在。")
    destination.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(source, topdown=True, followlinks=False):
        root_path = Path(root)
        relative_root = root_path.relative_to(source)
        for name in list(dirs):
            path = root_path / name
            if path.is_symlink():
                raise BackupError("备份数据中存在符号链接，无法安全备份。")
            (destination / relative_root / name).mkdir(parents=True, exist_ok=True)
        for name in sorted(files):
            path = root_path / name
            if path.is_symlink():
                raise BackupError("备份数据中存在符号链接，无法安全备份。")
            if name.endswith(("-wal", "-shm", "-journal")):
                continue
            if not path.is_file():
                raise BackupError("备份数据中存在不支持的文件类型。")
            relative = relative_root / name
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if known_db(relative):
                _snapshot_sqlite(path, target)
            else:
                try:
                    shutil.copy2(path, target)
                except OSError as exc:
                    raise BackupError("复制备份文件失败，请检查存储空间或权限。") from exc


def _read_kb_rows(libraries_root: Path) -> list[dict]:
    kb_db = libraries_root / "kb.db"
    if not kb_db.is_file():
        raise BackupError("知识库元数据数据库缺失。")
    connection = sqlite3.connect(str(kb_db))
    connection.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in connection.execute("SELECT * FROM knowledge_bases ORDER BY kb_id")
        ]
    except sqlite3.Error as exc:
        raise BackupError("知识库元数据数据库无法读取。") from exc
    finally:
        connection.close()


def _read_kb_children(libraries_root: Path, kb_id: str) -> tuple[list[dict], list[dict]]:
    kb_db = libraries_root / "kb.db"
    if not kb_db.is_file():
        raise BackupError("知识库元数据数据库缺失。")
    connection = sqlite3.connect(str(kb_db))
    connection.row_factory = sqlite3.Row
    try:
        docs = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM kb_documents WHERE kb_id = ? ORDER BY doc_id",
                (kb_id,),
            )
        ]
        media = [
            dict(row)
            for row in connection.execute(
                "SELECT * FROM kb_media WHERE kb_id = ? ORDER BY media_id",
                (kb_id,),
            )
        ]
        return docs, media
    except sqlite3.Error as exc:
        raise BackupError("知识库元数据数据库无法读取。") from exc
    finally:
        connection.close()


def _read_other_child_ids(
    libraries_root: Path, kb_id: str
) -> tuple[set[str], set[str]]:
    kb_db = libraries_root / "kb.db"
    if not kb_db.is_file():
        raise BackupError("知识库元数据数据库缺失。")
    connection = sqlite3.connect(str(kb_db))
    try:
        docs = {
            str(row[0])
            for row in connection.execute(
                "SELECT doc_id FROM kb_documents WHERE kb_id != ?", (kb_id,)
            )
        }
        media = {
            str(row[0])
            for row in connection.execute(
                "SELECT media_id FROM kb_media WHERE kb_id != ?", (kb_id,)
            )
        }
        return docs, media
    except sqlite3.Error as exc:
        raise BackupError("知识库元数据数据库无法读取。") from exc
    finally:
        connection.close()


def _read_kb_tables(libraries_root: Path) -> tuple[list[dict], list[dict], list[dict]]:
    kb_db = libraries_root / "kb.db"
    if not kb_db.is_file():
        raise BackupError("知识库元数据数据库缺失。")
    connection = sqlite3.connect(str(kb_db))
    connection.row_factory = sqlite3.Row
    try:
        kbs = [dict(row) for row in connection.execute("SELECT * FROM knowledge_bases ORDER BY kb_id")]
        docs = [dict(row) for row in connection.execute("SELECT * FROM kb_documents ORDER BY kb_id, doc_id")]
        media = [dict(row) for row in connection.execute("SELECT * FROM kb_media ORDER BY kb_id, media_id")]
        return kbs, docs, media
    except sqlite3.Error as exc:
        raise BackupError("知识库元数据数据库无法读取。") from exc
    finally:
        connection.close()


def _count_table_by_kb(libraries_root: Path, table: str) -> dict[str, int]:
    connection = sqlite3.connect(str(libraries_root / "kb.db"))
    try:
        return {
            str(row[0]): int(row[1])
            for row in connection.execute(
                f"SELECT kb_id, COUNT(*) FROM {table} GROUP BY kb_id"
            )
        }
    except sqlite3.Error as exc:
        raise BackupError("知识库元数据数据库无法读取。") from exc
    finally:
        connection.close()


def _count_documents(doc_db: Path) -> int:
    if not doc_db.is_file():
        return 0
    connection = sqlite3.connect(str(doc_db))
    try:
        row = connection.execute("SELECT COUNT(*) FROM documents").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error as exc:
        raise BackupError("文档数据库无法读取。") from exc
    finally:
        connection.close()


def _sqlite_ok(path: Path) -> bool:
    try:
        connection = sqlite3.connect(str(path))
        try:
            row = connection.execute("PRAGMA integrity_check").fetchone()
            return bool(row and row[0] == "ok")
        finally:
            connection.close()
    except sqlite3.Error:
        return False


def _read_index_info(path: Path) -> tuple[int, int]:
    try:
        return _read_index_metadata(path)
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError("索引文件无法读取。") from exc


def _active_index_info(library_dir: Path, kb: dict, chunks: int) -> tuple[int | None, int]:
    try:
        path = index_path(library_dir, kb.get("vector_generation"))
    except ValueError as exc:
        raise BackupError("知识库的活动索引版本无效。") from exc
    if not path.is_file():
        if kb.get("vector_generation") == "legacy" and chunks == 0:
            return None, 0
        raise BackupError("知识库的活动索引文件缺失。")
    try:
        return _read_index_info(path)
    except BackupError as exc:
        raise BackupError("知识库的活动索引文件无法读取。") from exc


def _collect_library_entries(libraries_root: Path) -> list[dict]:
    kbs = _read_kb_rows(libraries_root)
    doc_counts = _count_table_by_kb(libraries_root, "kb_documents")
    media_counts = _count_table_by_kb(libraries_root, "kb_media")
    entries: list[dict] = []
    for kb in kbs:
        kb_id = kb.get("kb_id")
        if not isinstance(kb_id, str) or not _safe_component(kb_id):
            raise BackupError("知识库元数据中的库 ID 无效。")
        library_dir = libraries_root / kb_id
        chunks = _count_documents(library_dir / "doc.db")
        dimension, index_count = _active_index_info(library_dir, kb, chunks)
        entries.append(
            {
                "kb_id": kb_id,
                "kb_name": kb.get("kb_name"),
                "documents": doc_counts.get(kb_id, 0),
                "chunks": chunks,
                "media": media_counts.get(kb_id, 0),
                "vector_generation": kb.get("vector_generation"),
                "vector_fingerprint": kb.get("vector_fingerprint"),
                "vector_connection": kb.get("vector_connection"),
                "dimension": dimension,
                "index_count": index_count,
                "embedding_provider_id": kb.get("embedding_provider_id"),
                "rerank_provider_id": kb.get("rerank_provider_id"),
            }
        )
    return entries


def _filter_kb_db(kb_db: Path, kb_id: str) -> None:
    connection = sqlite3.connect(str(kb_db))
    try:
        exists = connection.execute(
            "SELECT 1 FROM knowledge_bases WHERE kb_id = ?", (kb_id,)
        ).fetchone()
        if not exists:
            raise BackupError("要备份的知识库不存在。")
        for table in ("kb_media", "kb_documents", "knowledge_bases"):
            connection.execute(f"DELETE FROM {table} WHERE kb_id <> ?", (kb_id,))
        connection.commit()
    except sqlite3.Error as exc:
        raise BackupError("无法生成单库备份的知识库元数据。") from exc
    finally:
        connection.close()


def _collect_manifest_files(staging: Path) -> list[dict]:
    files: list[dict] = []
    for root, dirs, names in os.walk(staging, topdown=True, followlinks=False):
        root_path = Path(root)
        relative_root = root_path.relative_to(staging)
        for name in list(dirs):
            if (root_path / name).is_symlink():
                raise BackupError("备份数据中存在符号链接，无法安全备份。")
        for name in sorted(names):
            path = root_path / name
            if path.is_symlink():
                raise BackupError("备份数据中存在符号链接，无法安全备份。")
            if not path.is_file():
                raise BackupError("备份数据中存在不支持的文件类型。")
            relative = (relative_root / name).as_posix()
            if relative == "manifest.json":
                continue
            size = path.stat().st_size
            files.append({"path": relative, "size": size, "sha256": _sha256_file(path)})
    files.sort(key=lambda item: item["path"])
    return files


def _backup_name(scope: str, automatic: bool) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    token = uuid.uuid4().hex
    if automatic:
        return f"auto-before-restore-{stamp}-{token}.zip"
    if scope == "full":
        return f"knowledge-base-full-{stamp}-{token}.zip"
    return f"knowledge-base-library-{stamp}-{token}.zip"


def _write_backup_zip(staging: Path, manifest: dict, temporary: Path, final: Path) -> None:
    data = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        with open(temporary, "wb") as raw:
            with zipfile.ZipFile(
                raw, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
            ) as archive:
                manifest_info = zipfile.ZipInfo("manifest.json")
                manifest_info.compress_type = zipfile.ZIP_DEFLATED
                manifest_info.external_attr = 0o644 << 16
                archive.writestr(manifest_info, data)
                for item in manifest["files"]:
                    archive.write(staging / item["path"], arcname=item["path"])
            raw.flush()
            os.fsync(raw.fileno())
        os.replace(temporary, final)
    except OSError as exc:
        raise BackupError("写入备份文件失败，请检查存储空间或权限。") from exc


def _read_manifest_from_zip(path: Path) -> dict:
    try:
        with zipfile.ZipFile(path) as archive:
            try:
                info = archive.getinfo("manifest.json")
            except KeyError as exc:
                raise BackupError("备份缺少 manifest.json。") from exc
            if info.is_dir():
                raise BackupError("备份清单格式无效。")
            if info.flag_bits & 0x1:
                raise BackupError("备份文件已加密，当前不支持。")
            if info.file_size > MAX_MANIFEST_BYTES:
                raise BackupError("备份清单过大。")
            raw = archive.read(info)
    except zipfile.BadZipFile as exc:
        raise BackupError("备份文件不是有效的 ZIP。") from exc
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise BackupError("备份清单无法解析。") from exc
    if not isinstance(manifest, dict):
        raise BackupError("备份清单格式无效。")
    if manifest.get("format") != BACKUP_FORMAT:
        raise BackupError("无法识别该备份格式。")
    if manifest.get("format_version") != BACKUP_VERSION:
        raise BackupError("备份格式版本不受支持。")
    return manifest


def _validate_library_entry_fields(entry: dict, errors: list[str]) -> None:
    kb_id = entry.get("kb_id")
    if not isinstance(kb_id, str) or not _safe_component(kb_id):
        _add(errors, "备份清单中的知识库 ID 无效。")
    kb_name = entry.get("kb_name")
    if not isinstance(kb_name, str) or not kb_name.strip():
        _add(errors, "备份清单中的知识库名称无效。")
    for field in ("documents", "chunks", "media", "index_count"):
        value = entry.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            _add(errors, "备份清单中的知识库数量信息无效。")
    generation = entry.get("vector_generation")
    if not isinstance(generation, str) or not generation:
        _add(errors, "备份清单中的索引版本信息无效。")
    dimension = entry.get("dimension")
    if dimension is not None and (
        isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0
    ):
        _add(errors, "备份清单中的索引维度无效。")
    if isinstance(entry.get("index_count"), int) and entry.get("index_count", 0) > 0:
        if dimension is None:
            _add(errors, "备份清单中的索引维度无效。")
    for field in ("embedding_provider_id", "rerank_provider_id"):
        value = entry.get(field)
        if value is not None and not isinstance(value, str):
            _add(errors, "备份清单中的模型绑定信息无效。")
    fingerprint = entry.get("vector_fingerprint")
    if fingerprint is not None and not isinstance(fingerprint, str):
        _add(errors, "备份清单中的模型指纹信息无效。")
    connection = entry.get("vector_connection")
    if connection is not None and not isinstance(connection, str):
        _add(errors, "备份清单中的嵌入连接信息无效。")


def _validate_manifest(manifest: dict, errors: list[str]) -> None:
    scope = manifest.get("scope")
    if scope not in ("full", "library"):
        _add(errors, "备份清单的备份范围无效。")
    if not isinstance(manifest.get("created_at"), str):
        _add(errors, "备份清单缺少创建时间。")
    automatic = manifest.get("automatic", False)
    if not isinstance(automatic, bool):
        _add(errors, "备份清单的自动备份标记无效。")
    feedback = manifest.get("feedback")
    if not isinstance(feedback, bool):
        _add(errors, "备份清单的反馈数据标记无效。")

    libraries = manifest.get("libraries")
    if not isinstance(libraries, list):
        _add(errors, "备份清单缺少知识库列表。")
        libraries = []
    valid_libraries: list[dict] = []
    ids: list[str] = []
    names: list[str] = []
    for entry in libraries:
        if not isinstance(entry, dict):
            _add(errors, "备份清单中的知识库条目无效。")
            continue
        valid_libraries.append(entry)
        _validate_library_entry_fields(entry, errors)
        if isinstance(entry.get("kb_id"), str):
            ids.append(entry["kb_id"])
        if isinstance(entry.get("kb_name"), str):
            names.append(entry["kb_name"])
    if len(ids) != len(set(ids)):
        _add(errors, "备份清单中存在重复的知识库 ID。")
    if len(names) != len(set(names)):
        _add(errors, "备份清单中存在重复的知识库名称。")
    if scope == "library":
        if len(valid_libraries) != 1 or len(libraries) != 1:
            _add(errors, "单库备份只能包含一个知识库。")
        if not isinstance(manifest.get("kb_id"), str) or (
            valid_libraries and manifest.get("kb_id") != valid_libraries[0].get("kb_id")
        ):
            _add(errors, "单库备份的库 ID 与清单不一致。")
        if feedback is not False:
            _add(errors, "单库备份不应包含反馈数据。")

    files = manifest.get("files")
    if not isinstance(files, list):
        _add(errors, "备份清单缺少文件列表。")
        files = []
    seen: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            _add(errors, "备份清单中的文件条目无效。")
            continue
        try:
            safe = _safe_zip_name(item.get("path"))
        except BackupError as exc:
            _add(errors, str(exc))
            continue
        if safe == "manifest.json":
            _add(errors, "备份清单不能列出自身。")
            continue
        key = safe.casefold()
        if key in seen:
            _add(errors, "备份清单中存在重复文件。")
            continue
        seen.add(key)
        size = item.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            _add(errors, "备份清单中的文件大小无效。")
        digest = item.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            _add(errors, "备份清单中的文件校验和无效。")
    if "libraries/kb.db" not in seen:
        _add(errors, "备份清单缺少知识库元数据。")
    if scope == "library":
        if "feedback.sqlite3" in seen:
            _add(errors, "单库备份不应包含反馈数据。")
    elif feedback is True:
        if "feedback.sqlite3" not in seen:
            _add(errors, "备份清单声明包含反馈数据，但缺少对应文件。")
    elif feedback is False:
        if "feedback.sqlite3" in seen:
            _add(errors, "备份清单声明不含反馈数据，但文件列表中存在反馈数据。")


def _validate_zip_entries(infos: list[zipfile.ZipInfo], errors: list[str]) -> dict[str, zipfile.ZipInfo]:
    file_entries: dict[str, zipfile.ZipInfo] = {}
    directories: set[str] = set()
    if len(infos) > MAX_BACKUP_FILES:
        _add(errors, "备份文件条目数量过多。")
    for info in infos:
        if info.flag_bits & 0x1:
            _add(errors, "备份文件已加密，当前不支持。")
            continue
        mode = (info.external_attr >> 16) & 0xFFFF
        if mode:
            file_type = stat.S_IFMT(mode)
            if file_type not in (0, stat.S_IFREG, stat.S_IFDIR) or (
                file_type == stat.S_IFDIR and not info.is_dir()
            ):
                _add(errors, "备份中包含不支持的条目类型。")
                continue
        if info.file_size < 0 or info.compress_size < 0:
            _add(errors, "备份文件大小信息无效。")
            continue
        if (
            info.file_size > 1024 * 1024
            and info.compress_size > 0
            and info.file_size > info.compress_size * 100
        ):
            _add(errors, "备份文件压缩比异常。")
            continue
        try:
            safe = _safe_zip_name(info.filename)
        except BackupError as exc:
            _add(errors, str(exc))
            continue
        key = safe.casefold()
        if info.is_dir():
            if safe in ("manifest.json", "feedback.sqlite3"):
                _add(errors, "备份清单中的目录项无效。")
                continue
            if key in directories or key in file_entries:
                _add(errors, "备份中存在重复条目。")
                continue
            directories.add(key)
            parts = safe.split("/")
            for index in range(1, len(parts)):
                directories.add("/".join(parts[:index]).casefold())
        else:
            if key in file_entries or key in directories:
                _add(errors, "备份中存在重复条目。")
                continue
            parts = safe.split("/")
            if any(
                "/".join(parts[:index]).casefold() in file_entries
                for index in range(1, len(parts))
            ):
                _add(errors, "备份中存在文件与目录冲突。")
                continue
            file_entries[key] = info
    return file_entries


def _extract_backup_zip(
    archive: zipfile.ZipFile,
    manifest: dict,
    extracted_root: Path,
    file_entries: dict[str, zipfile.ZipInfo],
    errors: list[str],
) -> None:
    for item in manifest["files"]:
        key = item["path"].casefold()
        info = file_entries.get(key)
        if info is None or info.is_dir():
            _add(errors, "备份文件清单与 ZIP 内容不一致。")
            return
        if info.file_size != item["size"]:
            _add(errors, "备份文件大小与清单不一致。")
            return
        destination = extracted_root / item["path"]
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            written = 0
            with archive.open(info) as source, open(destination, "wb") as target:
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    written += len(block)
                    if written > item["size"]:
                        raise BackupError("备份文件大小与清单不一致。")
                    digest.update(block)
                    target.write(block)
        except BackupError as exc:
            _add(errors, str(exc))
            return
        except Exception:
            _add(errors, "无法解压备份文件。")
            return
        if written != item["size"] or digest.hexdigest() != item["sha256"]:
            _add(errors, "备份文件校验和不一致。")
            return


def _fast_extract_path(path: str) -> bool:
    lower = path.casefold()
    if lower in ("libraries/kb.db", "feedback.sqlite3"):
        return True
    if lower.startswith("libraries/") and lower.endswith("/doc.db"):
        return True
    if lower.startswith("libraries/") and lower.endswith("/versions/catalog.json"):
        return True
    return False


def _prepare_fast_library_dirs(extracted_root: Path, manifest: dict) -> None:
    libraries_root = extracted_root / "libraries"
    libraries_root.mkdir(parents=True, exist_ok=True)
    for entry in manifest.get("libraries", []):
        if not isinstance(entry, dict):
            continue
        kb_id = entry.get("kb_id")
        if isinstance(kb_id, str) and _safe_component(kb_id):
            (libraries_root / kb_id).mkdir(parents=True, exist_ok=True)


def _extract_backup_zip_fast(
    archive: zipfile.ZipFile,
    manifest: dict,
    extracted_root: Path,
    file_entries: dict[str, zipfile.ZipInfo],
    errors: list[str],
) -> None:
    for item in manifest["files"]:
        key = item["path"].casefold()
        info = file_entries.get(key)
        if info is None or info.is_dir():
            _add(errors, "备份文件清单与 ZIP 内容不一致。")
            return
        if info.file_size != item["size"]:
            _add(errors, "备份文件大小与清单不一致。")
            return
        destination = None
        if _fast_extract_path(item["path"]):
            destination = extracted_root / item["path"]
        target = None
        try:
            if destination is not None:
                destination.parent.mkdir(parents=True, exist_ok=True)
                target = open(destination, "wb")
            digest = hashlib.sha256()
            written = 0
            with archive.open(info) as source:
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    written += len(block)
                    if written > item["size"]:
                        raise BackupError("备份文件大小与清单不一致。")
                    digest.update(block)
                    if target is not None:
                        target.write(block)
        except BackupError as exc:
            _add(errors, str(exc))
            return
        except Exception:
            _add(errors, "无法解压备份文件。")
            return
        finally:
            if target is not None:
                target.close()
        if written != item["size"] or digest.hexdigest() != item["sha256"]:
            _add(errors, "备份文件校验和不一致。")
            return


def _parse_metadata(value: Any) -> dict | None:
    if not isinstance(value, str):
        return None
    try:
        data = json.loads(value)
    except (json.JSONDecodeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _locate_media_file(library_dir: Path, row: dict) -> Path | None:
    media_id = row.get("media_id")
    kb_id = row.get("kb_id")
    doc_id = row.get("doc_id")
    if not all(isinstance(value, str) and value for value in (media_id, kb_id, doc_id)):
        return None
    media_dir = library_dir / "medias" / kb_id / doc_id
    if not media_dir.is_dir():
        return None
    file_path = row.get("file_path")
    if isinstance(file_path, str) and file_path:
        name = file_path.replace("\\", "/").rsplit("/", 1)[-1]
        if name:
            candidate = media_dir / name
            if candidate.is_file() and not candidate.is_symlink():
                if candidate.name == media_id or candidate.name.startswith(media_id + "."):
                    return candidate
    candidates = []
    try:
        for path in media_dir.iterdir():
            if path.is_file() and not path.is_symlink():
                if path.name == media_id or path.name.startswith(media_id + "."):
                    candidates.append(path)
    except OSError:
        return None
    if len(candidates) == 1:
        return candidates[0]
    return None


def _archive_relative(libraries_root: Path, path: Path) -> str:
    try:
        return path.relative_to(libraries_root.parent).as_posix().casefold()
    except ValueError:
        return path.as_posix().casefold()


def _media_manifest_entry(
    manifest_files: dict[str, dict], kb_id: str, row: dict
) -> dict | None:
    media_id = row.get("media_id")
    doc_id = row.get("doc_id")
    if not isinstance(media_id, str) or not media_id:
        return None
    if not isinstance(doc_id, str) or not doc_id:
        return None
    prefix = f"libraries/{kb_id}/medias/{kb_id}/{doc_id}/".casefold()
    media_prefix = media_id.casefold()
    file_path = row.get("file_path")
    if isinstance(file_path, str) and file_path:
        name = file_path.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        if name:
            candidate = manifest_files.get(prefix + name)
            if candidate is not None and (
                name == media_prefix or name.startswith(media_prefix + ".")
            ):
                return candidate
    candidates = []
    for key, item in manifest_files.items():
        if not key.startswith(prefix):
            continue
        name = key.rsplit("/", 1)[-1]
        if name == media_prefix or name.startswith(media_prefix + "."):
            candidates.append(item)
    if len(candidates) == 1:
        return candidates[0]
    return None


def _validate_index_presence(
    library_dir: Path,
    kb: dict,
    entry: dict,
    manifest_files: dict[str, dict],
    errors: list[str],
) -> None:
    libraries_root = library_dir.parent
    generation = kb.get("vector_generation")
    try:
        active_path = index_path(library_dir, generation)
    except ValueError:
        _add(errors, "知识库的活动索引版本无效。")
        return
    active_expected = not (
        generation == "legacy"
        and entry.get("chunks") == 0
        and entry.get("index_count") == 0
        and entry.get("dimension") is None
    )
    active_key = _archive_relative(libraries_root, active_path)
    if active_expected:
        if active_key not in manifest_files:
            _add(errors, "活动索引文件缺失。")
    elif active_key in manifest_files:
        _add(errors, "活动索引文件与备份清单不一致。")

    catalog_path = library_dir / "versions" / "catalog.json"
    catalog: dict | None = None
    if catalog_path.is_file():
        try:
            raw = catalog_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            _add(errors, "索引版本目录无法解析。")
            data = None
        if data is not None:
            if not isinstance(data, dict):
                _add(errors, "索引版本目录格式无效。")
            else:
                catalog = data
                for key, item in catalog.items():
                    if not isinstance(key, str) or not isinstance(item, dict):
                        _add(errors, "索引版本目录条目无效。")
                        continue
                    state = item.get("state")
                    if state not in (
                        "ready",
                        "building",
                        "failed",
                        "cancelled",
                        "interrupted",
                    ):
                        _add(errors, "索引版本目录包含未知状态。")
                        continue
                    try:
                        path = index_path(library_dir, key)
                    except ValueError:
                        _add(errors, "索引版本目录包含无效的版本引用。")
                        continue
                    if state == "ready":
                        dimension = item.get("dimension")
                        count = item.get("count")
                        if (
                            isinstance(dimension, bool)
                            or not isinstance(dimension, int)
                            or dimension <= 0
                        ):
                            _add(errors, "索引版本目录中的维度无效。")
                            continue
                        if (
                            isinstance(count, bool)
                            or not isinstance(count, int)
                            or count < 0
                        ):
                            _add(errors, "索引版本目录中的数量无效。")
                            continue
                        if _archive_relative(libraries_root, path) not in manifest_files:
                            _add(errors, "索引版本目录引用的索引文件缺失。")
    elif generation != "legacy":
        _add(errors, "缺少索引版本目录。")

    if generation != "legacy":
        active_entry = catalog.get(generation) if isinstance(catalog, dict) else None
        if not isinstance(active_entry, dict):
            _add(errors, "活动索引版本未记录在版本目录中。")
        elif active_entry.get("state") != "ready":
            _add(errors, "活动索引版本未就绪。")


def _validate_index(library_dir: Path, kb: dict, entry: dict, errors: list[str]) -> None:
    generation = kb.get("vector_generation")
    try:
        active_path = index_path(library_dir, generation)
    except ValueError:
        _add(errors, "知识库的活动索引版本无效。")
        return
    if active_path.is_file():
        try:
            dimension, count = _read_index_info(active_path)
        except BackupError:
            _add(errors, "活动索引文件无法读取。")
        else:
            if entry.get("dimension") != dimension:
                _add(errors, "活动索引维度与备份清单不一致。")
            if entry.get("index_count") != count:
                _add(errors, "活动索引向量数量与备份清单不一致。")
            if entry.get("chunks") != count:
                _add(errors, "活动索引向量数量与分块数量不一致。")
    else:
        if (
            generation != "legacy"
            or entry.get("chunks") != 0
            or entry.get("index_count") != 0
            or entry.get("dimension") is not None
        ):
            _add(errors, "活动索引文件缺失。")

    catalog_path = library_dir / "versions" / "catalog.json"
    catalog: dict | None = None
    if catalog_path.is_file():
        try:
            raw = catalog_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            _add(errors, "索引版本目录无法解析。")
            data = None
        if data is not None:
            if not isinstance(data, dict):
                _add(errors, "索引版本目录格式无效。")
            else:
                catalog = data
                for key, item in catalog.items():
                    if not isinstance(key, str) or not isinstance(item, dict):
                        _add(errors, "索引版本目录条目无效。")
                        continue
                    state = item.get("state")
                    if state not in ("ready", "building", "failed", "cancelled", "interrupted"):
                        _add(errors, "索引版本目录包含未知状态。")
                        continue
                    try:
                        path = index_path(library_dir, key)
                    except ValueError:
                        _add(errors, "索引版本目录包含无效的版本引用。")
                        continue
                    if state == "ready":
                        dimension = item.get("dimension")
                        count = item.get("count")
                        if (
                            isinstance(dimension, bool)
                            or not isinstance(dimension, int)
                            or dimension <= 0
                        ):
                            _add(errors, "索引版本目录中的维度无效。")
                            continue
                        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                            _add(errors, "索引版本目录中的数量无效。")
                            continue
                        if not path.is_file():
                            _add(errors, "索引版本目录引用的索引文件缺失。")
                            continue
                        try:
                            actual_dimension, actual_count = _read_index_info(path)
                        except BackupError:
                            _add(errors, "索引版本文件无法读取。")
                            continue
                        if actual_dimension != dimension:
                            _add(errors, "索引版本维度与目录不一致。")
                        if actual_count != count:
                            _add(errors, "索引版本数量与目录不一致。")
    elif generation != "legacy":
        _add(errors, "缺少索引版本目录。")

    if generation != "legacy":
        active_entry = catalog.get(generation) if isinstance(catalog, dict) else None
        if not isinstance(active_entry, dict):
            _add(errors, "活动索引版本未记录在版本目录中。")
        elif active_entry.get("state") != "ready":
            _add(errors, "活动索引版本未就绪。")


def _duplicate_positions(connection: sqlite3.Connection) -> bool | None:
    try:
        row = connection.execute(
            "SELECT 1 FROM documents "
            "WHERE json_valid(metadata) = 1 "
            "GROUP BY json_extract(metadata, '$.kb_doc_id'), "
            "json_extract(metadata, '$.chunk_index') "
            "HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return row is not None


def _validate_library(
    libraries_root: Path,
    kb: dict,
    entry: dict,
    errors: list[str],
    warnings: list[str],
    *,
    deep: bool = True,
    model_probe=None,
    manifest_files: dict[str, dict] | None = None,
) -> None:
    kb_id = kb.get("kb_id")
    if not isinstance(kb_id, str) or not kb_id:
        _add(errors, "知识库元数据中的库 ID 无效。")
        return
    if kb.get("kb_name") != entry.get("kb_name"):
        _add(errors, "知识库名称与备份清单不一致。")

    kb_db = libraries_root / "kb.db"
    doc_ids: set[str] = set()
    declared_chunks: dict[str, int] = {}
    actual_docs = 0
    actual_media = 0
    try:
        connection = sqlite3.connect(str(kb_db))
        connection.row_factory = sqlite3.Row
        try:
            for row in connection.execute(
                "SELECT doc_id, chunk_count FROM kb_documents WHERE kb_id = ?",
                (kb_id,),
            ):
                actual_docs += 1
                doc_id = row["doc_id"]
                if not isinstance(doc_id, str) or not doc_id:
                    _add(errors, "知识库文档 ID 无效。")
                    continue
                if doc_id in doc_ids:
                    _add(errors, "知识库中存在重复的文档 ID。")
                    continue
                doc_ids.add(doc_id)
                declared = row["chunk_count"]
                if isinstance(declared, bool) or not isinstance(declared, int):
                    declared = 0
                declared_chunks[doc_id] = declared
            count_row = connection.execute(
                "SELECT COUNT(*) FROM kb_media WHERE kb_id = ?", (kb_id,)
            ).fetchone()
            actual_media = int(count_row[0]) if count_row else 0
        finally:
            connection.close()
    except sqlite3.Error:
        _add(errors, "知识库元数据数据库无法读取。")
        return

    if actual_docs != entry.get("documents"):
        _add(errors, "知识库文档数量与备份清单不一致。")
    if actual_media != entry.get("media"):
        _add(errors, "知识库媒体数量与备份清单不一致。")
    if kb.get("doc_count") != actual_docs:
        _add(errors, "知识库元数据中的文档计数不一致。")
    if kb.get("chunk_count") != entry.get("chunks"):
        _add(errors, "知识库元数据中的分块计数不一致。")

    library_dir = libraries_root / kb_id
    if not library_dir.is_dir():
        _add(errors, "备份中缺少知识库数据目录。")
        return

    doc_db = library_dir / "doc.db"
    chunk_counts: dict[str, int] = {}
    if doc_db.is_file():
        if not _sqlite_ok(doc_db):
            _add(errors, "文档数据库完整性检查未通过。")
        else:
            try:
                connection = sqlite3.connect(str(doc_db))
                try:
                    count_row = connection.execute(
                        "SELECT COUNT(*) FROM documents"
                    ).fetchone()
                    total_chunks = int(count_row[0]) if count_row else 0
                    if total_chunks != entry.get("chunks"):
                        _add(errors, "文档分块数量与备份清单不一致。")
                    duplicate_id = connection.execute(
                        "SELECT 1 FROM documents GROUP BY doc_id HAVING COUNT(*) > 1 LIMIT 1"
                    ).fetchone()
                    if duplicate_id is not None:
                        _add(errors, "文档数据库中存在重复的分块 ID。")

                    duplicate_positions = _duplicate_positions(connection)
                    if duplicate_positions is True:
                        _add(errors, "文档中存在重复的分块序号。")
                    use_temp_positions = duplicate_positions is None
                    if use_temp_positions:
                        try:
                            connection.execute("PRAGMA temp_store=FILE")
                            connection.execute("DROP TABLE IF EXISTS temp._backup_positions")
                            connection.execute(
                                "CREATE TEMP TABLE _backup_positions ("
                                "doc_id TEXT NOT NULL, chunk_index INTEGER NOT NULL, "
                                "UNIQUE(doc_id, chunk_index))"
                            )
                        except sqlite3.Error:
                            _add(errors, "无法检查文档中的重复分块序号。")
                            use_temp_positions = False
                    reported_duplicate_position = False
                    for row in connection.execute(
                        "SELECT doc_id, metadata FROM documents"
                    ):
                        chunk_id = row[0]
                        if not isinstance(chunk_id, str) or not chunk_id:
                            _add(errors, "文档数据库中的分块 ID 无效。")
                            continue
                        metadata = _parse_metadata(row[1])
                        if metadata is None:
                            _add(errors, "文档数据库中的分块元数据无法解析。")
                            continue
                        if metadata.get("kb_id") != kb_id:
                            _add(errors, "文档分块所属知识库与备份不一致。")
                            continue
                        target_doc = metadata.get("kb_doc_id")
                        if target_doc not in doc_ids:
                            _add(errors, "文档分块引用了不存在的文档。")
                            continue
                        chunk_index = metadata.get("chunk_index")
                        if (
                            isinstance(chunk_index, bool)
                            or not isinstance(chunk_index, int)
                            or chunk_index < 0
                        ):
                            _add(errors, "文档分块序号无效。")
                            continue
                        if use_temp_positions:
                            try:
                                connection.execute(
                                    "INSERT INTO _backup_positions VALUES (?, ?)",
                                    (target_doc, chunk_index),
                                )
                            except sqlite3.IntegrityError:
                                if not reported_duplicate_position:
                                    _add(errors, "文档中存在重复的分块序号。")
                                    reported_duplicate_position = True
                        chunk_counts[target_doc] = chunk_counts.get(target_doc, 0) + 1
                    for doc_id, declared in declared_chunks.items():
                        if declared != chunk_counts.get(doc_id, 0):
                            _add(errors, "文档元数据中的分块计数不一致。")
                finally:
                    connection.close()
            except sqlite3.Error:
                _add(errors, "文档数据库无法读取。")
    else:
        if entry.get("chunks") != 0 or actual_docs:
            _add(errors, "文档数据库缺失。")

    try:
        connection = sqlite3.connect(str(kb_db))
        connection.row_factory = sqlite3.Row
        try:
            for row in connection.execute(
                "SELECT * FROM kb_media WHERE kb_id = ?", (kb_id,)
            ):
                media_row = dict(row)
                if media_row.get("doc_id") not in doc_ids:
                    _add(errors, "媒体文件引用了不存在的文档。")
                size = media_row.get("file_size")
                valid_size = not (
                    isinstance(size, bool) or not isinstance(size, int) or size < 0
                )
                if not deep:
                    if manifest_files is not None:
                        item = _media_manifest_entry(manifest_files, kb_id, media_row)
                        if item is None:
                            _add(errors, "媒体文件缺失。")
                        elif not valid_size:
                            _add(errors, "媒体文件大小信息无效。")
                        elif item.get("size") != size:
                            _add(errors, "媒体文件大小与元数据不一致。")
                    continue
                path = _locate_media_file(library_dir, media_row)
                if path is None:
                    _add(errors, "媒体文件缺失。")
                    continue
                if not valid_size:
                    _add(errors, "媒体文件大小信息无效。")
                else:
                    try:
                        if path.stat().st_size != size:
                            _add(errors, "媒体文件大小与元数据不一致。")
                    except OSError:
                        _add(errors, "媒体文件无法读取。")
        finally:
            connection.close()
    except sqlite3.Error:
        _add(errors, "知识库元数据数据库无法读取。")

    if deep:
        _validate_index(library_dir, kb, entry, errors)
    elif manifest_files is not None:
        _validate_index_presence(library_dir, kb, entry, manifest_files, errors)

    if model_probe is not None:
        embed_ref = kb.get("embedding_provider_id")
        if isinstance(embed_ref, str) and embed_ref:
            try:
                probe = model_probe(embed_ref, entry.get("dimension") or 0)
            except Exception:
                probe = {"available": False}
            if not isinstance(probe, dict):
                probe = {"available": False}
            if not probe.get("available"):
                warnings.append(
                    f"知识库「{kb.get('kb_name')}」绑定的嵌入模型 {embed_ref} 当前不可用，恢复后需重新配置。"
                )
            else:
                fingerprint = probe.get("fingerprint")
                legacy = probe.get("legacy")
                saved = kb.get("vector_fingerprint")
                model_matches = isinstance(saved, str) and saved in (
                    fingerprint,
                    legacy,
                )
                if isinstance(saved, str) and not model_matches:
                    if isinstance(fingerprint, str) or isinstance(legacy, str):
                        warnings.append(
                            f"知识库「{kb.get('kb_name')}」的嵌入模型指纹与备份索引不一致，恢复后可能需要重建索引。"
                        )
                    else:
                        warnings.append(
                            f"无法验证知识库「{kb.get('kb_name')}」的嵌入模型指纹，恢复后请检查模型配置。"
                        )
                if (
                    isinstance(saved, str)
                    and saved == fingerprint
                    and isinstance(kb.get("vector_connection"), str)
                    and isinstance(probe.get("connection"), str)
                    and kb.get("vector_connection") != probe.get("connection")
                ):
                    warnings.append(
                        f"知识库「{kb.get('kb_name')}」的嵌入连接配置与备份索引不同，恢复后首次检索前会自动抽样验证。"
                    )
        rerank_ref = kb.get("rerank_provider_id")
        if isinstance(rerank_ref, str) and rerank_ref:
            try:
                probe = model_probe(rerank_ref, 0)
            except Exception:
                probe = {"available": False}
            if not isinstance(probe, dict):
                probe = {"available": False}
            if not probe.get("available"):
                warnings.append(
                    f"知识库「{kb.get('kb_name')}」绑定的重排模型 {rerank_ref} 当前不可用，恢复后需重新配置。"
                )


def _validate_libraries(
    libraries_root: Path,
    entries: list[dict],
    errors: list[str],
    warnings: list[str],
    model_probe=None,
    *,
    deep: bool = True,
    manifest_files: dict[str, dict] | None = None,
) -> None:
    try:
        kbs = _read_kb_rows(libraries_root)
    except BackupError as exc:
        _add(errors, str(exc))
        return
    if not _sqlite_ok(libraries_root / "kb.db"):
        _add(errors, "知识库元数据数据库完整性检查未通过。")
        return

    expected_dirs = {
        entry.get("kb_id") for entry in entries if isinstance(entry.get("kb_id"), str)
    }
    try:
        for child in libraries_root.iterdir():
            if child.name == "kb.db":
                continue
            if child.is_dir() and not child.is_symlink():
                if child.name not in expected_dirs:
                    _add(errors, "备份包含未列入清单的知识库目录。")
            else:
                _add(errors, "备份包含未列入清单的元数据文件。")
    except OSError:
        _add(errors, "无法读取知识库数据目录。")

    kb_by_id: dict[str, dict] = {}
    for kb in kbs:
        kb_id = kb.get("kb_id")
        if isinstance(kb_id, str):
            if kb_id in kb_by_id:
                _add(errors, "知识库元数据中存在重复的库 ID。")
            kb_by_id[kb_id] = kb
    entry_by_id: dict[str, dict] = {}
    for entry in entries:
        kb_id = entry.get("kb_id")
        if isinstance(kb_id, str):
            entry_by_id[kb_id] = entry
    for kb_id in entry_by_id:
        if kb_id not in kb_by_id:
            _add(errors, "备份清单中的知识库不存在于元数据。")
    for kb_id in kb_by_id:
        if kb_id not in entry_by_id:
            _add(errors, "元数据中的知识库未列入备份清单。")

    names: set[str] = set()
    for kb in kbs:
        name = kb.get("kb_name")
        if isinstance(name, str):
            if name in names:
                _add(errors, "知识库元数据中存在重复的库名称。")
            names.add(name)

    try:
        connection = sqlite3.connect(str(libraries_root / "kb.db"))
        try:
            for field, table in (("doc_id", "kb_documents"), ("media_id", "kb_media")):
                row = connection.execute(
                    f"SELECT 1 FROM {table} GROUP BY {field} HAVING COUNT(*) > 1 LIMIT 1"
                ).fetchone()
                if row is not None:
                    _add(errors, f"知识库元数据中存在重复的 {field}。")
        finally:
            connection.close()
    except sqlite3.Error:
        _add(errors, "知识库元数据数据库无法读取。")

    for kb_id, kb in kb_by_id.items():
        entry = entry_by_id.get(kb_id)
        if entry is not None:
            _validate_library(
                libraries_root,
                kb,
                entry,
                errors,
                warnings,
                deep=deep,
                model_probe=model_probe,
                manifest_files=manifest_files,
            )


def _validate_feedback(extracted_root: Path, manifest: dict, errors: list[str]) -> None:
    feedback_path = extracted_root / "feedback.sqlite3"
    if manifest.get("scope") != "full":
        if feedback_path.exists():
            _add(errors, "单库备份不应包含反馈数据。")
        return
    if manifest.get("feedback") is True:
        if not feedback_path.is_file():
            _add(errors, "备份缺少反馈数据文件。")
            return
        if not _sqlite_ok(feedback_path):
            _add(errors, "反馈数据库完整性检查未通过。")
            return
        try:
            connection = sqlite3.connect(str(feedback_path))
            try:
                row = connection.execute("PRAGMA user_version").fetchone()
                version = int(row[0]) if row else 0
            finally:
                connection.close()
        except sqlite3.Error:
            _add(errors, "反馈数据库无法读取。")
            return
        if version not in (0, 1):
            _add(errors, "反馈数据版本不受当前插件支持。")
    elif feedback_path.exists():
        _add(errors, "备份清单与反馈数据不一致。")


def _unique_kb_name(base: Any, existing: set[str]) -> str:
    value = base.strip() if isinstance(base, str) and base.strip() else "恢复的知识库"
    value = value[:100]
    if value not in existing:
        return value
    number = 1
    while True:
        suffix = "（恢复）" if number == 1 else f"（恢复 {number}）"
        candidate = value[: max(0, 100 - len(suffix))] + suffix
        if candidate not in existing:
            return candidate
        number += 1


def _normalize_plan(
    plan: Any, manifest: dict, current: dict, errors: list[str]
) -> dict | None:
    if not isinstance(plan, dict):
        _add(errors, "恢复计划格式无效。")
        return None
    mode = plan.get("mode")
    libraries = {
        entry.get("kb_id"): entry
        for entry in manifest.get("libraries", [])
        if isinstance(entry, dict)
    }
    if mode == "full":
        if manifest.get("scope") != "full":
            _add(errors, "单库备份不能用于整库恢复。")
            return None
        return {"mode": "full"}
    if mode == "library":
        if manifest.get("scope") not in ("full", "library"):
            _add(errors, "该备份不能用于单库恢复。")
            return None
        kb_id = plan.get("kb_id")
        if not isinstance(kb_id, str) or kb_id not in libraries:
            _add(errors, "请选择备份中的知识库。")
            return None
        conflict = plan.get("conflict", "new")
        if conflict not in ("overwrite", "new"):
            _add(errors, "单库恢复的冲突处理方式无效。")
            return None
        current_by_id = current.get("by_id", {})
        current_names = current.get("names", set())
        if conflict == "overwrite" and kb_id not in current_by_id:
            _add(errors, "当前不存在同 ID 的知识库，无法覆盖；请选择导入为新库。")
            return None
        if conflict == "overwrite":
            target_name = current_by_id[kb_id].get("kb_name") or libraries[kb_id].get("kb_name")
        else:
            target_name = _unique_kb_name(libraries[kb_id].get("kb_name"), current_names)
        return {
            "mode": "library",
            "kb_id": kb_id,
            "conflict": conflict,
            "source_kb_id": kb_id,
            "target_kb_id": kb_id if conflict == "overwrite" else None,
            "target_kb_name": target_name,
        }
    _add(errors, "恢复计划无效。")
    return None


def _backup_summary(path: Path, manifest: dict) -> dict:
    return {
        "name": path.name,
        "path": str(path),
        "size": path.stat().st_size if path.is_file() else 0,
        "format": manifest.get("format"),
        "format_version": manifest.get("format_version"),
        "scope": manifest.get("scope"),
        "created_at": manifest.get("created_at"),
        "automatic": bool(manifest.get("automatic")),
        "feedback": bool(manifest.get("feedback")),
        "libraries": manifest.get("libraries", []),
    }


def _insert_row(connection: sqlite3.Connection, table: str, row: dict) -> None:
    columns = [
        item[1]
        for item in connection.execute(f"PRAGMA table_info({table})").fetchall()
        if item[1] != "id"
    ]
    present = [column for column in columns if column in row]
    extra = set(row) - set(columns) - {"id"}
    if extra:
        raise BackupError("备份数据库结构与当前版本不兼容。")
    if not present:
        raise BackupError("备份数据库缺少必要字段。")
    placeholders = ",".join("?" for _ in present)
    quoted = ",".join(f'"{column}"' for column in present)
    connection.execute(
        f"INSERT INTO {table} ({quoted}) VALUES ({placeholders})",
        [row[column] for column in present],
    )


class RestoreTransaction:
    """Apply and roll back the directory swap for one restore operation."""

    def __init__(
        self,
        *,
        workdir: Path,
        libraries_root: Path,
        feedback_path: Path,
        target_libraries: Path,
        target_feedback: Path | None,
        mode: str,
        strict_kb_ids: set[str],
        report: dict,
    ) -> None:
        self.workdir = workdir
        self.libraries_root = libraries_root
        self.feedback_path = feedback_path
        self.target_libraries = target_libraries
        self.target_feedback = target_feedback
        self.mode = mode
        self.strict_kb_ids = set(strict_kb_ids)
        self.report = report
        self.previous = workdir / "previous"
        self.moved_libraries = False
        self.applied_libraries = False
        self.moved_feedback = False
        self.applied_feedback = False
        self.applied = False

    def apply(self) -> None:
        if self.applied:
            return
        self.previous.mkdir(parents=True, exist_ok=True)
        current = self.libraries_root
        if current.is_symlink():
            raise BackupError("当前知识库目录不是普通目录，无法安全恢复。")
        if not self.target_libraries.is_dir():
            raise BackupError("恢复目标数据不完整。")
        try:
            if current.exists():
                os.replace(current, self.previous / "libraries")
                self.moved_libraries = True
            os.replace(self.target_libraries, current)
            self.applied_libraries = True
            if self.mode == "full":
                current_feedback = self.feedback_path
                previous_feedback = self.previous / "feedback.sqlite3"
                if current_feedback.exists():
                    os.replace(current_feedback, previous_feedback)
                    self.moved_feedback = True
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = Path(str(current_feedback) + suffix)
                    if sidecar.exists():
                        os.replace(sidecar, Path(str(previous_feedback) + suffix))
                        self.moved_feedback = True
                if self.target_feedback is not None:
                    if not self.target_feedback.is_file():
                        raise BackupError("备份中的反馈数据缺失。")
                    os.replace(self.target_feedback, current_feedback)
                    self.applied_feedback = True
        except OSError as exc:
            raise BackupError("替换知识库数据目录失败，请检查存储空间或权限。") from exc
        self.applied = True

    def rollback(self) -> None:
        errors: list[str] = []
        current = self.libraries_root
        try:
            if self.applied_libraries and current.exists():
                failed = self.workdir / "failed-libraries"
                if failed.exists():
                    shutil.rmtree(failed)
                os.replace(current, failed)
            if self.moved_libraries:
                previous = self.previous / "libraries"
                if previous.exists():
                    os.replace(previous, current)
                else:
                    errors.append("找不到恢复前的知识库目录。")
        except OSError:
            errors.append("恢复前的知识库目录未能还原。")
        if self.mode == "full":
            current_feedback = self.feedback_path
            previous_feedback = self.previous / "feedback.sqlite3"
            try:
                if self.applied_feedback and current_feedback.exists():
                    failed_feedback = self.workdir / "failed-feedback.sqlite3"
                    if failed_feedback.exists():
                        failed_feedback.unlink()
                    os.replace(current_feedback, failed_feedback)
                if self.moved_feedback:
                    if previous_feedback.exists():
                        os.replace(previous_feedback, current_feedback)
                    for suffix in ("-wal", "-shm", "-journal"):
                        previous_sidecar = Path(str(previous_feedback) + suffix)
                        if previous_sidecar.exists():
                            os.replace(previous_sidecar, Path(str(current_feedback) + suffix))
            except OSError:
                errors.append("恢复前的反馈数据未能还原。")
        if errors:
            raise BackupError("恢复回滚失败，请重启插件并使用恢复前的安全备份。")
        self._cleanup()

    def commit(self) -> None:
        self.applied = True
        self._cleanup()

    def _cleanup(self) -> None:
        shutil.rmtree(self.workdir, ignore_errors=True)


class BackupManager:
    """Create, inspect, and restore knowledge base backup archives."""

    def __init__(
        self,
        root: Path,
        *,
        activity_check=None,
        model_probe=None,
    ) -> None:
        self.root = Path(root).resolve()
        self.libraries = self.root / "libraries"
        self.backups_dir = self.root / "backups"
        self.feedback = self.root / "feedback.sqlite3"
        self.activity_check = activity_check
        self.model_probe = model_probe
        self.manager = None
        self._lock = asyncio.Lock()
        self._upload_locks: dict[str, asyncio.Lock] = {}
        self._upload_start_lock = asyncio.Lock()
        self._validating_uploads: set[str] = set()
        self._download_key_value: bytes | None = None
        self._download_key_lock = threading.Lock()
        self.backups_dir.mkdir(parents=True, exist_ok=True)

    def bind(self, manager) -> None:
        self.manager = manager

    def exclusive(self):
        return self._lock

    async def _ensure_not_busy(self) -> None:
        if self.activity_check is None:
            return
        try:
            reason = await self.activity_check()
        except Exception as exc:
            raise BackupBusyError("无法确认后台任务状态，请稍后重试。") from exc
        if reason:
            raise BackupBusyError(reason)

    def _create_files(self, scope: str, kb_id: str | None, automatic: bool) -> dict:
        if scope not in ("full", "library"):
            raise BackupError("备份范围无效。")
        if not self.libraries.is_dir() or not (self.libraries / "kb.db").is_file():
            raise BackupError("知识库数据目录尚未就绪。")
        if scope == "full":
            source_size = _tree_size(self.libraries)
            if self.feedback.is_file():
                source_size += self.feedback.stat().st_size
        else:
            if not isinstance(kb_id, str) or not kb_id:
                raise BackupError("请选择要备份的知识库。")
            if not _safe_component(kb_id):
                raise BackupError("知识库 ID 无效。")
            library_dir = self.libraries / kb_id
            if not library_dir.is_dir():
                raise BackupError("要备份的知识库不存在。")
            source_size = _tree_size(library_dir) + (self.libraries / "kb.db").stat().st_size
        _ensure_free_space(self.backups_dir, source_size * 2 + 16 * 1024 * 1024, "创建备份")
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        staging = self.backups_dir / f".staging-{uuid.uuid4().hex}"
        staging.mkdir(parents=True, exist_ok=False)
        temporary = None
        try:
            staging_libraries = staging / "libraries"
            if scope == "full":
                _copy_tree_with_snapshots(
                    self.libraries, staging_libraries, _is_known_library_db
                )
                if self.feedback.is_file():
                    _snapshot_sqlite(self.feedback, staging / "feedback.sqlite3")
            else:
                staging_libraries.mkdir(parents=True)
                _snapshot_sqlite(self.libraries / "kb.db", staging_libraries / "kb.db")
                _filter_kb_db(staging_libraries / "kb.db", kb_id)
                _copy_tree_with_snapshots(
                    library_dir,
                    staging_libraries / kb_id,
                    lambda relative: relative == Path("doc.db"),
                )

            entries = _collect_library_entries(staging_libraries)
            errors: list[str] = []
            warnings: list[str] = []
            _validate_libraries(staging_libraries, entries, errors, warnings)
            if errors:
                raise BackupError("无法生成一致的备份：" + "；".join(errors[:3]))
            files = _collect_manifest_files(staging)
            if not any(item["path"] == "libraries/kb.db" for item in files):
                raise BackupError("备份中缺少知识库元数据。")
            manifest = {
                "format": BACKUP_FORMAT,
                "format_version": BACKUP_VERSION,
                "scope": scope,
                "created_at": _now_iso(),
                "automatic": bool(automatic),
                "feedback": (staging / "feedback.sqlite3").is_file(),
                "libraries": entries,
                "files": files,
            }
            if scope == "library":
                manifest["kb_id"] = kb_id
                manifest["kb_name"] = entries[0]["kb_name"] if entries else ""
            name = _backup_name(scope, automatic)
            final = self.backups_dir / name
            temporary = self.backups_dir / f".tmp-{uuid.uuid4().hex}.zip"
            _write_backup_zip(staging, manifest, temporary, final)
            return {
                "name": name,
                "path": str(final),
                "size": final.stat().st_size,
                "scope": scope,
                "created_at": manifest["created_at"],
                "automatic": manifest["automatic"],
                "feedback": manifest["feedback"],
                "libraries": entries,
                "files": len(files),
            }
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            shutil.rmtree(staging, ignore_errors=True)

    async def create(self, scope: str, kb_id: str | None = None) -> dict:
        async with self._lock:
            await self._ensure_not_busy()
            if self.manager is None:
                raise BackupBusyError("知识库服务尚未就绪。")
            try:
                async with self.manager.kb_db.pause_writes():
                    return await asyncio.to_thread(
                        self._create_files, scope, kb_id, False
                    )
            except WriteInProgressError as exc:
                raise BackupBusyError(str(exc)) from exc

    async def create_safety_locked(self) -> dict:
        return await asyncio.to_thread(self._create_files, "full", None, True)

    def download_path(self, name: str) -> Path:
        if (
            not isinstance(name, str)
            or not _safe_component(name)
            or name.startswith(".")
            or not name.lower().endswith(".zip")
        ):
            raise BackupError("备份文件名无效。")
        path = self.backups_dir / name
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise BackupError("备份文件不存在。") from exc
        if (
            path.is_symlink()
            or resolved.parent != self.backups_dir.resolve()
            or not resolved.is_file()
        ):
            raise BackupError("备份文件不存在。")
        return resolved

    def _listing_sync(self) -> list[dict]:
        items: list[dict] = []
        if not self.backups_dir.is_dir():
            return items
        for path in self.backups_dir.iterdir():
            if (
                path.name.startswith(".")
                or path.suffix.lower() != ".zip"
                or path.is_symlink()
                or not path.is_file()
            ):
                continue
            try:
                stat_result = path.stat()
                item = {
                    "name": path.name,
                    "path": str(path),
                    "size": stat_result.st_size,
                    "modified_at": _iso_mtime(stat_result.st_mtime),
                    "valid": True,
                    "scope": None,
                    "created_at": None,
                    "automatic": False,
                    "feedback": False,
                    "libraries": [],
                }
                manifest = _read_manifest_from_zip(path)
                item.update(
                    {
                        "scope": manifest.get("scope"),
                        "created_at": manifest.get("created_at"),
                        "automatic": bool(manifest.get("automatic")),
                        "feedback": bool(manifest.get("feedback")),
                        "libraries": manifest.get("libraries", []),
                    }
                )
            except Exception:
                item = {
                    "name": path.name,
                    "path": str(path),
                    "size": path.stat().st_size if path.is_file() else 0,
                    "modified_at": _iso_mtime(path.stat().st_mtime)
                    if path.is_file()
                    else None,
                    "valid": False,
                    "error": "备份清单无法读取。",
                    "scope": None,
                    "created_at": None,
                    "automatic": False,
                    "feedback": False,
                    "libraries": [],
                }
            items.append(item)
        items.sort(key=lambda item: item["name"], reverse=True)
        return items

    async def listing(self) -> list[dict]:
        await asyncio.to_thread(_cleanup_expired_uploads, self.backups_dir)
        return await asyncio.to_thread(self._listing_sync)

    async def delete(self, name: str) -> dict:
        async with self._lock:
            path = self.download_path(name)
            try:
                path.unlink()
            except FileNotFoundError as exc:
                raise BackupError("备份文件不存在。") from exc
            except OSError as exc:
                raise BackupError("删除备份文件失败，请检查权限。") from exc
            return {"name": name, "deleted": True}

    def _upload_lock(self, upload_id: str) -> asyncio.Lock:
        lock = self._upload_locks.get(upload_id)
        if lock is None:
            lock = asyncio.Lock()
            self._upload_locks[upload_id] = lock
        return lock

    def _normalize_upload_state(
        self, upload_id: str, meta: dict, session_dir: Path
    ) -> None:
        if meta.get("state") != "validating" or upload_id in self._validating_uploads:
            return
        meta["state"] = "uploading"
        meta["last_error"] = "上次校验被中断，请重试完成上传。"
        now = time.time()
        meta["updated_at"] = now
        meta["expires_at"] = now + UPLOAD_TTL_SECONDS
        _write_upload_meta(session_dir, meta)

    def _load_upload_meta_checked(
        self, upload_id: str, session_dir: Path
    ) -> dict:
        meta = _read_upload_meta(session_dir)
        if meta is None:
            raise BackupNotFoundError("上传会话不存在或已过期。")
        self._normalize_upload_state(upload_id, meta, session_dir)
        if meta.get("state") != "validating" and _upload_expired(meta):
            shutil.rmtree(session_dir, ignore_errors=True)
            raise BackupNotFoundError("上传会话不存在或已过期。")
        return meta

    async def start_upload(
        self, name: Any, size: Any, fingerprint: Any
    ) -> dict:
        display_name = _upload_display_name(name)
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise BackupError("上传文件大小无效。")
        if not isinstance(fingerprint, str) or not fingerprint.strip():
            raise BackupError("上传文件标识无效。")
        if len(fingerprint) > MAX_UPLOAD_FINGERPRINT_CHARS:
            raise BackupError("上传文件标识过长。")
        async with self._upload_start_lock:
            await asyncio.to_thread(_cleanup_expired_uploads, self.backups_dir)
            existing = await asyncio.to_thread(
                _find_reusable_upload,
                self.backups_dir,
                display_name,
                size,
                fingerprint,
            )
            if existing is not None:
                session_dir, meta = existing
                now = time.time()
                meta["updated_at"] = now
                meta["expires_at"] = now + UPLOAD_TTL_SECONDS
                await asyncio.to_thread(_write_upload_meta, session_dir, meta)
                info = await asyncio.to_thread(
                    _upload_session_info, meta, session_dir
                )
                return {**info, "reused": True}
            await asyncio.to_thread(
                _ensure_free_space, self.backups_dir, size, "保存上传的备份"
            )
            upload_id = uuid.uuid4().hex
            session_dir = self.backups_dir / ".uploads" / upload_id
            total_chunks = (size + UPLOAD_CHUNK_BYTES - 1) // UPLOAD_CHUNK_BYTES
            now = time.time()
            meta = {
                "id": upload_id,
                "name": display_name,
                "size": size,
                "fingerprint": fingerprint,
                "chunk_size": UPLOAD_CHUNK_BYTES,
                "total_chunks": total_chunks,
                "created_at": now,
                "updated_at": now,
                "expires_at": now + UPLOAD_TTL_SECONDS,
                "state": "uploading",
                "last_error": None,
            }

            def create() -> None:
                session_dir.parent.mkdir(parents=True, exist_ok=True)
                session_dir.mkdir(parents=True, exist_ok=False)
                try:
                    with open(session_dir / "data.part", "wb") as handle:
                        handle.flush()
                        os.fsync(handle.fileno())
                    _ensure_upload_bitset(session_dir / "chunks.bin", total_chunks)
                    _write_upload_meta(session_dir, meta)
                except BaseException:
                    shutil.rmtree(session_dir, ignore_errors=True)
                    raise

            try:
                await asyncio.to_thread(create)
            except OSError as exc:
                raise BackupError("创建上传会话失败，请检查存储空间或权限。") from exc
            info = await asyncio.to_thread(_upload_session_info, meta, session_dir)
            return {**info, "reused": False}

    async def upload_status(self, upload_id: str) -> dict:
        session_dir = _upload_session_dir(self.backups_dir, upload_id)
        lock = self._upload_lock(upload_id)
        async with lock:
            meta = await asyncio.to_thread(
                self._load_upload_meta_checked, upload_id, session_dir
            )
            return await asyncio.to_thread(_upload_session_info, meta, session_dir)

    async def write_upload_chunk(
        self,
        upload_id: str,
        index: int,
        stream,
        content_length: Any = None,
    ) -> dict:
        session_dir = _upload_session_dir(self.backups_dir, upload_id)
        lock = self._upload_lock(upload_id)
        async with lock:
            meta = await asyncio.to_thread(
                self._load_upload_meta_checked, upload_id, session_dir
            )
            if meta.get("state") != "uploading":
                raise BackupBusyError("上传会话正在校验，请稍候。")
            try:
                size = int(meta["size"])
                chunk_size = int(meta["chunk_size"])
                total_chunks = int(meta["total_chunks"])
            except (KeyError, TypeError, ValueError) as exc:
                raise BackupError("上传会话信息损坏，请取消后重新上传。") from exc
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or index < 0
                or index >= total_chunks
            ):
                raise BackupError("分块序号超出范围。")
            offset = index * chunk_size
            expected = min(chunk_size, size - offset)
            if content_length is not None:
                try:
                    length = int(content_length)
                except (TypeError, ValueError) as exc:
                    raise BackupError("无效的 Content-Length。") from exc
                if length < 0:
                    raise BackupError("无效的 Content-Length。")
                if length != expected:
                    raise BackupError(
                        f"分块大小不正确：期望 {expected} 字节，实际 {length} 字节。"
                    )
            part_path = session_dir / "data.part"
            bitset_path = session_dir / "chunks.bin"
            if not part_path.is_file() or part_path.is_symlink():
                raise BackupError("上传会话数据缺失，请取消后重新上传。")
            already = await asyncio.to_thread(
                _upload_bit_is_set, bitset_path, index, total_chunks
            )
            if already:
                received = 0
                try:
                    async for block in stream:
                        if not block:
                            continue
                        received += len(block)
                        if received > expected:
                            raise BackupError(
                                f"分块大小不正确：期望 {expected} 字节。"
                            )
                except ClientDisconnect as exc:
                    raise BackupError("上传连接已中断，请重试该分块。") from exc
                if received != expected:
                    raise BackupError(
                        f"分块大小不正确：期望 {expected} 字节，实际 {received} 字节。"
                    )
                return await asyncio.to_thread(
                    _upload_session_info, meta, session_dir
                )
            await asyncio.to_thread(
                _ensure_free_space, self.backups_dir, expected, "写入上传分块"
            )
            written = 0
            try:
                with open(part_path, "r+b") as handle:
                    handle.seek(offset)
                    async for block in stream:
                        if not block:
                            continue
                        if written + len(block) > expected:
                            raise BackupError(
                                f"分块大小不正确：期望 {expected} 字节。"
                            )
                        await asyncio.to_thread(handle.write, block)
                        written += len(block)
                    if written != expected:
                        raise BackupError(
                            f"分块大小不正确：期望 {expected} 字节，实际 {written} 字节。"
                        )
                    await asyncio.to_thread(handle.flush)
                    await asyncio.to_thread(os.fsync, handle.fileno())
            except ClientDisconnect as exc:
                raise BackupError("上传连接已中断，请重试该分块。") from exc
            except OSError as exc:
                raise BackupError("保存上传分块失败，请检查存储空间或权限。") from exc
            await asyncio.to_thread(_set_upload_bit, bitset_path, index, total_chunks)
            now = time.time()
            meta["updated_at"] = now
            meta["expires_at"] = now + UPLOAD_TTL_SECONDS
            meta["last_error"] = None
            try:
                await asyncio.to_thread(_write_upload_meta, session_dir, meta)
            except OSError as exc:
                raise BackupError("更新上传会话失败，请检查存储空间或权限。") from exc
            return await asyncio.to_thread(_upload_session_info, meta, session_dir)

    async def _reset_upload_after_failure(
        self, upload_id: str, session_dir: Path, message: str
    ) -> None:
        lock = self._upload_lock(upload_id)
        async with lock:
            meta = _read_upload_meta(session_dir)
            if meta is None:
                return
            meta["state"] = "uploading"
            meta["last_error"] = message[:1000]
            now = time.time()
            meta["updated_at"] = now
            meta["expires_at"] = now + UPLOAD_TTL_SECONDS
            try:
                _write_upload_meta(session_dir, meta)
            except OSError:
                pass

    async def complete_upload(self, upload_id: str) -> dict:
        session_dir = _upload_session_dir(self.backups_dir, upload_id)
        lock = self._upload_lock(upload_id)
        async with self._lock:
            await self._ensure_not_busy()
            async with lock:
                meta = await asyncio.to_thread(
                    self._load_upload_meta_checked, upload_id, session_dir
                )
                if meta.get("state") != "uploading":
                    raise BackupBusyError("上传会话正在校验，请稍候。")
                try:
                    size = int(meta["size"])
                    chunk_size = int(meta["chunk_size"])
                    total_chunks = int(meta["total_chunks"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise BackupError("上传会话信息损坏，请取消后重新上传。") from exc
                part_path = session_dir / "data.part"
                if not part_path.is_file() or part_path.is_symlink():
                    raise BackupError("上传会话数据缺失，请取消后重新上传。")
                received, next_missing, _ = await asyncio.to_thread(
                    _scan_upload_bitset,
                    session_dir / "chunks.bin",
                    total_chunks,
                    chunk_size,
                    size,
                )
                if received != total_chunks or next_missing != total_chunks:
                    raise BackupError(
                        f"还有 {total_chunks - received} 个分块未上传完成，"
                        f"请从第 {next_missing + 1} 个分块继续上传。"
                    )
                try:
                    part_size = part_path.stat().st_size
                except OSError as exc:
                    raise BackupError("上传会话数据无法读取，请取消后重新上传。") from exc
                if part_size != size:
                    raise BackupError("上传文件大小与声明不一致，请重新上传缺失分块。")
                meta["state"] = "validating"
                meta["last_error"] = None
                now = time.time()
                meta["updated_at"] = now
                meta["expires_at"] = now + UPLOAD_TTL_SECONDS
                await asyncio.to_thread(_write_upload_meta, session_dir, meta)
                self._validating_uploads.add(upload_id)
            finalized = False
            try:
                try:
                    report, _manifest, _ = await asyncio.to_thread(
                        self._inspect_archive, part_path, None, None, fast=True
                    )
                except BaseException as exc:
                    await self._reset_upload_after_failure(
                        upload_id, session_dir, f"校验失败：{exc}"
                    )
                    raise
                if not report.get("valid"):
                    message = "备份预检未通过：" + "；".join(
                        report.get("errors", [])[:3]
                    )
                    await self._reset_upload_after_failure(
                        upload_id, session_dir, message
                    )
                    raise BackupError(message)
                async with lock:
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                    final_name = (
                        f"knowledge-base-import-{stamp}-{uuid.uuid4().hex}.zip"
                    )
                    final_path = self.backups_dir / final_name
                    try:
                        await asyncio.to_thread(os.replace, part_path, final_path)
                    except OSError as exc:
                        await self._reset_upload_after_failure(
                            upload_id,
                            session_dir,
                            "保存上传的备份文件失败，请检查存储空间或权限。",
                        )
                        raise BackupError(
                            "保存上传的备份文件失败，请检查存储空间或权限。"
                        ) from exc
                    report["backup"]["name"] = final_name
                    report["backup"]["path"] = str(final_path)
                    report["backup"]["size"] = final_path.stat().st_size
                    report["uploaded"] = True
                    finalized = True
            finally:
                self._validating_uploads.discard(upload_id)
                if finalized:
                    await asyncio.to_thread(
                        shutil.rmtree, session_dir, True
                    )
                    self._upload_locks.pop(upload_id, None)
            return report

    async def abort_upload(self, upload_id: str) -> dict:
        session_dir = _upload_session_dir(self.backups_dir, upload_id)
        lock = self._upload_lock(upload_id)
        async with lock:
            meta = await asyncio.to_thread(
                self._load_upload_meta_checked, upload_id, session_dir
            )
            if meta.get("state") == "validating":
                raise BackupBusyError("上传会话正在校验，请稍候。")
            try:
                await asyncio.to_thread(shutil.rmtree, session_dir, True)
            except OSError as exc:
                raise BackupError("删除上传会话失败，请检查权限。") from exc
            self._upload_locks.pop(upload_id, None)
        return {"id": upload_id, "deleted": True}

    def _download_key(self) -> bytes:
        with self._download_key_lock:
            if self._download_key_value is not None:
                return self._download_key_value
            path = self.backups_dir / ".download-key"
            if path.is_symlink():
                raise BackupError("下载签名密钥文件无效。")
            key: bytes | None = None
            try:
                raw = path.read_text(encoding="utf-8").strip()
                candidate = bytes.fromhex(raw)
                if len(candidate) >= 32:
                    key = candidate
            except FileNotFoundError:
                key = None
            except ValueError:
                key = None
            except OSError as exc:
                raise BackupError("无法读取下载签名密钥。") from exc
            if key is None:
                key = secrets.token_bytes(32)
                try:
                    _write_private_text(path, key.hex())
                except OSError as exc:
                    raise BackupError("无法保存下载签名密钥。") from exc
            self._download_key_value = key
            return key

    def _create_download_ticket_sync(
        self, name: str, ttl_seconds: Any = None
    ) -> dict:
        path = self.download_path(name)
        if ttl_seconds is None:
            ttl = DOWNLOAD_TICKET_TTL_SECONDS
        else:
            if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int):
                raise BackupError("签名下载有效期无效。")
            ttl = ttl_seconds
        if ttl < 1 or ttl > MAX_DOWNLOAD_TICKET_TTL_SECONDS:
            raise BackupError("签名下载有效期无效。")
        try:
            stat_result = path.stat()
        except OSError as exc:
            raise BackupError("备份文件不存在。") from exc
        exp = int(time.time()) + ttl
        signature = _download_signature(
            self._download_key(),
            path.name,
            stat_result.st_size,
            stat_result.st_mtime_ns,
            exp,
        )
        return {
            "name": path.name,
            "path": (
                f"/backups/{quote(path.name, safe='')}/download-signed"
                f"?exp={exp}&sig={signature}"
            ),
            "exp": exp,
            "expires_at": _iso_mtime(exp),
            "ttl_seconds": ttl,
            "size": stat_result.st_size,
        }

    async def create_download_ticket(
        self, name: str, ttl_seconds: Any = None
    ) -> dict:
        return await asyncio.to_thread(
            self._create_download_ticket_sync, name, ttl_seconds
        )

    def verify_download_ticket(self, name: str, exp: Any, sig: Any) -> Path:
        path = self.download_path(name)
        if not isinstance(sig, str) or not sig:
            raise BackupError("签名下载链接无效。")
        try:
            exp_value = int(exp)
        except (TypeError, ValueError) as exc:
            raise BackupError("签名下载链接无效。") from exc
        now = int(time.time())
        if exp_value <= now:
            raise BackupError("签名下载链接已过期，请重新生成。")
        if exp_value > now + MAX_DOWNLOAD_TICKET_TTL_SECONDS + 300:
            raise BackupError("签名下载有效期无效。")
        try:
            stat_result = path.stat()
        except OSError as exc:
            raise BackupError("备份文件不存在。") from exc
        expected = _download_signature(
            self._download_key(),
            path.name,
            stat_result.st_size,
            stat_result.st_mtime_ns,
            exp_value,
        )
        if not hmac.compare_digest(expected, sig):
            raise BackupError("签名下载链接无效。")
        return path

    async def accept_upload(self, upload) -> dict:
        async with self._lock:
            self.backups_dir.mkdir(parents=True, exist_ok=True)
            try:
                length = int(getattr(upload, "content_length", 0) or 0)
            except (TypeError, ValueError):
                length = 0
            _ensure_free_space(self.backups_dir, max(length, 0), "保存上传的备份")
            temporary = self.backups_dir / f".upload-{uuid.uuid4().hex}.zip"
            try:
                try:
                    await upload.save(temporary)
                except ValueError as exc:
                    raise BackupError("备份文件无法保存。") from exc
                except OSError as exc:
                    raise BackupError("保存上传的备份文件失败，请检查存储空间或权限。") from exc
                report, _manifest, _ = await asyncio.to_thread(
                    self._inspect_archive, temporary, None, None, fast=True
                )
                if not report.get("valid"):
                    raise BackupError(
                        "备份预检未通过：" + "；".join(report.get("errors", [])[:3])
                    )
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                final_name = (
                    f"knowledge-base-import-{stamp}-{uuid.uuid4().hex}.zip"
                )
                final_path = self.backups_dir / final_name
                os.replace(temporary, final_path)
                report["backup"]["name"] = final_name
                report["backup"]["path"] = str(final_path)
                report["backup"]["size"] = final_path.stat().st_size
                report["uploaded"] = True
                return report
            finally:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def _current_kb_info(self) -> dict:
        if not (self.libraries / "kb.db").is_file():
            return {"by_id": {}, "names": set()}
        try:
            kbs = _read_kb_rows(self.libraries)
        except BackupError:
            return {"by_id": {}, "names": set()}
        return {
            "by_id": {
                kb["kb_id"]: kb for kb in kbs if isinstance(kb.get("kb_id"), str)
            },
            "names": {
                kb["kb_name"] for kb in kbs if isinstance(kb.get("kb_name"), str)
            },
        }

    def _inspect_archive(
        self,
        archive_path: Path,
        plan: Any,
        workdir: Path | None,
        *,
        fast: bool = False,
    ) -> tuple[dict, dict | None, Path | None]:
        report = {
            "valid": False,
            "fast": bool(fast),
            "errors": [],
            "warnings": [],
            "backup": {},
            "plan": None,
        }
        errors = report["errors"]
        warnings = report["warnings"]
        manifest = None
        created_workdir = workdir is None
        if created_workdir:
            workdir = self.backups_dir / f".preflight-{uuid.uuid4().hex}"
        try:
            workdir.mkdir(parents=True, exist_ok=True)
            archive_path = Path(archive_path)
            if archive_path.is_symlink() or not archive_path.is_file():
                raise BackupError("备份文件不存在。")
            manifest = _read_manifest_from_zip(archive_path)
            report["backup"] = _backup_summary(archive_path, manifest)
            _validate_manifest(manifest, errors)
            if errors:
                return report, manifest, None
            with zipfile.ZipFile(archive_path) as archive:
                infos = archive.infolist()
                file_entries = _validate_zip_entries(infos, errors)
                if errors:
                    return report, manifest, None
                manifest_paths = {
                    item["path"].casefold() for item in manifest["files"]
                }
                zip_paths = {
                    key for key in file_entries if key != "manifest.json"
                }
                if "manifest.json" not in file_entries:
                    _add(errors, "备份缺少 manifest.json。")
                if manifest_paths != zip_paths:
                    _add(errors, "备份文件清单与 ZIP 内容不一致。")
                if errors:
                    return report, manifest, None
                extracted_root = workdir / "source"
                if fast:
                    _prepare_fast_library_dirs(extracted_root, manifest)
                    required = sum(
                        int(item["size"])
                        for item in manifest["files"]
                        if _fast_extract_path(item["path"])
                    )
                    _ensure_free_space(extracted_root, required, "校验备份")
                    _extract_backup_zip_fast(
                        archive, manifest, extracted_root, file_entries, errors
                    )
                    if errors:
                        return report, manifest, None
                else:
                    required = sum(int(item["size"]) for item in manifest["files"])
                    _ensure_free_space(extracted_root, required, "校验备份")
                    extracted_root.mkdir(parents=True, exist_ok=False)
                    _extract_backup_zip(
                        archive, manifest, extracted_root, file_entries, errors
                    )
                    if errors:
                        return report, manifest, None
            if fast:
                manifest_files = {
                    item["path"].casefold(): item for item in manifest["files"]
                }
                _validate_libraries(
                    extracted_root / "libraries",
                    manifest["libraries"],
                    errors,
                    warnings,
                    model_probe=self.model_probe,
                    deep=False,
                    manifest_files=manifest_files,
                )
                _validate_feedback(extracted_root, manifest, errors)
                warnings.append(
                    "上传完成仅执行快速校验：索引内容与媒体文件深度校验将在恢复预检时进行。"
                )
            else:
                _validate_libraries(
                    extracted_root / "libraries",
                    manifest["libraries"],
                    errors,
                    warnings,
                    model_probe=self.model_probe,
                )
                _validate_feedback(extracted_root, manifest, errors)
            if plan is not None:
                report["plan"] = _normalize_plan(
                    plan, manifest, self._current_kb_info(), errors
                )
            report["valid"] = not errors
            return report, manifest, (None if created_workdir else extracted_root)
        except BackupError as exc:
            _add(errors, str(exc))
        except (OSError, sqlite3.Error, zipfile.BadZipFile, json.JSONDecodeError, RecursionError):
            _add(errors, "无法读取备份文件。")
        except Exception as exc:
            logger.warning(f"读取备份失败：{type(exc).__name__}")
            _add(errors, "无法读取备份文件。")
        finally:
            if created_workdir:
                shutil.rmtree(workdir, ignore_errors=True)
        report["valid"] = False
        return report, manifest, None

    async def preflight_locked(self, name: str, plan: Any) -> dict:
        path = self.download_path(name)
        report, _, _ = await asyncio.to_thread(self._inspect_archive, path, plan, None)
        return report

    async def preflight(self, name: str, plan: Any) -> dict:
        async with self._lock:
            return await self.preflight_locked(name, plan)

    def _build_library_target(
        self,
        extracted_root: Path,
        manifest: dict,
        plan: dict,
        workdir: Path,
    ) -> tuple[Path, str, str]:
        source_libraries = extracted_root / "libraries"
        source_kb_id = plan["kb_id"]
        source_entry = next(
            (
                entry
                for entry in manifest["libraries"]
                if entry.get("kb_id") == source_kb_id
            ),
            None,
        )
        if source_entry is None:
            raise BackupError("备份中找不到所选知识库。")
        source_kbs = _read_kb_rows(source_libraries)
        source_kb = next(
            (kb for kb in source_kbs if kb.get("kb_id") == source_kb_id), None
        )
        if source_kb is None:
            raise BackupError("备份中找不到所选知识库。")
        source_docs, source_media = _read_kb_children(source_libraries, source_kb_id)
        source_library = source_libraries / source_kb_id
        if not source_library.is_dir():
            raise BackupError("备份中缺少所选知识库的数据目录。")

        target_libraries = workdir / "target" / "libraries"
        if target_libraries.exists():
            shutil.rmtree(target_libraries)
        if not self.libraries.is_dir() or not (self.libraries / "kb.db").is_file():
            raise BackupError("当前知识库元数据缺失，无法合并单库恢复。")
        source_size = _tree_size(source_library)
        media_size = 0
        for row in source_media:
            media_path = _locate_media_file(source_library, row)
            if media_path is not None:
                try:
                    media_size += media_path.stat().st_size
                except OSError:
                    pass
        _ensure_free_space(
            workdir,
            _tree_size(self.libraries) + source_size + media_size * 2 + 16 * 1024 * 1024,
            "恢复知识库",
        )
        _copy_tree_with_snapshots(
            self.libraries, target_libraries, _is_known_library_db
        )
        current_kbs = _read_kb_rows(target_libraries)
        current_by_id = {kb["kb_id"]: kb for kb in current_kbs}
        current_names = {kb["kb_name"] for kb in current_kbs}
        conflict = plan.get("conflict")
        if conflict == "overwrite":
            if source_kb_id not in current_by_id:
                raise BackupError("当前不存在同 ID 的知识库，无法覆盖。")
            final_id = source_kb_id
            final_name = current_by_id[source_kb_id]["kb_name"]
        elif conflict == "new":
            final_id = str(uuid.uuid4())
            while final_id in current_by_id:
                final_id = str(uuid.uuid4())
            final_name = _unique_kb_name(source_kb.get("kb_name"), current_names)
        else:
            raise BackupError("单库恢复的冲突处理方式无效。")

        other_docs, other_media = _read_other_child_ids(target_libraries, final_id)
        source_doc_rows = [
            row for row in source_docs if row.get("kb_id") == source_kb_id
        ]
        source_media_rows = [
            row for row in source_media if row.get("kb_id") == source_kb_id
        ]
        if conflict == "new":
            doc_map = {}
            for row in source_doc_rows:
                new = str(uuid.uuid4())
                while new in other_docs or new in doc_map.values():
                    new = str(uuid.uuid4())
                doc_map[row["doc_id"]] = new
            media_map = {}
            for row in source_media_rows:
                new = str(uuid.uuid4())
                while new in other_media or new in media_map.values():
                    new = str(uuid.uuid4())
                media_map[row["media_id"]] = new
        else:
            doc_map = {}
            for row in source_doc_rows:
                old = row["doc_id"]
                new = old
                while new in other_docs or new in doc_map.values():
                    new = str(uuid.uuid4())
                doc_map[old] = new
            media_map = {}
            for row in source_media_rows:
                old = row["media_id"]
                new = old
                while new in other_media or new in media_map.values():
                    new = str(uuid.uuid4())
                media_map[old] = new

        target_library = target_libraries / final_id
        if target_library.exists():
            shutil.rmtree(target_library)
        shutil.copytree(source_library, target_library)

        files_root = target_library / "files"
        if files_root.is_dir() and final_id != source_kb_id:
            old_files = files_root / source_kb_id
            if old_files.is_dir():
                new_files = files_root / final_id
                if new_files.exists():
                    shutil.rmtree(new_files)
                os.replace(old_files, new_files)

        media_files: dict[str, Path] = {}
        for row in source_media_rows:
            path = _locate_media_file(target_library, row)
            if path is None:
                raise BackupError("备份中的媒体文件缺失。")
            media_files[row["media_id"]] = path
        media_temp = workdir / "media-temp"
        if media_temp.exists():
            shutil.rmtree(media_temp)
        media_temp.mkdir(parents=True)
        temp_paths: dict[str, Path] = {}
        for media_id, path in media_files.items():
            destination = media_temp / f"{media_id}{path.suffix}"
            shutil.copy2(path, destination)
            temp_paths[media_id] = destination

        medias_dir = target_library / "medias"
        if medias_dir.exists():
            shutil.rmtree(medias_dir)
        final_media_paths: dict[str, str] = {}
        for row in source_media_rows:
            old_media_id = row["media_id"]
            new_media_id = media_map[old_media_id]
            new_doc_id = doc_map.get(row["doc_id"], row["doc_id"])
            suffix = temp_paths[old_media_id].suffix
            destination = (
                target_library
                / "medias"
                / final_id
                / new_doc_id
                / f"{new_media_id}{suffix}"
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(temp_paths[old_media_id], destination)
            final_media_paths[old_media_id] = str(destination)
        shutil.rmtree(media_temp, ignore_errors=True)

        kb_db = target_libraries / "kb.db"
        connection = sqlite3.connect(str(kb_db))
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("DELETE FROM kb_media WHERE kb_id = ?", (final_id,))
            connection.execute("DELETE FROM kb_documents WHERE kb_id = ?", (final_id,))
            connection.execute("DELETE FROM knowledge_bases WHERE kb_id = ?", (final_id,))
            kb_row = dict(source_kb)
            kb_row["kb_id"] = final_id
            kb_row["kb_name"] = final_name
            _insert_row(connection, "knowledge_bases", kb_row)
            for doc in source_doc_rows:
                row = dict(doc)
                row["kb_id"] = final_id
                row["doc_id"] = doc_map[doc["doc_id"]]
                _insert_row(connection, "kb_documents", row)
            for media in source_media_rows:
                row = dict(media)
                row["kb_id"] = final_id
                row["doc_id"] = doc_map[media["doc_id"]]
                row["media_id"] = media_map[media["media_id"]]
                row["file_path"] = final_media_paths[media["media_id"]]
                _insert_row(connection, "kb_media", row)
            connection.commit()
            if connection.execute(
                "SELECT 1 FROM kb_documents GROUP BY doc_id HAVING COUNT(*) > 1 LIMIT 1"
            ).fetchone():
                raise BackupError("恢复后的文档 ID 存在冲突。")
            if connection.execute(
                "SELECT 1 FROM kb_media GROUP BY media_id HAVING COUNT(*) > 1 LIMIT 1"
            ).fetchone():
                raise BackupError("恢复后的媒体 ID 存在冲突。")
            if connection.execute(
                "SELECT 1 FROM knowledge_bases GROUP BY kb_name HAVING COUNT(*) > 1 LIMIT 1"
            ).fetchone():
                raise BackupError("恢复后的知识库名称存在冲突。")
        except sqlite3.Error as exc:
            raise BackupError("无法写入恢复后的知识库元数据。") from exc
        finally:
            connection.close()

        doc_db = target_library / "doc.db"
        if doc_db.is_file():
            connection = sqlite3.connect(str(doc_db))
            try:
                last_doc_id: str | None = None
                while True:
                    if last_doc_id is None:
                        rows = connection.execute(
                            "SELECT doc_id, metadata FROM documents "
                            "ORDER BY doc_id LIMIT 512"
                        ).fetchall()
                    else:
                        rows = connection.execute(
                            "SELECT doc_id, metadata FROM documents "
                            "WHERE doc_id > ? ORDER BY doc_id LIMIT 512",
                            (last_doc_id,),
                        ).fetchall()
                    if not rows:
                        break
                    last_doc_id = rows[-1][0]
                    for chunk_id, metadata in rows:
                        try:
                            value = json.loads(metadata)
                        except (TypeError, json.JSONDecodeError, RecursionError) as exc:
                            raise BackupError("文档数据库的元数据无法解析。") from exc
                        if not isinstance(value, dict):
                            raise BackupError("文档数据库的元数据无法解析。")
                        value["kb_id"] = final_id
                        old_doc = value.get("kb_doc_id")
                        if old_doc in doc_map:
                            value["kb_doc_id"] = doc_map[old_doc]
                        connection.execute(
                            "UPDATE documents SET metadata = ? WHERE doc_id = ?",
                            (json.dumps(value, ensure_ascii=False), chunk_id),
                        )
                    connection.commit()
            except sqlite3.Error as exc:
                raise BackupError("无法更新恢复后的文档元数据。") from exc
            finally:
                connection.close()

        final_entry = dict(source_entry)
        final_entry["kb_id"] = final_id
        final_entry["kb_name"] = final_name
        final_kbs = _read_kb_rows(target_libraries)
        final_kb = next(
            (kb for kb in final_kbs if kb.get("kb_id") == final_id), None
        )
        if final_kb is None:
            raise BackupError("恢复后的知识库元数据缺失。")
        validation_errors: list[str] = []
        validation_warnings: list[str] = []
        _validate_library(
            target_libraries,
            final_kb,
            final_entry,
            validation_errors,
            validation_warnings,
        )
        if validation_errors:
            raise BackupError(
                "恢复后的知识库校验未通过：" + "；".join(validation_errors[:3])
            )
        return target_libraries, final_id, final_name

    async def prepare_restore_locked(self, name: str, plan: Any) -> RestoreTransaction:
        if not isinstance(plan, dict):
            raise BackupError("缺少恢复计划。")
        path = self.download_path(name)
        workdir = self.backups_dir / f".restore-{uuid.uuid4().hex}"
        workdir.mkdir(parents=True, exist_ok=False)
        try:
            report, manifest, extracted_root = await asyncio.to_thread(
                self._inspect_archive, path, plan, workdir
            )
            if (
                not report.get("valid")
                or manifest is None
                or extracted_root is None
            ):
                raise BackupError(
                    "备份预检未通过：" + "；".join(report.get("errors", [])[:3])
                )
            normalized = report.get("plan")
            if not isinstance(normalized, dict):
                raise BackupError("恢复计划无效。")
            mode = normalized.get("mode")
            if mode == "full":
                target_libraries = extracted_root / "libraries"
                target_feedback = (
                    extracted_root / "feedback.sqlite3"
                    if manifest.get("feedback")
                    else None
                )
                strict_kb_ids = {
                    entry["kb_id"] for entry in manifest.get("libraries", [])
                }
            elif mode == "library":
                target_libraries, final_id, final_name = await asyncio.to_thread(
                    self._build_library_target, extracted_root, manifest, normalized, workdir
                )
                target_feedback = None
                strict_kb_ids = {final_id}
                normalized["target_kb_id"] = final_id
                normalized["target_kb_name"] = final_name
                report["plan"] = normalized
            else:
                raise BackupError("恢复计划无效。")
            return RestoreTransaction(
                workdir=workdir,
                libraries_root=self.libraries,
                feedback_path=self.feedback,
                target_libraries=target_libraries,
                target_feedback=target_feedback,
                mode=mode,
                strict_kb_ids=strict_kb_ids,
                report=report,
            )
        except BaseException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise

    def _rewrite_media_paths_sync(self, strict_kb_ids: set[str]) -> None:
        kb_db = self.libraries / "kb.db"
        if not kb_db.is_file():
            raise BackupError("知识库元数据数据库缺失。")
        connection = sqlite3.connect(str(kb_db))
        connection.row_factory = sqlite3.Row
        try:
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT media_id, kb_id, doc_id, file_path, file_name FROM kb_media"
                )
            ]
            updates: list[tuple[str, str]] = []
            for row in rows:
                kb_id = row.get("kb_id")
                if not isinstance(kb_id, str):
                    continue
                library_dir = self.libraries / kb_id
                path = _locate_media_file(library_dir, row)
                if path is None:
                    if kb_id in strict_kb_ids:
                        raise BackupError("恢复后的媒体文件缺失。")
                    continue
                final = str(path.resolve())
                if row.get("file_path") != final:
                    updates.append((final, row["media_id"]))
            for final, media_id in updates:
                connection.execute(
                    "UPDATE kb_media SET file_path = ? WHERE media_id = ?",
                    (final, media_id),
                )
            connection.commit()
        except sqlite3.Error as exc:
            raise BackupError("恢复后无法更新媒体文件路径。") from exc
        finally:
            connection.close()

    async def rewrite_media_paths(self, strict_kb_ids: set[str]) -> None:
        await asyncio.to_thread(
            self._rewrite_media_paths_sync, set(strict_kb_ids)
        )
