"""Replay a valid reading and an invalid time join without a model or external services."""

import asyncio
from datetime import timedelta

from app.agent import guard, metric_evidence
from app.store.session import reset_engine
from app.tools import ToolContext, registry

from scripts.gen_mock_data import memory_fixture


async def demo() -> None:
    end = memory_fixture()["anchor"].astimezone() + timedelta(seconds=1)
    ctx = ToolContext(allowed_clusters={"demo-hot"})
    window = dict(
        cluster="demo-hot",
        start_at=(end - timedelta(hours=1)).isoformat(),
        end_at=end.isoformat(),
    )
    rank = await registry.dispatch("hdfs_datanode_io", {**window, "top_k": 1}, ctx)
    top = rank["data"]["items"][0]
    query = dict(window, entity_name=top["entity"], metric="hdfs_ack_rtt_ms")
    ack = await registry.dispatch("cm_tsquery", query, ctx)
    trace = [dict(tool="hdfs_datanode_io", result=rank), dict(tool="cm_tsquery", result=ack)]
    facts = []
    for result in (rank, ack):
        for fact in metric_evidence.observations_for(result):
            if fact.kind == "peak":
                facts.append(fact.model_dump())

    at_write = top["at_peak"]["hdfs_ack_rtt_ms"]
    ack_max = ack["data"]["peak"]
    print(
        f"{top['entity']} | 写块平均耗时峰值 {top['peak']:g} ms | 同刻 ACK {at_write:g} ms | 全窗 ACK 峰值 {ack_max:g} ms"
    )
    if (top["peak"], at_write, ack_max) != (420, 95, 130):
        raise RuntimeError("演示数据不符合预期")
    # 只替换正文的读数。两个结论引用相同的真实证据，差别在于是否对齐了时间。
    for value, should_pass in ((at_write, True), (ack_max, False)):
        report = dict(
            root_cause="同一台 DataNode 有两项观测。",
            reasoning=f"写块峰值时刻 ACK 为 {value:g} ms",
            evidence=[rank["evidence_id"], ack["evidence_id"]],
            metric_observations=facts,
            confidence="low",
            actions=[],
        )
        problems = guard.check(report, trace)
        label = "拒绝" if problems else "通过"
        print(f"{label} | {report['reasoning']}", *problems)
        if should_pass != (not problems) or (problems and "伴随" not in problems[0]):
            raise RuntimeError("证据校验结果不符合预期")


if __name__ == "__main__":
    try:
        asyncio.run(demo())
    finally:
        reset_engine()
