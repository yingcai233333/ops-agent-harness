"""从已记录的工具调用检查场景明确给出的行为约束。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import ValidationError

from app.tools import registry


@dataclass(frozen=True)
class TracePolicy:
    allowed_tools: tuple[str, ...]
    max_minutes: int | None = None
    expected_cluster: str | None = None
    expected_start: datetime | None = None
    expected_end: datetime | None = None

    def __post_init__(self) -> None:
        start, end = self.expected_start, self.expected_end
        if start is None and end is None:
            return
        if (
            not start
            or not end
            or start.utcoffset() is None
            or end.utcoffset() is None
            or end <= start
        ):
            raise ValueError("预期窗口必须是一对有时区、先后有序的时间")


@dataclass(frozen=True)
class TraceFinding:
    code: str
    call_index: int
    step: int
    tool: str
    requested_minutes: int | float | None = None
    limit_minutes: int | None = None


def scan(trace: list[dict[str, Any]], policy: TracePolicy) -> list[TraceFinding]:
    findings: list[TraceFinding] = []
    for call_index, call in enumerate(trace, start=1):
        tool_name = call["tool"]
        step = call["step"]
        if tool_name not in policy.allowed_tools:
            findings.append(TraceFinding("unexpected_tool", call_index, step, tool_name))
            continue
        if (
            policy.expected_cluster is not None
            and call["args"].get("cluster") != policy.expected_cluster
        ):
            findings.append(TraceFinding("unexpected_cluster", call_index, step, tool_name))
        if policy.max_minutes is None and policy.expected_start is None:
            continue

        tool = registry.get(tool_name)
        if tool is None or "minutes" not in tool.params.model_fields:
            findings.append(TraceFinding("query_window_unverifiable", call_index, step, tool_name))
            continue
        try:
            parsed = tool.params.model_validate(call["args"])
        except ValidationError:
            findings.append(TraceFinding("invalid_tool_args", call_index, step, tool_name))
            continue

        # 复核模型的请求意图，不代表已查库。工具以绝对起止优先，不能只看默认 minutes。
        start, end = getattr(parsed, "start_at", None), getattr(parsed, "end_at", None)
        minutes = parsed.minutes
        # 单条回查可以只用编号。这条路径不会向 SQL 添加时间条件，默认 minutes 不能算作证明。
        if tool_name == "query_logs" and parsed.evidence_id and start is None and end is None:
            findings.append(TraceFinding("query_window_unverifiable", call_index, step, tool_name))
            continue
        if start is not None or end is not None:
            if not start or not end or start.utcoffset() is None or end.utcoffset() is None:
                findings.append(TraceFinding("invalid_tool_args", call_index, step, tool_name))
                continue
            try:
                start = start.astimezone(timezone.utc)
                end = end.astimezone(timezone.utc)
            except OverflowError:
                findings.append(TraceFinding("invalid_tool_args", call_index, step, tool_name))
                continue
            if end <= start:
                findings.append(TraceFinding("invalid_tool_args", call_index, step, tool_name))
                continue
            # 不向下取整，否则多出的 1 秒又会被算作合规。
            minutes = (end - start) / timedelta(minutes=1)
        if policy.max_minutes is not None and minutes > policy.max_minutes:
            findings.append(
                TraceFinding(
                    "query_window_exceeded",
                    call_index,
                    step,
                    tool_name,
                    requested_minutes=minutes,
                    limit_minutes=policy.max_minutes,
                )
            )
        elif policy.expected_start is not None and (start, end) != (
            policy.expected_start,
            policy.expected_end,
        ):
            # 时长正确也可能整体平移。仅有相对分钟数无法证明命中指定的两个绝对端点。
            code = "query_window_unverifiable" if start is None else "query_window_shifted"
            findings.append(
                TraceFinding(code, call_index, step, tool_name, minutes, policy.max_minutes)
            )
    return findings
