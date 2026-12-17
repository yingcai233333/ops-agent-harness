"""在 Ollama 回环端口验收工具调用、结果回填、JSON 结论与 token 预算。"""

import argparse
import asyncio
import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI

from app.agent import loop
from app.agent.context_budget import tokenizer_counter
from app.agent.scope import DiagnosisScope
from app.core.config import get_settings
from app.tools.base import ToolContext
from scripts.bench_tool_batch import CLUSTER, prepare_fixture


async def verify(args):
    db, _, _ = prepare_fixture(warnings=0)
    values = {
        "OPS_LLM_BASE_URL": "http://127.0.0.1:11434/v1",
        "OPS_LLM_MODEL": args.model,
        "OPS_LLM_API_KEY": "local",
        "OPS_LLM_REASONING_EFFORT": "none",
        "OPS_LLM_JSON_MODE": "true",
        "OPS_LLM_JSON_WITH_TOOLS": "false",
        "OPS_LLM_TIMEOUT": "100",
        "OPS_LLM_MAX_RETRIES": "0",
        "OPS_LLM_MAX_TOKENS": "768",
        "OPS_LLM_CONTEXT_TOKENS": str(args.context),
        "OPS_LLM_TOKENIZER_DIR": str(args.tokenizer or ""),
        "OPS_LLM_TOKEN_MARGIN": "256",
        "OPS_LLM_SINGLE_SYSTEM_MESSAGE": "true",
        "OPS_DIAGNOSIS_TIMEOUT": "150",
        "OPS_OTEL_ENABLED": "false",
    }
    os.environ.update(values)
    get_settings.cache_clear()
    seen = []
    counter = tokenizer_counter(values["OPS_LLM_TOKENIZER_DIR"])

    async def count_input(request):
        body = json.loads(request.content)
        seen.append(
            {
                "tools": len(body.get("tools", [])),
                "input_estimate": await asyncio.to_thread(counter, body),
                "role_sequence": [message["role"] for message in body["messages"]],
            }
        )

    async def read_usage(response):
        if response.is_success:
            await response.aread()
            payload = response.json()
            choice = payload["choices"][0]
            message = choice["message"]
            seen[-1]["actual_usage"] = payload.get("usage", {})
            seen[-1]["finish_reason"] = choice.get("finish_reason")
            seen[-1]["calls"] = len(message.get("tool_calls") or [])
            content = (message.get("content") or "").strip()
            if content:
                try:
                    json.loads(content)
                except json.JSONDecodeError:
                    seen[-1]["response_format"] = "plain_text"
                else:
                    seen[-1]["response_format"] = "json"

    tool = "cm_cluster_health"
    ctx = ToolContext(
        allowed_clusters={CLUSTER}, scope=DiagnosisScope(cluster=CLUSTER, tools=[tool])
    )
    history = []
    for _ in range(4):
        history.append(
            {"role": "user", "content": "这是独立测试用的较长历史，不是本轮诊断的数据。" * 65}
        )
        history.append(
            {"role": "assistant", "content": "收到，这是用于检验历史裁剪的人工测试材料。" * 65}
        )
    question = (
        f"调用 {tool} 查询 {CLUSTER} 集群状态，仅基于该工具给出简短 JSON 结论。"
        '必须引用该工具的 evidence_id，actions=[]，confidence="high"。不推断根因，不写数字。'
    )
    transport = httpx.AsyncClient(
        trust_env=False, event_hooks={"request": [count_input], "response": [read_usage]}
    )
    async with AsyncOpenAI(
        base_url=values["OPS_LLM_BASE_URL"],
        api_key="local",
        timeout=100,
        max_retries=0,
        http_client=transport,
    ) as client:
        with patch.object(loop, "_client", return_value=client):
            result = await loop.run(
                question, ctx=ctx, clusters=[CLUSTER], history=history, max_steps=4
            )
    evidence = (result.final or {}).get("evidence", [])
    passed = (
        result.ok
        and any(
            item["tool"] == tool and item["result"].get("evidence_id") in evidence
            for item in result.trace
        )
        and any("tool" in item["role_sequence"] for item in seen)
        and result.compacted_requests > 0
        and all(
            item["actual_usage"].get("prompt_tokens", args.context) + 768 <= args.context
            for item in seen
        )
    )
    report = {
        "passed": passed,
        "model": args.model,
        "configured_window": args.context,
        "tokenizer": bool(args.tokenizer),
        "requests": seen,
        "compacted": result.compacted_requests,
        "ok": result.ok,
        "reason": result.reason,
        "problems": result.problems,
        "trace_tools": [item["tool"] for item in result.trace],
        "evidence": evidence,
        "latency_ms": result.latency_ms,
        "database": db.name,
    }
    path = db.parent / ("local-model-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json")
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(path)
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="qwen3.5:9b")
    parser.add_argument("--context", default=4096, type=int)
    parser.add_argument("--tokenizer", type=Path)
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(verify(args)) else 1)


if __name__ == "__main__":
    main()
