"""每库一份正文和 FTS，多份独立 FAISS 索引。未启用的版本不参与线上写入。"""

import asyncio
import copy
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from collections import defaultdict, deque
from contextlib import closing
from pathlib import Path

import numpy as np
from sqlalchemy import update

from ..engine.db.vec_db.faiss_impl.chunk_edit import ChunkEditor
from ..engine.db.vec_db.faiss_impl.embedding_storage import EmbeddingStorage
from ..engine.db.vec_db.faiss_impl.vec_db import FaissVecDB
from ..engine.concurrency import finish_write
from ..engine.knowledge_base.index_identity import index_path, model_identity, pausable_write
from ..engine.knowledge_base.models import KnowledgeBase
from ..engine.ports import EmbeddingProvider


_CODE_EXTENSIONS = {
    ".py", ".pyw", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".java", ".kt", ".kts", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
    ".cs", ".go", ".rs", ".rb", ".php", ".swift", ".scala", ".sh", ".bash",
    ".zsh", ".ps1", ".bat", ".cmd", ".sql", ".html", ".htm", ".css", ".scss",
    ".sass", ".less", ".vue", ".svelte", ".json", ".yaml", ".yml", ".toml",
    ".xml", ".ini", ".cfg", ".gradle", ".lua", ".r", ".pl", ".m", ".mm",
    ".dart", ".ex", ".exs", ".erl", ".hs", ".clj", ".groovy",
}
_CODE_NAMES = {"dockerfile", "makefile", "cmakelists.txt"}
_CODE_MARKERS = (
    re.compile(r"\bdef\s+[A-Za-z_]\w*\s*\("),
    re.compile(r"\bclass\s+[A-Za-z_]\w*\s*[:(]"),
    re.compile(r"\bfunction\s+[A-Za-z_]\w*\s*\("),
    re.compile(r"^\s*(?:from\s+\S+\s+import\s+|import\s+\S+)", re.MULTILINE),
    re.compile(r"\breturn\b"),
    re.compile(r"\b(?:const|let|var)\s+[A-Za-z_]\w*\s*="),
    re.compile(r"^\s*#include\s*[<\"]", re.MULTILINE),
    re.compile(r"\b(?:public|private|protected)\s+(?:static\s+)?[A-Za-z_]\w*\s+\w+", re.MULTILINE),
    re.compile(r"\b(?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM|CREATE\s+TABLE)\b", re.IGNORECASE),
    re.compile(r"=>|```"),
)


def _content_kind(name, body):
    """按扩展名优先、正文特征其次，给出可解释的内容类型。"""
    filename = Path(name or "")
    suffix = filename.suffix.lower()
    if suffix in _CODE_EXTENSIONS or filename.name.lower() in _CODE_NAMES:
        return "code"
    text = body or ""
    if "```" in text:
        return "code"
    if sum(1 for pattern in _CODE_MARKERS if pattern.search(text)) >= 2:
        return "code"
    if text.count(";") >= 2 and "{" in text and "}" in text:
        return "code"
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if cjk == 0 and latin == 0:
        return "other"
    if cjk == 0:
        return "en"
    if latin == 0:
        return "zh"
    ratio = cjk / (cjk + latin)
    if ratio >= 0.8:
        return "zh"
    if ratio <= 0.2:
        return "en"
    return "mixed"


def _length_bucket(length):
    if length < 200:
        return "short"
    if length < 1000:
        return "medium"
    return "long"


def _snapshot(helper, catalog, with_details=False):
    """读两个既有数据库，不调用旧模型；不从有重叠的分块拼造整篇原稿。"""
    source = helper.kb_dir / "doc.db"
    if not source.is_file():
        raise ValueError("找不到原分块存储，不能创建空索引覆盖原资料。")
    digest = hashlib.sha256()
    rows = []
    details = []
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("ATTACH DATABASE ? AS catalog", (catalog.as_uri() + "?mode=ro",))
        query = """SELECT d.id,d.doc_id,d.text,d.metadata,k.doc_name,k.doc_id AS document_id FROM documents d
            LEFT JOIN catalog.kb_documents k ON k.doc_id=json_extract(d.metadata,'$.kb_doc_id') AND k.kb_id=? ORDER BY d.id"""
        for rowid, chunk, body, meta, name, document_id in conn.execute(query, (helper.kb.kb_id,)):
            if name is None:
                raise ValueError("存在未关联文档的分块，无法生成可信的资料快照。")
            record = json.dumps(
                [rowid, chunk, body, meta, name],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
            digest.update(len(record).to_bytes(8, "big"))
            digest.update(record)
            title = Path(name).stem.strip()
            rows.append((rowid, f"{title}\n\n{body}" if title else body))
            length = len(body)
            details.append(
                {
                    "id": int(rowid),
                    "document": str(document_id or name),
                    "name": name,
                    "text": body,
                    "length": length,
                    "kind": _content_kind(name, body),
                    "bucket": _length_bucket(length),
                }
            )
    if with_details:
        return digest.hexdigest(), rows, details
    return digest.hexdigest(), rows


def _validated_index(path, dimension, rows):
    """复用与启用共用校验；不完整或损坏的版本不得被选中。"""
    import faiss

    if not path.is_file():
        raise ValueError("版本文件缺失，请重新构建。")
    try:
        store = EmbeddingStorage(dimension, str(path))
        ids = faiss.vector_to_array(store.index.id_map)
    except (RuntimeError, OSError, AttributeError, ValueError) as exc:
        raise ValueError("索引文件与当前模型不匹配或已损坏，请重新构建。") from exc
    if len(ids) != len(rows) or set(ids.tolist()) != {i for i, _ in rows}:
        raise ValueError("索引分块校验未通过。")
    return store


_VERIFY_SAMPLE_SIZE = 32
_VERIFY_SEARCH_K = 5
_VERIFY_LIMITS = {
    "mean_cosine": 0.999,
    "min_cosine": 0.99,
    "norm_ratio_min": 0.95,
    "norm_ratio_max": 1.05,
    "mean_rel_l2": 0.05,
    "max_rel_l2": 0.10,
    "self_topk": 0.95,
    "topk_overlap": 0.80,
}
_VERIFY_REBUILD_KEYS = {
    "model",
    "compare",
    "sample",
    "norm_nonzero",
    "mean_cosine",
    "min_cosine",
    "norm_ratio",
    "mean_rel_l2",
    "max_rel_l2",
    "self_topk",
    "topk_overlap",
}


def _verify_sample_size(total):
    total = int(total or 0)
    if total <= 0:
        return 0
    if total <= 32:
        return total
    if total <= 1000:
        return _VERIFY_SAMPLE_SIZE
    if total <= 10000:
        return 64
    if total <= 100000:
        return 128
    return 256


def _select_sample(ids, details, size, seed):
    """按内容类型+长度分层的确定性抽样，层内按文档轮转。"""
    values = [int(value) for value in ids]
    if size <= 0 or not values:
        return []
    if size >= len(values):
        return sorted(values)
    by_id = {int(detail["id"]): detail for detail in details}
    strata = defaultdict(lambda: defaultdict(list))
    for chunk_id in values:
        detail = by_id.get(chunk_id)
        if detail is None:
            key, document = ("other", "short"), "unknown"
        else:
            key, document = (detail["kind"], detail["bucket"]), detail["document"]
        strata[key][document].append(chunk_id)
    rng = random.Random(seed)
    queues = {}
    for key in sorted(strata):
        documents = sorted(strata[key])
        rng.shuffle(documents)
        items = {}
        for document in documents:
            bucket = sorted(strata[key][document])
            rng.shuffle(bucket)
            items[document] = deque(bucket)
        queue = []
        while len(queue) < size and any(items[document] for document in documents):
            for document in documents:
                if items[document]:
                    queue.append(items[document].popleft())
                    if len(queue) >= size:
                        break
        queues[key] = queue
    selected = []
    keys = sorted(queues)
    cursors = {key: 0 for key in keys}
    while len(selected) < size:
        progressed = False
        for key in keys:
            position = cursors[key]
            queue = queues[key]
            if position < len(queue):
                selected.append(queue[position])
                cursors[key] = position + 1
                progressed = True
                if len(selected) >= size:
                    break
        if not progressed:
            break
    return sorted(selected)


def _sample_coverage(details, sample_ids):
    by_id = {int(detail["id"]): detail for detail in details}
    sampled = [by_id[chunk_id] for chunk_id in sample_ids if chunk_id in by_id]
    return {
        "documents_total": len({detail["document"] for detail in details}),
        "documents_sampled": len({detail["document"] for detail in sampled}),
        "kinds_total": sorted({detail["kind"] for detail in details}),
        "kinds_sampled": sorted({detail["kind"] for detail in sampled}),
        "lengths_total": sorted({detail["bucket"] for detail in details}),
        "lengths_sampled": sorted({detail["bucket"] for detail in sampled}),
        "sample_digest": ""
        if not sample_ids
        else hashlib.sha256(
            ",".join(str(chunk_id) for chunk_id in sorted(sample_ids)).encode()
        ).hexdigest()[:16],
    }


def _check(key, label, value, requirement, passed, *, skipped=False):
    return {
        "key": key,
        "label": label,
        "value": value,
        "requirement": requirement,
        "passed": bool(passed),
        "skipped": bool(skipped),
    }


def _verification_report(source, target, checks, metrics, *, already=False, reason=""):
    passed = bool(checks) and all(check["passed"] for check in checks)
    if passed:
        reason = ""
    elif not reason:
        failed = [check for check in checks if not check["passed"]]
        reason = "；".join(
            f"{check['label']}：{check['value']}（要求 {check['requirement']}）"
            for check in failed
        ) or "兼容性验证未通过。"
    return {
        "passed": passed,
        "already": already,
        "source": source,
        "target": target,
        "checks": checks,
        "metrics": metrics,
        "thresholds": {
            "sample_size": _verify_sample_size(metrics.get("total_chunks", 0)),
            "search_k": _VERIFY_SEARCH_K,
            **_VERIFY_LIMITS,
        },
        "reason": reason,
        "verified_at": time.time(),
    }


def _load_source_index(path, rows):
    """只读旧索引的向量与 ID；不调用旧嵌入模型，也不修改索引。"""
    import faiss

    if not path.is_file():
        raise ValueError("版本文件缺失，请重新构建。")
    try:
        index = EmbeddingStorage._read_index(str(path))
        ids = faiss.vector_to_array(index.id_map)
        inner = faiss.downcast_index(index.index)
    except (RuntimeError, OSError, AttributeError, ValueError, TypeError) as exc:
        raise ValueError("索引文件与当前模型不匹配或已损坏，请重新构建。") from exc
    if len(ids) != len(rows) or set(ids.tolist()) != {i for i, _ in rows}:
        raise ValueError("索引分块校验未通过。")
    if not isinstance(inner, faiss.IndexFlatL2) or int(index.d) != int(inner.d):
        raise ValueError("索引文件与当前模型不匹配或已损坏，请重新构建。")
    return index, inner, ids


def _source_binding(h, ident, stored, dimension):
    active = ident == h.kb.vector_generation
    model = stored.get("model")
    label = stored.get("label")
    fingerprint = stored.get("fingerprint")
    connection = stored.get("connection")
    if active:
        model = h.kb.embedding_provider_id or model
        if h.kb.vector_fingerprint:
            fingerprint = h.kb.vector_fingerprint
        connection = h.kb.vector_connection
        if stored.get("model") != model:
            label = None
        if not label:
            vec = getattr(h, "vec_db", None)
            if vec is not None:
                try:
                    label = model_identity(model, vec.embedding_provider).get("label")
                except Exception:
                    label = None
            label = label or model
    return {
        "id": ident,
        "model": model,
        "label": label or model,
        "dimension": dimension if dimension is not None else stored.get("dimension"),
        "fingerprint": fingerprint,
        "connection": connection,
    }


def _catalog_file(h):
    return h.kb_dir / "versions" / "catalog.json"


def _load(h):
    try:
        return json.loads(_catalog_file(h).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _save(h, records):
    path = _catalog_file(h)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, mode="w", encoding="utf-8"
    ) as f:
        tmp = Path(f.name)
        try:
            json.dump(records, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class IndexVersions:
    def __init__(self, manager):
        self.manager = manager
        manager.versions = self
        self.jobs = {}
        self.progress = {}
        self._accepting = True

    def stop_accepting(self):
        self._accepting = False

    def _require_accepting(self):
        if not self._accepting:
            raise ValueError("知识库插件正在停止，不能开始新的索引构建。")

    def _helper(self, kb_id):
        h = self.manager.kb_insts.get(kb_id)
        if not h:
            raise ValueError("知识库不存在。")
        return h

    def _lock(self, kb_id):
        return self.manager.kb_db.index_lock(kb_id)

    async def _model(self, ref):
        if not isinstance(ref, str) or not ref:
            raise ValueError("请选择嵌入模型。")
        ep = await self.manager.provider_manager.get_provider_by_id(ref)
        if not isinstance(ep, EmbeddingProvider):
            raise ValueError("所选嵌入模型不可用。")
        return ep, model_identity(ref, ep)

    async def _source(self, h, with_details=False):
        return await asyncio.to_thread(_snapshot, h, self.manager.db_path, with_details)

    def _entries(self, h, revision, n):
        entries = _load(h)
        active = h.kb.vector_generation
        vec = getattr(h, "vec_db", None)
        info = (
            model_identity(h.kb.embedding_provider_id, vec.embedding_provider)
            if vec
            else {
                "model": h.kb.embedding_provider_id,
                "label": h.kb.embedding_provider_id,
                "dimension": None,
            }
        )
        entries[active] = {
            **entries.get(active, {}),
            **info,
            "fingerprint": h.kb.vector_fingerprint,
            "connection": h.kb.vector_connection,
            "id": active,
            "state": "ready",
            "revision": revision,
            "count": n,
        }
        for entry in entries.values():
            if (
                entry["state"] == "building"
                and (h.kb.kb_id, entry["id"]) not in self.jobs
            ):
                entry.update(state="interrupted", error="上次构建中断，可重新构建。")
        return entries

    async def listing(self, kb_id):
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            rev, rows = await self._source(h)
            entries = self._entries(h, rev, len(rows))
            rows = []
            for v in entries.values():
                active = v["id"] == h.kb.vector_generation
                rows.append(
                    {
                        **v,
                        "active": active,
                        "stale": v["revision"] != rev,
                        "done": self.progress.get(
                            (kb_id, v["id"]),
                            v["count"] if v["state"] == "ready" else 0,
                        ),
                        "connection_pending": bool(
                            active and getattr(h, "connection_pending", False)
                        ),
                        "connection_blocked": bool(
                            active and getattr(h, "connection_blocked", False)
                        ),
                        "connection_error": (
                            getattr(h, "connection_error", None) if active else None
                        ),
                    }
                )
            return rows

    @pausable_write
    async def verify(self, kb_id, ident, ref, confirm=False, force=False):
        """抽样比较旧索引向量与新模型，通过后由用户确认才创建复用版本。"""
        if not isinstance(confirm, bool):
            raise ValueError("确认参数无效。")
        if not isinstance(force, bool):
            raise ValueError("强制抽样参数无效。")
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            ep, info = await self._model(ref)
            target = {
                "model": ref,
                "label": info["label"],
                "dimension": info["dimension"],
                "fingerprint": info["fingerprint"],
                "connection": info["connection"],
            }
            rev, rows, details = await self._source(h, with_details=True)
            entries = self._entries(h, rev, len(rows))
            v = entries.get(ident)
            if not v:
                raise ValueError("版本不存在。")
            stored = _load(h).get(ident, {})
            source = _source_binding(h, ident, stored, stored.get("dimension"))
            source.update(revision=rev, count=len(rows))
            fingerprint_match = bool(
                source["fingerprint"] and source["fingerprint"] == target["fingerprint"]
            )
            connection_match = bool(
                source.get("connection")
                and source.get("connection") == target.get("connection")
            )
            connection_check = bool(
                fingerprint_match
                and ident == h.kb.vector_generation
                and not connection_match
            )
            phase = "confirm" if confirm else "verify"
            all_documents = {detail["document"] for detail in details}
            all_kinds = {detail["kind"] for detail in details}
            all_lengths = {detail["bucket"] for detail in details}

            def finalize(report):
                metrics = report["metrics"]
                metrics.setdefault("total_chunks", len(rows))
                metrics.setdefault("sample_size", 0)
                metrics.setdefault("documents_total", len(all_documents))
                metrics.setdefault("documents_sampled", 0)
                metrics.setdefault("kinds_total", sorted(all_kinds))
                metrics.setdefault("kinds_sampled", [])
                metrics.setdefault("lengths_total", sorted(all_lengths))
                metrics.setdefault("lengths_sampled", [])
                report["phase"] = phase
                report["forced"] = bool(force)
                report["fingerprint_match"] = fingerprint_match
                report["connection_match"] = connection_match
                report["connection_changed"] = connection_check
                report["connection_verified"] = bool(
                    connection_check and report["passed"] and report["already"]
                )
                report["force_rebuild"] = bool(
                    fingerprint_match
                    and (force or connection_check)
                    and not report["passed"]
                    and any(
                        check["key"] in _VERIFY_REBUILD_KEYS and not check["passed"]
                        for check in report["checks"]
                    )
                )
                return report

            def result(report, version=None, created=False, existing=False):
                finalize(report)
                return {
                    **report,
                    "version": version,
                    "created": created,
                    "existing": existing,
                }

            if v.get("state") != "ready" or v.get("revision") != rev:
                report = _verification_report(
                    source,
                    target,
                    [
                        _check(
                            "source",
                            "源版本",
                            "不可用或资料已变化",
                            "可用且资料未变化",
                            False,
                        )
                    ],
                    {"total_chunks": len(rows)},
                    reason="版本未就绪或资料已变化，请重新构建。",
                )
                return result(report)
            path = index_path(h.kb_dir, ident)
            if path.is_symlink() or not path.resolve().is_relative_to(h.kb_dir.resolve()):
                report = _verification_report(
                    source,
                    target,
                    [_check("index", "索引文件", "版本路径无效", "位于知识库目录内", False)],
                    {"total_chunks": len(rows)},
                    reason="版本路径无效。",
                )
                return result(report)
            if not rows:
                if source["fingerprint"] == target["fingerprint"]:
                    if ident == h.kb.vector_generation:
                        report = _verification_report(
                            source,
                            target,
                            [
                                _check("empty", "空知识库", "没有旧向量需要比较", "—", True, skipped=True),
                                _check("fingerprint", "模型指纹", "与目标模型一致", "无需抽样验证", True),
                            ],
                            {"sample_size": 0, "total_chunks": 0},
                            already=True,
                        )
                        result_report = result(report)
                        if result_report.get("connection_verified"):
                            await h.confirm_connection(target["connection"])
                        return result_report
                    try:
                        index, _, _ = await asyncio.to_thread(_load_source_index, path, rows)
                        source["dimension"] = int(index.d)
                    except ValueError as exc:
                        report = _verification_report(
                            source,
                            target,
                            [_check("index", "索引文件", str(exc), "完整且与资料一致", False)],
                            {"total_chunks": len(rows)},
                            reason=str(exc),
                        )
                        return result(report)
                    if int(index.d) != int(info["dimension"]):
                        report = _verification_report(
                            source,
                            target,
                            [
                                _check("index", "索引文件", "分块与索引一致", "完整且与资料一致", True),
                                _check(
                                    "dimension",
                                    "向量维度",
                                    f"{int(index.d)} / {int(info['dimension'])}",
                                    "一致",
                                    False,
                                ),
                            ],
                            {"sample_size": 0, "total_chunks": 0},
                            reason=f"向量维度不同（源 {int(index.d)} 维，目标 {int(info['dimension'])} 维），不能复用现有索引。",
                        )
                        return result(report)
                    report = _verification_report(
                        source,
                        target,
                        [
                            _check("index", "索引文件", "分块与索引一致", "完整且与资料一致", True),
                            _check("dimension", "向量维度", f"{int(index.d)} / {int(info['dimension'])}", "一致", True),
                            _check("fingerprint", "模型指纹", "与目标模型一致", "无需抽样验证", True),
                            _check("sample", "抽样分块", "指纹一致，未重新计算向量", "—", True, skipped=True),
                        ],
                        {"sample_size": 0, "total_chunks": 0},
                        already=True,
                    )
                    return result(report)
                report = _verification_report(
                    source,
                    target,
                    [_check("sample", "抽样分块", "0 个", "至少 1 个", False)],
                    {"sample_size": 0, "total_chunks": 0},
                    reason="知识库还没有分块，没有可验证的旧向量；请直接构建新版本。",
                )
                return result(report)
            try:
                index, inner, ids = await asyncio.to_thread(_load_source_index, path, rows)
                source_dim = int(index.d)
            except ValueError as exc:
                report = _verification_report(
                    source,
                    target,
                    [_check("index", "索引文件", str(exc), "完整且与资料一致", False)],
                    {"total_chunks": len(rows)},
                    reason=str(exc),
                )
                return result(report)
            source["dimension"] = source_dim
            target_dim = int(info["dimension"])
            if target_dim != source_dim:
                report = _verification_report(
                    source,
                    target,
                    [
                        _check("index", "索引文件", "分块与索引一致", "完整且与资料一致", True),
                        _check("dimension", "向量维度", f"{source_dim} / {target_dim}", "一致", False),
                    ],
                    {"sample_size": 0, "total_chunks": len(rows)},
                    reason=f"向量维度不同（源 {source_dim} 维，目标 {target_dim} 维），不能复用现有索引。",
                )
                return result(report)
            if (
                source["fingerprint"] == target["fingerprint"]
                and not connection_check
                and not force
            ):
                report = _verification_report(
                    source,
                    target,
                    [
                        _check("index", "索引文件", "分块与索引一致", "完整且与资料一致", True),
                        _check("dimension", "向量维度", f"{source_dim} / {target_dim}", "一致", True),
                        _check("fingerprint", "模型指纹", "与目标模型一致", "无需抽样验证", True),
                        _check("sample", "抽样分块", "指纹一致，未重新计算向量", "—", True, skipped=True),
                    ],
                    {"sample_size": 0, "total_chunks": len(rows)},
                    already=True,
                )
                return result(report)
            planned_size = _verify_sample_size(len(rows))
            base_seed = f"{source['fingerprint']}:{rev}:{ident}:{len(rows)}"
            seed = base_seed + (":force" if force else "") + (":confirm" if confirm else "")
            sample_ids = _select_sample(ids, details, planned_size, seed)
            if confirm and planned_size < len(ids):
                first_samples = [
                    set(_select_sample(ids, details, planned_size, base_seed)),
                    set(_select_sample(ids, details, planned_size, base_seed + ":force")),
                ]
                attempt = 1
                while set(sample_ids) in first_samples and attempt <= 8:
                    seed = f"{base_seed}{':force' if force else ''}:confirm:{attempt}"
                    sample_ids = _select_sample(ids, details, planned_size, seed)
                    attempt += 1
            position_by_id = {int(chunk_id): pos for pos, chunk_id in enumerate(ids)}
            sample_pairs = sorted(
                (position_by_id[chunk_id], chunk_id) for chunk_id in sample_ids
            )
            positions = [position for position, _ in sample_pairs]
            sample_ids = [chunk_id for _, chunk_id in sample_pairs]
            text_by_id = {int(rowid): text for rowid, text in rows}
            texts = [text_by_id[chunk_id] for chunk_id in sample_ids]
            coverage = _sample_coverage(details, sample_ids)
            try:
                vectors = np.asarray(await ep.get_embeddings(texts), dtype=np.float32)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                report = _verification_report(
                    source,
                    target,
                    [
                        _check("index", "索引文件", "分块与索引一致", "完整且与资料一致", True),
                        _check("dimension", "向量维度", f"{source_dim} / {target_dim}", "一致", True),
                        _check("model", "目标模型抽样", f"计算失败：{exc}", "返回有效向量", False),
                    ],
                    {
                        "sample_size": len(texts),
                        "total_chunks": len(rows),
                        "sample_seed": seed,
                        **coverage,
                    },
                    reason=f"目标模型计算抽样向量失败：{exc}",
                )
                return result(report)
            if vectors.shape != (len(texts), target_dim) or not np.isfinite(vectors).all():
                report = _verification_report(
                    source,
                    target,
                    [
                        _check("index", "索引文件", "分块与索引一致", "完整且与资料一致", True),
                        _check("dimension", "向量维度", f"{source_dim} / {target_dim}", "一致", True),
                        _check("model", "目标模型抽样", "返回数量、维度或数值不正确", "返回有效向量", False),
                    ],
                    {
                        "sample_size": len(texts),
                        "total_chunks": len(rows),
                        "sample_seed": seed,
                        **coverage,
                    },
                    reason="目标模型返回的向量数量、维度或数值不正确。",
                )
                return result(report)

            cosines = []
            ratios = []
            rels = []
            self_top1 = 0.0
            self_topk = 0.0
            neighbor_samples = 0
            top1_agreement = 0.0
            topk_overlap = 0.0
            invalid_norm = 0
            k = min(_VERIFY_SEARCH_K, len(ids))
            try:
                for pos, chunk_id, new_vector in zip(positions, sample_ids, vectors):
                    old_vector = np.asarray(inner.reconstruct(int(pos)), dtype=np.float32).reshape(-1)
                    new_vector = np.asarray(new_vector, dtype=np.float32).reshape(-1)
                    old64 = old_vector.astype(np.float64)
                    new64 = new_vector.astype(np.float64)
                    old_norm = float(np.linalg.norm(old64))
                    new_norm = float(np.linalg.norm(new64))
                    if old_norm <= 0.0 or new_norm <= 0.0:
                        invalid_norm += 1
                        cosine = 0.0
                        ratio = 0.0
                        rel = 1.0
                    else:
                        cosine = float(np.dot(old64, new64) / (old_norm * new_norm))
                        cosine = max(-1.0, min(1.0, cosine))
                        ratio = new_norm / old_norm
                        rel = float(np.linalg.norm(new64 - old64) / old_norm)
                    cosines.append(cosine)
                    ratios.append(ratio)
                    rels.append(rel)
                    _, old_ids = index.search(old_vector.reshape(1, -1), k)
                    _, new_ids = index.search(new_vector.reshape(1, -1), k)
                    old_list = [int(i) for i in old_ids[0] if int(i) >= 0]
                    new_list = [int(i) for i in new_ids[0] if int(i) >= 0]
                    if new_list and new_list[0] == chunk_id:
                        self_top1 += 1.0
                    if chunk_id in new_list:
                        self_topk += 1.0
                    old_neighbors = [i for i in old_list if i != chunk_id]
                    new_neighbors = [i for i in new_list if i != chunk_id]
                    if old_neighbors and new_neighbors:
                        neighbor_samples += 1
                        if old_neighbors[0] == new_neighbors[0]:
                            top1_agreement += 1.0
                        old_set = set(old_neighbors)
                        new_set = set(new_neighbors)
                        topk_overlap += len(old_set & new_set) / len(old_set | new_set)
            except (RuntimeError, ValueError) as exc:
                report = _verification_report(
                    source,
                    target,
                    [
                        _check("index", "索引文件", "分块与索引一致", "完整且与资料一致", True),
                        _check("dimension", "向量维度", f"{source_dim} / {target_dim}", "一致", True),
                        _check("compare", "向量比较", f"读取旧向量失败：{exc}", "可读取旧向量", False),
                    ],
                    {
                        "sample_size": len(texts),
                        "total_chunks": len(rows),
                        "sample_seed": seed,
                        **coverage,
                    },
                    reason=f"读取旧向量或比较检索结果失败：{exc}",
                )
                return result(report)
            n = len(positions)
            mean_cosine = sum(cosines) / n
            min_cosine = min(cosines)
            mean_rel = sum(rels) / n
            max_rel = max(rels)
            norm_min = min(ratios)
            norm_max = max(ratios)
            self_top1_rate = self_top1 / n
            self_topk_rate = self_topk / n
            top1_rate = top1_agreement / neighbor_samples if neighbor_samples else None
            overlap_rate = topk_overlap / neighbor_samples if neighbor_samples else None
            metrics = {
                "sample_size": n,
                "total_chunks": len(rows),
                "sample_seed": seed,
                **coverage,
                "search_k": k,
                "neighbor_samples": neighbor_samples,
                "mean_cosine": round(mean_cosine, 6),
                "min_cosine": round(min_cosine, 6),
                "norm_ratio_min": round(norm_min, 6),
                "norm_ratio_max": round(norm_max, 6),
                "mean_rel_l2": round(mean_rel, 6),
                "max_rel_l2": round(max_rel, 6),
                "self_top1": round(self_top1_rate, 6),
                "self_topk": round(self_topk_rate, 6),
                "top1_agreement": None if top1_rate is None else round(top1_rate, 6),
                "topk_overlap": None if overlap_rate is None else round(overlap_rate, 6),
                "invalid_norm": invalid_norm,
            }
            checks = [
                _check("index", "索引文件", "分块与索引一致", "完整且与资料一致", True),
                _check("dimension", "向量维度", f"{source_dim} / {target_dim}", "一致", True),
                _check(
                    "fingerprint",
                    "模型指纹",
                    "与目标模型一致，仍强制抽样" if fingerprint_match else "与目标模型不同",
                    "一致" if fingerprint_match else "不同",
                    True,
                ),
                _check("sample", "抽样分块", f"{n} / {len(rows)}", "至少 1 个", n > 0),
                _check("norm_nonzero", "向量模长非零", f"{invalid_norm} 个零向量", "0 个", invalid_norm == 0),
                _check(
                    "mean_cosine",
                    "平均余弦相似度",
                    f"{mean_cosine:.6f}",
                    f"≥ {_VERIFY_LIMITS['mean_cosine']:g}",
                    mean_cosine >= _VERIFY_LIMITS["mean_cosine"],
                ),
                _check(
                    "min_cosine",
                    "最小余弦相似度",
                    f"{min_cosine:.6f}",
                    f"≥ {_VERIFY_LIMITS['min_cosine']:g}",
                    min_cosine >= _VERIFY_LIMITS["min_cosine"],
                ),
                _check(
                    "norm_ratio",
                    "向量模长比",
                    f"{norm_min:.4f} – {norm_max:.4f}",
                    f"{_VERIFY_LIMITS['norm_ratio_min']:g} – {_VERIFY_LIMITS['norm_ratio_max']:g}",
                    norm_min >= _VERIFY_LIMITS["norm_ratio_min"]
                    and norm_max <= _VERIFY_LIMITS["norm_ratio_max"],
                ),
                _check(
                    "mean_rel_l2",
                    "平均相对 L2",
                    f"{mean_rel:.4f}",
                    f"≤ {_VERIFY_LIMITS['mean_rel_l2']:g}",
                    mean_rel <= _VERIFY_LIMITS["mean_rel_l2"],
                ),
                _check(
                    "max_rel_l2",
                    "最大相对 L2",
                    f"{max_rel:.4f}",
                    f"≤ {_VERIFY_LIMITS['max_rel_l2']:g}",
                    max_rel <= _VERIFY_LIMITS["max_rel_l2"],
                ),
                _check(
                    "self_topk",
                    "自检索命中率 top-5",
                    f"{self_topk_rate:.1%}",
                    f"≥ {_VERIFY_LIMITS['self_topk']:.0%}",
                    self_topk_rate >= _VERIFY_LIMITS["self_topk"],
                ),
                _check(
                    "topk_overlap",
                    "近邻集合重合度 top-5",
                    "索引过小，跳过" if neighbor_samples == 0 else f"{overlap_rate:.1%}",
                    f"≥ {_VERIFY_LIMITS['topk_overlap']:.0%}",
                    True if neighbor_samples == 0 else overlap_rate >= _VERIFY_LIMITS["topk_overlap"],
                    skipped=neighbor_samples == 0,
                ),
            ]
            report = _verification_report(
                source,
                target,
                checks,
                metrics,
                reason="兼容性指标未全部达标，请查看各项检查结果或重新构建。",
            )
            if report["passed"] and fingerprint_match and (force or connection_check):
                report["already"] = True
                if connection_check:
                    report["reason"] = "模型指纹一致，连接抽样通过，原版本可继续使用。"
                else:
                    report["reason"] = "指纹一致，强制抽样通过，原版本可继续使用。"
            finalize(report)
            if report["connection_verified"]:
                await h.confirm_connection(target["connection"])
            if not report["passed"] or not confirm or report["already"]:
                return result(report)

            if not self._accepting:
                raise ValueError("知识库插件正在停止，不能创建复用版本。")
            changed = False
            for other_id, other in entries.items():
                if other_id == ident:
                    continue
                if other.get("state") not in ("ready", "building"):
                    continue
                if other.get("revision") != rev or other.get("fingerprint") != target["fingerprint"]:
                    continue
                if other["state"] == "building":
                    raise ValueError("目标模型的版本正在构建，请等待完成后再试。")
                try:
                    await asyncio.to_thread(
                        _validated_index,
                        index_path(h.kb_dir, other_id),
                        target_dim,
                        rows,
                    )
                except ValueError:
                    if other_id != h.kb.vector_generation:
                        other.update(state="failed", error="索引文件不完整，已跳过复用。")
                        changed = True
                    continue
                if changed:
                    _save(h, entries)
                return result(report, other, existing=True)
            if not self._accepting:
                raise ValueError("知识库插件正在停止，不能创建复用版本。")
            new_id = uuid.uuid4().hex
            new_path = index_path(h.kb_dir, new_id)
            try:
                new_path.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(shutil.copy2, path, new_path)
                await asyncio.to_thread(_validated_index, new_path, target_dim, rows)
            except BaseException as exc:
                new_path.unlink(missing_ok=True)
                if isinstance(exc, (OSError, ValueError)):
                    raise ValueError("复用版本创建失败，原索引未改变。") from exc
                raise
            if not self._accepting:
                new_path.unlink(missing_ok=True)
                raise ValueError("知识库插件正在停止，不能创建复用版本。")
            previous = {
                "version": ident,
                "model": source["model"],
                "label": source["label"],
                "dimension": source["dimension"],
                "fingerprint": source["fingerprint"],
                "connection": source.get("connection"),
            }
            history = v.get("previous_bindings")
            previous_bindings = [
                item for item in (history if isinstance(history, list) else [])
                if isinstance(item, dict)
            ]
            entry = {
                **target,
                "id": new_id,
                "state": "ready",
                "created": time.time(),
                "count": len(rows),
                "revision": rev,
                "tested": False,
                "reused_from": ident,
                "previous_bindings": [*previous_bindings, previous],
                "verification": report,
            }
            entries[new_id] = entry
            try:
                _save(h, entries)
            except BaseException as exc:
                new_path.unlink(missing_ok=True)
                if isinstance(exc, OSError):
                    raise ValueError("未能保存版本目录，复用版本未创建。") from exc
                raise
            return result(report, entry, created=True)

    @pausable_write
    async def create(self, kb_id, ref, force=False):
        if not isinstance(force, bool):
            raise ValueError("强制重建参数无效。")
        self._require_accepting()
        async with self._lock(kb_id):
            self._require_accepting()
            h = self._helper(kb_id)
            ep, info = await self._model(ref)
            self._require_accepting()
            rev, rows = await self._source(h)
            entries = self._entries(h, rev, len(rows))
            for ident, v in entries.items():
                if force:
                    break
                if (
                    v["state"] in ("ready", "building")
                    and v["revision"] == rev
                    and v.get("fingerprint") == info["fingerprint"]
                ):
                    if v["state"] == "building" or (
                        not rows and ident == h.kb.vector_generation
                    ):
                        return {"id": ident, "reused": True}
                    try:
                        await asyncio.to_thread(
                            _validated_index,
                            index_path(h.kb_dir, ident),
                            ep.get_dim(),
                            rows,
                        )
                    except ValueError:
                        if ident != h.kb.vector_generation:
                            v.update(
                                state="failed", error="索引文件不完整，已跳过复用。"
                            )
                        continue
                    return {"id": ident, "reused": True}
            # 从再次检查到登记新作业没有 await，停用不能插进来。
            self._require_accepting()
            if any(key[0] == kb_id for key in self.jobs):
                raise ValueError("本库已有索引正在构建，请先等待或取消。")
            ident = uuid.uuid4().hex
            entries[ident] = {
                **info,
                "id": ident,
                "state": "building",
                "created": time.time(),
                "count": len(rows),
                "revision": rev,
                "tested": False,
                **({"forced_rebuild": True} if force else {}),
            }
            _save(h, entries)
            key = (kb_id, ident)
            task = asyncio.create_task(self._build(kb_id, ident, rows, rev, ep, info))
            self.jobs[key] = task
            task.add_done_callback(
                lambda _: (self.jobs.pop(key, None), self.progress.pop(key, None))
            )
            return {"id": ident, "reused": False}

    async def _build(self, kb_id, ident, rows, rev, ep, info):
        state = "ready"
        message = ""
        try:
            store = EmbeddingStorage(ep.get_dim())
            for pos in range(0, len(rows), 32):
                batch = rows[pos : pos + 32]
                vectors = np.asarray(
                    await ep.get_embeddings([text for _, text in batch]),
                    dtype=np.float32,
                )
                if (
                    vectors.shape != (len(batch), ep.get_dim())
                    or not np.isfinite(vectors).all()
                ):
                    raise ValueError("向量数量、维度或数值不正确。")
                await store.insert_batch(vectors, [i for i, _ in batch])
                self.progress[(kb_id, ident)] = pos + len(batch)
                await asyncio.sleep(0)
            async with self._lock(kb_id):
                h = self._helper(kb_id)
                latest, _ = await self._source(h)
                _, now = await self._model(info["model"])
                if latest != rev or now["fingerprint"] != info["fingerprint"]:
                    raise ValueError("构建期间资料或模型改变，请重新构建。")
                EmbeddingStorage._write_index(
                    store.index, str(index_path(h.kb_dir, ident))
                )
        except asyncio.CancelledError:
            state = "cancelled"
            message = "已取消，原索引未改变。"
        except Exception as exc:
            state = "failed"
            message = "重建未完成，原索引未改变。请检查模型及资料后重试。"
            if isinstance(exc, ValueError) and str(exc).startswith("构建期间"):
                message = str(exc)
        finally:
            async with self._lock(kb_id):
                h = self.manager.kb_insts.get(kb_id)
                if h:
                    entries = _load(h)
                    if ident in entries and entries[ident]["state"] == "building":
                        entries[ident].update(state=state, error=message)
                        _save(h, entries)

    @pausable_write
    async def cancel(self, kb_id, ident):
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            task = self.jobs.get((kb_id, ident))
            entries = _load(h)
            if not task or entries.get(ident, {}).get("state") != "building":
                raise ValueError("该版本不在构建中。")
            entries[ident].update(state="cancelled", error="已取消，原索引未改变。")
            _save(h, entries)
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _open(self, h, v, rows, rev):
        if v.get("state") != "ready" or v.get("revision") != rev:
            raise ValueError("版本未就绪或资料已变化，请重新构建。")
        ep, info = await self._model(v["model"])
        if info["fingerprint"] != v.get("fingerprint"):
            raise ValueError("模型指纹已变化，请重新构建。")
        path = index_path(h.kb_dir, v["id"])
        store = await asyncio.to_thread(_validated_index, path, ep.get_dim(), rows)
        current = getattr(h, "vec_db", None)
        if current:
            db = copy.copy(current)
            db.embedding_provider = ep
            db.embedding_storage = store
            db.index_store_path = str(path)
            # 候选编辑器不消费正文库的恢复标记；恢复只能由活动索引处理。
            db.chunk_editor = ChunkEditor(db.document_storage, store)
            await db.chunk_editor.recover(allow_pending=False)
            return db, False
        db = FaissVecDB(str(h.kb_dir / "doc.db"), str(path), ep, None)
        try:
            await db.initialize(recover_pending=False)
        except BaseException:
            await db.close()
            raise
        return db, True

    @pausable_write
    async def trial(self, kb_id, ident, query):
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ValueError("请填写不超过 2000 字的试搜问题。")
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            rev, rows = await self._source(h)
            entries = self._entries(h, rev, len(rows))
            v = entries.get(ident)
            if not v:
                raise ValueError("版本不存在。")
            db, owns_documents = await self._open(h, v, rows, rev)
            try:
                hits = await db.retrieve(query.strip(), top_k=5)
                if rows and not hits:
                    raise ValueError("试搜没有返回有效分块，请检查候选索引。")
                v["tested"] = True
                _save(h, entries)
                return [
                    {
                        "content": r.data["text"],
                        "chunk_id": r.data["doc_id"],
                        "score": float(r.similarity),
                    }
                    for r in hits
                ]
            finally:
                if owns_documents:
                    await db.close()

    @pausable_write
    async def activate(self, kb_id, ident):
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            if ident == h.kb.vector_generation:
                return
            rev, rows = await self._source(h)
            entries = self._entries(h, rev, len(rows))
            v = entries.get(ident)
            if not v or not v.get("tested"):
                raise ValueError("请先在这个版本完成试搜，再确认切换。")
            async with h._vec_db_lock:
                db, owns_documents = await self._open(h, v, rows, rev)
                await finish_write(self._publish_activation(h, db, v, entries, not rows, owns_documents))

    async def _publish_activation(self, h, db, v, entries, empty, owns_documents):
        old = getattr(h, "vec_db", None)
        try:
            if old and empty and not index_path(h.kb_dir, h.kb.vector_generation).exists():
                await old.embedding_storage.save_index()
            # 先保存旧索引快照。SQLite 是活动指针的权威，提交成功后立即发布内存状态。
            _save(h, entries)
            async with self.manager.kb_db.get_db() as session:
                await session.execute(
                    update(KnowledgeBase)
                    .where(KnowledgeBase.kb_id == h.kb.kb_id)
                    .values(
                        embedding_provider_id=v["model"],
                        vector_generation=v["id"],
                        vector_fingerprint=v["fingerprint"],
                        vector_connection=v.get("connection"),
                    )
                )
                await session.commit()
                h.kb.embedding_provider_id = v["model"]
                h.kb.vector_generation = v["id"]
                h.kb.vector_fingerprint = v["fingerprint"]
                h.kb.vector_connection = v.get("connection")
                h.connection_pending = False
                h.connection_blocked = False
                h.connection_error = None
                h.vec_db = db
                h.init_error = None
        except BaseException:
            if owns_documents and getattr(h, "vec_db", None) is not db:
                await db.close()
            raise

    @pausable_write
    async def delete(self, kb_id, ident, confirmed):
        async with self._lock(kb_id):
            h = self._helper(kb_id)
            if ident == h.kb.vector_generation:
                raise ValueError("不能删除正在使用的索引。")
            if confirmed != ident:
                raise ValueError("请确认要删除的具体版本。")
            entries = _load(h)
            if ident not in entries or (kb_id, ident) in self.jobs:
                raise ValueError("不存在该版本，或构建尚未结束。")
            path = index_path(h.kb_dir, ident)
            # 目标只可能是服务端生成的单个向量文件；绝不删除正文或库目录。
            if path.is_symlink() or not path.resolve().is_relative_to(
                h.kb_dir.resolve()
            ):
                raise ValueError("版本路径无效。")
            remaining = {key: entry for key, entry in entries.items() if key != ident}
            # 先持久化目录：失败时尚未接触旧索引，硬退出最多留下未引用文件。
            try:
                _save(h, remaining)
            except OSError:
                raise ValueError("未能保存版本目录，索引文件未改动。") from None
            try:
                path.unlink(missing_ok=True)
            except OSError:
                try:
                    _save(h, entries)
                except OSError:
                    raise ValueError("索引文件未能删除，版本目录也未能恢复。请保留数据目录并检查存储权限。") from None
                raise ValueError("索引文件未能删除，版本记录已恢复。") from None

    async def close(self):
        self.stop_accepting()
        jobs = list(self.jobs.values())
        for task in jobs:
            task.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
