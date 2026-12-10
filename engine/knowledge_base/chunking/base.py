# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
"""文档分块器基类

定义了文档分块处理的抽象接口。
"""

from abc import ABC, abstractmethod


def validate_chunk_geometry(chunk_size: int, chunk_overlap: int) -> None:
    """校验选好默认值后的分块参数。"""
    if (
        type(chunk_size) is not int
        or type(chunk_overlap) is not int
        or not 0 <= chunk_overlap < chunk_size
    ):
        raise ValueError("相邻块的重叠字数必须小于块大小。")


class BaseChunker(ABC):
    """分块器基类

    所有分块器都应该继承此类并实现 chunk 方法。
    """

    @abstractmethod
    async def chunk(self, text: str, **kwargs) -> list[str]:
        """将文本分块

        Args:
            text: 输入文本

        Returns:
            list[str]: 分块后的文本列表

        """
