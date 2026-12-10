"""以同一离线模型比较真实上游与移植版；不修改上游目录或含密钥的部署环境。

从仓库根目录运行：python tests/compare_upstream.py --upstream /src/AstrBot [--disk 文档.md --radio 手册.md]
"""

import argparse
import asyncio
import hashlib
import importlib
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import types

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True


# 允许从任意目录名或单独解压的发行包运行。
def package(name, paths=(), **attrs):
    mod = types.ModuleType(name)
    mod.__path__ = [str(p) for p in paths]
    vars(mod).update(attrs)
    sys.modules[name] = mod
    return mod


package("comparison_port", [ROOT])
offline = importlib.import_module("comparison_port.tests.offline")
ports = importlib.import_module("comparison_port.engine.ports")


def upstream_class(source, data):
    code = source / "astrbot" / "core"
    logger = logging.getLogger("reference")
    package("astrbot", [source / "astrbot"], logger=logger)
    package("astrbot.core", [code], logger=logger, astrbot_config={})
    package("astrbot.core.provider", [code / "provider"])
    package("astrbot.core.provider.manager", ProviderManager=ports.ProviderManager)
    package(
        "astrbot.core.provider.provider",
        EmbeddingProvider=ports.EmbeddingProvider,
        RerankProvider=ports.RerankProvider,
        Provider=ports.Provider,
    )
    package("astrbot.core.utils", [code / "utils"])
    package(
        "astrbot.core.utils.astrbot_path",
        get_astrbot_knowledge_base_path=lambda: str(data),
    )
    package(
        "astrbot.core.i18n",
        get_config_locale=lambda _: "zh-CN",
        translate=ports.translate,
    )
    package("astrbot.core.db", [code / "db"])
    package("astrbot.core.db.vec_db", [code / "db" / "vec_db"])
    # 避免上游中文路径的临时桥接在 Windows 系统目录落盘，仅迁移临时位置，不替换 FAISS 行为。
    if os.name == "nt":
        import uuid

        emb = importlib.import_module(
            "astrbot.core.db.vec_db.faiss_impl.embedding_storage"
        )
        emb._make_temp_file = lambda prefix: str(
            Path(".work") / "bridge" / (prefix + uuid.uuid4().hex + ".faiss")
        )
        (ROOT / ".work" / "bridge").mkdir(parents=True, exist_ok=True)
    return importlib.import_module(
        "astrbot.core.knowledge_base.kb_mgr"
    ).KnowledgeBaseManager


async def collect(manager, inputs):
    await manager.initialize()
    result = {}
    try:
        for label, file, query in inputs:
            kb = await manager.create_kb(label, embedding_provider_id="dense")
            doc = await kb.upload_document(
                file_name=file.name, file_type="md", file_content=file.read_bytes()
            )
            chunks = await kb.get_chunks_by_doc_id(doc.doc_id, limit=doc.chunk_count)
            texts = [
                r["content"] for r in sorted(chunks, key=lambda k: k["chunk_index"])
            ]
            digest = hashlib.sha256(
                json.dumps(texts, ensure_ascii=False).encode()
            ).hexdigest()
            rows = {}
            for rerank in (None, "rank"):
                kb.kb.rerank_provider_id = rerank
                hits = (await manager.retrieve(query, [label], top_m_final=5))[
                    "results"
                ]
                rows[str(rerank)] = [
                    (h["doc_name"], h["chunk_index"], h["content"], h["score"])
                    for h in hits
                ]
            result[label] = (len(texts), digest, rows)
    finally:
        await manager.terminate()
    return result


async def run(args):
    os.chdir(ROOT)
    tmp = ROOT / ".work" / "compare"
    tmp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=tmp) as d:
        d = Path(d)
        inputs = []
        for label, file, query, sample in [
            (
                "型号",
                args.disk,
                "ST500DM002",
                "# Specifications\n\n## ST500DM002\nBarracuda. Capacity: 500 GB.\n\n## ST24000NM002H\nExos. Capacity: 24 TB.",
            ),
            (
                "操作",
                args.radio,
                "7300怎么开启天调",
                "# IC-7300\n\n## 特点\n内置自动天调。\n\n## 使用内置天调\n按 TUNER 开启内置天调。\n\n## 手动调谐\n按住 TUNER 一秒开始手动调谐。",
            ),
        ]:
            if not file:
                file = d / (label + ".md")
                file.write_text(sample, encoding="utf-8")
            inputs.append((label, Path(file).resolve(), query))
        reference = upstream_class(args.upstream.resolve(), d / "original")(
            offline.Providers()
        )
        expected = await collect(reference, inputs)
        from comparison_port.engine.knowledge_base.kb_mgr import KnowledgeBaseManager

        actual = await collect(
            KnowledgeBaseManager(offline.Providers(), d / "port"), inputs
        )
        report = {}
        for label in expected:
            count, digest, rows = actual[label]
            ref = expected[label]
            record = {
                "chunks": count,
                "all_chunk_texts_equal": (count, digest) == ref[:2],
                "modes": {},
            }
            report[label] = record
            for mode, hits in rows.items():
                import re

                text = hits[0][2] if hits else ""
                correct = (
                    (
                        bool(re.search(r"(?im)^#+\s*ST500DM002\b", text))
                        and bool(re.search(r"capacity|容量", text, re.I))
                    )
                    if label == "型号"
                    else bool(
                        re.search(r"按\s*[*`0-9]*TUNER[*`]*\s*开启内置天调", text, re.I)
                    )
                )
                record["modes"][mode] = {
                    "identical": hits == ref[2][mode],
                    "indices": [h[1] for h in hits],
                    "top1_expected": correct,
                    "first_excerpt": text[:190],
                }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        assert all(
            v["all_chunk_texts_equal"]
            and all(m["identical"] for m in v["modes"].values())
            for v in report.values()
        ), "分块、排名、分数或原文与上游不同"


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--upstream", type=Path, required=True)
    cli.add_argument("--disk", type=Path)
    cli.add_argument("--radio", type=Path)
    asyncio.run(run(cli.parse_args()))
