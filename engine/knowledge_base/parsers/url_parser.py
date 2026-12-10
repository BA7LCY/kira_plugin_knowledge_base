# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
import asyncio
import ipaddress
import json
import re
from urllib.parse import urlsplit, urlunsplit

import aiohttp


MAX_URL_BYTES = 4096
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_TEXT_BYTES = 1024 * 1024
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
_INVALID_URL = "请填写有效的公开 HTTP(S) 网页地址（最多 4096 字节，不包含账号或密码）。"
_LOCAL_SUFFIXES = ("localhost", "local", "localdomain", "lan", "internal", "home.arpa")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class URLImportError(OSError):
    """只有不含请求数据与凭据的导入错误可以进入任务状态。"""


def normalize_public_url(value: object) -> str:
    """只校验可判定的 URL 与目标；域名解析和网页跳转由 Tavily 完成。"""
    if not isinstance(value, str) or not 0 < len(value) <= MAX_URL_BYTES:
        raise ValueError(_INVALID_URL)
    try:
        if len(value.encode("utf-8")) > MAX_URL_BYTES or re.search(r"[\s\x00-\x1f\x7f\\]", value):
            raise ValueError
        parsed = urlsplit(value)
        host, port = parsed.hostname, parsed.port
        if (
            parsed.scheme not in ("http", "https")
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or "%" in host
            or parsed.netloc.endswith(":")
            or (parsed.netloc.startswith("[") and not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", parsed.netloc))
            or port == 0
        ):
            raise ValueError
        host = host.removesuffix(".")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            if parsed.netloc.startswith("["):
                # 不把无法解析的括号地址改写成普通 DNS 域名。
                raise ValueError from None
            host = host.encode("idna").decode("ascii").lower()
            labels = host.split(".")
            if (
                len(host) > 253
                or len(labels) < 2
                or not all(_DNS_LABEL.fullmatch(label) for label in labels)
                or re.fullmatch(r"[0-9]+|0x[0-9a-f]+", labels[-1])
                or any(host == suffix or host.endswith("." + suffix) for suffix in _LOCAL_SUFFIXES)
            ):
                raise ValueError from None
            authority = host
        else:
            address = getattr(ip, "ipv4_mapped", None) or ip
            if (
                not address.is_global or address.is_multicast or address.is_reserved
                or getattr(address, "is_site_local", False)
            ):
                raise ValueError
            authority = f"[{ip}]" if ip.version == 6 else str(ip)
        if port is not None:
            authority += f":{port}"
        # 片段只供浏览器定位，不交给第三方；查询参数仍用于实际提取。
        normalized = urlunsplit((parsed.scheme, authority, parsed.path, parsed.query, ""))
        if len(normalized.encode("utf-8")) > MAX_URL_BYTES:
            raise ValueError
        return normalized
    except ValueError:
        raise ValueError(_INVALID_URL) from None


async def extract_text_from_url(url: str, tavily_key: str) -> str:
    """使用上游传入的一把密钥向固定接口取网页正文，不在解析器内轮换。"""
    url = normalize_public_url(url)
    headers = {"Authorization": f"Bearer {tavily_key}", "Accept-Encoding": "identity"}
    payload = {"urls": [url], "extract_depth": "basic"}
    try:
        async with aiohttp.ClientSession(trust_env=True, auto_decompress=False) as session:
            async with session.post(
                TAVILY_EXTRACT_URL, json=payload, headers=headers,
                timeout=aiohttp.ClientTimeout(total=30), allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise URLImportError(f"Tavily 网页提取失败（HTTP {response.status}）。")
                if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
                    raise URLImportError("Tavily 返回了不支持的压缩响应，请改用文件上传。")
                if response.content_length is not None and response.content_length > MAX_RESPONSE_BYTES:
                    raise URLImportError("Tavily 网页响应超过 4 MiB，请改用文件上传。")
                body = bytearray()
                async for block in response.content.iter_chunked(64 * 1024):
                    if len(body) + len(block) > MAX_RESPONSE_BYTES:
                        raise URLImportError("Tavily 网页响应超过 4 MiB，请改用文件上传。")
                    body.extend(block)
    except asyncio.TimeoutError:
        raise URLImportError("Tavily 网页提取超时，请稍后重试。") from None
    except aiohttp.ClientError:
        raise URLImportError("无法连接 Tavily 网页提取服务，请检查网络后重试。") from None

    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise URLImportError("Tavily 网页响应不是有效的 JSON。") from None
    results = data.get("results") if isinstance(data, dict) else None
    if results == []:
        raise URLImportError("Tavily 没有提取到网页正文。")
    if not isinstance(results, list) or not isinstance(results[0], dict):
        raise URLImportError("Tavily 网页响应格式错误。")
    text = results[0].get("raw_content")
    if not isinstance(text, str):
        raise URLImportError("Tavily 网页响应缺少有效正文。")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError:
        raise URLImportError("Tavily 网页正文编码无效。") from None
    if size > MAX_TEXT_BYTES:
        raise URLImportError("Tavily 网页正文超过 1 MiB，请改用文件上传。")
    if not text.strip():
        raise URLImportError("Tavily 没有提取到网页正文。")
    return text
