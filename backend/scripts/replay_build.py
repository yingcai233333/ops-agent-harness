"""用两个内存构建工具演示跨场景执行。没有 CI 连接，也不向全局注册表添加工具。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import BaseModel, ConfigDict

from app.agent import loop
from app.agent.context_budget import tool_content
from app.agent.turn import TurnPlan
from app.core.config import Settings
from app.tools.base import Tool, ToolContext, ToolResult
from app.tools.execution import Attempt

BUILD = "build-42"
STATUS = "build_status"
DETAIL = "failed_step"


class BuildArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    build: str


class BuildPolicy:
    """只允许查指定构建。诊断结论必须同时引用构建结果和实际失败步骤。"""

    def __init__(self):
        self.reads = 0
        self.tools = {
            STATUS: Tool(name=STATUS, description="查看构建状态", params=BuildArgs, fn=self.status),
            DETAIL: Tool(name=DETAIL, description="查看失败步骤", params=BuildArgs, fn=self.detail),
        }
        self.ctx = ToolContext(allowed_tools=frozenset(self.tools))

    def _authorize_read(self, build: str) -> None:
        if build != BUILD:
            raise PermissionError("只能查询本次授权的构建")
        self.reads += 1

    async def status(self, ctx, build: str) -> ToolResult:
        self._authorize_read(build)
        return ToolResult(
            summary="构建失败",
            data={"build": build, "status": "failed"},
            evidence_id="status:" + build,
        )

    async def detail(self, ctx, build: str) -> ToolResult:
        self._authorize_read(build)
        return ToolResult(
            summary="单元测试阶段失败",
            evidence_id="step:" + build,
            data={"build": build, "step": "unit-test", "output": "fixture " * 480},
        )

    def plan(self) -> TurnPlan:
        messages = [
            {
                "role": "system",
                "content": "确认构建状态和失败步骤。仅返回 build、step、evidence 三个字段。",
            },
            {"role": "user", "content": f"{BUILD} 在哪一步失败？"},
        ]
        schemas = [tool.openai_schema() for tool in self.tools.values()]
        return TurnPlan(messages, schemas, self)

    async def dispatch(self, name: str, args: dict, attempt: Attempt) -> dict:
        return await self.tools[name].run(args, self.ctx, attempt=attempt)

    def ready_for_json(self, names: frozenset[str], trace: list[dict]) -> bool:
        completed = {entry["tool"] for entry in trace if entry["execution"] == "succeeded"}
        return names <= completed

    def compact(self, message: dict, *, keep_excerpt: bool) -> dict:
        # 大段构建输出可以省略。用于判定的构建号、失败步骤和引用必须保留。
        result = json.loads(message["content"])
        data = result.get("data") or {}
        if "output" not in data:
            return message
        data.pop("output")
        result["truncated"] = True
        return {**message, "content": tool_content(result)}

    def validate(self, final: dict, visible: list[dict]) -> list[str]:
        facts = {}
        for item in visible:
            result = item["result"]
            if "code" not in result and result["data"]["build"] == BUILD:
                facts[item["tool"]] = result
        if (
            STATUS not in facts
            or DETAIL not in facts
            or facts[STATUS]["data"]["status"] != "failed"
        ):
            return ["缺少构建失败记录或失败步骤"]
        refs = [facts[STATUS]["evidence_id"], facts[DETAIL]["evidence_id"]]
        if final.get("evidence") not in (refs, refs[::-1]):
            return ["请引用本次构建的两个证据编号"]
        if set(final) != {"build", "step", "evidence"} or final["build"] != BUILD:
            return ["只能报告指定构建"]
        if final["step"] != facts[DETAIL]["data"]["step"]:
            return ["失败步骤与本次构建不符"]
        return []

    def correction(self, problems: list[str]) -> str:
        return "按已返回的构建证据改写。" + problems[0]


class BuildGateway:
    """固定模型输出，不访问外部服务。测量每步实际传入的序列化请求字节，不估算费用。"""

    def __init__(self, case: str):
        self.case = case
        self.sizes = []

    def get(self):
        return SimpleNamespace(chat=SimpleNamespace(completions=self))

    async def create(self, **kwargs):
        self.sizes.append(len(tool_content(kwargs).encode("utf-8")))
        if len(self.sizes) == 1:
            calls = []
            for name in (STATUS, DETAIL):
                build = BUILD
                if self.case == "other_build" and name == DETAIL:
                    build = "build-77"
                if self.case == "unknown_tool" and name == DETAIL:
                    name = "unlisted"
                function = SimpleNamespace(name=name, arguments=json.dumps({"build": build}))
                calls.append(SimpleNamespace(id="call-" + name, function=function))
            msg = SimpleNamespace(content="", tool_calls=calls)
            reason = "length" if self.case == "truncated" else "tool_calls"
        else:
            final = {
                "build": BUILD,
                "step": "unit-test",
                "evidence": ["status:" + BUILD, "step:" + BUILD],
            }
            if self.case == "bad_reference":
                final["evidence"][1] = "step:build-77"
            if self.case == "rewrite" and len(self.sizes) == 2:
                final["step"] = "package"
            msg = SimpleNamespace(content=json.dumps(final), tool_calls=[])
            reason = "stop"
        return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=reason)])


# 预期终点、模型请求次数、提出并进入执行检查的调用数、实际读取数、驳回次数。
CASES = {
    "ok": ("ok", 2, 2, 2, 0),
    "compact": ("ok", 2, 2, 2, 0),
    "rewrite": ("ok", 3, 2, 2, 1),
    "bad_reference": ("rejected", 2, 2, 2, 1),
    "other_build": ("rejected", 2, 2, 1, 1),
    "unknown_tool": ("rejected", 2, 2, 1, 1),
    "truncated": ("truncated", 1, 0, 0, 0),
    "step_limit": ("step_limit", 1, 2, 2, 0),
    "context_limit": ("context_limit", 0, 0, 0, 0),
}


async def replay(case: str) -> dict:
    policy = BuildPolicy()
    gateway = BuildGateway(case)
    events = []
    limit = {"context_limit": 32, "compact": 2048}.get(case, 16384)
    settings = Settings(
        _env_file=None,
        llm_model="build-demo",
        llm_context_tokens=0,
        llm_json_with_tools=False,
        llm_json_mode=True,
        llm_request_max_bytes=limit,
        llm_single_system_message=True,
    )

    async def emit(kind, payload):
        events.append(kind)

    with patch.object(loop, "_ensure_tracing"):
        result = await loop.run_plan(
            policy.plan(),
            settings=settings,
            gateway=gateway,
            emit=emit,
            max_steps=1 if case == "step_limit" else 3,
            max_reject=1 if case == "rewrite" else 0,
        )
    reason = "ok" if result.ok else result.reason
    observed = reason, len(gateway.sizes), len(result.trace), policy.reads, events.count("rejected")
    sizes_ok = all(size <= limit for size in gateway.sizes)
    final_ok = events.count("final") == int(result.ok) and result.ok == bool(result.final)
    compact_ok = result.compacted_requests == int(case == "compact")
    return dict(
        case=case,
        passed=observed == CASES[case] and sizes_ok and final_ok and compact_ok,
        reason=reason,
        requests=len(gateway.sizes),
        attempts=len(result.trace),
        reads=policy.reads,
        rejections=events.count("rejected"),
        request_bytes=gateway.sizes,
        latency_ms=result.latency_ms,
        decisions=[entry["execution"] for entry in result.trace],
    )


async def main() -> None:
    rows = []
    for name in CASES:
        rows.append(await replay(name))
    print(json.dumps(rows, indent=2))
    if not all(row["passed"] for row in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
