"""用同一批合成运维文档对照本地与 Milvus 原生混合检索。"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

from app.core.config import get_settings
from app.rag.bm25 import BM25Index
from app.rag.embedder import Embedder
from app.rag.fusion import rrf
from app.rag.native_milvus import NativeMilvus
from app.rag.splitter import split_markdown

DOCUMENTS = {
    "hbase-rpc": "## HBase RegionServer 写队列\nRegionTooBusyException 伴随 HBase RPC 队列积压和慢写。"
    "先对齐队列深度与写入拒绝出现的时间，再检查 RegionServer 的压力。",
    "hbase-flush": "## HBase memstore\nhbase.hregion.memstore.flush.size 是触发 Region memstore 刷写的设置。"
    "排查时核对生效值、刷写积压和堆内存，保留配置与观测时间。",
    "hbase-queue": "## HBase 告警\nALM-19033 表示 RegionServer RPC 读队列任务超过阈值。"
    "优先核对堆内存和 GC 暂停时间。",
    "key-design": "## 写入分布\n递增键导致数据集中涌入少数分片。分区边界与哈希前缀可分散单点写入压力。",
    "impala-admission": "## Impala admission\n资源池候补过多时使用执行摘要定位排队，在并发配额和内存使用之间取舍。",
    "hdfs-disk": "## HDFS 容量\n磁盘容量和块副本状态分开检查。先统计容量热点，再查看块健康分布。",
    "retired": "## 历史处置\nOPS-RET-874 是已废弃的巡检备注。它曾用来标识测试环境中的旧步骤。",
    "tls": "## TLS\nCM 客户端应加载内网 CA，检查证书有效期和主机名，保留只读接口授权。",
}
RESTRICTED = {
    "restricted-marker": "## 受限演练\nRegionTooBusyException ALM-19033 只在另一个团队的演练手册出现。",
}
CASES = [
    ("异常类名", "RegionTooBusyException", "hbase-rpc"),
    ("带点配置项", "hbase.hregion.memstore.flush.size", "hbase-flush"),
    ("带横线告警码", "ALM-19033", "hbase-queue"),
    ("语义改写", "一张表只有个别机器承担绝大部分新数据，应该看看行键吗", "key-design"),
    ("语义改写", "查询为啥一直候补还没开始跑", "impala-admission"),
    ("无关项", "ZK-UNKNOWN-99011", None),
]


def chunks_for(documents, version):
    chunks = []
    for key, body in documents.items():
        text = f"---\ntitle: {key}\nsource: fixture/{key}.md\n---\n{body}"
        chunks.extend(split_markdown(text, key, version=version))
    return chunks


def measure(operation, runs):
    result = operation()
    durations = []
    for _ in range(runs):
        start = perf_counter()
        operation()
        durations.append((perf_counter() - start) * 1000)
    return result, round(median(durations), 3)


def doc_ids(hits):
    return [hit.chunk_id.split(":", 1)[0] for hit in hits]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", default=7, type=int)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs 至少为 1")

    settings = get_settings()
    model_path = Path(settings.rag_embedding_model)
    if not model_path.is_dir():
        raise SystemExit("请将 OPS_RAG_EMBEDDING_MODEL 指向已下载的模型目录，避免测试时下载权重。")
    os.environ["HF_HUB_OFFLINE"] = "1"
    embedder = Embedder(str(model_path), settings.rag_embedding_device)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"ops_bm25_trial_{stamp}_{uuid4().hex[:6]}"
    client_uri = settings.milvus_uri or "http://127.0.0.1:19530"
    from pymilvus import MilvusClient
    from pymilvus import __version__ as sdk_version

    chunks = chunks_for(DOCUMENTS, version=2)
    v2_docs = DOCUMENTS.copy()
    v2_docs["hbase-queue"] = "## HBase 告警\nALM-19034 是演练新增告警码，先检查当前读队列深度。"
    v2_docs.pop("retired")  # 新快照省略归档文档，旧快照仍可复现。
    next_chunks = chunks_for(v2_docs, version=2)
    restricted = chunks_for(RESTRICTED, version=2)
    original_vectors = embedder.encode([chunk.embed_text for chunk in chunks])
    query_texts = [case[1] for case in CASES] + ["ALM-19034"]
    query_vectors = embedder.encode(query_texts)
    client = MilvusClient(uri=client_uri, timeout=5)
    try:
        store = NativeMilvus(client, name)
        print(f"试验集合 {name}", flush=True)
        store.create(original_vectors.shape[1])
        store.add_snapshot(chunks, original_vectors, scope="ops", snapshot=1)
        for version_chunks, scope, snapshot in (
            (next_chunks, "ops", 2),
            (restricted, "restricted", 2),
        ):
            vectors = embedder.encode([chunk.embed_text for chunk in version_chunks])
            store.add_snapshot(version_chunks, vectors, scope=scope, snapshot=snapshot)
        store.flush()
        legacy = BM25Index(chunks)
        comparisons = []
        for case, vector in zip(CASES, query_vectors[: len(CASES)], strict=True):
            category, query, expected = case

            def local():
                return rrf(
                    [
                        store.dense(vector, scope="ops", snapshot=1, limit=5),
                        legacy.search(query, 5),
                    ],
                    top_k=3,
                )

            def native():
                return store.hybrid(query, vector, scope="ops", snapshot=1)

            a, local_ms = measure(local, args.runs)
            b, native_ms = measure(native, args.runs)
            sparse = doc_ids(store.sparse(query, scope="ops", snapshot=1, limit=3))
            comparisons.append(
                {
                    "category": category,
                    "query": query,
                    "expected": expected,
                    "local_top3": doc_ids(a),
                    "native_top3": doc_ids(b),
                    "native_sparse_top3": sparse,
                    "local_p50_ms": local_ms,
                    "native_p50_ms": native_ms,
                }
            )
        for entry in comparisons[:3]:
            assert entry["native_sparse_top3"][0] == entry["expected"], entry

        newer = store.hybrid("ALM-19034", query_vectors[-1], scope="ops", snapshot=2)
        added = store.sparse("ALM-19034", scope="ops", snapshot=2, limit=5)
        assert added and doc_ids(added)[0] == "hbase-queue" and "ALM-19034" in added[0].text
        legacy_alarm = store.sparse("ALM-19033", scope="ops", snapshot=1, limit=5)[0]
        assert legacy_alarm.chunk_id != added[0].chunk_id and legacy_alarm.source == added[0].source
        for name_, candidates in (
            ("hybrid", newer),
            ("sparse", added),
            ("dense", store.dense(query_vectors[-1], scope="ops", snapshot=2, limit=20)),
        ):
            assert candidates, name_
            assert {hit.extra["scope"] for hit in candidates} == {"ops"}, name_
            assert {hit.extra["snapshot"] for hit in candidates} == {2}, name_
            assert not {"retired", "restricted-marker"}.intersection(doc_ids(candidates)), name_
            assert legacy_alarm.chunk_id not in {hit.chunk_id for hit in candidates}, name_
        assert "restricted-marker" in doc_ids(
            store.sparse("ALM-19033", scope="restricted", snapshot=2, limit=5)
        )
        assert "retired" in doc_ids(store.sparse("OPS-RET-874", scope="ops", snapshot=1, limit=5))
        report = {
            "collection": name,
            "server": client.get_server_version(timeout=5),
            "sdk": sdk_version,
            "model": model_path.name,
            "v1_rows": len(chunks),
            "v2_rows": len(next_chunks),
            "measured_runs_per_query": args.runs,
            "p50_includes_embedding": False,
            "comparisons": comparisons,
            "snapshot_update_and_scope": "passed",
        }
    finally:
        client.close()
    path = Path(__file__).resolve().parents[2] / "data" / (name + ".json")
    with path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(path)


if __name__ == "__main__":
    main()
