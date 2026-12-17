# -*- coding: utf-8 -*-
"""Agent 控制循环。

结论通过护栏时 ok=True。请求过大、结论截断、非法 JSON、驳回次数耗尽、
步数耗尽均通过 RunResult.reason 报告。

设计要点：
- **工具失败不中断循环**，错误作为 tool 消息回灌，让模型自己调整
- **每步都 emit 事件**，前端才能看到「它在干什么」而不是干等
- **循环内校验**，将拒绝原因反馈给模型并限制重试次数
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import AsyncExitStack
from typing import Any

import httpx
from openai import APIError, AsyncOpenAI

from app.agent import cdp
from app.agent.cdp import (  # noqa: F401 兼容原入口
    HISTORY_MAX_CHARS,
    HISTORY_MAX_MESSAGES,
    build_messages,
)
from app.agent.context_budget import ContextLimitExceeded
from app.agent.steps import assistant_message, execute_calls, request_model
from app.agent.turn import Emit, RunResult, TurnPlan, TurnState
from app.core.config import Settings, get_settings
from app.core.egress import check_origin
from app.obs import tracing
from app.tools.base import ToolContext

# 进程内只初始化一次：重复 setup 会不断新建 TracerProvider，span 就串不起来了
_TRACING_READY = False


def _ensure_tracing() -> None:
    global _TRACING_READY
    if _TRACING_READY:
        return
    s = get_settings()
    tracing.setup_tracing(s.otel_enabled, s.otel_exporter)
    _TRACING_READY = True


def close_tracing() -> None:
    global _TRACING_READY
    try:
        tracing.shutdown_tracing()
    finally:
        _TRACING_READY = False


def _client() -> AsyncOpenAI:
    s = get_settings()
    if s.shared_deployment:
        check_origin(s.llm_base_url, s.allowed_model_origin)
    return AsyncOpenAI(
        api_key=s.llm_api_key or "local",
        base_url=s.llm_base_url,
        timeout=s.llm_timeout,
        max_retries=s.llm_max_retries,
        http_client=httpx.AsyncClient(trust_env=False, follow_redirects=False)
        if s.shared_deployment
        else None,
    )


class ModelGateway:
    """在所属事件循环内惰性初始化，并由持有者关闭 SDK 连接池。"""

    def __init__(self) -> None:
        self._connection: AsyncOpenAI | None = None

    def get(self) -> AsyncOpenAI:
        if self._connection is None:
            self._connection = _client()
        return self._connection

    async def close(self) -> None:
        client, self._connection = self._connection, None
        if client is not None:
            await client.close()


async def run(
    question: str,
    *,
    ctx: ToolContext,
    clusters: list[str],
    history: list[dict[str, Any]] | None = None,
    emit: Emit = None,
    max_steps: int = 10,
    # 2 次往往不够：模型第一次被驳回会补证据，第二次才学会删掉编造的数字。
    # 放宽到 3 次，同时 REJECT_TEMPLATE 里给了「删掉数字」的退路。
    max_reject: int = 3,
    gateway: ModelGateway | None = None,
    deadline: float | None = None,
) -> RunResult:
    s = get_settings()
    if deadline is None:
        deadline = asyncio.get_running_loop().time() + s.diagnosis_timeout
    if cdp.target_conflict(question, ctx):
        final = cdp.unavailable_cluster()
        if emit:
            await emit("final", {"conclusion": final, "evidence": [], "steps": 0})
        return RunResult(ok=True, final=final)
    plan = cdp.prepare(
        question,
        ctx,
        clusters,
        history,
        archive_filters=bool(s.rag_release_manifest),
        separate_json=s.llm_json_mode and not s.llm_json_with_tools,
    )
    return await run_plan(
        plan,
        settings=s,
        emit=emit,
        max_steps=max_steps,
        max_reject=max_reject,
        gateway=gateway,
        deadline=deadline,
    )


async def run_plan(
    plan: TurnPlan,
    *,
    settings: Settings,
    emit: Emit = None,
    max_steps: int = 10,
    max_reject: int = 3,
    gateway: ModelGateway | None = None,
    deadline: float | None = None,
) -> RunResult:
    """执行由服务端组装的计划。HTTP 只接受业务请求，不允许客户端注入策略或工具。"""
    s = settings
    _ensure_tracing()
    event_loop = asyncio.get_running_loop()
    # HTTP 入口可以把读取历史时已经开始计时的截止时间传进来。
    # 单独调用 run() 时从这里计时，模型重试和工具调用共用这一份预算。
    cutoff = deadline if deadline is not None else event_loop.time() + s.diagnosis_timeout
    budget = asyncio.timeout_at(cutoff)
    result = RunResult()
    started_at = time.monotonic()
    with tracing.span_agent() as span:
        try:
            if cutoff <= event_loop.time():
                result.reason = "run_timeout"
            else:
                async with budget, AsyncExitStack() as resources:
                    if gateway is None:
                        # HTTP 传入的 gateway 由应用关闭。脚本自己创建的连接随本轮退出关闭。
                        gateway = ModelGateway()
                        resources.push_async_callback(gateway.close)
                    state = TurnState(plan, result)
                    await _run(state, emit, max_steps, max_reject, s, gateway)
        except TimeoutError:
            # 只有本轮截止时间触发的超时才记为 run_timeout。
            if not budget.expired():
                raise
            result.reason = "run_timeout"
            result.final = None
            result.ok = False
        except APIError:
            # 一次模型请求可能发生在几次 SQL 之后。保留已执行的工具轨迹，让后台报告能展示部分证据。
            result.reason = "model_unavailable"
            result.problems = ["模型网关暂时无法完成响应，可查看已返回的工具观测"]
        except asyncio.CancelledError:
            if span is not None:
                span.set_attribute("ops_agent.outcome", "cancelled")
            raise
        result.latency_ms = int((time.monotonic() - started_at) * 1000)
        if result.reason == "run_timeout":
            result.problems = ["本轮诊断时间已用完，可缩小排查范围后重试"]
        if span is not None:
            span.set_attributes(
                {
                    "ops_agent.outcome": "ok" if result.ok else result.reason,
                    "ops_agent.steps": result.steps,
                    "ops_agent.tool_calls": len(result.trace),
                    "ops_agent.compacted_requests": result.compacted_requests,
                    "ops_agent.latency_ms": result.latency_ms,
                    "gen_ai.usage.input_tokens": result.prompt_tokens,
                    "gen_ai.usage.output_tokens": result.completion_tokens,
                }
            )
            if not result.ok:
                tracing.mark_error(span, result.reason)
        return result


async def _run(
    state: TurnState,
    emit: Emit,
    max_steps: int,
    max_reject: int,
    s: Settings,
    gateway: ModelGateway,
) -> None:
    """只控制步骤推进。领域判断由 plan.policy 提供，工具结果和可见证据分别保留。"""
    result = state.result
    if not state.plan.names and not state.plan.allow_without_tools:
        result.reason = "no_available_tools"
        result.problems = ["当前权限和任务范围内没有可用工具，请核对查询对象、工具和时间窗"]
        return
    if s.llm_single_system_message and state.messages[-1]["role"] == "system":
        hint = state.messages.pop()["content"]
        state.add_instruction(hint, single_system=True)

    for step in range(1, max_steps + 1):
        result.steps = step
        if emit:
            await emit("step", {"step": step, "phase": "thinking"})
        try:
            choice, tools_allowed = await request_model(state, s, gateway)
        except ContextLimitExceeded as exc:
            result.reason = "context_limit"
            result.problems = [str(exc)]
            return
        if choice.finish_reason == "length":
            # 工具参数也可能被截断。即使片段恰好是合法 JSON，也不执行不完整的一批调用。
            result.reason = "truncated"
            return
        if choice.message.tool_calls:
            if not tools_allowed:
                result.reason = "invalid_action"
                return
            await execute_calls(state, choice.message, emit)
        elif not await _accept_or_retry(
            state, choice.message, emit, max_reject, s.llm_single_system_message
        ):
            return
    result.reason = "step_limit"


async def _accept_or_retry(
    state: TurnState, msg: Any, emit: Emit, max_reject: int, single_system: bool
) -> bool:
    """只有需要模型重写时返回 True。重写也消耗主循环的一步。"""
    result = state.result
    content = (msg.content or "").strip()
    try:
        final = json.loads(content) if content else None
    except json.JSONDecodeError:
        # 部分单工具模型会抢先用 Markdown 模拟答案。只重试一回，不从正文推导调用。
        if (
            state.plan.conclusion_instruction
            and not state.conclusion_started
            and not result.trace
            and not state.rejections
            and max_reject > 0
        ):
            state.rejections += 1
            del state.messages[1 : state.history_end]
            state.history_end = 1
            # 该提示只存在于重试副本，不改用户原始问题，不重复上一次无效输出。
            state.messages[1]["content"] += (
                "\n请先调用工具获取数据。此步骤只调用工具，不要回答或生成 JSON。"
            )
            if emit:
                await emit(
                    "rejected",
                    {"attempt": state.rejections, "problems": ["缺少有效工具调用或结论"]},
                )
            return True
        if emit:
            await emit("error", {"code": "INVALID_JSON", "message": "模型没有返回有效的 JSON"})
        final = None
    if not isinstance(final, dict):
        result.reason = "invalid_action"
        return False
    problems = state.plan.policy.validate(final, state.visible)
    if problems is None:
        result.reason = "invalid_action"
        return False
    if problems:
        state.rejections += 1
        result.problems = problems
        result.last_rejected = final
        if emit:
            await emit("rejected", {"attempt": state.rejections, "problems": problems[:3]})
        if state.rejections > max_reject:
            result.reason = "rejected"
            return False
        state.messages.append(assistant_message(msg))
        state.add_instruction(state.plan.policy.correction(problems), single_system=single_system)
        return True

    result.final = final
    result.ok = True
    if emit:
        await emit(
            "final",
            {"conclusion": final, "evidence": final.get("evidence", []), "steps": result.steps},
        )
    return False
