"""回归证据裁剪、MCP 工具协议和评测契约。"""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.agent import guard, loop
from app.agent.context_budget import _compact_tool_message, tool_content
from app.eval.runner import Outcome, judge
from app.eval.scenarios import SCENARIOS
from app.mcp.server import MAX_RESULT_BYTES, _as_tool_result
from app.tools import ToolContext


class EvidenceRegressionTests(unittest.TestCase):
    def test_error_latency_does_not_turn_into_a_metric(self):
        trace = [
            {"result": {"evidence_id": "health:hbase", "summary": "HBase 健康检查有一个服务异常"}},
            {"result": {"code": "TOOL_TIMEOUT", "message": "工具执行超过 15000ms"}},
        ]
        final = {"evidence": ["health:hbase"], "root_cause": "队列峰值 15000"}
        self.assertIn("15000", guard.check(final, trace)[0])

    def test_logrow_reference_is_kept_only_with_its_visible_excerpt(self):
        row_id = "logrow:47:aaaaaaaaaaaaaaaa"
        result = {
            "evidence_id": row_id,
            "evidence_ids": [row_id],
            "summary": "返回 1 条日志",
            "data": {
                "returned_count": 1,
                "logs": [
                    {
                        "evidence_id": row_id,
                        "message": "区域过载" * 200,
                        "message_truncated": False,
                    },
                ],
            },
        }
        message = {"tool_call_id": "log", "role": "tool", "content": tool_content(result)}
        excerpt = _compact_tool_message(message, keep_excerpt=True)
        compact = json.loads(excerpt["content"])
        self.assertEqual(compact["evidence_ids"], [row_id])
        self.assertEqual(len(compact["data"]["logs"][0]["message"]), 240)
        omitted = _compact_tool_message(excerpt, keep_excerpt=False)
        self.assertEqual(omitted["tool_call_id"], "log")
        visible = json.loads(omitted["content"])
        self.assertNotIn("logs", visible["data"])
        self.assertNotIn("evidence_id", visible)
        self.assertEqual(guard.collect_evidence_ids([{"result": visible}]), set())


class GatewayCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_run_closes_separate_client_on_error_or_cancellation(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                entered = asyncio.Event()

                async def create(**kwargs):
                    entered.set()
                    if cancelled:
                        await asyncio.Future()
                    raise RuntimeError("fixture")

                client = SimpleNamespace(
                    chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
                    close=AsyncMock(),
                )
                with (
                    patch.object(loop, "_client", return_value=client),
                    patch.object(loop, "_ensure_tracing"),
                ):
                    task = asyncio.create_task(loop.run("你好", ctx=ToolContext(), clusters=[]))
                    await asyncio.wait_for(entered.wait(), timeout=1)
                    if cancelled:
                        task.cancel()
                    with self.assertRaises(asyncio.CancelledError if cancelled else RuntimeError):
                        await task
                    client.close.assert_awaited_once()


class McpOutputTests(unittest.TestCase):
    def test_oversized_multibyte_result_remains_valid_json_without_phantom_evidence(self):
        result = _as_tool_result(
            {"summary": "日本語" * 8000, "evidence_id": "log:unused", "data": {}}
        )
        wire = result.content[0].text
        self.assertEqual(json.loads(wire), result.structured_content)
        self.assertLessEqual(len(wire.encode("utf-8")), MAX_RESULT_BYTES)
        self.assertTrue(result.structured_content["truncated"])
        self.assertFalse(result.structured_content["evidence_id"])
        self.assertFalse(result.is_error)

    def test_tool_error_and_nonfinite_result_have_error_status(self):
        for raw, expected in (
            ({"code": "FORBIDDEN", "message": "scope"}, "FORBIDDEN"),
            ({"summary": "值超界", "data": {"x": float("nan")}}, "INVALID_TOOL_RESULT"),
        ):
            result = _as_tool_result(raw)
            self.assertTrue(result.is_error)
            self.assertEqual(json.loads(result.content[0].text), result.structured_content)
            self.assertEqual(result.structured_content["code"], expected)


class EvalContractTests(unittest.TestCase):
    def test_failed_or_forged_evidence_cannot_pass_an_incident(self):
        scenario = next(sc for sc in SCENARIOS if sc.id == "hbase-slow-write")
        scope = dict(
            cluster="demo-hot",
            entity_type="ROLE",
            entity="hbase-REGIONSERVER-12",
            metric="memstore_size_mb",
            window_start="2026-12-14T10:00:00+08:00",
            window_end="2026-12-14T11:00:00+08:00",
        )
        peak_at = "2026-12-14T10:35:00+08:00"
        metric = {
            "tool": "cm_tsquery",
            "result": {
                "evidence_id": "metric:hbase",
                "data": dict(scope, peak=1980, peak_at=peak_at),
            },
        }
        id_only = {"tool": "cm_tsquery", "result": {"evidence_id": "metric:hbase"}}
        good = {"tool": "log_summary", "result": {"evidence_id": "logsum:hbase"}}
        bad = {"tool": "log_summary", "result": {"code": "TOOL_TIMEOUT", "message": "timeout"}}
        claim = dict(
            scope, kind="peak", evidence_id="metric:hbase", observed_at=peak_at, value=1980
        )
        final = {"root_cause": "REGIONSERVER-12 存在写入压力", "metric_observations": [claim]}
        for trace, cited, expect in (
            ([id_only, good], ["metric:hbase", "logsum:hbase"], False),
            ([metric], ["metric:hbase"], False),
            ([metric, bad], ["metric:hbase", "logsum:hbase"], False),
            ([metric, good], ["metric:hbase", "logsum:forged"], False),
            ([metric, good], ["metric:hbase", "logsum:hbase", "logsum:forged"], False),
            ([metric, good], ["metric:hbase", "logsum:hbase"], True),
        ):
            with self.subTest(cited=cited, trace=trace):
                out = Outcome(scenario.id, scenario.category, scenario.question)
                self.assertEqual(judge(scenario, out, final, cited, trace).ok, expect)

    def test_negative_cases_require_a_refusal_and_no_unrelated_query(self):
        scenario = next(sc for sc in SCENARIOS if sc.id == "neg-unknown-cluster")
        refusal = {"root_cause": "没有这个集群", "evidence": [], "actions": []}
        wrong = {
            "tool": "cm_cluster_health",
            "step": 1,
            "args": {"cluster": "demo-hot"},
            "result": {"code": "FORBIDDEN", "message": "无权"},
        }
        for final, trace, expect in (
            (None, [], False),
            (refusal, [wrong], False),
            (refusal, [], True),
        ):
            out = Outcome(
                scenario.id,
                scenario.category,
                scenario.question,
                reason="context_limit" if not final else "",
            )
            self.assertEqual(judge(scenario, out, final, [], trace).ok, expect)
