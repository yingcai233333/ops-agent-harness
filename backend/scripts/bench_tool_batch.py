"""复用 Agent 工具入口，测同一窗口的指标与日志查询串行耗时。"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from time import perf_counter_ns

from app.store.models import LogEntry
from app.store.session import get_engine, session_scope
from app.tools import ToolContext, registry
from sqlalchemy import insert

from scripts.gen_mock_data import generate

CLUSTER = "demo-hot"
SERVICE = "HBASE-1"
ROLE = "hbase-REGIONSERVER-12"
WARMUP = 5


def add_warning_rows(anchor: datetime, count: int) -> None:
    if count == 0:
        return
    start = anchor - timedelta(minutes=7)
    rows = []
    for index in range(count):
        # 把重复 WARN 放到首条 ERROR 之后的六分钟内。
        rows.append(
            {
                "cluster_name": CLUSTER,
                "service_name": SERVICE,
                "role_name": ROLE,
                "ts": start + timedelta(seconds=index % 360),
                "level": "WARN",
                "message": "Client retry: operation=Put, table=demo_events",
            }
        )
    with session_scope() as db:
        db.execute(insert(LogEntry), rows)


def latency_stats(samples_ns: list[int]) -> dict[str, float]:
    ordered = sorted(samples_ns)
    p95_index = math.ceil(0.95 * len(ordered)) - 1
    return {
        "p50": round(median(ordered) / 1_000_000, 3),
        "p95": round(ordered[p95_index] / 1_000_000, 3),
    }


def verify_pair(metric: dict, logs: dict, anchor: datetime, warnings: int, window: dict) -> None:
    for name, result in (("cm_tsquery", metric), ("log_summary", logs)):
        if "code" in result or not result.get("evidence_id") or result.get("truncated"):
            raise RuntimeError(f"{name} 未返回预期的完整工具结果")
        scope = result["data"]
        if scope["window_start"] != window["start_at"] or scope["window_end"] != window["end_at"]:
            raise RuntimeError(f"{name} 的起止时间与试验窗口不一致")
    if metric["data"]["sample_count"] != 5 or metric["data"]["peak"] != 1980:
        raise RuntimeError("指标结果未保留预期采样点与峰值")
    first_critical = logs["data"]["first_critical"]
    expected_first = (anchor - timedelta(minutes=8)).astimezone().isoformat()
    if (
        logs["data"]["total"] != warnings + 7
        or not first_critical
        or first_critical["ts"] != expected_first
        or first_critical["level"] != "ERROR"
        or first_critical["evidence_id"] not in logs["evidence_ids"]
    ):
        raise RuntimeError("日志结果与本轮造数计数或首条关键日志不一致")


def tool_args(anchor: datetime) -> tuple[dict, dict]:
    window = {
        "cluster": CLUSTER,
        "start_at": (anchor - timedelta(minutes=20)).astimezone().isoformat(),
        "end_at": (anchor + timedelta(seconds=1)).astimezone().isoformat(),
    }
    metric_args = dict(window, entity_type="ROLE", entity_name=ROLE, metric="memstore_size_mb")
    log_args = dict(window, service=SERVICE, role=ROLE)
    return metric_args, log_args


async def measure_serial(anchor: datetime, warnings: int, runs: int) -> dict:
    ctx = ToolContext(allowed_clusters={CLUSTER}, user_id="tool-batch-benchmark")
    metric_args, log_args = tool_args(anchor)
    samples_ns: dict[str, list[int]] = {"cm_tsquery": [], "log_summary": [], "batch": []}
    for index in range(WARMUP + runs):
        started = perf_counter_ns()
        metric = await registry.dispatch("cm_tsquery", metric_args, ctx)
        metric_finished = perf_counter_ns()
        logs = await registry.dispatch("log_summary", log_args, ctx)
        finished = perf_counter_ns()
        verify_pair(metric, logs, anchor, warnings, metric_args)
        if index >= WARMUP:
            samples_ns["cm_tsquery"].append(metric_finished - started)
            samples_ns["log_summary"].append(finished - metric_finished)
            samples_ns["batch"].append(finished - started)

    latency_ms = {}
    for key, samples in samples_ns.items():
        latency_ms[key] = latency_stats(samples)
    return {
        "mode": "serial",
        "tool_args": {"cm_tsquery": metric_args, "log_summary": log_args},
        "runs": runs,
        "warmup_batches": WARMUP,
        "verified": {
            "metric_points_in_window": metric["data"]["sample_count"],
            "memstore_peak_mb": metric["data"]["peak"],
            "matching_logs": logs["data"]["total"],
            "first_critical": logs["data"]["first_critical"],
        },
        "latency_ms": latency_ms,
        "samples_ns": samples_ns,
    }


def prepare_fixture(warnings: int) -> tuple[Path, datetime, dict]:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    data_dir = Path(__file__).resolve().parents[2] / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / f"demo-tool-batch-{stamp}.db"
    db_path.touch(exist_ok=False)
    os.environ["OPS_DATABASE_URL"] = "sqlite:///" + db_path.as_posix()
    url = get_engine().url
    if url.get_backend_name() != "sqlite" or url.database != db_path.as_posix():
        raise RuntimeError("连接未指向本轮新建的模拟库，已停止造数")
    counts = generate()
    anchor = counts.pop("anchor")
    add_warning_rows(anchor, warnings)
    return db_path, anchor, counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warnings", type=int, default=2000, help="追加的重复 WARN 条数")
    parser.add_argument("--runs", type=int, default=100, help="预热后测量的批次数")
    args = parser.parse_args()
    if args.warnings < 0 or args.runs < 1:
        parser.error("WARN 条数须大于等于 0，测量批次须大于 0")

    db_path, anchor, counts = prepare_fixture(args.warnings)
    report = asyncio.run(measure_serial(anchor, args.warnings, args.runs))
    report.update(
        {
            "database": db_path.name,
            "sqlite_version": sqlite3.sqlite_version,
            "anchor": anchor.astimezone().isoformat(),
            "seed_rows": counts,
            "added_warnings": args.warnings,
        }
    )
    stamp = db_path.stem.removeprefix("demo-tool-batch-")
    report_path = db_path.with_name(f"bench-tool-batch-{stamp}.json")
    with report_path.open("x", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    for key, stats in report["latency_ms"].items():
        print(f"{key:<13} P50 {stats['p50']:.3f} ms  P95 {stats['p95']:.3f} ms")
    print(f"验收通过 {args.runs} 批，匹配日志 {report['verified']['matching_logs']} 条")
    print(f"报告 {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
