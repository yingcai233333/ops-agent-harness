"""一步模型交互和一批工具回填。调用者负责决定继续、重写或终止。"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from app.agent.context_budget import fit_request, tokenizer_counter
from app.agent.turn import Emit, TurnState, tool_content
from app.core.config import Settings
from app.obs import tracing
from app.tools.execution import Attempt


def assistant_message(msg: Any) -> dict[str, Any]:
    """把 SDK 的 message 转成可以回填进 messages 的干净 dict。

    不能直接 model_dump()：会带上 annotations / refusal / audio 等字段，
    部分网关不认，回填后直接 400。
    """
    out: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
    # 思考模式下 DeepSeek 要求把 reasoning_content 原样回传，漏了就 400。
    # SDK 没有把它声明成正式字段，所以从 model_extra 里取。
    reasoning = getattr(msg, "reasoning_content", None)
    if reasoning is None:
        reasoning = (getattr(msg, "model_extra", None) or {}).get("reasoning_content")
    if reasoning:
        out["reasoning_content"] = reasoning
    if msg.tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            }
            for tc in msg.tool_calls
        ]
    return out


async def request_model(state: TurnState, s: Settings, gateway) -> tuple[Any, bool]:
    """先确定本步工具与输出格式，再裁剪完整请求。返回模型选择和本步是否允许调工具。"""
    messages = state.messages
    result = state.result
    kwargs: dict[str, Any] = {
        "model": s.llm_model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": s.llm_max_tokens,
    }
    step_tools = state.plan.tools
    # 某些网关无法同时接收工具 schema 和强制 JSON。指定工具都查完后，单独请求 JSON 结论。
    separate_json = s.llm_json_mode and not s.llm_json_with_tools
    if separate_json and state.plan.policy.ready_for_json(state.plan.names, result.trace):
        step_tools = []
        # 仅在网关进入结论阶段时补一次格式说明。重写仍复用同一条说明。
        if state.plan.conclusion_instruction and not state.conclusion_started:
            state.add_instruction(
                state.plan.conclusion_instruction, single_system=s.llm_single_system_message
            )
            state.conclusion_started = True
    if step_tools:
        kwargs.update(tools=step_tools, tool_choice="auto")
    if s.llm_reasoning_effort.strip():
        kwargs["reasoning_effort"] = s.llm_reasoning_effort
    if s.llm_json_mode and (s.llm_json_with_tools or not step_tools):
        kwargs["response_format"] = {"type": "json_object"}

    before_fit = list(messages)
    fit_options = dict(
        history_end=state.history_end,
        limit=s.llm_request_max_bytes,
        compact_tool=state.plan.policy.compact,
    )
    if s.llm_context_tokens:
        # 为输出和模板预留空间。无本地模板时用保守字节估计。
        fit_options.update(
            token_limit=s.llm_context_tokens - s.llm_max_tokens - s.llm_token_margin,
            count_tokens=tokenizer_counter(s.llm_tokenizer_dir),
        )
    if s.llm_context_tokens and s.llm_tokenizer_dir:
        state.history_end = await asyncio.to_thread(fit_request, kwargs, **fit_options)
    else:
        state.history_end = fit_request(kwargs, **fit_options)
    if messages != before_fit:
        result.compacted_requests += 1

    client = gateway.get()
    with tracing.span_llm(s.llm_model, s.llm_provider_name) as sp:
        resp = await client.chat.completions.create(**kwargs)
        tracing.record_usage(sp, getattr(resp, "usage", None))
    usage = getattr(resp, "usage", None)
    if usage is not None:
        result.prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
        result.completion_tokens += int(getattr(usage, "completion_tokens", 0) or 0)
    state.note_visible()
    return resp.choices[0], bool(step_tools)


async def execute_calls(state: TurnState, msg: Any, emit: Emit) -> None:
    """每次请求都有独立的 call_id，即使拦截或报错也要回一条对应的 tool 消息。"""
    messages = state.messages
    result = state.result
    step = result.steps
    messages.append(assistant_message(msg))
    for tc in msg.tool_calls:
        name = tc.function.name
        try:
            parsed = json.loads(tc.function.arguments or "")
        except (json.JSONDecodeError, TypeError):
            parsed = None
        args = parsed if isinstance(parsed, dict) else {}

        if emit:
            await emit(
                "tool_call",
                {
                    "step": step,
                    "tool": name,
                    "args": args,
                    "call_id": tc.id,
                },
            )

        tool_label = name if name in state.plan.names else "unknown_tool"
        attempt = Attempt(state.repeats)
        tool_started = time.monotonic()
        with tracing.span_tool(tool_label) as tsp:
            if not isinstance(parsed, dict):
                tool_result = {"code": "INVALID_ARGS", "message": "工具参数必须是 JSON 对象"}
            elif name not in state.plan.names:
                tool_result = {"code": "TOOL_FORBIDDEN", "message": "本轮未提供该工具"}
            else:
                tool_result = await state.plan.policy.dispatch(name, args, attempt)
            decision = attempt.finish(tool_result)
            if tsp is not None:
                tsp.set_attribute("ops_agent.execution", decision)
                tsp.set_attribute("gen_ai.tool.status", "error" if "code" in tool_result else "ok")
                if "code" in tool_result:
                    tracing.mark_error(tsp, tool_result["code"])
                sampling = (tool_result.get("data") or {}).get("sampling")
                if isinstance(sampling, dict) and isinstance(sampling.get("status"), str):
                    tsp.set_attribute("ops_agent.sampling_status", sampling["status"])
        result.trace.append(
            {
                "step": step,
                "tool": name,
                "args": args,
                "result": tool_result,
                "execution": decision,
                "call_id": tc.id,
                "latency_ms": int((time.monotonic() - tool_started) * 1000),
            }
        )

        # tc.id 对应本次调用，evidence_id 则指向数据。回填要使用前者和 assistant 消息配对。
        messages.append(
            {
                "role": "tool",
                "tool_call_id": tc.id,
                "content": tool_content(tool_result),
            }
        )

        if emit:
            await emit(
                "tool_result",
                {
                    "step": step,
                    "tool": name,
                    "call_id": tc.id,
                    "summary": tool_result.get("summary", tool_result.get("message", ""))[:400],
                    "evidence_id": tool_result.get("evidence_id", ""),
                    "ok": "code" not in tool_result,
                },
            )
