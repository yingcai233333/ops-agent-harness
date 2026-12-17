"""用合成文档验收原生 BM25 质量、按身份读取、发布回滚和退役清理。"""

import json
import os
from datetime import datetime
from pathlib import Path
from time import time
from unittest.mock import patch

from app.core.config import get_settings
from app.rag.release import (
    active_release,
    clean_retired,
    milvus_client,
    read_manifest,
    rollback,
    search_release,
)
from scripts.compare_native_milvus import DOCUMENTS
from scripts.release_kb import publish

# 术语近邻故意相似，覆盖组件、错误码、配置项、是否存在答案。
EXTRA = {
    "hbase-read": ("ALM-19039", "HBase 客户端读请求超限，先看读吞吐与读请求返回码。"),
    "hbase-compaction": (
        "hbase.hstore.compactionThreshold",
        "合并 StoreFile，结合磁盘 I/O 判断是否堆积。",
    ),
    "hbase-flush-retry": (
        "hbase.hstore.blockingStoreFiles",
        "检查 StoreFile 数目，过多会阻塞 Region 的新写入。",
    ),
    "hbase-balance": (
        "hbase.balancer.period",
        "控制 HBase 均衡器的周期，观察 region 数量和写入速率。",
    ),
    "hbase-rpc-threads": (
        "hbase.regionserver.handler.count",
        "看 RegionServer 请求线程、队列长度和响应时延。",
    ),
    "impala-query-mem": (
        "MEM_LIMIT",
        "单个查询的内存限制和实际使用有差距时，需要看 EXPLAIN 和查询峰值。",
    ),
    "impala-reservation": (
        "IMPALA-RESERVATION-8345",
        "Admission 控制前检查池预留、等待队列和执行内存。",
    ),
    "impala-spill": (
        "IMPALA-SPILL-9427",
        "查询内存吃紧时数据溢写到临时盘，检查磁盘延迟与可用容量。",
    ),
    "impala-stat": ("COMPUTE STATS", "更新统计信息可以改善查询优化器对行数和连接方式的估计。"),
    "hdfs-underreplicated": ("HDFS-UR-28", "检查欠副本块及 DataNode 下线后重新复制的速度。"),
    "hdfs-journal": ("JN-STALE-182", "检查 JournalNode 的 edits 同步延迟和可用节点数。"),
    "tls-expired": ("CERT-EXP-920", "证书过期，更新服务器证书并保留可信 CA 和主机名校验。"),
    "collector-gap": (
        "COLLECT-STALE-451",
        "采集进程断开后先查水位，判断监控样本是晚到还是完全缺失。",
    ),
    "mysql-pool": ("DB-POOL-201", "连接池借满，检查每进程连接数、等待时限以及 SQL 归还连接。"),
    "sse-timeout": ("SSE-IDLE-408", "代理等待上游下一帧超过空闲时限。检查心跳和缓冲。"),
    "otlp-span": ("OTLP-TRACE-844", "用 trace_id 和 parent_span_id 核对模型与工具是否属于同一轮。"),
}

CASES = [{"query": term, "expected": name, "kind": "术语"} for name, (term, _) in EXTRA.items()]
CASES.extend(
    [
        {"query": "ALM-19033", "expected": "hbase-queue", "kind": "近邻错误码"},
        {
            "query": "hbase.hregion.memstore.flush.size",
            "expected": "hbase-flush",
            "kind": "近邻配置项",
        },
        {"query": "ALM-19039 HBase 读吞吐", "expected": "hbase-read", "kind": "近邻错误码"},
        {
            "query": "hbase.hstore.blockingStoreFiles Region 无法写入",
            "expected": "hbase-flush-retry",
            "kind": "近邻配置项",
        },
        {"query": "ALM-19038", "expected": None, "kind": "未知错误码"},
        {"query": "hbase.hregion.memstore.flush.pct", "expected": None, "kind": "未知配置项"},
        {"query": "IMPALA-SPILL-9428", "expected": None, "kind": "未知错误码"},
        {"query": "SSE-IDLE-409", "expected": None, "kind": "未知错误码"},
        {"query": "ZK-UNKNOWN-99011", "expected": None, "kind": "未知错误码"},
        {"query": "蛋糕怎样做比较松软", "expected": None, "kind": "无关主题"},
        {"query": "新加坡机场转机需要签证吗", "expected": None, "kind": "无关主题"},
        {"query": "季度股利现金分红怎么报税", "expected": None, "kind": "无关主题"},
        {
            "query": "调整行键避免少数分片承担集中涌入的写流量",
            "expected": "key-design",
            "kind": "语义改写",
        },
        {
            "query": "检查池的资源预留、候补队列及内存",
            "expected": "impala-reservation",
            "kind": "语义改写",
        },
        {
            "query": "数据库连接借不到了，线程都堵在等可用连接",
            "expected": "mysql-pool",
            "kind": "语义改写",
        },
        {
            "query": "服务端长连接怎样用心跳防止代理因为一直没有新消息而切断",
            "expected": "sse-timeout",
            "kind": "语义改写",
        },
    ]
)


def main():
    root = (
        Path(__file__).resolve().parents[2]
        / "data"
        / ("kb-release-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    )
    docs = root / "docs"
    docs.mkdir(parents=True)
    manifest = root / "manifest.json"
    os.environ["OPS_RAG_RELEASE_MANIFEST"] = str(manifest)
    get_settings.cache_clear()
    for name, body in DOCUMENTS.items():
        (docs / (name + ".md")).write_text(body, encoding="utf-8")
    for name, (term, body) in EXTRA.items():
        (docs / (name + ".md")).write_text(f"## {term}\n{body}", encoding="utf-8")
    with milvus_client() as client:
        first = publish(client, manifest, "ops", docs, CASES, 0.55)
        assert active_release(manifest, "ops").collection == first["release"]["collection"]
        finance = root / "finance"
        finance.mkdir()
        (finance / "restricted-check.md").write_text(
            "## ACL-SECRET-17\n仅用于验证隔离范围。", encoding="utf-8"
        )
        publish(
            client,
            manifest,
            "finance",
            finance,
            [
                {"query": "ACL-SECRET-17", "expected": "restricted-check"},
                {"query": "ALM-19033", "expected": None},
            ],
            0.55,
        )
        assert search_release("ACL-SECRET-17", "finance", 3)
        assert not search_release("ACL-SECRET-17", "ops", 3)
        assert not search_release("ALM-19033", "finance", 3)
        new_case = {"query": "OPS-NEW-111", "expected": "new-check", "kind": "新增"}
        (docs / "new-check.md").write_text("## OPS-NEW-111\n新增联调核对项。", encoding="utf-8")
        second = publish(client, manifest, "ops", docs, CASES + [new_case], 0.55)
        assert search_release("OPS-NEW-111", "ops", 3)
        rollback(manifest, "ops")
        assert not search_release("OPS-NEW-111", "ops", 3)
        third = publish(client, manifest, "ops", docs, CASES + [new_case], 0.55)
        assert clean_retired(manifest, client, grace_seconds=60) == []
        # 时间前移只用于这份独立夹具，加速验证实际 Milvus 删除。
        with patch("app.rag.release.time.time", return_value=time() + 120):
            removed = clean_retired(manifest, client, grace_seconds=60)
        assert removed == [second["release"]["collection"]], removed
        assert not client.has_collection(removed[0])
        assert client.has_collection(first["release"]["collection"])
        assert client.has_collection(third["release"]["collection"])
    report = {
        "cases": first["cases"],
        "active": read_manifest(manifest)["active"],
        "snapshots_published": 4,
        "rollback": "pass",
        "scope": "pass",
        "removed": removed,
    }
    (root / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"{len(CASES)}/{len(CASES)} 通过。{root}")


if __name__ == "__main__":
    main()
