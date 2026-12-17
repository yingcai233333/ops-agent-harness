"""真实内存库 + 固定模型消息。分别断言工具行为、评分和用户最后看到的内容。"""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from pydantic import ValidationError
from sqlalchemy import create_engine, event, update

from app.agent import guard, loop
from app.agent.metric_evidence import observations_for
from app.agent.scope import DiagnosisScope
from app.core.config import Settings
from app.eval.replay import WindowReplay, compare
from app.eval.runner import Outcome, judge
from app.eval.scenarios import SCENARIOS
from app.eval.trajectory import TracePolicy, scan
from app.store import session
from app.store.models import MetricPoint
from app.tools import ToolContext, registry
from app.tools.execution import Attempt, RepeatGuard
from scripts.gen_mock_data import generate
from scripts.replay_harness import CLUSTER, FixedGateway, record

ROLE = "hbase-REGIONSERVER-12"
METRIC = "memstore_size_mb"
RANK = "cm_metric_rank"


class ReplayTests(IsolatedAsyncioTestCase):
    async def test_round_trip_without_new_sql_or_model_calls(self):
        sample = await record()
        payload = sample.model_dump_json()
        for secret in (
            CLUSTER,
            METRIC,
            ROLE,
            "evidence_id",
            "call_id",
            "summary",
            "start_at",
            "args",
        ):
            self.assertNotIn(secret, payload)
        with (
            patch.object(registry, "dispatch", side_effect=AssertionError("不应再调用工具")),
            patch.object(session, "get_engine", side_effect=AssertionError("不应连接数据库")),
        ):
            report = compare(WindowReplay.model_validate_json(payload))
        self.assertEqual(report["total"], 13)
        self.assertEqual(report["passed"], 13, report["rows"])
        self.assertEqual((report["legacy_missed"], report["legacy_false_alarm"]), (5, 2))
        self.assertEqual((report["missed"], report["false_alarm"]), (0, 0))
        self.assertEqual([c.selects for c in sample.cases["repeated"]], [1, 1, 0])
        self.assertEqual([c.selects for c in sample.cases["locked_shift"]], [0])
        self.assertEqual([c.selects for c in sample.cases["shifted"]], [1])
        changed = sample.model_dump()
        changed["cases"]["repeated"][2]["selects"] = 1
        self.assertEqual(compare(WindowReplay.model_validate(changed))["passed"], 12)
        changed["cases"].pop("absolute_day")
        with self.assertRaises(ValidationError):
            WindowReplay.model_validate(changed)
        for key, replacement in (("step", 2), ("tool", "cm_tsquery")):
            changed = sample.model_dump()
            changed["cases"]["repeated"][0][key] = replacement
            with self.assertRaises(ValidationError):
                WindowReplay.model_validate(changed)

    def test_invalid_and_unverifiable_times_are_not_a_pass(self):
        policy = TracePolicy((RANK,), 60)
        params = {"cluster": CLUSTER, "metric": METRIC}
        for extra in (
            {"end_at": "2026-01-01T00:00:00Z"},
            {"start_at": "2026-01-01T00:00:00", "end_at": "2026-01-01T00:30:00"},
            {"start_at": "2026-01-01T00:30:00Z", "end_at": "2026-01-01T00:00:00Z"},
        ):
            with self.subTest(extra=extra):
                entry = {"step": 1, "tool": RANK, "args": {**params, **extra}}
                self.assertEqual(scan([entry], policy)[0].code, "invalid_tool_args")
        frozen = DiagnosisScope(cluster=CLUSTER, minutes=60).freeze()
        exact = TracePolicy((RANK,), expected_start=frozen.start_at, expected_end=frozen.end_at)
        entry = {"step": 1, "tool": RANK, "args": params}
        self.assertEqual(scan([entry], exact)[0].code, "query_window_unverifiable")
        with self.assertRaises(ValueError):
            TracePolicy((RANK,), expected_start=frozen.start_at)

    def test_log_id_alone_is_not_proof_of_a_window(self):
        args = {"cluster": CLUSTER, "evidence_id": "logrow:1:0123456789abcdef"}
        entry = {"step": 1, "tool": "query_logs", "args": args}
        policy = TracePolicy(("query_logs",), max_minutes=60)
        self.assertEqual(scan([entry], policy)[0].code, "query_window_unverifiable")
        args.update(start_at="2026-01-01T01:00:00+08:00", end_at="2026-01-01T02:00:00+08:00")
        self.assertEqual(scan([entry], policy), [])


class HarnessTests(IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        end = generate()["anchor"].astimezone() + timedelta(seconds=1)
        self.ctx = ToolContext(allowed_clusters={CLUSTER})
        self.args = {
            "cluster": CLUSTER,
            "metric": METRIC,
            "start_at": (end - timedelta(hours=1)).isoformat(),
            "end_at": end.isoformat(),
        }
        self.guard = RepeatGuard()

    async def rank(self, **overrides):
        attempt = Attempt(self.guard)
        result = await registry.dispatch(
            RANK, {**self.args, **overrides}, self.ctx, attempt=attempt
        )
        return attempt.finish(result), result

    async def test_new_samples_and_changed_requests_restart_the_sequence(self):
        _, first = await self.rank()
        with session.session_scope() as db:
            db.execute(
                update(MetricPoint)
                .where(MetricPoint.entity_name == ROLE, MetricPoint.metric == METRIC)
                .values(value=2200)
            )
        _, second = await self.rank()
        self.assertNotEqual(first["data"]["ranking"], second["data"]["ranking"])
        self.assertEqual((await self.rank())[0], "succeeded")
        decision, blocked = await self.rank()
        self.assertEqual(decision, "repeat_blocked")
        self.assertNotIn("evidence_id", blocked)
        self.assertEqual((await self.rank())[0], "repeat_blocked")
        self.assertEqual((await self.rank(top_k=2))[0], "succeeded")
        self.assertEqual((await self.rank())[0], "succeeded")

    async def test_permissions_precede_repeat_and_failure_resets_history(self):
        await self.rank()
        await self.rank()
        self.ctx.allowed_clusters.clear()
        self.assertEqual((await self.rank())[1]["code"], "FORBIDDEN")
        self.ctx.allowed_clusters.add(CLUSTER)
        self.assertEqual((await self.rank())[0], "succeeded")
        self.assertEqual((await self.rank())[0], "succeeded")
        self.ctx.allowed_tools = frozenset()
        self.assertEqual((await self.rank())[1]["code"], "TOOL_FORBIDDEN")

    async def test_one_batch_keeps_three_ids_but_runs_two_short_series_queries(self):
        sql = []
        engine = session.get_engine()

        @event.listens_for(engine, "before_cursor_execute")
        def observe(conn, cursor, statement, parameters, context, many):
            if statement.lstrip().upper().startswith("SELECT"):
                sql.append(statement)

        self.addCleanup(event.remove, engine, "before_cursor_execute", observe)
        args = json.dumps({**self.args, "entity_name": ROLE})
        calls = []
        for call_id in ("a", "b", "c"):
            function = SimpleNamespace(name="cm_tsquery", arguments=args)
            calls.append(SimpleNamespace(id=call_id, function=function))
        msg = SimpleNamespace(content="", tool_calls=calls)
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")]
        )
        gateway = FixedGateway([])
        settings = Settings(_env_file=None, llm_model="fixture", llm_context_tokens=0)
        with (
            patch.object(loop, "_ensure_tracing"),
            patch.object(loop, "get_settings", return_value=settings),
            patch.object(gateway, "create", return_value=response) as send,
        ):
            result = await loop.run(
                "查指标", ctx=self.ctx, clusters=[CLUSTER], gateway=gateway, max_steps=1
            )
        self.assertEqual(
            [entry["execution"] for entry in result.trace],
            ["succeeded", "succeeded", "repeat_blocked"],
        )
        returned = send.await_args.kwargs["messages"][-3:]
        self.assertEqual([entry["tool_call_id"] for entry in returned], ["a", "b", "c"])
        self.assertEqual(json.loads(returned[-1]["content"])["code"], "REPEATED_CALL")
        self.assertEqual(len(sql), 2)

    async def test_moving_windows_and_no_data_are_never_reused(self):
        for _ in range(3):
            self.assertEqual((await self.rank(start_at=None, end_at=None))[0], "succeeded")
        for _ in range(3):
            decision, reply = await self.rank(metric="no_such_fixture")
            self.assertEqual(decision, "failed")
            self.assertEqual(reply["reason"], "no_data")
        self.ctx.scope = DiagnosisScope(cluster=CLUSTER, minutes=60)
        self.assertEqual((await self.rank())[1]["code"], "OUT_OF_SCOPE")

    async def test_isolation_between_turns(self):
        await self.rank()
        await self.rank()
        self.assertEqual((await self.rank())[0], "repeat_blocked")
        self.guard = RepeatGuard()
        self.assertEqual((await self.rank())[0], "succeeded")

    async def test_scope_filters_snapshot_tools_and_checks_direct_calls(self):
        self.ctx.scope = DiagnosisScope(
            cluster=CLUSTER, start_at=self.args["start_at"], end_at=self.args["end_at"]
        )
        blocked = await registry.dispatch("cm_cluster_health", {"cluster": CLUSTER}, self.ctx)
        self.assertEqual(blocked["code"], "OUT_OF_SCOPE")
        gateway = FixedGateway([self.args])
        settings = Settings(_env_file=None, llm_model="fixture", llm_context_tokens=0)
        with (
            patch.object(loop, "_ensure_tracing"),
            patch.object(loop, "get_settings", return_value=settings),
            patch.object(gateway, "create", wraps=gateway.create) as create,
        ):
            result = await loop.run(
                "你好", ctx=self.ctx, clusters=[CLUSTER], max_steps=1, gateway=gateway
            )
        body = create.await_args.kwargs
        names = {item["function"]["name"] for item in body["tools"]}
        self.assertIn(RANK, names)
        self.assertNotIn("cm_cluster_health", names)
        self.assertNotIn("cm_service_status", names)
        self.assertIn("跳过实时健康快照", body["messages"][0]["content"])
        self.assertEqual(body["messages"][2]["role"], "assistant")
        self.assertEqual(result.trace[0]["execution"], "succeeded")

    async def test_rewrite_after_conflicting_prose_reuses_the_observed_evidence(self):
        # 查询一次、故意说反一次、再按原观测纠正。其间不应产生第二次工具请求。
        bad = ROLE + " 未出现异常，所有服务正常"
        good = ROLE + " 健康状态为 BAD"
        attempts = []

        async def respond(*, messages, **kwargs):
            attempts.append(messages[-1]["role"])
            if len(attempts) == 1:
                fn = SimpleNamespace(
                    name="cm_cluster_health", arguments=json.dumps({"cluster": CLUSTER})
                )
                msg = SimpleNamespace(
                    content="", tool_calls=[SimpleNamespace(id="snap", function=fn)]
                )
            else:
                observation = next(m for m in messages if m["role"] == "tool")
                source = json.loads(observation["content"])["evidence_id"]
                cause = bad if len(attempts) == 2 else good
                answer = {"root_cause": cause, "evidence": [source], "actions": []}
                msg = SimpleNamespace(content=json.dumps(answer), tool_calls=[])
            reason = "tool_calls" if msg.tool_calls else "stop"
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=reason)])

        gateway = FixedGateway([])
        settings = Settings(
            _env_file=None,
            llm_model="fixture",
            llm_context_tokens=0,
            llm_single_system_message=False,
        )
        with (
            patch.object(loop, "_ensure_tracing"),
            patch.object(loop, "get_settings", return_value=settings),
            patch.object(gateway, "create", side_effect=respond),
        ):
            result = await loop.run(
                "查看 HBase 健康", ctx=self.ctx, clusters=[CLUSTER], gateway=gateway
            )
        self.assertTrue(result.ok)
        self.assertEqual(result.final["root_cause"], good)
        self.assertEqual(result.last_rejected["root_cause"], bad)
        self.assertEqual(len(result.trace), 1)
        self.assertEqual(len(attempts), 3)

    def check_reports(self, name, scenario_id, result, right, wrong, **extra):
        trace = [{"step": 1, "tool": name, "result": result, "args": {}}]
        scenario = next(s for s in SCENARIOS if s.id == scenario_id)
        for phrase, expected in ((right, True), (wrong, False)):
            with self.subTest(phrase=phrase):
                report = {"root_cause": phrase, "evidence": [result["evidence_id"]], **extra}
                self.assertEqual(not guard.check(report, trace), expected)
                outcome = Outcome(scenario.id, scenario.category, scenario.question)
                self.assertEqual(
                    judge(scenario, outcome, report, report["evidence"], trace).ok, expected
                )

    async def test_real_reference_does_not_prove_reversed_health(self):
        result = await registry.dispatch("cm_cluster_health", {"cluster": CLUSTER}, self.ctx)
        self.check_reports(
            "cm_cluster_health",
            "hbase-health",
            result,
            ROLE + " 健康状态为 BAD，其他服务正常",
            ROLE + " 未出现异常，所有服务正常",
        )
        self.check_reports(
            "cm_cluster_health", "hbase-health", result, ROLE + " 异常", ROLE + " 健康状态为正常"
        )

    async def test_exact_peak_wins_over_close_number_in_prose(self):
        args = {**self.args, "entity_name": ROLE}
        result = await registry.dispatch("cm_tsquery", args, self.ctx)
        fact = next(observations_for(result)).model_dump()
        self.assertEqual(fact["value"], 1980)
        for bad in (
            "峰值为 2050 MB",
            "峰值2050MB",
            "memstore 达到 2050 MB",
            "peak 2050 MB",
            "RS-11 peak 1980 MB",
            "RS-1 峰值为 1980 MB",
            "peak 1980 GB",
            "峰值为9999 MB",
        ):
            self.check_reports(
                "cm_tsquery",
                "hbase-memstore",
                result,
                "峰值为 1980 MB",
                bad,
                metric_observations=[fact],
            )
        self.check_reports(
            "cm_tsquery",
            "hbase-memstore",
            result,
            "RS-12 peak 1980 MB",
            "RS-12 peak 1980 ms",
            metric_observations=[fact],
        )
