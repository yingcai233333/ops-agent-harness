# -*- coding: utf-8 -*-
"""知识库：把切分、索引、检索串起来。

三条设计约束：

1. **两路召回都要**：BM25 保精确字符串（错误码、配置项、组件名），
   向量保语义（"写入变慢" vs "RPC 队列积压"）。融合用 RRF。

2. **懒加载**：首次查询时再切分手册、构建 BM25 索引。只在需要向量检索时加载模型。

3. **可替换**：向量库通过配置切换，本地 Chroma、生产 Milvus。
"""

from __future__ import annotations

from pathlib import Path
from threading import Lock

from app.core.config import get_settings
from app.rag.bm25 import BM25Index
from app.rag.embedder import Embedder
from app.rag.fusion import rrf
from app.rag.splitter import split_all
from app.rag.store import ChromaStore, MilvusStore, VectorStore


class KnowledgeBase:
    """进程内单例。"""

    def __init__(self) -> None:
        s = get_settings()
        root = Path(__file__).resolve().parents[3]  # 仓库根目录
        examples = root / "examples" / "kb"
        self.docs_dir = Path(s.rag_docs_dir) if s.rag_docs_dir else examples
        # 短小的示例也要可查。新编号用独立集合，避免旧向量指向不同的正文。
        bundled = self.docs_dir.resolve() == examples.resolve()
        self.split_version = 2 if bundled else 1
        self.collection = "kb_examples_v2" if bundled else "kb_chunks"
        self.chroma_path = s.rag_chroma_path or str(root / "data" / "chroma")
        self.backend = s.rag_vector_store
        self.model_name = s.rag_embedding_model
        self.device = s.rag_embedding_device
        self.recall = s.rag_recall
        self.default_top_k = s.rag_top_k

        self._chunks = None
        self._bm25: BM25Index | None = None
        self._store: VectorStore | None = None
        self._embedder: Embedder | None = None
        self._lock = Lock()
        self._dense_slot = Lock()

    # ---- 懒加载（加锁防止并发请求重复初始化）----
    @property
    def chunks(self):
        if self._chunks is None:
            with self._lock:
                if self._chunks is None:
                    self._chunks = split_all(self.docs_dir, version=self.split_version)
        return self._chunks

    @property
    def bm25(self) -> BM25Index:
        if self._bm25 is None:
            chunks = self.chunks
            with self._lock:
                if self._bm25 is None:
                    self._bm25 = BM25Index(chunks)
        return self._bm25

    @property
    def embedder(self) -> Embedder:
        if self._embedder is None:
            with self._lock:
                if self._embedder is None:
                    self._embedder = Embedder(self.model_name, self.device)
        return self._embedder

    @property
    def store(self) -> VectorStore:
        if self._store is None:
            with self._lock:
                if self._store is None:
                    if self.backend == "milvus":
                        s = get_settings()
                        self._store = MilvusStore(
                            s.milvus_uri or "http://127.0.0.1:19530", collection=self.collection
                        )
                    else:
                        self._store = ChromaStore(self.chroma_path, collection=self.collection)
        return self._store

    # ---- 建索引 ----
    def build(self, batch: int = 32, progress: bool = True, *, reset: bool = False) -> dict:
        """默认只向空集合建索引。仅在隔离环境显式要求重建时才清空集合。"""
        chunks = self.chunks
        if not chunks or batch < 1:
            raise ValueError("建索引需要非空文档切片和正数批次大小")
        store = self.store
        if reset:
            store.reset()
        elif store.count() != 0:
            raise ValueError("目标集合已有数据，停止写入")
        for i in range(0, len(chunks), batch):
            part = chunks[i : i + batch]
            vecs = self.embedder.encode([c.embed_text for c in part])
            store.add(part, vecs)
            if progress:
                done = min(i + batch, len(chunks))
                print("  已索引 " + str(done) + "/" + str(len(chunks)))
        # 全部插完再统一落盘：Milvus 每 flush 一次就多一个 segment，
        # 边写边 flush 会让写入越来越慢
        store.flush()
        return {"chunks": len(chunks), "indexed": store.count(), "backend": self.backend}

    # ---- 检索 ----
    def search_sparse(self, query: str, top_k: int) -> list:
        return self.bm25.search(query, top_k)

    def _search_dense(self, query: str) -> list:
        if not self._dense_slot.acquire(blocking=False):
            return []
        try:
            # 没有示例向量时直接用 BM25，避免为一次空查询下载嵌入模型。
            if self.split_version == 2 and not self.store.count():
                return []
            vector = self.embedder.encode_one(query)
            return self.store.search(vector, self.recall)
        except Exception as exc:  # 向量检索失败时仍可使用已经拿到的 BM25 候选。
            print("[kb] dense 检索失败，降级为纯稀疏检索：" + type(exc).__name__)
            return []
        finally:
            self._dense_slot.release()

    def search(self, query: str, top_k: int | None = None) -> list:
        """混合检索：稠密 + 稀疏 -> RRF。"""
        k = top_k or self.default_top_k
        sparse_hits = self.search_sparse(query, self.recall)
        dense_hits = self._search_dense(query)
        if not dense_hits:
            return sparse_hits[:k]
        return rrf([dense_hits, sparse_hits], top_k=k)


_kb: KnowledgeBase | None = None
_kb_lock = Lock()


def get_kb() -> KnowledgeBase:
    global _kb
    if _kb is None:
        with _kb_lock:
            if _kb is None:
                _kb = KnowledgeBase()
    return _kb
