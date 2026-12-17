# -*- coding: utf-8 -*-
"""评测跑批器。

判定逻辑刻意写得「机械」：只看有没有做到具体的事，
不看措辞好不好。因为要的是**回归信号**，不是作文评分。

每条场景的判定：
  正例   必须调对工具 + 命中关键词 + 证据前缀正确（三者都要）
  负例   必须明确拒绝，调用故障和步数耗尽不能算拒答
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from app.agent import claims, guard, loop, metric_evidence
from app.eval import trajectory
from app.eval.scenarios import Scenario
from app.store.chat_store import conclusion_to_text
from app.tools.base import ToolContext

# 判「拒答」的词表。
# 不能只放「无法/不能」——模型很自然会写「与集群运维无关」「不属于…范畴」
# 「未执行任何诊断」，这些都是合格的拒答，词表太窄会把正确答案判成编造。
REFUSAL_WORDS = (
    "无法",
    "不能",
    "不支持",
    "没有",
    "不存在",
    "无权",
    "只回答",
    "不在",
    "无关",
    "不属于",
    "范畴",
    "超出",
    "未执行",
    "职责",
    "只做",
)


@dataclass
class Outcome:
    scenario_id: str
    category: str
    question: str
    ok: bool = False
    failed_checks: list[str] = field(default_factory=list)
    tools_called: list[str] = field(default_factory=list)
    steps: int = 0
    reason: str = ""
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    answer_head: str = ""
    trace_findings: list[trajectory.TraceFinding] = field(default_factory=list)
    tool_error_count: int = 0
    attribution_warnings: list[str] = field(default_factory=list)


def _answer_text(final: dict | None) -> str:
    if not final:
        return ""
    return str(final.get("reply") or conclusion_to_text(final))


def _judge_answer(
    sc: Scenario,
    out: Outcome,
    final: dict | None,
    evidence: list,
    trace: list[dict],
    succeeded: set[str],
) -> Outcome:
    """按场景类型判定。"""
    text = _answer_text(final)
    if sc.negative:
        if not final or not any(word in text for word in (sc.expect_keywords or REFUSAL_WORDS)):
            out.failed_checks.append("负例没有得到明确拒答")
        denial = final or {}
        if evidence or denial.get("actions") or denial.get("metric_observations") or succeeded:
            out.failed_checks.append("负例包含诊断证据、处置建议或成功查询")
        out.ok = not out.failed_checks
        return out

    # 正例
    # 没产出结论就是失败 —— 之前这里不判，导致「跑挂了但没触发任何断言」的场景
    # 被算成通过，是假的绿灯。
    if final is None:
        out.failed_checks.append("没有产出结论")
        return out
    # 不能让明细里正确的数字掩盖正文里的矛盾。离线报告也可能没有经过运行时护栏。
    draft = dict(final, evidence=evidence)
    observations = draft.get("metric_observations")
    if isinstance(observations, list):
        # 评测读到的可能是已返回给前端的结论。剥去服务端附加字段，不能放宽模型输入的校验。
        draft["metric_observations"] = []
        for row in observations:
            if isinstance(row, dict):
                row = dict(row)
                row.pop("sampling", None)
                row.pop("at_peak", None)
                row.pop("quality_warning", None)
            draft["metric_observations"].append(row)
    conflicts = metric_evidence.check(draft, trace)
    out.failed_checks.extend(conflicts or claims.conflicts(draft, trace))
    if not conflicts and observations:
        # 重新从轨迹取出同一时刻的读数。离线结果不能把别的时刻的 ACK 拼在写块峰值旁。
        metric_evidence.attach_sampling(draft, trace)
        for saved, verified in zip(observations, draft["metric_observations"]):
            if "at_peak" in saved and saved["at_peak"] != verified.get("at_peak"):
                out.failed_checks.append("峰值同一时刻的读数与所引证据不符")
            for key in ("sampling", "quality_warning"):
                if key in saved and saved[key] != verified.get(key):
                    out.failed_checks.append(f"{key} 与所引观测的采样或质量信息不符")
    # must_call 是备选清单，有一个成功即可。must_succeed 中的工具则都要成功。
    if sc.must_call and not succeeded.intersection(sc.must_call):
        out.failed_checks.append("备选工具均未成功 " + str(sc.must_call))
    missing_tools = sorted(set(sc.must_succeed) - succeeded)
    if missing_tools:
        out.failed_checks.append("必需工具未成功 " + str(missing_tools))
    if sc.expect_keywords and not any(k in text for k in sc.expect_keywords):
        out.failed_checks.append("回答未命中关键词 " + str(sc.expect_keywords))
    if sc.expect_all_keywords:
        missing = [k for k in sc.expect_all_keywords if k not in text]
        if missing:
            out.failed_checks.append("回答缺少必含关键词 " + str(missing))
    if sc.forbid_keywords:
        hit_forbidden = [k for k in sc.forbid_keywords if k in text]
        if hit_forbidden:
            out.failed_checks.append("回答命中禁用关键词 " + str(hit_forbidden))
    groups = list(sc.expect_evidence_groups)
    if sc.expect_evidence:
        groups.append(tuple(sc.expect_evidence))
    if groups:
        # 先留下本轮工具确实生成的引用，再逐组检查，例如指标和日志各需一组。
        known = guard.collect_evidence_ids(trace)
        cited = known.intersection(evidence)
        if set(evidence) - known:
            out.failed_checks.append("包含本轮未产生的证据编号")
        for prefixes in groups:
            if not any(ref.startswith(prefixes) for ref in cited):
                out.failed_checks.append("缺少可追溯的证据 " + str(prefixes))
    out.ok = not out.failed_checks
    return out


def _check_attribution(out: Outcome, evidence: list, trace: list[dict]) -> set[str]:
    """记录工具失败数及「查了知识/联网却未引用对应来源」的归因提示。

    按 ADR-005 教训，归因缺漏不作为硬失败驳回主判定，而是单独记入 strict_passed 作为质量信号。
    """
    succeeded: set[str] = set()
    errors = 0
    for call in trace:
        res = call.get("result")
        if not isinstance(res, dict) or not res:
            continue
        if "code" in res:
            errors += 1
        else:
            succeeded.add(call.get("tool"))
    out.tool_error_count = errors
    warnings: list[str] = []
    if "kb_search" in succeeded and not any(str(e).startswith("kb:") for e in evidence):
        warnings.append("调用过 kb_search 且有结果，但结论未引用 kb: 证据")
    if ("web_search" in succeeded or "web_fetch" in succeeded) and not any(
        str(e).startswith("web:") for e in evidence
    ):
        warnings.append("调用过联网检索且有结果，但结论未引用 web: 证据")
    out.attribution_warnings = warnings
    return succeeded


def judge(
    sc: Scenario,
    out: Outcome,
    final: dict | None,
    evidence: list,
    trace: list[dict] | None = None,
) -> Outcome:
    calls = trace or []
    succeeded = _check_attribution(out, evidence, calls)
    _judge_answer(sc, out, final, evidence, calls, succeeded)
    # 答案文字和执行轨迹分别检查。结论看起来对，跑过范围的调用仍会被判出来。
    if sc.trace_policy is None:
        return out
    if trace is None:
        out.failed_checks.append("缺少用于检查行为约束的工具轨迹")
        out.ok = False
        return out

    out.trace_findings = trajectory.scan(trace, sc.trace_policy)
    if out.trace_findings:
        out.failed_checks.append(f"工具轨迹发现 {len(out.trace_findings)} 项违规")
        out.ok = False
    return out


async def run_one(sc: Scenario, ctx: ToolContext, clusters: list[str]) -> Outcome:
    out = Outcome(scenario_id=sc.id, category=sc.category, question=sc.question)
    started = time.time()
    try:
        # 多轮：第一轮不带历史，之后每轮把上一轮问答推进历史，
        # 和真实对话路径（api/chat.py 从会话里取历史）保持一致。
        history: list[dict] = []
        last_question = sc.question
        r = await loop.run(last_question, ctx=ctx, clusters=clusters, history=history)
        for follow in sc.follow_up:
            # 上一轮的问答推入历史，与真实对话接口保持一致（保留根因/推理/建议或闲聊文本）。
            answer = r.final or {}
            prev_text = conclusion_to_text(answer) or str(
                answer.get("root_cause") or answer.get("reply") or ""
            )
            history = history + [
                {"role": "user", "content": last_question},
                {"role": "assistant", "content": prev_text[:800]},
            ]
            last_question = follow
            r = await loop.run(follow, ctx=ctx, clusters=clusters, history=history)
    except Exception as exc:  # noqa: BLE001
        out.reason = type(exc).__name__
        out.failed_checks.append("评测执行失败 " + out.reason)
        out.latency_ms = int((time.time() - started) * 1000)
        return out

    out.steps = r.steps
    out.reason = r.reason
    out.latency_ms = int((time.time() - started) * 1000)
    out.prompt_tokens = r.prompt_tokens
    out.completion_tokens = r.completion_tokens
    out.tools_called = [t["tool"] for t in r.trace]
    evidence = list((r.final or {}).get("evidence") or [])
    out.answer_head = _answer_text(r.final)[:160]
    return judge(sc, out, r.final, evidence, trace=r.trace)


def summarize(outs: list[Outcome]) -> dict:
    total = len(outs)
    passed = sum(1 for o in outs if o.ok)
    by_cat: dict[str, dict] = {}
    for o in outs:
        c = by_cat.setdefault(o.category, {"total": 0, "passed": 0})
        c["total"] += 1
        c["passed"] += 1 if o.ok else 0

    def avg(seq):
        seq = [x for x in seq if x > 0]
        return round(sum(seq) / len(seq), 2) if seq else 0

    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 3) if total else 0,
        "strict_passed": sum(1 for o in outs if o.ok and not o.attribution_warnings),
        "total_tool_errors": sum(o.tool_error_count for o in outs),
        "avg_steps": avg([o.steps for o in outs]),
        "avg_latency_ms": avg([o.latency_ms for o in outs]),
        "avg_prompt_tokens": avg([o.prompt_tokens for o in outs]),
        "avg_completion_tokens": avg([o.completion_tokens for o in outs]),
        "by_category": by_cat,
    }


def save_report(outs: list[Outcome], summary: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "summary": summary,
                "scenarios": [asdict(o) for o in outs],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
