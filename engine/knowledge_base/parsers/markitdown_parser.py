# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
import os
from pathlib import Path
from zipfile import ZipFile, is_zipfile

from markitdown_no_magika import MarkItDown, StreamInfo

from ..import_budget import (
    ImportLimitError, MAX_ARCHIVE_ENTRIES, MAX_ARCHIVE_EXPANDED_BYTES, MAX_TEXT_BYTES,
    check_extracted_text, open_source,
)
from .base import (
    BaseParser,
    ParseResult,
)


class MarkitdownParser(BaseParser):
    """解析 docx, xls, xlsx 格式"""

    async def parse(self, file_content: bytes | Path, file_name: str) -> ParseResult:
        extension = os.path.splitext(file_name)[1].lower()
        with open_source(file_content) as stream:
            # 转换器也可能按内容识别封装格式，不只看后缀。
            if extension in {".docx", ".xlsx", ".epub"} or is_zipfile(stream):
                with ZipFile(stream) as archive:
                    members = archive.infolist()
                    if len(members) > MAX_ARCHIVE_ENTRIES:
                        raise ImportLimitError("文档包条目超过 10000 个，请拆分后重试。")
                    if sum(member.file_size for member in members) > MAX_ARCHIVE_EXPANDED_BYTES:
                        raise ImportLimitError("文档包声明的解封大小超过 256 MiB，请拆分后重试。")
            elif extension in {".txt", ".md", ".markdown", ".adoc", ".rst"}:
                stream.seek(0, os.SEEK_END)
                if stream.tell() > MAX_TEXT_BYTES * 4:
                    raise ImportLimitError("文本解码输入超过 128 MiB，请拆分后重试。")
            stream.seek(0)
            md = MarkItDown(enable_plugins=False)
            result = md.convert(stream, stream_info=StreamInfo(extension=extension, filename=file_name))
        check_extracted_text(result.markdown)
        return ParseResult(
            text=result.markdown,
            media=[],
        )
