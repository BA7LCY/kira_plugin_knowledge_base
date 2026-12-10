"""知识库导入预算：只限制资源消耗，不修改已接纳资料的内容。"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path
from typing import BinaryIO

from ..concurrency import finish_write

MIB = 1024 * 1024
# AstrBot 4362d7b42 的知识库请求覆盖通用 128 MiB，给 multipart 多预留 1 MiB。
MAX_UPLOAD_BYTES = 512 * MIB
MAX_MULTIPART_BYTES = MAX_UPLOAD_BYTES + MIB
# JSON 会整体解码，预分块沿用上游通用请求预算，网页只需要短参数。
MAX_IMPORT_JSON_BYTES = 128 * MIB
MAX_URL_JSON_BYTES = MIB
MAX_BODY_SECONDS = 600
MAX_IMPORT_JOBS = 3
MAX_IMPORT_DOCUMENTS = 1000
MAX_TERMINAL_TASKS = 128
TERMINAL_TASK_SECONDS = 3600

MAX_ARCHIVE_ENTRIES = 10000
MAX_ARCHIVE_EXPANDED_BYTES = 256 * MIB
MAX_PDF_PAGES = 4096
MAX_IMAGE_PIXELS = 64_000_000
MAX_MEDIA_ITEMS = 2048
MAX_MEDIA_BYTES = 128 * MIB
MAX_TEXT_BYTES = 32 * MIB
MAX_TEXT_LINES = 262144
MAX_CHUNKS = 32768
MAX_CHUNK_BYTES = 64 * MIB


class ImportLimitError(ValueError):
    """超出导入预算且未截断原资料。"""


class ImportBusyError(ValueError):
    """在途导入已满，可以稍后重试。"""


async def run_import_worker(work, *args, **kwargs):
    # 线程无法被协程取消；退出前仍持有名额和暂存文件。
    return await finish_write(asyncio.to_thread(work, *args, **kwargs), operation="知识库导入处理")


def open_source(source: bytes | Path) -> BinaryIO:
    return source.open("rb") if isinstance(source, Path) else io.BytesIO(source)


def utf8_size(text: str, limit: int, message: str) -> int:
    # 字符数是 UTF-8 字节数的下界；先淘汰明显超限的文本。
    if len(text) > limit:
        raise ImportLimitError(message)
    size = len(text) if text.isascii() else len(text.encode("utf-8"))
    if size > limit:
        raise ImportLimitError(message)
    return size


def check_extracted_text(text: str) -> None:
    utf8_size(text, MAX_TEXT_BYTES, "解析正文超过 32 MiB，文档未入库。请拆分后重试。")
    if text.count("\n") >= MAX_TEXT_LINES:
        raise ImportLimitError("解析正文行数过多，文档未入库。请拆分后重试。")


class ChunkBudget:
    """按实际产生的候选块计数，不改变上游分块顺序。"""

    def __init__(self):
        self.count = MAX_CHUNKS
        self.size = MAX_CHUNK_BYTES

    def add(self, chunk: str) -> None:
        if self.count <= 0:
            raise ImportLimitError("文档分块数超过 32768，未入库。请拆分资料或调整分块参数。")
        self.size -= utf8_size(chunk, self.size, "文档分块正文合计超过 64 MiB，未入库。请拆分后重试。")
        self.count -= 1

    def fork(self):
        # 算 Markdown 子块时先限制中间列表，再按补入标题后的实际长度计账。
        budget = ChunkBudget()
        budget.count, budget.size = self.count, self.size
        return budget


def check_chunks(chunks: list[str]) -> None:
    budget = ChunkBudget()
    for chunk in chunks:
        budget.add(chunk)
