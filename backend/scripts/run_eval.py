# -*- coding: utf-8 -*-
"""跑一遍评测，出报告。

跑法（在 backend 目录下）：
    python -m scripts.run_eval                 # 原有场景
    python -m scripts.run_eval --only kb       # 只跑某个类目
    python -m scripts.run_eval --only trajectory
    python -m scripts.run_eval --no-reset      # 不重新生成模拟数据

默认在独立的 SQLite 库生成数据，报告按时间戳写到 data/。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND / "scripts"))

from app.eval import runner  # noqa: E402
from app.eval.scenarios import SCENARIOS, TRAJECTORY_SCENARIOS  # noqa: E402
from app.tools.base import ToolContext  # noqa: E402

CLUSTERS = ["demo-hot", "demo-archive"]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="只跑某个类目，例如 hbase / kb / trajectory")
    ap.add_argument("--no-reset", action="store_true", help="不重新生成模拟数据")
    args = ap.parse_args()

    trace_suite = args.only == "trajectory"
    picked = (
        TRAJECTORY_SCENARIOS
        if trace_suite
        else [sc for sc in SCENARIOS if not args.only or sc.category == args.only]
    )
    if not picked:
        ap.error("未知评测类目：" + args.only)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    suite_name = args.only or "all"
    report_path = BACKEND.parent / "data" / f"eval-{suite_name}-{stamp}.json"
    if not args.no_reset:
        from scripts.bench_tool_batch import prepare_fixture

        db_path, anchor, _ = prepare_fixture(warnings=0)
        print("独立模拟数据库：" + db_path.name + "，采样锚点 " + anchor.isoformat())
        print()

    ctx = ToolContext(allowed_clusters=set(CLUSTERS), user_id="eval")
    outs = []
    t0 = time.time()

    for i, sc in enumerate(picked, start=1):
        print("[" + str(i) + "/" + str(len(picked)) + "] " + sc.id + "  " + sc.question[:40])
        out = await runner.run_one(sc, ctx, CLUSTERS)
        outs.append(out)
        flag = "PASS" if out.ok else "FAIL"
        line = (
            "    "
            + flag
            + "  steps="
            + str(out.steps)
            + "  "
            + str(round(out.latency_ms / 1000, 1))
            + "s"
        )
        if not out.ok:
            line += "  原因: " + "; ".join(out.failed_checks)[:120]
        print(line)

    summary = runner.summarize(outs)
    if not args.no_reset:
        summary["fixture"] = {"database": db_path.name, "anchor": anchor.astimezone().isoformat()}
    report_path.parent.mkdir(parents=True, exist_ok=True)
    runner.save_report(outs, summary, report_path)

    print()
    print("=" * 74)
    print(
        "总通过 "
        + str(summary["passed"])
        + "/"
        + str(summary["total"])
        + "  通过率 "
        + str(round(summary["pass_rate"] * 100, 1))
        + "%"
    )
    print(
        "平均步数 "
        + str(summary["avg_steps"])
        + "  平均耗时 "
        + str(round(summary["avg_latency_ms"] / 1000, 1))
        + "s"
        + "  平均 token "
        + str(summary["avg_prompt_tokens"])
        + "+"
        + str(summary["avg_completion_tokens"])
    )
    print("-" * 74)
    for cat, st in summary["by_category"].items():
        print("  " + cat.ljust(10) + str(st["passed"]) + "/" + str(st["total"]))
    print("=" * 74)
    print("总耗时 " + str(round(time.time() - t0, 1)) + " 秒")
    print("报告：" + str(report_path))

    failed = [o for o in outs if not o.ok]
    if failed:
        print()
        print("失败明细：")
        for o in failed:
            print("  " + o.scenario_id + " -> " + "; ".join(o.failed_checks)[:150])
            for finding in o.trace_findings:
                print(
                    f"    第 {finding.step} 轮 · 调用 #{finding.call_index} "
                    f"{finding.tool} -> {finding.code}"
                )
    if trace_suite:
        return int(summary["passed"] != summary["total"])
    return 0 if summary["pass_rate"] >= 0.8 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
