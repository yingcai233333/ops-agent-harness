"""一小时的查询条件没变，补到的样本改变了可引用的事实。"""

import json
from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from sqlalchemy import create_engine

from app.agent import guard, loop, metric_evidence
from app.core.config import Settings
from app.eval.runner import Outcome, judge
from app.eval.scenarios import SCENARIOS
from app.store import session
from app.store.models import MetricPoint
from app.tools import ToolContext, registry
from scripts.gen_mock_data import generate
from scripts.replay_harness import CLUSTER, FixedGateway

ROLE = "hbase-REGIONSERVER-12"
METRIC = "memstore_size_mb"


def report(reply, value):
    fact = next(metric_evidence.observations_for(reply))
    return {
        "root_cause": f"RS-12 的峰值为 {value} MB",
        "evidence": [reply["evidence_id"]],
        "metric_observations": [fact.model_dump()],
    }


class ObservationTests(IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        self.ctx = ToolContext(allowed_clusters={CLUSTER})
        self.end = generate()["anchor"].astimezone() + timedelta(seconds=1)
        self.start = self.end - timedelta(hours=1)
        self.args = dict(
            cluster=CLUSTER,
            metric=METRIC,
            start_at=self.start.isoformat(),
            end_at=self.end.isoformat(),
        )
        self.series = dict(self.args, entity_name=ROLE)

    def late_point(self):
        ts = self.end - timedelta(microseconds=500000)
        with session.session_scope() as db:
            db.add(
                MetricPoint(
                    cluster_name=CLUSTER,
                    entity_name=ROLE,
                    entity_type="ROLE",
                    metric=METRIC,
                    ts=ts.replace(tzinfo=None),
                    value=2200,
                )
            )

    async def test_rank_uses_effective_filters_both_endpoints_and_observation(self):
        async def query(**kwargs):
            result = await registry.dispatch("cm_metric_rank", {**self.args, **kwargs}, self.ctx)
            return result["evidence_id"]

        first = await query()
        self.assertTrue(first.startswith(f"rank:{CLUSTER}:{METRIC}:"))
        self.assertEqual(
            first,
            await query(
                minutes=120,
                order="DESC",
                entity_type="role",
                start_at=self.start.astimezone(timezone.utc).isoformat(),
            ),
        )
        # 即使结果行相同，查询范围、排序方向或请求的行数变化也要能区分。
        for change in (
            dict(top_k=50),
            dict(order="asc"),
            dict(start_at=self.start + timedelta(microseconds=1)),
            dict(end_at=self.end - timedelta(minutes=15)),
            dict(end_at=self.end - timedelta(microseconds=1)),
        ):
            self.assertNotEqual(first, await query(**change))
        self.late_point()
        newer = await query()
        self.assertNotEqual(first, newer)
        self.assertEqual(first.rsplit(":", 1)[0], newer.rsplit(":", 1)[0])

    async def pair(self):
        old = await registry.dispatch("cm_tsquery", self.series, self.ctx)
        self.late_point()
        new = await registry.dispatch("cm_tsquery", self.series, self.ctx)
        self.assertEqual([old["data"]["peak"], new["data"]["peak"]], [1980, 2200])
        trace = [{"tool": "cm_tsquery", "result": reply} for reply in (old, new)]
        return old, new, trace

    async def test_query_stable_across_offsets_but_observation_changes(self):
        old, new, trace = await self.pair()
        args = dict(self.series, end_at=self.end.astimezone(timezone.utc), minutes=10)
        again = await registry.dispatch("cm_tsquery", args, self.ctx)
        self.assertEqual(new["evidence_id"], again["evidence_id"])
        self.assertNotEqual(old["evidence_id"], new["evidence_id"])
        self.assertEqual(old["evidence_id"].rsplit(":", 1)[0], new["evidence_id"].rsplit(":", 1)[0])
        for selected, good, bad in ((old, 1980, 2200), (new, 2200, 1980)):
            self.assertEqual(guard.check(report(selected, good), trace), [])
            self.assertTrue(guard.check(report(selected, bad), trace))
        # 只提交末次样本，不可以借用同一次结果里未选中的峰值。
        last_only = report(new, 2200)
        last_only["metric_observations"] = [
            list(metric_evidence.observations_for(new))[1].model_dump()
        ]
        self.assertTrue(guard.check(last_only, trace))

    async def test_distinct_versions_need_unambiguous_text_and_legacy_collisions_fail_closed(self):
        old, new, trace = await self.pair()
        both = report(old, 1980)
        both["evidence"].append(new["evidence_id"])
        both["metric_observations"].extend(report(new, 2200)["metric_observations"])
        self.assertTrue(guard.check(both, trace))
        both["root_cause"] = "两次查询的峰值不同，详见指标明细"
        self.assertEqual(guard.check(both, trace), [])
        new["evidence_id"] = old["evidence_id"]
        self.assertTrue(guard.check(report(old, 1980), trace))
        self.assertFalse(guard.check(report(old, 1980), [trace[0], trace[0]]))

    async def test_no_data_is_cleared_only_by_a_success_in_the_same_window(self):
        old, new, trace = await self.pair()
        scope = {key: old["data"][key] for key in metric_evidence.MetricScope.model_fields}
        missing = {
            "tool": "cm_tsquery",
            "result": {"code": "INVALID_INPUT", "reason": "no_data", "data": scope},
        }
        timeout = {"tool": "cm_tsquery", "result": {"code": "TOOL_TIMEOUT"}}
        self.assertEqual(metric_evidence.empty_windows([missing, timeout]), [scope])
        self.assertEqual(metric_evidence.empty_windows([missing, timeout, *trace]), [])
        other = dict(scope, entity="hbase-REGIONSERVER-11")
        missing["result"]["data"] = other
        self.assertEqual(metric_evidence.empty_windows([missing, *trace]), [other])

    async def test_other_versions_cannot_justify_actions_or_untyped_readings(self):
        old, new, trace = await self.pair()
        draft = report(old, 1980)
        draft["actions"] = ["核实 RS-12 峰值 2200 MB"]
        self.assertTrue(guard.check(draft, trace))
        draft.update(actions=[], root_cause="本次读数为 2200")
        self.assertTrue(guard.check(draft, trace))
        draft["root_cause"] = "本次读数为 1980"
        self.assertEqual(guard.check(draft, trace), [])

    async def test_judge_rechecks_attached_report_without_changing_it(self):
        old, new, trace = await self.pair()
        scenario = next(item for item in SCENARIOS if item.id == "hbase-memstore")
        draft = report(old, 1980)
        metric_evidence.attach_sampling(draft, trace)
        for value, expected in ((1980, True), (2200, False)):
            draft["metric_observations"][0]["value"] = value
            outcome = Outcome(scenario.id, scenario.category, scenario.question)
            result = judge(scenario, outcome, draft, draft["evidence"], trace)
            self.assertEqual(result.ok, expected, result.failed_checks)
            self.assertIn("sampling", draft["metric_observations"][0])

    async def test_conflicting_draft_never_reaches_final_event(self):
        settings = Settings(
            _env_file=None, llm_model="fixture", llm_context_tokens=0, llm_request_max_bytes=65536
        )
        gateway = FixedGateway([])
        events = []

        async def emit(name, data):
            events.append(name)

        async def respond(**kwargs):
            seen = [json.loads(m["content"]) for m in kwargs["messages"] if m["role"] == "tool"]
            if len(seen) < 2:
                if seen:
                    self.late_point()
                function = SimpleNamespace(name="cm_tsquery", arguments=json.dumps(self.series))
                call = SimpleNamespace(id=str(len(seen)), function=function)
                msg = SimpleNamespace(content="", tool_calls=[call])
            else:
                msg = SimpleNamespace(content=json.dumps(report(seen[0], 2200)), tool_calls=[])
            reason = "tool_calls" if msg.tool_calls else "stop"
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=reason)])

        gateway.create = respond
        with (
            patch.object(loop, "_ensure_tracing"),
            patch.object(loop, "get_settings", return_value=settings),
        ):
            result = await loop.run(
                "查 RS-12 峰值",
                ctx=self.ctx,
                clusters=[CLUSTER],
                gateway=gateway,
                max_steps=3,
                max_reject=0,
                emit=emit,
            )
        self.assertEqual(result.reason, "rejected")
        self.assertIn("rejected", events)
        self.assertNotIn("final", events)
