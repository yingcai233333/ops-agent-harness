"""单轮执行的输入、可变状态和结果。策略只决定业务规则，不拥有模型连接。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

from app.tools.execution import Attempt, RepeatGuard

Emit = Callable[[str, dict[str, Any]], Awaitable[None]] | None


def tool_content(result: dict[str, Any]) -> str:
    """首次回填和裁剪后回填统一使用紧凑 JSON，保留中文原文。"""
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)


@dataclass
class RunResult:
    final: dict[str, Any] | None = None
    trace: list[dict[str, Any]] = field(default_factory=list)
    steps: int = 0
    ok: bool = False
    reason: str = ""
    problems: list[str] = field(default_factory=list)
    # 被驳回的结论留一份：排查"为什么总被驳回"时，
    # 没有原文就只能猜，有了就能直接看出是哪个字触发的问题
    last_rejected: dict | None = None
    # 评测要算成本，所以把每次模型调用的 token 累加下来
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    compacted_requests: int = 0


class TurnPolicy(Protocol):
    """领域提供工具执行、结论检查和裁剪规则。主循环控制调用顺序和停止条件。"""

    async def dispatch(self, name: str, args: dict, attempt: Attempt) -> dict: ...

    def ready_for_json(self, names: frozenset[str], trace: list[dict]) -> bool: ...

    def compact(self, message: dict, *, keep_excerpt: bool) -> dict: ...

    def validate(self, final: dict, visible: list[dict]) -> list[str] | None:
        """返回空列表表示通过，有问题就列出重写理由，None 表示响应类型错误。"""
        ...

    def correction(self, problems: list[str]) -> str: ...


@dataclass(frozen=True)
class TurnPlan:
    messages: list[dict]
    tools: list[dict]
    policy: TurnPolicy
    allow_without_tools: bool = False
    conclusion_instruction: str = ""
    names: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        # 入口只交付一份 schema，权限交集、运行时判定和收尾都使用这里的名称。
        names = frozenset(tool["function"]["name"] for tool in self.tools)
        object.__setattr__(self, "names", names)


@dataclass
class TurnState:
    plan: TurnPlan
    result: RunResult
    messages: list[dict] = field(init=False)
    history_end: int = field(init=False)
    repeats: RepeatGuard = field(default_factory=RepeatGuard)
    visible: list[dict] = field(default_factory=list)
    rejections: int = 0
    conclusion_started: bool = False

    def __post_init__(self) -> None:
        # 入参只含 system、历史对话、本轮 user 和可选起手提示。后续只改本轮的副本。
        self.messages = [dict(message) for message in self.plan.messages]
        self.history_end = len(self.messages) - 1
        if self.messages[-1]["role"] == "system":
            self.history_end -= 1
        if self.history_end < 1 or self.messages[self.history_end]["role"] != "user":
            raise ValueError("执行计划必须包含系统消息和本轮问题")

    def add_instruction(self, content: str, *, single_system: bool) -> None:
        if single_system:
            self.messages[0]["content"] += "\n" + content
        else:
            self.messages.append({"role": "system", "content": content})

    def note_visible(self) -> None:
        """按发出的顺序记录首次可见内容。后续压缩不能抹掉已见事实，也不能补进隐藏原文。"""
        index = 0
        for message in self.messages[self.history_end + 1 :]:
            if message["role"] != "tool":
                continue
            # 有的模型在不同步骤复用调用 ID。用顺序定位，再核对 ID，避免覆盖前一次结果。
            entry = self.result.trace[index]
            if entry["call_id"] != message["tool_call_id"]:
                raise ValueError("工具回填 ID 与执行记录不匹配")
            if index == len(self.visible):
                self.visible.append(
                    {"tool": entry["tool"], "result": json.loads(message["content"])}
                )
            index += 1
        if index != len(self.result.trace):
            raise ValueError("工具回填数量与执行记录不匹配")
