# SPDX-License-Identifier: AGPL-3.0-or-later
# 来源：AstrBot 4362d7b42；2026-12-05 适配独立插件的请求、目录与生命周期。
import base64
import traceback
from io import BytesIO
from typing import TYPE_CHECKING

from ..engine.ports import logger
from ..engine.knowledge_base.kb_helper import KBHelper
from ..engine.knowledge_base.kb_mgr import KnowledgeBaseManager
from ..engine.db.vec_db.faiss_impl.embedding_storage import EmbeddingStorage

if TYPE_CHECKING:
    from ..engine.db.vec_db.faiss_impl import FaissVecDB


async def generate_tsne_visualization(
    query: str,
    kb_names: list[str],
    kb_manager: KnowledgeBaseManager,
) -> str | None:
    """生成 t-SNE 可视化图片

    Args:
        query: 查询文本
        kb_names: 知识库名称列表
        kb_manager: 知识库管理器

    Returns:
        图片路径或 None

    """
    try:
        import faiss
        import matplotlib  # type: ignore[reportMissingImports]
        import numpy as np

        matplotlib.use("Agg")  # 使用非交互式后端
        import matplotlib.pyplot as plt  # type: ignore[reportMissingImports]
        from matplotlib import font_manager  # type: ignore[reportMissingImports]
        from sklearn.manifold import TSNE  # type: ignore[reportMissingImports]
    except ImportError as e:
        raise Exception(
            "绘制分布图需要 matplotlib 和 scikit-learn，普通检索不受影响。",
        ) from e

    try:
        # 只画第一个能查到的库；其余库名只用于提示，避免让人以为图画了全部库
        kb_helper: KBHelper | None = None
        found_count = 0
        for kb_name in kb_names:
            helper = await kb_manager.get_kb_by_name(kb_name)
            if helper:
                found_count += 1
                if kb_helper is None:
                    kb_helper = helper

        if not kb_helper:
            logger.warning("未找到知识库")
            return None

        kb = kb_helper.kb
        index_path = kb_helper.kb_dir / "index.faiss"

        # 读取 FAISS 索引
        if not index_path.exists():
            logger.warning(f"FAISS 索引不存在: {index_path!s}")
            return None

        index = EmbeddingStorage._read_index(str(index_path))

        if index.ntotal == 0:
            logger.warning("索引为空")
            return None

        # 提取所有向量
        logger.info(f"提取 {index.ntotal} 个向量用于可视化...")
        if isinstance(index, faiss.IndexIDMap):
            base_index = faiss.downcast_index(index.index)
            if hasattr(base_index, "reconstruct_n"):
                vectors = base_index.reconstruct_n(0, index.ntotal)
            else:
                vectors = np.zeros((index.ntotal, index.d), dtype=np.float32)
                for i in range(index.ntotal):
                    base_index.reconstruct(i, vectors[i])
        elif hasattr(index, "reconstruct_n"):
            vectors = index.reconstruct_n(0, index.ntotal)
        else:
            vectors = np.zeros((index.ntotal, index.d), dtype=np.float32)
            for i in range(index.ntotal):
                index.reconstruct(i, vectors[i])

        # 获取查询向量
        vec_db: FaissVecDB = kb_helper.vec_db  # type: ignore
        embedding_provider = vec_db.embedding_provider
        query_embedding = await embedding_provider.get_embedding(query)
        query_vector = np.array([query_embedding], dtype=np.float32)

        # 合并所有向量和查询向量
        all_vectors = np.vstack([vectors, query_vector])

        # t-SNE 降维
        logger.info("开始 t-SNE 降维...")
        perplexity = min(30, all_vectors.shape[0] - 1)
        tsne = TSNE(n_components=2, random_state=42, perplexity=perplexity)
        vectors_2d = tsne.fit_transform(all_vectors)

        # 分离知识库向量和查询向量
        kb_vectors_2d = vectors_2d[:-1]
        query_vector_2d = vectors_2d[-1]

        # 可视化
        logger.info("生成可视化图表...")
        # matplotlib 自带字体没有中文，先找系统里的中文字体；找不到就退回英文标注，不出方块
        cjk_font = None
        for font_name in (
            "Microsoft YaHei",
            "SimHei",
            "PingFang SC",
            "Hiragino Sans GB",
            "Noto Sans CJK SC",
            "Source Han Sans SC",
            "WenQuanYi Zen Hei",
        ):
            if any(item.name == font_name for item in font_manager.fontManager.ttflist):
                cjk_font = font_name
                break
        if cjk_font:
            plt.rcParams["font.sans-serif"] = [cjk_font, "DejaVu Sans"]
            plt.rcParams["axes.unicode_minus"] = False
        labels = (
            {
                "kb_vectors": "知识库向量",
                "query": "查询",
                "colorbar": "向量序号",
                "x": "t-SNE 维度 1",
                "y": "t-SNE 维度 2",
                "title": "t-SNE 分布图：查询在知识库中的位置",
                "detail": f"（{index.ntotal} 个向量，{index.d} 维，知识库：{kb.kb_name}）",
                "only_first": "本次只画出第一个库",
            }
            if cjk_font
            else {
                "kb_vectors": "Knowledge Base Vectors",
                "query": "Query",
                "colorbar": "Vector Index",
                "x": "t-SNE Dimension 1",
                "y": "t-SNE Dimension 2",
                "title": "t-SNE Visualization: Query in Knowledge Base",
                "detail": f"({index.ntotal} vectors, {index.d} dimensions, KB: {kb.kb_name})",
                "only_first": "only the first KB is drawn",
            }
        )

        plt.figure(figsize=(14, 10))

        # 绘制知识库向量
        scatter = plt.scatter(
            kb_vectors_2d[:, 0],
            kb_vectors_2d[:, 1],
            alpha=0.5,
            s=40,
            c=range(len(kb_vectors_2d)),
            cmap="viridis",
            label=labels["kb_vectors"],
        )

        # 绘制查询向量（红色 X）
        plt.scatter(
            query_vector_2d[0],
            query_vector_2d[1],
            c="red",
            s=300,
            marker="X",
            edgecolors="black",
            linewidths=2,
            label=labels["query"],
            zorder=5,
        )

        # 添加查询文本标注
        plt.annotate(
            labels["query"],
            (query_vector_2d[0], query_vector_2d[1]),
            xytext=(10, 10),
            textcoords="offset points",
            fontsize=10,
            bbox={"boxstyle": "round,pad=0.5", "fc": "yellow", "alpha": 0.7},
            arrowprops={"arrowstyle": "->", "connectionstyle": "arc3,rad=0"},
        )

        plt.colorbar(scatter, label=labels["colorbar"])
        title = f"{labels['title']}\n{labels['detail']}"
        if found_count > 1:
            if cjk_font:
                title += f"（多库检索时{labels['only_first']}）"
            else:
                title += f" (when searching several KBs, {labels['only_first']})"
        plt.title(title, fontsize=14, pad=20)
        plt.xlabel(labels["x"], fontsize=12)
        plt.ylabel(labels["y"], fontsize=12)
        plt.grid(True, alpha=0.3)
        # 点少的时候查询标注容易和右上角图例叠在一起，交给 matplotlib 自己选空位
        plt.legend(fontsize=10, loc="best")

        # base64 编码图片返回
        buffer = BytesIO()
        plt.savefig(buffer, format="png", dpi=150, bbox_inches="tight")
        plt.close()
        buffer.seek(0)
        img_base64 = base64.b64encode(buffer.read()).decode("utf-8")
        return img_base64

    except Exception as e:
        logger.error(f"生成 t-SNE 可视化时出错: {e}")
        logger.error(traceback.format_exc())
        return None