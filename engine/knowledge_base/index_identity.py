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


def model_identity(ref, provider):
    client = getattr(provider, "client", None)
    info = getattr(client, "model", None)
    name = getattr(info, "model_name", None) or ref
    cfg = getattr(info, "model_config", {}) or {}
    signature = [
        "kb-title-content-v1",
        ref,
        name,
        int(provider.get_dim()),
        type(client or provider).__qualname__,
        {
            k: cfg.get(k)
            for k in ("dimensions", "input_type", "encoding_format", "normalize")
        },
        getattr(info, "provider_config", {}).get("base_url") if info else None,
    ]
    fingerprint = hashlib.sha256(
        json.dumps(signature, sort_keys=True, default=str).encode()
    ).hexdigest()
    return {
        "model": ref,
        "label": str(name),
        "dimension": int(provider.get_dim()),
        "fingerprint": fingerprint,
    }


def serialized_write(fn):
    @wraps(fn)
    async def locked(owner, *args, **kwargs):
        helper = getattr(owner, "kb", None)
        kb_id = (
            helper.kb_id
            if helper is not None
            else (args[0] if args else kwargs["kb_id"])
        )
        async with owner.kb_db.index_lock(kb_id):
            if getattr(owner, "_retired", False):
                raise ValueError("知识库实例已刷新，请重试。")
            return await fn(owner, *args, **kwargs)

    return locked
