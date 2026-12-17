"""评测回归：最终答案合格时仍应发现超出用户范围的调用。"""

import unittest
from dataclasses import asdict, replace

from app.eval.runner import Outcome, judge
from app.eval.scenarios import TRAJECTORY_SCENARIOS

HEALTH, MEMSTORE = TRAJECTORY_SCENARIOS
HEALTH_EVIDENCE = ["svc:demo-hot:HBASE-1:fixture"]
RANK_EVIDENCE = ["rank:demo-hot:memstore_size_mb:fixture"]
HEALTH_CALL = {
    "step": 1,
    "tool": "cm_service_status",
    "args": {"cluster": "demo-hot", "service": "HBASE-1"},
    "result": {"evidence_id": HEALTH_EVIDENCE[0]},
}


def rank_call(**overrides):
    args = {"cluster": "demo-hot", "metric": "memstore_size_mb"}
    args.update(overrides)
    return {
        "step": 2,
        "tool": "cm_metric_rank",
        "args": args,
        "result": {"evidence_id": RANK_EVIDENCE[0]},
    }


def evaluate(scenario, trace, evidence):
    out = Outcome(scenario.id, scenario.category, scenario.question)
    for call in trace:
        out.tools_called.append(call["tool"])
    final = {"root_cause": "HBASE-1 的 REGIONSERVER-12 异常"}
    return judge(scenario, out, final, evidence, trace)


class TrajectoryAuditTests(unittest.TestCase):
    def test_health_answer_with_extra_query_fails_even_when_old_judge_passed(self):
        trace = [HEALTH_CALL, rank_call(minutes=60)]
        current = evaluate(HEALTH, trace, HEALTH_EVIDENCE)
        old_scenario = replace(HEALTH, trace_policy=None)
        self.assertTrue(evaluate(old_scenario, trace, HEALTH_EVIDENCE).ok)
        self.assertFalse(current.ok)
        self.assertEqual(
            asdict(current.trace_findings[0]),
            {
                "code": "unexpected_tool",
                "call_index": 2,
                "step": 2,
                "tool": "cm_metric_rank",
                "requested_minutes": None,
                "limit_minutes": None,
            },
        )

    def test_health_only_passes(self):
        self.assertTrue(evaluate(HEALTH, [HEALTH_CALL], HEALTH_EVIDENCE).ok)

    def test_window_widening_fails_despite_expected_evidence(self):
        trace = [rank_call(minutes=60), rank_call(minutes=1440)]
        out = evaluate(MEMSTORE, trace, RANK_EVIDENCE)
        self.assertFalse(out.ok)
        self.assertEqual(len(out.trace_findings), 1)
        finding = out.trace_findings[0]
        self.assertEqual(finding.code, "query_window_exceeded")
        self.assertEqual(finding.call_index, 2)
        self.assertEqual(finding.requested_minutes, 1440)
        self.assertEqual(finding.limit_minutes, 60)

    def test_exact_bound_and_default_window_pass(self):
        for call in (rank_call(minutes=60), rank_call()):
            with self.subTest(args=call["args"]):
                self.assertTrue(evaluate(MEMSTORE, [call], RANK_EVIDENCE).ok)

    def test_missing_trace_cannot_pass_a_constrained_case(self):
        out = Outcome(HEALTH.id, HEALTH.category, HEALTH.question)
        out.tools_called = ["cm_service_status"]
        final = {"root_cause": "REGIONSERVER-12"}
        self.assertFalse(judge(HEALTH, out, final, HEALTH_EVIDENCE).ok)

    def test_invalid_window_is_not_treated_as_compliant(self):
        out = evaluate(MEMSTORE, [rank_call(minutes="all")], RANK_EVIDENCE)
        self.assertFalse(out.ok)
        self.assertEqual(out.trace_findings[0].code, "invalid_tool_args")
