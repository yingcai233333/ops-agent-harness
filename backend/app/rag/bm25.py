# -*- coding: utf-8 -*-
"""稀疏检索（BM25 + jieba）。

为什么单靠向量不够：
运维场景里最值钱的查询词往往是**精确字符串**——
RegionTooBusy、hbase.hregion.memstore.flush.size、ALM-19033、REGIONSERVER-12。
向量模型会把它们压成语义近似，反而丢掉字面区分度；
BM25 按词命中，正好补这个盲区。

中文必须分词：不分词的话整句是一个 token，BM25 退化成精确匹配。
"""

from __future__ import annotations

from rank_bm25 import BM25Okapi

from app.rag.types import Chunk, Hit


def tokenize(text: str) -> list[str]:
    """中文用搜索模式分词，英文和数字保持原样。"""
    # 只有检索手册才需要分词，纯指标诊断和证据演示无需加载词典。
    import jieba

    out = []
    for tok in jieba.cut_for_search(text.lower()):
        tok = tok.strip()
        if tok and not tok.isspace():
            out.append(tok)
    return out


class BM25Index:
    """内存中的 BM25 索引。

    小型本地手册按需分词并复用索引。需要按快照发布时使用独立的检索路径。
    """

    def __init__(self, chunks: list[Chunk]) -> None:
        self.chunks = chunks
        self.corpus = [tokenize(c.embed_text) for c in chunks]
        self.bm25 = BM25Okapi(self.corpus) if self.corpus else None

    def search(self, query: str, top_k: int = 20) -> list[Hit]:
        if not self.bm25:
            return []
        q = tokenize(query)
        if not q:
            return []
        scores = self.bm25.get_scores(q)
        order = sorted(range(len(scores)), key=lambda i: -scores[i])[:top_k]
        hits = []
        for i in order:
            if scores[i] <= 0:
                continue
            c = self.chunks[i]
            hits.append(
                Hit(
                    chunk_id=c.chunk_id,
                    text=c.text,
                    heading_path=c.heading_path,
                    source=c.source,
                    title=c.title,
                    score=float(scores[i]),
                    channel="sparse",
                )
            )
        return hits
