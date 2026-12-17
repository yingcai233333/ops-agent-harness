"""CDP 诊断策略。只把这次任务真正能使用的工具交给执行循环。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

from app.agent import context_budget, guard, metric_evidence, prompts, router
from app.agent.turn import TurnPlan
from app.infra import PROFILES
from app.tools import ToolContext, registry
from app.tools.execution import Attempt
from app.tools.time_window import TS_QUERY_MAX_MINUTES

SHORT_WINDOW_TOOLS = metric_evidence.OBSERVATION_TOOLS


def unavailable_cluster() -> dict:
    return dict(
        root_cause="指定集群不可访问或不在本轮范围内，无法核实本次请求。",
        confidence="low",
        evidence=[],
        metric_observations=[],
        actions=[],
    )


def target_conflict(question: str, ctx: ToolContext) -> bool:
    """只收窄范围。正文里提到的名称不能扩大服务端授予的权限。"""
    target = router.named_cluster(question)
    if target is None:
        return False
    return target not in ctx.allowed_clusters or (
        ctx.scope is not None and target != ctx.scope.cluster
    )


def effective_schemas(ctx: ToolContext, *, archive_filters: bool) -> list[dict]:
    """身份权限、调用方范围、工具能力取交集。传空列表给 schemas 仍然是空列表。"""
    scope = ctx.scope
    windowed = scope is not None and scope.start_at is not None
    if scope is not None and scope.cluster not in ctx.allowed_clusters:
        return []
    selected = []
    for tool in registry.all_tools():
        if not ctx.permits_tool(tool.name) or (ctx.shared and tool.side_effect):
            continue
        fields = tool.params.model_fields
        if "cluster" in fields:
            if not ctx.allowed_clusters:
                continue
            if windowed:
                duration = scope.end_at - scope.start_at
                if tool.name in SHORT_WINDOW_TOOLS and duration > timedelta(
                    minutes=TS_QUERY_MAX_MINUTES
                ):
                    continue
                if not scope.allows_target_tool(tool.name):
                    continue
        selected.append(tool.name)
    return registry.schemas(selected, archive_filters=archive_filters, window_only=windowed)


def _ready_for_json(ctx: ToolContext, names: frozenset[str], trace: list[dict]) -> bool:
    """只在工具和 JSON 互斥的网关使用。允许清单不强制模型查遍所有工具才能答题。"""
    if any(entry["result"].get("code") == "FORBIDDEN" for entry in trace):
        return True
    if ctx.scope is None or ctx.scope.tools is None:
        return False
    pending = set(names)
    incident = bool(ctx.evidence_source)
    if incident and len(names) > 1:
        # 告警追问额外允许翻阅案例。没有查知识库不能阻塞一个已经完成的诊断。
        pending.discard("kb_search")
    first_critical = None
    verified_rows = set()
    for entry in trace:
        result = entry["result"]
        if "code" in result and result.get("reason") != "no_data":
            continue
        tool = entry["tool"]
        data = result.get("data") or {}
        if incident and tool == "log_summary":
            if str(entry["args"].get("level") or "").strip():
                continue  # 告警要求检查全部级别
            first_critical = (data.get("first_critical") or {}).get("evidence_id")
        if incident and tool == "query_logs":
            for row in data.get("logs") or []:
                verified_rows.add(row.get("evidence_id"))
        pending.discard(tool)
    if incident and {"log_summary", "query_logs"} <= names and "log_summary" not in pending:
        if first_critical and first_critical not in verified_rows:
            return False
        pending.discard("query_logs")
    return not pending


@dataclass(frozen=True)
class DiagnosticPolicy:
    ctx: ToolContext
    chat_only: bool

    async def dispatch(self, name: str, args: dict, attempt: Attempt) -> dict:
        return await registry.dispatch(name, args, self.ctx, attempt=attempt)

    def ready_for_json(self, names: frozenset[str], trace: list[dict]) -> bool:
        return _ready_for_json(self.ctx, names, trace)

    def compact(self, message: dict, *, keep_excerpt: bool) -> dict:
        return context_budget._compact_tool_message(message, keep_excerpt=keep_excerpt)

    def validate(self, final: dict, visible: list[dict]) -> list[str] | None:
        # 入口决定回复形状。模型不能自己声明 kind=chat 绕过诊断检查。
        if self.chat_only:
            reply = final.get("reply")
            if not isinstance(reply, str) or not reply.strip():
                return None
            final.clear()
            final.update(kind="chat", reply=reply)
            return []
        for field in ("kind", "reply", "metric_no_data"):
            final.pop(field, None)
        # 模型即使在同一批里同时请求了两个集群，也不能用另一个集群的证据代答。
        denied = any(entry["result"].get("code") == "FORBIDDEN" for entry in visible)
        if denied:
            if (
                final.get("evidence")
                or final.get("metric_observations")
                or final.get("confidence") != "low"
            ):
                return ["请求的集群不可访问，禁止改用其他集群的证据"]
            final.clear()
            final.update(unavailable_cluster())
            return []
        problems = guard.check(final, visible)
        if not problems:
            metric_evidence.attach_sampling(final, visible)
            empty = metric_evidence.empty_windows(visible)
            if empty:
                final["metric_no_data"] = empty
                # 所有证据都缺样时，只报告覆盖情况。缺数据不能推导故障或处置动作。
                if all(entry["result"].get("reason") == "no_data" for entry in visible):
                    final.update(
                        root_cause="指定范围内缺少指标样本，无法判断状态。",
                        reasoning="缺少采样不能说明指标为零或服务正常。",
                        actions=[],
                    )
        return problems

    def correction(self, problems: list[str]) -> str:
        return prompts.REJECT_TEMPLATE.format(problems="；".join(problems[:3]))


# 历史裁剪：只带最近几条，且限制单条长度。
# 不裁剪的话，几轮长结论就能把上下文吃满，token 成本也跟着涨。
HISTORY_MAX_MESSAGES = 8
HISTORY_MAX_CHARS = 1000


def build_messages(
    question: str,
    clusters: list[str],
    history: list[dict[str, Any]] | None = None,
    *,
    route: str | None = None,
) -> list[dict[str, Any]]:
    """组装一次请求的消息列表。

    单独抽成函数是为了能单测：历史插在哪、怎么裁、提示词顺序对不对，
    这些错了很难从最终答案上看出来——只会表现为「它好像没记住上一轮」。

    顺序：system -> 历史(user/assistant 交替) -> 本轮 user -> 起手提示(system)
    起手提示放在问题**之后**，因为它是对这一轮的指令，放前面会被历史冲淡。
    """
    if route is None:
        route = router.classify(question, clusters)
    system_prompt = prompts.CHAT_SYSTEM if route == "chat" else prompts.SYSTEM
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt.format(clusters="、".join(clusters))}
    ]

    if history:
        for h in history[-HISTORY_MAX_MESSAGES:]:
            role = str(h.get("role") or "")
            content = str(h.get("content") or "")[:HISTORY_MAX_CHARS]
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})

    messages.append({"role": "user", "content": question})

    route_hint = router.HINTS.get(route, "")
    if route_hint:
        messages.append({"role": "system", "content": route_hint})
    return messages


def prepare(
    question: str,
    ctx: ToolContext,
    clusters: list[str],
    history: list[dict] | None,
    *,
    archive_filters: bool,
    separate_json: bool = False,
) -> TurnPlan:
    # 先判意图：闲聊走完全不同的 system prompt。
    # 不这么做的话，「你好」也会触发一次完整的集群扫描，然后被证据护栏驳回。
    route = router.classify(question, clusters)
    messages = build_messages(question, clusters, history, route=route)
    if ctx.scope is not None:
        # 脚本直接调 run 时也冻结相对范围。复制上下文，避免污染下一轮。
        ctx = replace(ctx, scope=ctx.scope.freeze())
    chat_only = route == "chat" and ctx.scope is None
    tools = [] if chat_only else effective_schemas(ctx, archive_filters=archive_filters)
    plan = TurnPlan(
        messages, tools, DiagnosticPolicy(ctx, chat_only), allow_without_tools=chat_only
    )
    if ctx.scope is not None:
        prompt_scope = ctx.scope
        if ctx.scope.tools is not None:
            prompt_scope = ctx.scope.model_copy(update={"tools": sorted(plan.names)})
        scope_data = prompt_scope.model_dump_json(exclude_none=True)
        window_only = ctx.scope.start_at is not None
        # 显式诊断不应收到闲聊指令。固定窗口也不能按默认排障流程先查实时健康。
        if messages[-1]["role"] == "system" and (window_only or route == "chat"):
            messages.pop()
        instruction = prompts.SYSTEM
        if separate_json and len(plan.names) == 1 and ctx.scope.tools:
            # 单工具任务先收集证据。提前给小模型结论模板可能诱使它跳过工具直接填空。
            instruction = prompts.SINGLE_TOOL
            conclusion = prompts.CONCLUSION
            if plan.names.intersection(PROFILES):
                conclusion += prompts.RANK_CONCLUSION
            plan = replace(plan, conclusion_instruction=conclusion)
        messages[0]["content"] = (
            instruction.format(clusters=ctx.scope.cluster) + "\n调用者的诊断范围：" + scope_data
        )
        if window_only:
            messages[0]["content"] += (
                "\n本轮只查指定历史窗口，跳过实时健康快照。每次查集群数据都照抄范围中的 "
                "cluster、start_at 和 end_at，按日志编号回查时也要带上。"
            )
    return plan
