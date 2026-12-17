# -*- coding: utf-8 -*-
"""向量库抽象。

本地索引使用 Chroma，远程服务可选 Milvus。两个实现共享向量读写接口。
"""

from __future__ import annotations

from abc import ABC, abstractmethod

import numpy as np

from app.rag.types import Chunk, Hit


class VectorStore(ABC):
    @abstractmethod
    def add(self, chunks: list[Chunk], vectors: np.ndarray) -> None: ...

    @abstractmethod
    def search(self, vector: np.ndarray, top_k: int) -> list[Hit]: ...

    @abstractmethod
    def count(self) -> int: ...

    @abstractmethod
    def reset(self) -> None: ...

    def flush(self) -> None:
        """把缓冲写盘。Chroma 不需要，Milvus 需要。

        单独一个方法而不是放进 add()：批量灌数据时只在最后调一次，
        否则每批都固化一个 segment，写到最后会非常慢。
        """


class ChromaStore(VectorStore):
    """本地开发用，持久化到磁盘，重启不丢。"""

    def __init__(self, path: str, collection: str = "kb_chunks"):
        import chromadb

        self.client = chromadb.PersistentClient(path=path)
        self.name = collection
        self.col = self.client.get_or_create_collection(
            name=collection, metadata={"hnsw:space": "cosine"}
        )

    def add(self, chunks, vectors):
        if not chunks:
            return
        self.col.add(
            ids=[c.chunk_id for c in chunks],
            embeddings=[v.tolist() for v in vectors],
            documents=[c.text for c in chunks],
            metadatas=[
                {
                    "heading_path": c.heading_path,
                    "source": c.source,
                    "title": c.title,
                    "doc_id": c.doc_id,
                }
                for c in chunks
            ],
        )

    def search(self, vector, top_k):
        res = self.col.query(query_embeddings=[vector.tolist()], n_results=top_k)
        ids = (res.get("ids") or [[]])[0]
        docs = (res.get("documents") or [[]])[0]
        metas = (res.get("metadatas") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]
        hits = []
        for i, cid in enumerate(ids):
            m = metas[i] or {}
            hits.append(
                Hit(
                    chunk_id=cid,
                    text=docs[i] or "",
                    heading_path=m.get("heading_path", ""),
                    source=m.get("source", ""),
                    title=m.get("title", ""),
                    # chroma 返回余弦距离，换成相似度便于阅读
                    score=float(1.0 - dists[i]) if i < len(dists) else 0.0,
                    channel="dense",
                )
            )
        return hits

    def count(self) -> int:
        return self.col.count()

    def reset(self) -> None:
        self.client.delete_collection(self.name)
        self.col = self.client.get_or_create_collection(
            name=self.name, metadata={"hnsw:space": "cosine"}
        )


class MilvusStore(VectorStore):
    """生产用，连 Milvus。

    用的是 **MilvusClient**，不是老的 ORM 风格 API（Collection / utility.*）。
    后者在 pymilvus 3.1 会被移除，实测跑起来会刷一堆 deprecation 警告。
    MilvusClient 的写法也更短：建集合、插入、检索都是字典进出。

    标量字段用 dynamic field 承载（enable_dynamic_field=True），
    这样加字段不用改 schema——和 Chroma 那边的行为保持一致。
    """

    def __init__(self, uri: str, collection: str = "kb_chunks", dim: int = 1024):
        from pymilvus import MilvusClient

        self.client = MilvusClient(uri=uri)
        self.name = collection
        self.dim = dim
        if not self.client.has_collection(collection):
            self._create()

    def _create(self) -> None:
        self.client.create_collection(
            collection_name=self.name,
            dimension=self.dim,
            metric_type="COSINE",
            auto_id=False,
            primary_field_name="chunk_id",
            id_type="string",
            max_length=512,
            enable_dynamic_field=True,
        )

    def add(self, chunks, vectors):
        if not chunks:
            return
        rows = []
        for c, v in zip(chunks, vectors):
            rows.append(
                {
                    "chunk_id": c.chunk_id,
                    "vector": v.tolist(),
                    "text": c.text[:8000],
                    "heading_path": c.heading_path[:500],
                    "source": c.source[:500],
                    "title": c.title[:500],
                }
            )
        # 注意：这里**不能**每次 flush。
        # Milvus 的 flush 会把内存数据固化成一个新 segment，
        # 每 32 条 flush 一次会造出几十个碎片段，越写越慢（实测卡在 672 条不动）。
        # 正确做法是全部插完再 flush 一次，见 flush()。
        self.client.insert(collection_name=self.name, data=rows)

    def search(self, vector, top_k):
        res = self.client.search(
            collection_name=self.name,
            data=[vector.tolist()],
            limit=top_k,
            output_fields=["text", "heading_path", "source", "title"],
        )
        hits = []
        for row in res[0] if res else []:
            e = row.get("entity") or {}
            hits.append(
                Hit(
                    # 主键按字段名返回（chunk_id），不是通用的 "id"。
                    # 写成 row.get("id") 会拿到 None，最终变成 kb:None，护栏直接拒。
                    chunk_id=row.get("chunk_id") or row.get("id") or "",
                    text=e.get("text") or "",
                    heading_path=e.get("heading_path") or "",
                    source=e.get("source") or "",
                    title=e.get("title") or "",
                    score=float(row.get("distance") or 0.0),
                    channel="dense",
                )
            )
        return hits

    def count(self) -> int:
        try:
            stats = self.client.get_collection_stats(self.name)
            return int(stats.get("row_count", 0))
        except Exception:  # noqa: BLE001
            return 0

    def reset(self) -> None:
        if self.client.has_collection(self.name):
            self.client.drop_collection(self.name)
        self._create()

    def flush(self) -> None:
        self.client.flush(self.name)
        # 预加载：Milvus 的 segment 是懒加载的，不预热的话
        # 建完索引后的第一个查询要等 11 秒（实测），预热后 2-3 毫秒。
        self.client.load_collection(self.name)
