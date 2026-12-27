from pathlib import Path
from types import SimpleNamespace

import pytest

from ..application import dashboard
from ..application.dashboard import KnowledgeBaseService, _directory_size


class FakeKB:
    def __init__(self, kb_id, name, *, doc_count=0, chunk_count=0):
        self.kb_id = kb_id
        self.kb_name = name
        self.doc_count = doc_count
        self.chunk_count = chunk_count

    def model_dump(self):
        return {
            "kb_id": self.kb_id,
            "kb_name": self.kb_name,
            "doc_count": self.doc_count,
            "chunk_count": self.chunk_count,
        }


class FakeManager:
    def __init__(self, items):
        self.items = items

    async def list_kbs(self):
        return [kb for kb, _ in self.items]

    async def get_kb(self, kb_id):
        for kb, helper in self.items:
            if kb.kb_id == kb_id:
                return helper
        return None


def helper_for(kb_dir, init_error=None):
    return SimpleNamespace(kb_dir=kb_dir, init_error=init_error)


async def test_list_kbs_reports_directory_size(tmp_path):
    root = tmp_path / "kb-a"
    files = {
        "doc.db": b"a" * 10,
        "medias/kb-a/doc/image.png": b"b" * 20,
        "versions/catalog.json": b"c" * 30,
        "index.faiss": b"d" * 40,
    }
    for relative, data in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    manager = FakeManager([(FakeKB("kb-a", "资料", doc_count=2, chunk_count=7), helper_for(root))])
    service = KnowledgeBaseService(manager, tmp_path / "staging")

    result = await service.list_kbs(page=1, page_size=20)

    item = result["items"][0]
    assert item["size_bytes"] == sum(len(data) for data in files.values())
    assert item["doc_count"] == 2
    assert item["chunk_count"] == 7


async def test_list_kbs_keeps_unknown_size_without_failing(tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    missing = tmp_path / "missing"
    unreadable = tmp_path / "unreadable"
    (unreadable / "nested").mkdir(parents=True)
    (unreadable / "nested" / "data.bin").write_bytes(b"x")
    real_scandir = dashboard.os.scandir

    def scandir(path):
        if Path(path) == unreadable / "nested":
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(dashboard.os, "scandir", scandir)
    manager = FakeManager(
        [
            (FakeKB("empty", "空库"), helper_for(empty)),
            (FakeKB("missing", "缺目录"), helper_for(missing)),
            (FakeKB("unreadable", "不可读"), helper_for(unreadable, "索引初始化失败")),
        ]
    )
    service = KnowledgeBaseService(manager, tmp_path / "staging")

    result = await service.list_kbs(page=1, page_size=20)

    items = {item["kb_id"]: item for item in result["items"]}
    assert items["empty"]["size_bytes"] == 0
    assert items["missing"]["size_bytes"] is None
    assert items["unreadable"]["size_bytes"] is None
    assert items["unreadable"]["init_error"] == "索引初始化失败"
    assert all("doc_count" in item and "chunk_count" in item for item in items.values())


def test_directory_size_skips_symlinks(tmp_path):
    root = tmp_path / "kb"
    root.mkdir()
    (root / "small.bin").write_bytes(b"x" * 5)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "large.bin").write_bytes(b"y" * 100)
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不允许创建目录符号链接")

    assert _directory_size(root) == 5
