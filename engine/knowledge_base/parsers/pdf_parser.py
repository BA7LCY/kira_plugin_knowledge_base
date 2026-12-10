# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
"""PDF 文件解析器

支持解析 PDF 文件中的文本和图片资源。
"""

from pathlib import Path, PurePosixPath

from pypdf import PdfReader

from ..import_budget import (
    ImportLimitError, MAX_IMAGE_PIXELS, MAX_MEDIA_BYTES, MAX_MEDIA_ITEMS, MAX_PDF_PAGES,
    MAX_TEXT_BYTES, check_extracted_text, open_source, utf8_size,
)
from .base import (
    BaseParser,
    MediaItem,
    ParseResult,
)


class PDFParser(BaseParser):
    """PDF 文档解析器

    提取 PDF 中的文本内容和嵌入的图片资源。
    """

    async def parse(self, file_content: bytes | Path, file_name: str) -> ParseResult:
        """解析 PDF 文件

        Args:
            file_content: 文件内容
            file_name: 文件名

        Returns:
            ParseResult: 包含文本和图片的解析结果

        """
        with open_source(file_content) as source:
            return self._extract(PdfReader(source))

    def _extract(self, reader: PdfReader) -> ParseResult:
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ImportLimitError("PDF 超过 4096 页，请拆分后重试。")
        text_parts = []
        media_items = []
        text_remaining = MAX_TEXT_BYTES
        media_remaining = MAX_MEDIA_BYTES
        image_attempts = 0

        # 提取文本
        for page in reader.pages:
            text = page.extract_text()
            if text:
                text_remaining -= 2 if text_parts else 0
                text_remaining -= utf8_size(text, text_remaining, "PDF 正文超过 32 MiB，请拆分后重试。")
                text_parts.append(text)

        # 提取图片
        image_counter = 0
        for page_num, page in enumerate(reader.pages):
            try:
                # 安全检查 Resources
                if "/Resources" not in page:
                    continue

                resources = page["/Resources"]
                if not resources or "/XObject" not in resources:  # type: ignore
                    continue

                xobjects = resources["/XObject"].get_object()  # type: ignore
                if not xobjects:
                    continue

                for obj_name in xobjects:
                    try:
                        obj = xobjects[obj_name]

                        if obj.get("/Subtype") != "/Image":
                            continue

                        image_attempts += 1
                        if image_attempts > MAX_MEDIA_ITEMS:
                            raise ImportLimitError("PDF 图片数量超过 2048 张，请拆分后重试。")
                        if int(obj.get("/Width", 0)) * int(obj.get("/Height", 0)) > MAX_IMAGE_PIXELS:
                            raise ImportLimitError("PDF 单张图片超过 6400 万像素，请缩小后重试。")
                        if obj.get("/Filter") == "/DCTDecode":
                            # 单一 JPEG 过滤器返回原编码字节，不重复压缩。
                            image_data = obj.get_data()
                            suffix = ".jpg"
                            mime_type = "image/jpeg"
                        else:
                            # Flate 等流的 get_data 只是像素；由 pypdf 生成完整图片。
                            image = page.images[obj_name]
                            image_data = image.data
                            suffix = PurePosixPath(image.name).suffix.lower()
                            mime_type = {
                                ".png": "image/png",
                                ".jpg": "image/jpeg",
                                ".jpeg": "image/jpeg",
                                ".tif": "image/tiff",
                                ".tiff": "image/tiff",
                                ".jp2": "image/jp2",
                            }.get(suffix)
                        if not image_data or not mime_type:
                            continue

                        media_remaining -= len(image_data)
                        if media_remaining < 0:
                            raise ImportLimitError("PDF 提取图片合计超过 128 MiB，请拆分后重试。")
                        image_counter += 1
                        media_items.append(
                            MediaItem(
                                media_type="image",
                                file_name=f"page_{page_num}_img_{image_counter}{suffix}",
                                content=image_data,
                                mime_type=mime_type,
                            ),
                        )
                    except ImportLimitError:
                        raise
                    except Exception:
                        # 单个图片提取失败不影响整体
                        continue
            except ImportLimitError:
                raise
            except Exception:
                # 页面处理失败不影响其他页面
                continue

        full_text = "\n\n".join(text_parts)
        check_extracted_text(full_text)
        return ParseResult(text=full_text, media=media_items)
