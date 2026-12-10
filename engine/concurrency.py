"""短写操作的取消保护；调用方必须持有相应的写锁。"""
import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

from .ports import logger

_T = TypeVar("_T")


async def finish_write(
    write: Coroutine[Any, Any, _T], *, operation: str = "知识库提交",
) -> _T:
    """等待不能安全取消的操作真正结束，再释放外层库锁或导入名额。"""
    task = asyncio.create_task(write)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                # 多次取消也不能让未完成的提交脱离锁保护。
                continue
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.warning(f"请求取消后，{operation}失败：{type(error).__name__}")
        raise
