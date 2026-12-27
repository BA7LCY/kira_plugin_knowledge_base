"""KiraAI 模型适配：插件只保存模型引用，不复制供应商地址或密钥。"""

import asyncio
import math
from dataclasses import dataclass
from numbers import Real
from pathlib import Path
from types import SimpleNamespace
from ..engine.knowledge_base.index_identity import model_identity
from ..engine.ports import EmbeddingProvider
from .tavily_keys import TavilyKeys


_FLOAT32_MAX = float.fromhex("0x1.fffffep+127")


def _embedding_rows(
    vectors: object, count: int, dimension: int | None = None,
) -> list[list[float]]:
    error = "嵌入结果数量、维度或数值异常，请检查当前模型。"
    if not isinstance(vectors, (list, tuple)) or len(vectors) != count:
        raise ValueError(error)
    result = []
    for row in vectors:
        if not isinstance(row, (list, tuple)) or not row:
            raise ValueError(error)
        if dimension is None:
            dimension = len(row)
        if len(row) != dimension:
            raise ValueError(error)
        numbers = []
        for item in row:
            if isinstance(item, bool) or not isinstance(item, Real):
                raise ValueError(error)
            try:
                number = float(item)
            except (OverflowError, TypeError, ValueError):
                raise ValueError(error) from None
            if not math.isfinite(number) or abs(number) > _FLOAT32_MAX:
                raise ValueError(error)
            numbers.append(number)
        result.append(numbers)
    return result


class KiraEmbedding(EmbeddingProvider):
    def __init__(self, client, dimension):
        self.client = client
        self.dimension = dimension

    def get_dim(self):
        return self.dimension

    async def get_embeddings(self, texts):
        return _embedding_rows(await self.client.embed(texts), len(texts), self.dimension)


@dataclass(frozen=True)
class Rank:
    index: int
    relevance_score: float


class KiraRerank:
    def __init__(self, client):
        self.client = client

    async def rerank(self, query, documents, top_n=None):
        rows = await self.client.rerank(query=query, documents=documents, top_n=top_n)
        result = []
        seen = set()
        for row in rows:
            index, score = row.index, float(row.score)
            if (
                type(index) != int
                or not 0 <= index < len(documents)
                or index in seen
                or not math.isfinite(score)
            ):
                raise ValueError("重排模型返回了无效的候选编号或分数。")
            seen.add(index)
            result.append(Rank(index, score))
        return result


class KiraChat:
    def __init__(self, client):
        self.client = client

    async def text_chat(self, prompt, system_prompt, **kwargs):
        from core.provider import LLMRequest

        reply = await self.client.chat(
            LLMRequest(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ]
            )
        )
        if getattr(reply, "status", "success") != "success" or not reply.text_response:
            raise ValueError("对话模型没有成功返回答案，请检查 KiraAI 的模型配置。")
        return SimpleNamespace(completion_text=reply.text_response)


class KiraProviders:
    def __init__(self, ctx, data_dir: Path):
        self.ctx = ctx
        # 宿主通过直接调用者识别插件，数据目录只能在已注册的入口解析。
        self.tavily = TavilyKeys(data_dir / "tavily_key.txt", self._fallback_tavily_key)
        self._cache = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def ref(kind, info):
        return f"{kind}:{info.provider_id}:{info.model_id}"

    def catalog(self):
        manager = self.ctx.provider_mgr
        out = {"embedding": [], "rerank": [], "llm": [], "defaults": {}}
        for kind in ("embedding", "rerank", "llm"):
            try:
                out["defaults"][kind] = self.ref(
                    kind, manager.get_default_model_info("default_" + kind)
                )
            except (ValueError, KeyError, AttributeError):
                pass
        for pid in manager.get_all_providers():
            for info in manager.get_model_infos(pid):
                kind = info.model_type.value
                if kind in ("embedding", "rerank", "llm"):
                    out[kind].append(
                        {
                            "id": self.ref(kind, info),
                            "name": f"{info.provider_name} / {info.model_name}",
                        }
                    )
        return out

    def describe_model(self, ref, dimension=0):
        """Return provider availability and fingerprint without calling a model."""
        if not isinstance(ref, str) or len(parts := ref.split(":", 2)) != 3:
            return {"available": False, "fingerprint": None}
        kind, pid, mid = parts
        if kind not in ("embedding", "rerank", "llm"):
            return {"available": False, "fingerprint": None}
        try:
            client = self.ctx.provider_mgr.get_model_client(pid, mid, kind)
        except Exception:
            return {"available": False, "fingerprint": None}
        if client is None:
            return {"available": False, "fingerprint": None}
        if kind != "embedding" or not isinstance(dimension, int) or dimension <= 0:
            return {"available": True, "fingerprint": None}
        try:
            identity = model_identity(
                ref, SimpleNamespace(client=client, get_dim=lambda: dimension)
            )
        except Exception:
            return {"available": True, "fingerprint": None}
        return {
            "available": True,
            "fingerprint": identity.get("fingerprint"),
            "legacy": identity.get("legacy"),
            "connection": identity.get("connection"),
            "label": identity.get("label"),
            "dimension": identity.get("dimension"),
        }

    async def get_provider_by_id(self, ref):
        if not isinstance(ref, str) or len(parts := ref.split(":", 2)) != 3:
            return None
        kind, pid, mid = parts
        if kind not in ("embedding", "rerank", "llm"):
            return None
        async with self._lock:
            client = self.ctx.provider_mgr.get_model_client(pid, mid, kind)
            if client is None:
                return None
            info = client.model
            # 不让每个新客户端都触发 FAISS 重开；变更实际模型名则重新探测。
            signature = (
                id(self.ctx.provider_mgr.get_all_providers().get(pid)),
                info.model_name,
                repr(info.model_config),
            )
            cached = self._cache.get(ref)
            if cached and cached[0] == signature:
                cached[1].client = client
                return cached[1]
            if kind == "embedding":
                probe = _embedding_rows(await client.embed(["astrbot"]), 1)
                model = KiraEmbedding(client, len(probe[0]))
            elif kind == "rerank":
                model = KiraRerank(client)
            else:
                model = KiraChat(client)
            self._cache[ref] = signature, model
            return model

    def _fallback_tavily_key(self):
        try:
            cfg = self.ctx.plugin_mgr.get_plugin_config("search") or {}
            value = (cfg.get("section_source") or {}).get("tavily_key") or cfg.get("tavily_key")
        except Exception:
            return None
        return value.strip() if isinstance(value, str) and value.strip() else None

    def next_tavily_key(self):
        return self.tavily.next_key()
