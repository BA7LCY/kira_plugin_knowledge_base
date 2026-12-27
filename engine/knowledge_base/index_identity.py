"""索引身份：只由服务端生成文件名；模型指纹不保存凭据。"""

import hashlib
import json
import re
from functools import wraps
from pathlib import Path


def index_path(folder: Path, version: str) -> Path:
    if version == "legacy":
        return folder / "index.faiss"
    if not isinstance(version, str) or not re.fullmatch("[0-9a-f]{32}", version):
        raise ValueError("无效的索引版本")
    return folder / "versions" / (version + ".faiss")


def _digest(signature) -> str:
    return hashlib.sha256(
        json.dumps(signature, sort_keys=True, default=str).encode()
    ).hexdigest()


def model_identity(ref, provider):
    """Return the model identity, connection identity and legacy v1 fingerprint.

    The model fingerprint excludes the provider reference, API address and API
    key: moving the same upstream model to another connection must not require
    rebuilding vectors.  The connection fingerprint covers the provider
    reference and API address so a connection change can be verified once
    before the existing index is reused.  The legacy fingerprint reproduces
    the old v1 formula and is only used to migrate existing knowledge bases.
    """
    client = getattr(provider, "client", None)
    info = getattr(client, "model", None)
    name = getattr(info, "model_name", None) or ref
    cfg = getattr(info, "model_config", {}) or {}
    dimension = int(provider.get_dim())
    client_type = type(client or provider).__qualname__
    vector_config = {
        k: cfg.get(k)
        for k in ("dimensions", "input_type", "encoding_format", "normalize")
    }
    base_url = getattr(info, "provider_config", {}).get("base_url") if info else None
    legacy = _digest(
        [
            "kb-title-content-v1",
            ref,
            name,
            dimension,
            client_type,
            vector_config,
            base_url,
        ]
    )
    fingerprint = _digest(
        ["kb-model-v2", name, dimension, client_type, vector_config]
    )
    connection = _digest(["kb-connection-v1", ref, base_url])
    return {
        "model": ref,
        "label": str(name),
        "dimension": dimension,
        "fingerprint": fingerprint,
        "connection": connection,
        "legacy": legacy,
    }


def pausable_write(fn):
    """Hold the database write guard so backup can pause all ordinary writes."""
    @wraps(fn)
    async def guarded(owner, *args, **kwargs):
        database = getattr(owner, "kb_db", None)
        if database is None:
            database = owner.manager.kb_db
        async with database.write_guard():
            return await fn(owner, *args, **kwargs)

    return guarded


def serialized_write(fn):
    @wraps(fn)
    async def locked(owner, *args, **kwargs):
        helper = getattr(owner, "kb", None)
        kb_id = (
            helper.kb_id
            if helper is not None
            else (args[0] if args else kwargs["kb_id"])
        )
        async with owner.kb_db.write_guard():
            async with owner.kb_db.index_lock(kb_id):
                if getattr(owner, "_retired", False):
                    raise ValueError("知识库实例已刷新，请重试。")
                return await fn(owner, *args, **kwargs)

    return locked
