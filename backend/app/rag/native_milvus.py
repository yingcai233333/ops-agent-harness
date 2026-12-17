"""独立快照里的 Milvus 原生 BM25 和稠密检索。"""

from __future__ import annotations

import hashlib
import json
import re

import numpy as np
from pymilvus import AnnSearchRequest, DataType, Function, FunctionType, MilvusClient, RRFRanker

from app.rag.bm25 import tokenize
from app.rag.types import Chunk, Hit

TECHNICAL_TERM = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[._-][A-Za-z0-9]+)+")
OUTPUT = ["chunk_id", "doc_id", "text", "source", "title", "heading_path", "scope", "snapshot"]


def lexical_text(text: str) -> str:
    """中英分词后为带点、带横线的整串增加一个可精确匹配的词项。"""
    terms = tokenize(text)
    for term in dict.fromkeys(TECHNICAL_TERM.findall(text.lower())):
        digest = hashlib.sha256(term.encode("utf-8")).hexdigest()[:24]
        terms.append("opslex" + digest)
    return " ".join(terms)


class NativeMilvus:
    """独立的实验入口，调用方显式选择集合、可见范围和快照。"""

    def __init__(self, client: MilvusClient, name: str, timeout: float = 15) -> None:
        self.client = client
        self.name = name
        self.timeout = timeout

    def create(self, dim: int) -> None:
        if self.client.has_collection(self.name, timeout=self.timeout):
            raise ValueError("试验集合已存在，请使用新的集合名")
        schema = self.client.create_schema(auto_id=False, enable_dynamic_field=False)
        schema.add_field("row_id", DataType.VARCHAR, is_primary=True, max_length=64)
        for field, size in {
            "chunk_id": 512,
            "doc_id": 512,
            "scope": 64,
            "title": 1024,
            "source": 2048,
            "heading_path": 1536,
            "text": 8192,
        }.items():
            schema.add_field(field, DataType.VARCHAR, max_length=size)
        schema.add_field("snapshot", DataType.INT64)
        schema.add_field(
            "terms",
            DataType.VARCHAR,
            max_length=65535,
            enable_analyzer=True,
            analyzer_params={"tokenizer": "standard", "filter": ["lowercase"]},
        )
        schema.add_field("dense", DataType.FLOAT_VECTOR, dim=dim)
        schema.add_field("sparse", DataType.SPARSE_FLOAT_VECTOR)
        schema.add_function(
            Function(
                name="ops_bm25",
                input_field_names=["terms"],
                output_field_names=["sparse"],
                function_type=FunctionType.BM25,
            )
        )
        indexes = self.client.prepare_index_params()
        indexes.add_index(field_name="dense", index_type="FLAT", metric_type="COSINE")
        indexes.add_index(
            field_name="sparse",
            index_type="SPARSE_INVERTED_INDEX",
            metric_type="BM25",
            params={"inverted_index_algo": "DAAT_MAXSCORE"},
        )
        self.client.create_collection(
            self.name, schema=schema, index_params=indexes, timeout=self.timeout
        )

    def add_snapshot(
        self, chunks: list[Chunk], vectors: np.ndarray, *, scope: str, snapshot: int
    ) -> None:
        if len(chunks) != len(vectors) or not chunks:
            raise ValueError("每个切片应有且只有一个向量")
        rows = []
        for chunk, vector in zip(chunks, vectors, strict=True):
            identity = json.dumps([scope, snapshot, chunk.chunk_id], ensure_ascii=False)
            rows.append(
                {
                    "row_id": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
                    "chunk_id": chunk.chunk_id,
                    "doc_id": chunk.doc_id,
                    "text": chunk.text,
                    "source": chunk.source,
                    "title": chunk.title,
                    "heading_path": chunk.heading_path,
                    "scope": scope,
                    "snapshot": snapshot,
                    "dense": vector.tolist(),
                    "terms": lexical_text(chunk.embed_text),
                }
            )
        self.client.insert(self.name, rows, timeout=self.timeout)

    def flush(self) -> None:
        self.client.flush(self.name, timeout=self.timeout)
        self.client.load_collection(self.name, timeout=self.timeout)

    @staticmethod
    def _filter(scope: str, snapshot: int) -> str:
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", scope)
            or type(snapshot) is not int
            or snapshot < 1
        ):
            raise ValueError("范围或快照编号无效")
        return f'scope == "{scope}" and snapshot == {snapshot}'

    @staticmethod
    def _hits(rows, channel: str) -> list[Hit]:
        hits = []
        for row in rows[0]:
            entity = row["entity"]
            hits.append(
                Hit(
                    chunk_id=entity["chunk_id"],
                    text=entity["text"],
                    heading_path=entity["heading_path"],
                    source=entity["source"],
                    title=entity["title"],
                    score=float(row["distance"]),
                    channel=channel,
                    extra={
                        "doc_id": entity["doc_id"],
                        "scope": entity["scope"],
                        "snapshot": entity["snapshot"],
                    },
                )
            )
        return hits

    def _search(
        self,
        data: list,
        field: str,
        metric: str,
        scope: str,
        snapshot: int,
        limit: int,
        excluded_docs: list[str] | None = None,
    ) -> list[Hit]:
        expression = self._filter(scope, snapshot)
        if excluded_docs:
            # 在召回前排除越权或不适用的版本，给真正可用的资料留足候选位置。
            expression += " and doc_id not in " + json.dumps(excluded_docs, ensure_ascii=False)
        rows = self.client.search(
            self.name,
            data=data,
            anns_field=field,
            search_params={"metric_type": metric},
            filter=expression,
            limit=limit,
            output_fields=OUTPUT,
            consistency_level="Strong",
            timeout=self.timeout,
        )
        return self._hits(rows, "sparse" if field == "sparse" else "dense")

    def dense(
        self,
        vector: np.ndarray,
        *,
        scope: str,
        snapshot: int,
        limit: int,
        excluded_docs: list[str] | None = None,
    ) -> list[Hit]:
        return self._search(
            [vector.tolist()], "dense", "COSINE", scope, snapshot, limit, excluded_docs
        )

    def sparse(
        self,
        query: str,
        *,
        scope: str,
        snapshot: int,
        limit: int,
        excluded_docs: list[str] | None = None,
    ) -> list[Hit]:
        return self._search(
            [lexical_text(query)], "sparse", "BM25", scope, snapshot, limit, excluded_docs
        )

    def hybrid(
        self,
        query: str,
        vector: np.ndarray,
        *,
        scope: str,
        snapshot: int,
        recall: int = 5,
        limit: int = 3,
    ) -> list[Hit]:
        expression = self._filter(scope, snapshot)
        requests = [
            AnnSearchRequest(
                [vector.tolist()], "dense", {"metric_type": "COSINE"}, recall, expr=expression
            ),
            AnnSearchRequest(
                [lexical_text(query)], "sparse", {"metric_type": "BM25"}, recall, expr=expression
            ),
        ]
        rows = self.client.hybrid_search(
            self.name,
            requests,
            RRFRanker(60),
            limit=limit,
            output_fields=OUTPUT,
            consistency_level="Strong",
            timeout=self.timeout,
        )
        return self._hits(rows, "hybrid")
