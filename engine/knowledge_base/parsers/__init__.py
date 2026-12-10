# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
"""文档解析器模块"""

from .base import BaseParser, MediaItem, ParseResult
from .epub_parser import EpubParser
from .pdf_parser import PDFParser
from .text_parser import TextParser

__all__ = [
    "BaseParser",
    "EpubParser",
    "MediaItem",
    "PDFParser",
    "ParseResult",
    "TextParser",
]
