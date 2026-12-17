# -*- coding: utf-8 -*-
"""倒数排名融合（RRF）。

公式：score(d) = Σ 1 / (k + rank_i(d))，k 默认 60。

为什么用 RRF 而不是加权求和：
稠密检索的分数是余弦相似度（0~1），BM25 的分数是无上界的实数，
两者量纲完全不同，直接加权需要先归一化，而归一化本身又要调参。
RRF 只看**排名**不看分数，天然免疫这个问题——
这也是它从 2009 年到现在一直是混合检索默认做法的原因。

参考：Cormack et al., SIGIR 2009.
"""

from __future__ import annotations

from app.rag.types import Hit


def rrf(lists: list[list[Hit]], k: int = 60, top_k: int = 5) -> list[Hit]:
    """把多路召回结果按 RRF 融合。

    lists 里每一路都应该是按相关性降序排好的。
    """
    scores: dict[str, float] = {}
    pool: dict[str, Hit] = {}
    for one in lists:
        for rank, hit in enumerate(one):
            scores[hit.chunk_id] = scores.get(hit.chunk_id, 0.0) + 1.0 / (k + rank + 1)
            # 保留第一次见到的正文，但把分数和来源记下来
            if hit.chunk_id not in pool:
                pool[hit.chunk_id] = hit

    merged = []
    # 两路都命中时单个 chunk 的 RRF 分数会翻倍，用它判断是不是 hybrid
    single = 1.0 / (k + 1)
    for cid, s in sorted(scores.items(), key=lambda kv: -kv[1]):
        h = pool[cid]
        h.rrf = s
        # channel 原来的写法是 if s > 0，但 RRF 分数恒为正，
        # 等于无条件覆盖成 hybrid，召回通道的信息全丢了。
        # 改成：分数超过单路理论上限才算两路都命中。
        if s > single * 1.0001:
            h.channel = "hybrid"
        merged.append(h)
    return merged[:top_k]
