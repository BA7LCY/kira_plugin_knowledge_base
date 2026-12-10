"""公开可复现的模型替身：只检验工程一致性，不声称等同生产语义模型。"""

import hashlib
import math
import re
from collections import Counter
from types import SimpleNamespace
from ..engine.ports import EmbeddingProvider


def terms(text):
    tokens = []
    for part in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text.casefold()):
        if part.isascii():
            tokens.append(part)
        else:
            tokens.extend(
                part[i : i + n] for n in (1, 2) for i in range(len(part) - n + 1)
            )
    return Counter(tokens)


class OfflineEmbedding(EmbeddingProvider):
    def get_dim(self):
        return 256

    async def get_embeddings(self, texts):
        vectors = []
        for text in texts:
            v = [0.0] * self.get_dim()
            for term, count in terms(text).items():
                slot = int.from_bytes(
                    hashlib.blake2s(term.encode(), digest_size=4).digest(), "big"
                )
                v[slot % len(v)] += math.log1p(count) * (1 if slot & 256 else -1)
            norm = math.sqrt(sum(n * n for n in v)) or 1
            vectors.append([n / norm for n in v])
        return vectors


class OfflineRank:
    async def rerank(self, query, documents, top_n=None):
        target = terms(query)

        def score(t):
            doc = terms(t)
            return sum(min(count, doc[word]) for word, count in target.items()) / max(
                1, sum(target.values())
            )

        ranked = [
            SimpleNamespace(index=i, relevance_score=score(t))
            for i, t in enumerate(documents)
        ]
        return sorted(ranked, key=lambda r: -r.relevance_score)[:top_n]


class Providers:
    def __init__(self):
        self.ep, self.rp = OfflineEmbedding(), OfflineRank()

    async def get_provider_by_id(self, ref):
        return {"dense": self.ep, "rank": self.rp}.get(ref)

    def next_tavily_key(self):
        return None
