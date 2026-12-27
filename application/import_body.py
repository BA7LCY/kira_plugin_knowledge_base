"""在 KiraAI 路由内约束实际导入字节，不改宿主中间件。"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, suppress

from fastapi import HTTPException, Request
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import parse_options_header
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from ..engine.concurrency import finish_write
from ..engine.knowledge_base.import_budget import (
    ImportLimitError, MAX_BODY_SECONDS, MAX_MULTIPART_BYTES, run_import_worker,
)


def _check_length(request: Request, limit: int | None, *, required: bool = False) -> None:
    value = request.headers.get("content-length")
    if value is None:
        if required:
            raise HTTPException(411, "文件上传需要 Content-Length。请使用插件页面或支持的客户端。")
        return
    if not value.isascii() or not value.isdecimal():
        raise HTTPException(400, "无效的 Content-Length。")
    if limit is None:
        return
    digits = value.lstrip("0") or "0"
    if len(digits) > len(str(limit)) or int(digits) > limit:
        raise ImportLimitError(f"导入请求超过 {limit} 字节，未接纳任务。")


async def _limited_stream(request: Request, limit: int | None):
    received = 0
    async for block in request.stream():
        received += len(block)
        if limit is not None and received > limit:
            raise ImportLimitError(f"导入请求超过 {limit} 字节，未接纳任务。")
        yield block


async def read_import_json(request: Request, max_bytes: int):
    _check_length(request, max_bytes)
    body = bytearray()
    try:
        async with asyncio.timeout(MAX_BODY_SECONDS):
            async for block in _limited_stream(request, max_bytes):
                body.extend(block)
    except TimeoutError as exc:
        raise HTTPException(408, "等待导入请求超时，未接纳任务。") from exc
    except ClientDisconnect as exc:
        raise HTTPException(400, "导入请求已中断，未接纳任务。") from exc
    return await run_import_worker(json.loads, body)


@asynccontextmanager
async def read_import_form(
    request: Request,
    *,
    max_bytes: int | None = None,
    unlimited: bool = False,
    timeout_seconds: float | None = MAX_BODY_SECONDS,
):
    limit = None if unlimited else (MAX_MULTIPART_BYTES if max_bytes is None else max_bytes)
    if parse_options_header(request.headers.get("content-type", ""))[0] != b"multipart/form-data":
        raise HTTPException(400, "Content-Type 须为 multipart/form-data。")
    _check_length(request, limit, required=True)
    parser = MultiPartParser(request.headers, _limited_stream(request, limit))
    try:
        if timeout_seconds is None:
            form = await parser.parse()
        else:
            async with asyncio.timeout(timeout_seconds):
                form = await parser.parse()
    except BaseException as exc:
        # 早期 Starlette 只对 MultiPartException 关闭未完成的暂存句柄。
        for handle in getattr(parser, "_files_to_close_on_error", ()):
            with suppress(OSError):
                handle.close()
        if isinstance(exc, TimeoutError):
            raise HTTPException(408, "等待上传超时，未接纳任务。") from exc
        if isinstance(exc, (MultipartParseError, MultiPartException, ClientDisconnect)):
            raise HTTPException(400, "无法读取上传表单，未接纳任务。") from exc
        raise
    try:
        yield form
    finally:
        await finish_write(form.close(), operation="关闭知识库上传表单")
