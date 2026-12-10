# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
"""文档分块模块"""

from .base import BaseChunker
from .fixed_size import FixedSizeChunker
from .markdown import MarkdownChunker

__all__ = [
    "BaseChunker",
    "FixedSizeChunker",
    "MarkdownChunker",
]
