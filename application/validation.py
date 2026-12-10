"""校验界面参数，避免无效的并发数或分块大小造成挂起。"""

from .dashboard import KnowledgeBaseServiceError
from ..engine.knowledge_base.chunking.base import validate_chunk_geometry


def checked(data, *, partial_chunks=False):
    if not isinstance(data, dict):
        raise KnowledgeBaseServiceError("请使用有效的表单。")
    data = dict(data)
    for key, lo, hi in [
        ("chunk_size", 1, 100000),
        ("chunk_overlap", 0, 99999),
        ("batch_size", 1, 2048),
        ("tasks_limit", 1, 128),
        ("max_retries", 1, 20),
        ("top_k", 1, 1000),
        ("top_k_fusion", 1, 1000),
        ("top_k_dense", 1, 10000),
        ("top_k_sparse", 1, 10000),
        ("top_m_final", 1, 1000),
    ]:
        if key not in data:
            continue
        val = data[key]
        if val is None:
            # 导入任务已有默认值，不把显式空选项交给后台批处理。
            if key in ("batch_size", "tasks_limit", "max_retries"):
                del data[key]
            continue
        if (
            type(val) not in (int, str)
            or not str(val).isdecimal()
            or not lo <= int(val) <= hi
        ):
            raise KnowledgeBaseServiceError(f"{key} 需要填写 {lo} 到 {hi} 的整数。")
        data[key] = int(val)
    if not partial_chunks and ("chunk_overlap" in data or "chunk_size" in data):
        size, overlap = data.get("chunk_size"), data.get("chunk_overlap")
        try:
            validate_chunk_geometry(512 if size is None else size, 50 if overlap is None else overlap)
        except ValueError as exc:
            raise KnowledgeBaseServiceError(str(exc)) from exc
    if "query" in data and (
        not isinstance(data["query"], str) or not data["query"].strip()
    ):
        raise KnowledgeBaseServiceError("查询不能为空。")
    return data
