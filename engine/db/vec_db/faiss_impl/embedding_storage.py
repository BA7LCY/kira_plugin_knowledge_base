# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 移植至独立知识库插件。
from __future__ import annotations

import os
import tempfile
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    import faiss

class EmbeddingStorage:
    def __init__(self, dimension: int, path: str | None = None) -> None:
        try:
            import faiss
        except ImportError:
            raise ImportError(
                "faiss 未安装。请使用 'pip install faiss-cpu' 或 'pip install faiss-gpu' 安装。",
            )
        self.dimension = dimension
        self.path = path
        self.index = None
        if path and os.path.exists(path):
            self.index = self._read_index(path)
            if self.index.d != dimension:
                raise ValueError("嵌入模型维度与现有索引不同，请使用原模型或重新建库。")
        else:
            if dimension <= 0:
                raise ValueError(
                    f"无效的嵌入向量维度: {dimension}。请检查该知识库使用的 Embedding "
                    "Provider 是否正确配置了 embedding_dimensions。",
                )
            base_index = faiss.IndexFlatL2(dimension)
            self.index = faiss.IndexIDMap(base_index)

    @staticmethod
    def _read_index(path: str) -> faiss.Index:
        """读取 Faiss 索引，兼容含非 ASCII 字符的 Windows 路径。"""
        import faiss

        if os.name == "nt" and not path.isascii():
            with open(path, "rb") as stream:
                return faiss.deserialize_index(np.frombuffer(stream.read(), dtype=np.uint8))
        return faiss.read_index(path)

    @staticmethod
    def _write_index(index: faiss.Index, path: str, *, durable: bool = False) -> None:
        """保存 Faiss 索引，兼容含非 ASCII 字符的 Windows 路径。"""
        import faiss

        dirname = os.path.dirname(path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)

        # 由 Python 打开本机路径，避免在系统目录中转中文路径。
        parent = dirname or "."
        with tempfile.NamedTemporaryFile(dir=parent, delete=False, suffix=".tmp") as stream:
            temp_path = stream.name
        try:
            if os.name == "nt" and not path.isascii():
                with open(temp_path, "wb") as stream:
                    stream.write(faiss.serialize_index(index))
            else:
                faiss.write_index(index, temp_path)
            if durable:
                with open(temp_path, "r+b") as stream:
                    os.fsync(stream.fileno())
            os.replace(temp_path, path)
            if durable and hasattr(os, "O_DIRECTORY"):
                fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    async def insert(self, vector: np.ndarray, id: int) -> None:
        """插入向量"""
        assert self.index is not None, "FAISS index is not initialized."
        if vector.shape[0] != self.dimension:
            raise ValueError(
                f"向量维度不匹配, 期望: {self.dimension}, 实际: {vector.shape[0]}",
            )
        self.index.add_with_ids(vector.reshape(1, -1), np.array([id], dtype=np.int64))
        await self.save_index()

    async def insert_batch(self, vectors: np.ndarray, ids: list[int]) -> None:
        """批量插入向量"""
        assert self.index is not None, "FAISS index is not initialized."
        if len(vectors.shape) != 2:
            raise ValueError(
                f"向量必须是二维数组, 当前维度: {len(vectors.shape)}",
            )
        if vectors.shape[1] != self.dimension:
            raise ValueError(
                f"向量维度不匹配, 期望: {self.dimension}, 实际: {vectors.shape[1]}",
            )
        self.index.add_with_ids(vectors, np.array(ids, dtype=np.int64))
        await self.save_index()

    async def search(self, vector: np.ndarray, k: int) -> tuple:
        """搜索向量

        接受 1D (d,) 或 2D (1, d) 向量，自动展平为 Faiss 期望的 (1, d)。
        """
        assert self.index is not None, "FAISS index is not initialized."
        with np.errstate(over="ignore", invalid="ignore"):
            vector = np.asarray(vector, dtype=np.float32).ravel()
        if not np.isfinite(vector).all():
            raise ValueError("查询向量包含非有限数值。")
        if vector.shape[0] != self.dimension:
            raise ValueError(
                f"向量维度不匹配, 期望: {self.dimension}, 实际: {vector.shape[0]}",
            )
        distances, indices = self.index.search(vector.reshape(1, -1), k)
        return distances, indices

    async def delete(self, ids: list[int]) -> None:
        """删除向量

        删除不存在的 ID 时 Faiss 会抛 RuntimeError。
        由于 remove_ids 为幂等操作，此处忽略该错误。
        """
        assert self.index is not None, "FAISS index is not initialized."
        try:
            self.index.remove_ids(np.array(ids, dtype=np.int64))
        except RuntimeError:
            # 幂等：删除已不存在的 ID，安全忽略
            pass
        await self.save_index()

    async def save_index(self) -> None:
        """保存索引（兼容含非 ASCII 字符的 Windows 路径）"""
        if self.index is None or not self.path:
            return
        self._write_index(self.index, self.path)
