# -*- coding: utf-8 -*-
"""跑一次完整的诊断，验证「数据 -> 工具 -> Agent -> 结论」整条链路。

跑法（在 backend 目录下）：
    python scripts/run_demo.py
    python scripts/run_demo.py --question "Impala 有个查询特别慢"

本脚本使用合成监控数据。模型请求会发送到所配置的网关。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_BACKEND))
sys.path.insert(0, str(_BACKEND / "scripts"))

from app.agent import guard, loop  # noqa: E402
from app.store.chat_store import conclusion_to_text  # noqa: E402
from app.tools.base import ToolContext  # noqa: E402

DEFAULT_Q = "demo-hot 集群 HBase 的写入最近变得很慢，帮我看下是什么原因。"


async def emit(event: str, data: dict) -> None:
    mark = {
        "step": "  ",
        "tool_call": "->",
        "tool_result": "<-",
        "rejected": "!!",
        "final": "==",
        "error": "xx",
    }.get(event, "  ")
    if event == "step":
        print(mark + " [step " + str(data["step"]) + "] 思考中")
    elif event == "tool_call":
        print(
            mark
            + " 调用 "
            + data["tool"]
            + "("
            + json.dumps(data["args"], ensure_ascii=False)
            + ")"
        )
    elif event == "tool_result":
        status = "ok" if data.get("ok") else "失败"
        print(mark + " 返回[" + status + "] " + str(data.get("summary", ""))[:160])
    elif event == "rejected":
        print(mark + " 结论被驳回（第 " + str(data["attempt"]) + " 次）：" + str(data["problems"]))
    elif event == "final":
        print(mark + " 结论通过校验")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--question", default=DEFAULT_Q)
    args = ap.parse_args()
    from scripts.gen_mock_data import memory_fixture

    counts = memory_fixture()
    print("模拟数据：" + str({k: v for k, v in counts.items() if k != "anchor"}))

    ctx = ToolContext(allowed_clusters={"demo-hot", "demo-archive"}, user_id="demo")
    print("问题：" + args.question)
    print("-" * 70)

    r = await loop.run(args.question, ctx=ctx, clusters=["demo-hot", "demo-archive"], emit=emit)

    print("-" * 70)
    print("步数 " + str(r.steps) + "，成功 " + str(r.ok) + "，原因 " + (r.reason or "-"))
    all_ok = True
    if r.final:
        final = r.final
        print()
        print(conclusion_to_text(final))
        print()
        print("置信度：" + str(final.get("confidence", "")))
        cited = final.get("evidence", [])
        real = guard.collect_evidence_ids(r.trace)
        print(
            "引用证据 "
            + str(len(cited))
            + " 条，全部真实存在："
            + str(all(c in real for c in cited))
        )
        print()
        print("证据清单：")
        for e in cited:
            print("  * " + str(e))
    else:
        all_ok = False
        print("没有产出结论。")
        if r.problems:
            print("最后的问题：" + str(r.problems[:3]))

    print()
    print("工具调用轨迹：")
    for t in r.trace:
        res = t["result"]
        tag = "ok" if "code" not in res else res.get("code")
        print(
            "  step"
            + str(t["step"])
            + " "
            + t["tool"]
            + " -> "
            + tag
            + ("  " + str(res.get("summary", ""))[:90] if tag == "ok" else "")
        )

    return 0 if r.ok and all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
