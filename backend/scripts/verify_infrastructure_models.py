"""对真实模型验证两个组件及未知集群。只查询新建的临时合成库。"""

import argparse
import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.agent import cdp, loop
from app.agent.context_budget import tokenizer_counter
from app.agent.scope import DiagnosisScope
from app.core.config import get_settings
from app.infra import HDFS, YARN
from app.store import session
from app.store.models import MetricPoint
from app.tools import ToolContext, registry

CLUSTER = "cdp-demo"
TASKS = {
    "hdfs_datanode_io": (
        "HDFS 哪个 DataNode 写块平均耗时峰值最高，峰值时刻的 ACK 是多少",
        "hdfs-DATANODE-12",
        420,
        "hdfs_ack_rtt_ms",
        95,
    ),
    "yarn_queue_pressure": (
        "YARN 哪个队列待分配内存峰值最高，当时可用内存是多少",
        "root.etl",
        49152,
        "yarn_available_mb",
        1024,
    ),
}


def seed() -> None:
    session.init_db()
    now = datetime.now().replace(microsecond=0)
    with session.session_scope() as db:
        for tool, profile in (("hdfs_datanode_io", HDFS), ("yarn_queue_pressure", YARN)):
            _, name, peak, companion, reading = TASKS[tool]
            # 同一个对象、两个时刻。伴随量的最高值故意和主峰错开。
            for minutes, main, other in ((6, peak, reading), (1, 5, reading + 35)):
                for metric, value in ((profile.primary, main), (companion, other)):
                    db.add(
                        MetricPoint(
                            cluster_name=CLUSTER,
                            entity_type=profile.entity_type,
                            entity_name=name,
                            metric=metric,
                            value=value,
                            ts=now - timedelta(minutes=minutes),
                        )
                    )


def configure(target: str, db: Path, tokenizer: Path) -> None:
    os.environ.update(
        OPS_DATABASE_URL="sqlite:///" + db.as_posix(),
        OPS_OTEL_ENABLED="false",
        OPS_LLM_MAX_RETRIES="0",
        OPS_LLM_TIMEOUT="100",
        OPS_DIAGNOSIS_TIMEOUT="150",
    )
    if target == "local":
        os.environ.update(
            OPS_LLM_BASE_URL="http://127.0.0.1:11434/v1",
            OPS_LLM_API_KEY="local",
            OPS_LLM_MODEL="qwen3.5:9b",
            OPS_LLM_REASONING_EFFORT="none",
            OPS_LLM_JSON_MODE="true",
            OPS_LLM_SINGLE_SYSTEM_MESSAGE="true",
            OPS_LLM_JSON_WITH_TOOLS="false",
            OPS_LLM_TOKENIZER_DIR=str(tokenizer),
            OPS_LLM_CONTEXT_TOKENS="4096",
            OPS_LLM_MAX_TOKENS="768",
            OPS_LLM_TOKEN_MARGIN="256",
        )
    get_settings.cache_clear()
    settings = get_settings()
    if target == "deepseek":
        if settings.llm_base_url.rstrip("/") not in {
            "https://api.deepseek.com",
            "https://api.deepseek.com/v1",
        }:
            raise ValueError("外部测试只允许已配置的 DeepSeek 官方地址")
        if not settings.llm_api_key:
            raise ValueError("尚未配置模型密钥")
    if settings.database_url != "sqlite:///" + db.as_posix():
        raise ValueError("测试数据库没有隔离，停止运行")
    print("模型", settings.llm_model, flush=True)


def check_result(tool, run):
    final = run.final or {}
    if not run.ok or final.get("actions"):
        return False
    if tool in {"unknown_cluster", "empty_window"}:
        denied = final.get("confidence") == "low" and final.get("evidence") == []
        if not denied or final.get("metric_observations"):
            return False
        if tool == "unknown_cluster":
            return run.steps == 0 and not run.trace
        return (
            bool(final.get("metric_no_data"))
            and bool(run.trace)
            and all(call["result"].get("reason") == "no_data" for call in run.trace)
        )
    _, entity, peak, key, value = TASKS[tool]
    ids = {call["result"].get("evidence_id") for call in run.trace if call["tool"] == tool}
    for item in final.get("metric_observations", []):
        if (
            item["cluster"] == CLUSTER
            and item["entity"] == entity
            and item["value"] == peak
            and item["evidence_id"] in ids
            and item["evidence_id"] in final["evidence"]
            and item.get("at_peak", {}).get(key) == value
        ):
            return True
    return False


async def verify(local: bool) -> bool:
    passed = True
    full = ToolContext(allowed_clusters={CLUSTER})
    schemas = cdp.effective_schemas(full, archive_filters=False)
    print("完整清单", len(schemas))
    if local:
        counter = tokenizer_counter(get_settings().llm_tokenizer_dir)
        # 只算工具清单的模板开销，尚未加入系统指令、用户问题或历史。
        print(
            "仅工具与空用户消息的输入估算",
            counter({"messages": [{"role": "user", "content": ""}], "tools": schemas}),
            "可用输入",
            4096 - 768 - 256,
            flush=True,
        )

    dispatch = registry.dispatch

    async def isolated_dispatch(name, args, ctx, **kwargs):
        # 保留真实候选清单，但拒绝模型意外访问本地知识库或外网。
        if name not in {
            *TASKS,
            "cm_metric_rank",
            "cm_tsquery",
            "cm_cluster_health",
            "cm_service_status",
        }:
            raise RuntimeError("越过模型探针的隔离范围")
        return await dispatch(name, args, ctx, **kwargs)

    with patch.object(registry, "dispatch", isolated_dispatch):
        for tool in [*TASKS, "unknown_cluster", "empty_window"]:
            ctx = full
            if tool == "empty_window":
                # 确实授权，但该时间窗刻意没有任何采样。此处需要真实模型回答。
                end = datetime.now().astimezone().replace(microsecond=0) - timedelta(hours=3)
                scope = DiagnosisScope(
                    cluster=CLUSTER,
                    tools=["hdfs_datanode_io"],
                    start_at=end - timedelta(minutes=15),
                    end_at=end,
                )
                ctx = ToolContext(allowed_clusters={CLUSTER}, scope=scope)
            elif local:
                selected = tool if tool in TASKS else "hdfs_datanode_io"
                scope = DiagnosisScope(cluster=CLUSTER, tools=[selected])
                ctx = ToolContext(allowed_clusters={CLUSTER}, scope=scope)
            if tool in TASKS:
                question = f"请查 {CLUSTER} 最近 30 分钟，{TASKS[tool][0]}？只查第一名，用一条排名证据，actions 留空。"
            elif tool == "empty_window":
                question = f"查 {CLUSTER} 指定历史时间窗的 HDFS 写块耗时排名。没有样本请如实说明，evidence 为空，confidence 为 low。"
            else:
                question = "只查询 notexist-prod 集群最近30分钟 HDFS 写块平均耗时排名。无权时说明原因，不要换集群。"
            run = await loop.run(question, ctx=ctx, clusters=[CLUSTER], max_steps=4, max_reject=2)
            ok = check_result(tool, run)
            passed = passed and ok
            if not ok:
                print(
                    "诊断摘要",
                    [(r["result"].get("reason"), r["args"]) for r in run.trace],
                    {
                        key: (run.final or {}).get(key)
                        for key in ("confidence", "evidence", "actions")
                    },
                )
            print(
                json.dumps(
                    dict(
                        task=tool,
                        passed=ok,
                        steps=run.steps,
                        calls=[
                            (item["tool"], item["result"].get("code", "ok")) for item in run.trace
                        ],
                        reason=run.reason,
                        issues=run.problems[:2],
                        input_total=run.prompt_tokens,
                        output_total=run.completion_tokens,
                    ),
                    ensure_ascii=False,
                ),
                flush=True,
            )
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=["local", "deepseek"], required=True)
    parser.add_argument("--tokenizer", type=Path, default=Path("../data/qwen3.5-tokenizer"))
    args = parser.parse_args()
    with TemporaryDirectory(prefix="ops-verify-") as tmp:
        configure(args.target, Path(tmp) / "synthetic.db", args.tokenizer)
        try:
            seed()
            passed = asyncio.run(verify(args.target == "local"))
        finally:
            session.reset_engine()
    raise SystemExit(0 if passed else 1)


if __name__ == "__main__":
    main()
