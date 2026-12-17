"""同窗对照。固定模型只发请求，查询、参数、范围和证据均经过正式代码。"""

import json
from contextlib import nullcontext
from datetime import date, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine, delete, event, select

from app.agent import cdp, claims, guard, loop, metric_evidence, router
from app.agent.cdp_compaction import compact_tool_message
from app.agent.scope import DiagnosisScope
from app.agent.turn import tool_content
from app.core.config import Settings
from app.eval.runner import Outcome, judge
from app.eval.scenarios import SCENARIOS
from app.infra import HDFS, YARN
from app.knowledge.draft import Content
from app.rag.archive_metadata import ArchiveMetadata, excluded_versions
from app.store import session
from app.store.chat_store import conclusion_to_text
from app.store.models import Host, MetricPoint, Role
from app.store.starrocks import ReadConnection
from app.tools import ToolContext, registry
from app.tools.execution import Attempt, RepeatGuard
from app.tools.kb_tool import KbSearchParams
from scripts.gen_mock_data import generate
from scripts.replay_harness import FixedGateway

MAIN, COLD = "demo-hot", "demo-archive"
DN, QUEUE = "hdfs_datanode_io", "yarn_queue_pressure"


def conclusion(result, index=0):
    fact = list(metric_evidence.observations_for(result))[index]
    return dict(
        root_cause=f"{fact.entity} 的峰值为 {fact.value}",
        evidence=[fact.evidence_id],
        metric_observations=[fact.model_dump()],
        actions=[],
        confidence="low",
    )


class InfrastructureTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        self.enterContext(patch.object(session, "_engine", self.engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        self.anchor = generate()["anchor"].astimezone()
        self.peak_at = self.anchor - timedelta(minutes=15)
        self.end = self.anchor + timedelta(seconds=1)
        self.start = self.end - timedelta(hours=1)
        self.window = dict(start_at=self.start.isoformat(), end_at=self.end.isoformat())
        self.ctx = ToolContext(allowed_clusters={MAIN, COLD})

    async def query(self, name, cluster=MAIN, **overrides):
        args = {"cluster": cluster, **self.window, **overrides}
        return await registry.dispatch(name, args, self.ctx)

    async def test_datanode_matches_host_and_ack_is_at_the_write_peak(self):
        with session.session_scope() as db:
            hosts = set(db.execute(select(Host.cluster_name, Host.hostname)).all())
            for role in db.scalars(select(Role)):
                self.assertIn((role.cluster_name, role.host_name), hosts)
        result = await self.query(DN, top_k=1)
        data = result["data"]
        self.assertTrue(data["has_more"])
        (row,) = data["items"]
        self.assertEqual(
            (row["entity"], row["peak"], row["peak_at"]),
            ("hdfs-DATANODE-12", 420, self.peak_at.isoformat()),
        )
        ack = await self.query("cm_tsquery", entity_name=row["entity"], metric="hdfs_ack_rtt_ms")
        self.assertEqual((row["at_peak"]["hdfs_ack_rtt_ms"], ack["data"]["peak"]), (95, 130))
        self.assertNotEqual(ack["data"]["peak_at"], row["peak_at"])
        cold = await self.query(DN, COLD)
        self.assertEqual(cold["data"]["items"][0]["peak"], 16)

    async def test_queue_peak_and_last_are_different_and_isolated_by_cluster(self):
        data = (await self.query(QUEUE, COLD, queue="root.etl"))["data"]
        (item,) = data["items"]
        self.assertEqual(item["peak"], 49152)
        self.assertEqual(item["at_peak"]["yarn_available_mb"], 1024)
        self.assertEqual(item["at_peak"]["yarn_pending_containers"], 12)
        series = await self.query(
            "cm_tsquery",
            COLD,
            entity_name=item["entity"],
            entity_type=data["entity_type"],
            metric=data["metric"],
        )
        self.assertEqual(series["data"]["peak_at"], item["peak_at"])
        self.assertEqual(series["data"]["last"], 0)
        control = await self.query(QUEUE, queue="root.etl")
        self.assertEqual(control["data"]["items"][0]["peak"], 0)
        self.assertEqual(
            control["data"]["items"][0]["peak_at"],
            (self.anchor - timedelta(minutes=55)).isoformat(),
        )

    async def test_summary_and_source_log_stay_on_the_right_role(self):
        for cluster, svc, role, text in (
            (MAIN, "HDFS-1", "hdfs-DATANODE-12", "BlockReceiver"),
            (COLD, "YARN-1", "yarn-RESOURCEMANAGER-01", "root.etl"),
        ):
            filters = dict(service=svc, role=role, level="WARN")
            logs = await self.query("log_summary", cluster, **filters)
            self.assertEqual(logs["data"]["total"], 1)
            (ref,) = logs["data"]["groups"][0]["sample_evidence_ids"]
            detail = await self.query("query_logs", cluster, **filters, evidence_id=ref)
            self.assertIn(text, detail["data"]["logs"][0]["message"])
            filters["role"] = "other"
            wrong = await self.query("query_logs", cluster, **filters, evidence_id=ref)
            self.assertEqual(wrong["reason"], "no_data")

    async def test_same_window_contrast_and_replay(self):
        policy = cdp.DiagnosticPolicy(self.ctx, chat_only=False)
        for cluster, write_ms, pending_mb in ((MAIN, 420, 0), (COLD, 16, 49152)):
            self.ctx.scope = DiagnosisScope(cluster=cluster, tools=[DN, QUEUE], **self.window)
            trace = []
            draft = dict(
                root_cause="同窗对照，仅列观测。", evidence=[], metric_observations=[], actions=[]
            )
            for name, peak in ((DN, write_ms), (QUEUE, pending_mb)):
                result = await self.query(name, cluster)
                self.assertEqual(result["data"]["items"][0]["peak"], peak)
                trace.append({"tool": name, "result": result})
                draft["evidence"].append(result["evidence_id"])
                draft["metric_observations"].extend(conclusion(result)["metric_observations"])
            self.assertEqual(policy.validate(draft, trace), [])
            left, right = draft["metric_observations"]
            self.assertEqual(left["window_start"], right["window_start"])
            self.assertEqual(left["window_end"], right["window_end"])
            self.assertIn("hdfs_ack_rtt_ms", left["at_peak"])
            self.assertIn("yarn_available_mb", right["at_peak"])
            if cluster == MAIN:
                self.assertIn("同一时刻 hdfs_ack_rtt_ms 95", conclusion_to_text(draft))
                left["at_peak"]["hdfs_ack_rtt_ms"] = 130
                self.assertTrue(policy.validate(draft, trace))
                self.assertEqual(
                    trace[0]["result"]["data"]["items"][0]["at_peak"]["hdfs_ack_rtt_ms"], 95
                )

    async def test_missing_zero_duplicate_and_window_boundaries(self):
        peak = self.peak_at.isoformat()
        before = await self.query(DN, end_at=peak)
        self.assertLess(before["data"]["items"][0]["peak"], 420)
        filters = dict(start_at=peak, datanode="hdfs-DATANODE-12")
        full = await self.query(DN, **filters)
        self.assertEqual(full["data"]["items"][0]["peak"], 420)
        with session.session_scope() as db:
            db.execute(
                delete(MetricPoint).where(
                    MetricPoint.entity_name == filters["datanode"],
                    MetricPoint.metric == "hdfs_ack_rtt_ms",
                    MetricPoint.ts == self.peak_at.replace(tzinfo=None),
                )
            )
        partial = await self.query(DN, **filters)
        self.assertIsNone(partial["data"]["items"][0]["at_peak"]["hdfs_ack_rtt_ms"])
        self.assertNotEqual(full["evidence_id"], partial["evidence_id"])
        with session.session_scope() as db:
            db.add(
                MetricPoint(
                    cluster_name=MAIN,
                    entity_name=filters["datanode"],
                    entity_type="ROLE",
                    metric="hdfs_write_block_avg_ms",
                    value=419,
                    ts=self.peak_at.replace(tzinfo=None),
                )
            )
        self.assertEqual((await self.query(DN, **filters))["code"], "INVALID_INPUT")
        empty = await self.query(QUEUE, queue="root.absent")
        self.assertEqual(empty["reason"], "no_data")
        self.assertNotIn("evidence_id", empty)
        missing = metric_evidence.empty_windows([dict(tool=QUEUE, result=empty)])
        self.assertEqual(missing[0]["entity"], "root.absent")

    def insert_point(self, name, metric, value, when, kind="ROLE"):
        with session.session_scope() as db:
            db.add(
                MetricPoint(
                    cluster_name=MAIN,
                    entity_name=name,
                    entity_type=kind,
                    metric=metric,
                    value=value,
                    ts=when.replace(tzinfo=None),
                )
            )

    async def test_denied_cluster_cannot_be_replaced_by_an_accessible_one(self):
        denied = await self.query(DN, "unavailable")
        self.assertEqual(denied["code"], "FORBIDDEN")
        policy = cdp.DiagnosticPolicy(self.ctx, chat_only=False)
        trace = [dict(tool=DN, result=denied)]
        self.assertTrue(policy.ready_for_json(frozenset({DN}), trace))
        success = await self.query(DN)
        trace.append(dict(tool=DN, result=success))
        self.assertTrue(policy.validate(conclusion(success), trace))
        low = dict(root_cause="改查其他集群", confidence="low", evidence=[])
        self.assertFalse(policy.validate(low, trace))
        self.assertIn("无法", low["root_cause"])

    async def test_case_and_aliases_do_not_relax_structured_identity(self):
        for tool, cluster, valid, invalid in (
            (
                DN,
                MAIN,
                ("hdfs-datanode-12", "DataNode-12", "DN-012"),
                ("DN-09", "DataNode-09", "RS-12"),
            ),
            (
                QUEUE,
                COLD,
                ("ROOT.ETL", "队列 Root.Etl"),
                ("batch.bad", "队列 batch", "队列 root.fake"),
            ),
        ):
            result = await self.query(tool, cluster)
            trace = [dict(tool=tool, result=result)]
            report = conclusion(result)
            value = report["metric_observations"][0]["value"]
            for alias in valid + invalid:
                with self.subTest(alias=alias):
                    draft = dict(report, root_cause=f"{alias} 峰值为 {value}")
                    self.assertEqual(bool(guard.check(draft, trace)), alias in invalid)
            report["metric_observations"][0]["entity"] = valid[0]
            self.assertTrue(guard.check(report, trace))

    async def test_companion_cannot_borrow_the_separate_ack_peak(self):
        ranking = await self.query(DN)
        ack = await self.query(
            "cm_tsquery", entity_name="hdfs-DATANODE-12", metric="hdfs_ack_rtt_ms"
        )
        trace = [dict(tool=DN, result=ranking), dict(tool="cm_tsquery", result=ack)]
        answer = conclusion(ranking)
        answer["root_cause"] = "同一台 DataNode 有两项观测。"
        answer["metric_observations"].extend(conclusion(ack)["metric_observations"])
        answer["evidence"].append(ack["evidence_id"])
        for text in ("写块峰值时刻 ACK 为 95 ms", "ACK 峰值为 130 ms"):
            self.assertFalse(guard.check(dict(answer, reasoning=text), trace), text)
        for text in (
            "写块峰值时刻 ACK 为 130 ms",
            "峰值时刻，ACK 为 130 ms",
            "同时 ACK 延迟为 95 s",
            "该时刻 ACK 为 130 ms",
        ):
            self.assertTrue(guard.check(dict(answer, reasoning=text), trace), text)
        queue = await self.query(QUEUE, COLD)
        queue_trace = [dict(tool=QUEUE, result=queue)]
        valid = dict(conclusion(queue), reasoning="峰值时可用内存为 1024 MB")
        self.assertFalse(guard.check(valid, queue_trace))
        self.assertTrue(
            guard.check(dict(valid, reasoning="峰值时可用内存为 49152 MB"), queue_trace)
        )

    async def test_rank_refresh_removes_only_matching_empty_windows(self):
        with session.session_scope() as db:
            db.execute(delete(MetricPoint).where(MetricPoint.entity_type == "QUEUE"))
        trace = []
        for filters in (
            {},
            {"queue": "root.etl"},
            {"queue": "root.other"},
            {"queue": "root.etl", "end_at": self.peak_at.isoformat()},
        ):
            trace.append(dict(tool=QUEUE, result=await self.query(QUEUE, **filters)))
        missing = metric_evidence.empty_windows(trace)
        draft = dict(root_cause="直接扩容", actions=["立即扩容"], evidence=[], confidence="low")
        self.assertFalse(cdp.DiagnosticPolicy(self.ctx, False).validate(draft, trace))
        self.assertEqual(draft["actions"], [])
        self.assertIn("缺少指标样本", draft["root_cause"])
        self.assertEqual(len(missing), 4)
        self.assertIn("全部对象", conclusion_to_text(dict(metric_no_data=missing)))
        self.insert_point("root.etl", YARN.primary, 0, self.anchor, "QUEUE")
        full = await self.query(QUEUE, queue="root.etl")
        trace.append(dict(tool=QUEUE, result=full))
        self.assertEqual(metric_evidence.empty_windows(trace), missing[2:])
        self.assertNotIn("code", full)

    async def test_individual_sampling_and_visible_snapshot(self):
        stale = self.end - timedelta(minutes=40)
        self.insert_point("hdfs-DATANODE-32", HDFS.primary, 540, stale)
        result = await self.query(DN, top_k=2)
        first, second = result["data"]["items"]
        self.assertEqual(first["sampling"]["gap_seconds"], 2400)
        self.assertEqual(second["sampling"]["status"], "within_gap")
        message = compact_tool_message(
            {"role": "tool", "content": tool_content(result)}, keep_excerpt=True
        )
        visible = json.loads(message["content"])
        self.assertEqual(visible["data"]["latest_sample_at"], first["latest_sample_at"])
        draft = conclusion(result)
        metric_evidence.attach_sampling(draft, [dict(tool=DN, result=visible)])
        saved = draft["metric_observations"][0]
        self.assertEqual(saved["sampling"]["status"], "lagging")
        self.assertIn("at_peak", saved)
        self.assertIn("采样滞后", conclusion_to_text(draft))
        del first["latest_sample_at"]
        legacy = compact_tool_message(
            {"role": "tool", "content": tool_content(result)}, keep_excerpt=True
        )
        self.assertIsNone(json.loads(legacy["content"])["data"].get("latest_sample_at"))

    async def test_conflicts_affect_only_the_invalid_object_or_reading(self):
        name = "hdfs-DATANODE-12"
        for metric, value in ((HDFS.primary, 420), ("hdfs_ack_rtt_ms", 95)):
            self.insert_point(name, metric, value, self.peak_at)
        clean = await self.query(DN)
        self.assertEqual(clean["data"]["items"][0]["at_peak"]["hdfs_ack_rtt_ms"], 95)
        self.assertNotIn("quality_warning", clean["data"]["items"][0])
        for value in (600, 601):
            self.insert_point("hdfs-DATANODE-99", HDFS.primary, value, self.peak_at)
        self.insert_point(name, "hdfs_ack_rtt_ms", 130, self.peak_at)
        mixed = await self.query(DN)
        self.assertEqual(mixed["data"]["items"][0]["entity"], name)
        self.assertEqual(len(mixed["data"]["items"]), len(clean["data"]["items"]))
        draft = conclusion(mixed)
        trace = [dict(tool=DN, result=mixed)]
        self.assertTrue(guard.check(dict(draft, reasoning="峰值时 ACK 为 95 ms"), trace))
        metric_evidence.attach_sampling(draft, trace)
        first = draft["metric_observations"][0]
        self.assertIsNone(first["at_peak"]["hdfs_ack_rtt_ms"])
        self.assertIn("已排除 1", first["quality_warning"])
        self.assertIn("冲突", conclusion_to_text(draft))

    async def test_locked_node_or_queue_requires_exact_name_and_metric_access(self):
        for tool, profile, target in ((DN, HDFS, "hdfs-DATANODE-12"), (QUEUE, YARN, "root.etl")):
            subject = {"queue": target} if tool == QUEUE else {"role": target}
            scope = DiagnosisScope(cluster=MAIN, service=profile.service, **subject, **self.window)
            self.ctx.scope = scope
            args = {profile.selector: target}
            self.assertNotIn("code", await self.query(tool, **args))
            for bad in ({}, {profile.selector: target.upper()}):
                self.assertEqual((await self.query(tool, **bad))["code"], "OUT_OF_SCOPE")
            ts = dict(entity_name=target, entity_type=profile.entity_type, metric=profile.primary)
            self.assertNotIn("code", await self.query("cm_tsquery", **ts))
            self.ctx.scope = scope.model_copy(update={"metrics": [profile.primary]})
            self.assertEqual((await self.query(tool, **args))["code"], "OUT_OF_SCOPE")
            names = {
                s["function"]["name"]
                for s in cdp.effective_schemas(self.ctx, archive_filters=False)
            }
            self.assertNotIn(tool, names)
            self.assertIn("cm_tsquery", names)
            if tool == QUEUE:
                self.assertNotIn("log_summary", names)
                self.assertEqual(
                    (await self.query("cm_tsquery", **dict(ts, entity_type="ROLE")))["code"],
                    "OUT_OF_SCOPE",
                )
        with self.assertRaises(ValueError):
            DiagnosisScope(cluster=MAIN, service=HDFS.service, queue="root.etl", **self.window)

    async def test_no_sql_outside_scope_or_budget(self):
        statements = []
        event.listen(self.engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
        self.ctx.allowed_clusters = {MAIN}
        self.assertEqual((await self.query(QUEUE, COLD))["code"], "FORBIDDEN")
        self.assertEqual((await self.query(QUEUE, top_k=11))["code"], "INVALID_ARGS")
        self.assertEqual((await self.query(QUEUE, queue=" "))["code"], "INVALID_ARGS")
        self.assertEqual((await self.query(DN, node="typo"))["code"], "INVALID_ARGS")
        self.assertEqual((await self.query(DN, end_at=None))["code"], "INVALID_INPUT")
        wide = dict(start_at=(self.end - timedelta(minutes=121)).isoformat())
        self.assertEqual((await self.query(QUEUE, **wide))["code"], "INVALID_INPUT")
        for scope in (dict(service="HDFS-1", role="hdfs-DATANODE-12"), wide):
            self.ctx.scope = DiagnosisScope(**{"cluster": MAIN, **self.window, **scope})
            names = {
                s["function"]["name"]
                for s in cdp.effective_schemas(self.ctx, archive_filters=False)
            }
            self.assertEqual(names.intersection({DN, QUEUE}), {DN} if "role" in scope else set())
            self.assertEqual((await self.query(DN))["code"], "OUT_OF_SCOPE")
        self.ctx.allowed_tools = frozenset({"cm_tsquery"})
        self.assertEqual((await self.query(QUEUE))["code"], "TOOL_FORBIDDEN")
        self.assertEqual(statements, [])

    async def test_fixed_window_repeats_have_one_select_per_accepted_call(self):
        statements = []
        event.listen(self.engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
        state = RepeatGuard()
        decisions = []
        for i in range(3):
            args = {"cluster": MAIN, **self.window, "minutes": 5 + i}
            if i == 1:
                args["end_at"] = self.end.astimezone(timezone.utc).isoformat()
            attempt = Attempt(state)
            reply = await registry.dispatch(DN, args, self.ctx, attempt=attempt)
            decisions.append(attempt.finish(reply))
        self.assertEqual(decisions, ["succeeded", "succeeded", "repeat_blocked"])
        self.assertEqual(len(statements), 2)

    async def test_rank_claims_match_visible_entity_value_and_time(self):
        for name, cluster, other in ((DN, MAIN, "hdfs-DATANODE-09"), (QUEUE, COLD, "root.fake")):
            result = await self.query(name, cluster)
            trace = [dict(tool=name, result=result)]
            draft = conclusion(result)
            self.assertFalse(guard.check(draft, trace))
            self.assertTrue(
                guard.check(
                    dict(draft, root_cause=f"{other} 峰值为 {result['data']['items'][0]['peak']}"),
                    trace,
                )
            )
            for change in (
                dict(observed_at=self.end.isoformat()),
                dict(value=1),
                dict(entity=other),
            ):
                bad = {**draft["metric_observations"][0], **change}
                self.assertTrue(guard.check(dict(draft, metric_observations=[bad]), trace))
            compact = compact_tool_message(
                {"role": "tool", "content": tool_content(result)}, keep_excerpt=True
            )
            visible = [dict(tool=name, result=json.loads(compact["content"]))]
            self.assertFalse(guard.check(draft, visible))
            self.assertTrue(guard.check(conclusion(result, 1), visible))

    async def test_utc_projection_with_mocked_starrocks_session(self):
        # 只验证 UTC 读写约定与路由，不代表连接过实际 StarRocks。
        with session.session_scope() as db:
            db.execute(delete(MetricPoint))
            ts = self.peak_at.astimezone(timezone.utc).replace(tzinfo=None)
            db.add(
                MetricPoint(
                    cluster_name=COLD,
                    entity_type="QUEUE",
                    entity_name="root.x",
                    metric="yarn_pending_mb",
                    ts=ts,
                    value=1234,
                )
            )
        self.ctx.evidence_source = "starrocks_all"
        with patch(
            "app.store.monitoring.starrocks_read", side_effect=session.session_scope
        ) as source:
            result = await self.query(QUEUE, COLD)
        source.assert_called_once()
        self.assertEqual(result["data"]["items"][0]["peak_at"], self.peak_at.isoformat())

    async def test_starrocks_driver_shape_and_bound_values(self):
        # 使用真实 SQL 编译和返回适配，驱动层用一行内存记录代替网络。
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        ts = self.peak_at.astimezone(timezone.utc).replace(tzinfo=None)
        row = {"entity": "root.test", "ts": ts}
        for name, value in zip(YARN.metrics, [1000, 200, 800, 2, 1], strict=True):
            row[name] = value
            row["bad_" + name] = 0
        row.update(rn=1, latest=ts, invalid=0, excluded=0)
        cursor.description = [(field,) for field in row]
        cursor.fetchall.return_value = [tuple(row.values())]
        self.ctx.evidence_source = "starrocks_all"
        reader = ReadConnection(connection, datetime_as_utc=True)
        with patch("app.store.monitoring.starrocks_read", return_value=nullcontext(reader)):
            result = await self.query(QUEUE, COLD, queue="root.test")
        sql, values = cursor.execute.call_args.args
        self.assertNotIn("root.test", sql)
        self.assertIn("root.test", values.values())
        self.assertIn("row_number()", sql.lower())
        self.assertEqual(result["data"]["items"][0]["peak_at"], self.peak_at.isoformat())

    async def test_agent_with_fixed_messages_and_live_sql_and_judge(self):
        settings = Settings(
            _env_file=None, llm_model="fixture", llm_context_tokens=0, llm_request_max_bytes=65536
        )
        self.enterContext(patch.object(loop, "get_settings", return_value=settings))
        self.enterContext(patch.object(loop, "_ensure_tracing"))
        for case, name, cluster in (("hdfs-slow-worker", DN, MAIN), ("yarn-pressure", QUEUE, COLD)):
            scenario = next(sc for sc in SCENARIOS if sc.id == case)
            self.ctx.scope = DiagnosisScope(cluster=cluster, tools=[name], **self.window)
            gateway = FixedGateway([])

            async def respond(**request):
                replies = [m for m in request["messages"] if m["role"] == "tool"]
                if replies:
                    output = conclusion(json.loads(replies[0]["content"]))
                    message = SimpleNamespace(content=json.dumps(output), tool_calls=[])
                else:
                    self.assertEqual([t["function"]["name"] for t in request["tools"]], [name])
                    args = dict(cluster=cluster, **self.window)
                    fn = SimpleNamespace(name=name, arguments=json.dumps(args))
                    message = SimpleNamespace(
                        content="", tool_calls=[SimpleNamespace(id="one", function=fn)]
                    )
                reason = "tool_calls" if message.tool_calls else "stop"
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=message, finish_reason=reason)]
                )

            gateway.create = respond
            result = await loop.run(
                scenario.question, ctx=self.ctx, clusters=[cluster], gateway=gateway, max_steps=2
            )
            self.assertTrue(result.ok, (result.reason, result.problems))
            self.assertEqual([t["execution"] for t in result.trace], ["succeeded"])
            out = Outcome(case, scenario.category, scenario.question, tools_called=[name])
            judge(scenario, out, result.final, result.final["evidence"], trace=result.trace)
            self.assertFalse(out.failed_checks, out.failed_checks)
            row = result.final["metric_observations"][0]
            original = row["sampling"]["status"]
            row["sampling"]["status"] = "tampered"
            changed = Outcome(case, scenario.category, scenario.question, tools_called=[name])
            judge(scenario, changed, result.final, result.final["evidence"], trace=result.trace)
            self.assertTrue(any("sampling" in msg for msg in changed.failed_checks))
            row["sampling"]["status"] = original
            if name == DN:
                result.final["metric_observations"][0]["at_peak"]["hdfs_ack_rtt_ms"] = 130
                wrong = Outcome(case, scenario.category, scenario.question, tools_called=[name])
                judge(scenario, wrong, result.final, result.final["evidence"], trace=result.trace)
                self.assertIn("峰值同一时刻的读数与所引证据不符", wrong.failed_checks)

    def test_archive_filter_and_intent(self):
        archives = {}
        for i, component in enumerate(("HDFS", "YARN", "GENERAL")):
            draft = Content(
                title="记录", body="核对采样点", component=component, category="incident"
            )
            self.assertEqual(
                KbSearchParams(query="核对", component=component).component, draft.component
            )
            archives[component] = ArchiveMetadata(
                doc_key=str(i) * 32,
                version=1,
                category="incident",
                component=component,
                effective_on=date.today(),
            )
        self.assertEqual(
            excluded_versions(
                archives,
                clusters={MAIN},
                component="HDFS",
                component_version="",
                as_of=date.today(),
            ),
            ["YARN"],
        )
        self.assertEqual(router.classify("YARN 一直排队"), "fault")
        self.assertEqual(router.classify("HDFS 的 HA 和 QJM 是怎么工作的？"), "knowledge")

    async def test_queue_names_ignore_metadata_but_reject_other_subjects(self):
        result = await self.query(QUEUE, COLD)
        trace = [dict(tool=QUEUE, result=result)]
        report = conclusion(result)
        for prefix in (
            "root.etl 在 fair-scheduler.xml 中的",
            "root.etl 对照 yarn.scheduler.capacity",
            "root.etl 在 v3.4",
            "对照 Impala 队列时 root.etl",
            "HDFS 队列和 HBase 队列对照下 root.etl",
            "队列 root.etl 参见 scheduler.json 和 yarn.log",
            "root.etl 队列对照其他配置 spark.executor.memory",
        ):
            with self.subTest(prefix=prefix):
                draft = dict(report, root_cause=f"{prefix} 峰值为 49152 MB")
                self.assertFalse(guard.check(draft, trace))
        for prefix in (
            "batch.bad",
            "队列 batch.bad",
            "batch.bad 队列",
            "YARN 队列 batch.bad",
            "queue=batch",
            "queue root.etl2",
            "参照 yarn.scheduler.capacity 的 root.fake",
        ):
            with self.subTest(prefix=prefix):
                draft = dict(report, root_cause=f"{prefix} 峰值为 49152 MB")
                self.assertTrue(claims.conflicts(draft, trace))

    async def test_queue_peak_context_covers_every_companion_until_time_changes(self):
        result = await self.query(QUEUE, COLD)
        trace = [dict(tool=QUEUE, result=result)]
        report = conclusion(result)
        prefix = "root.etl 峰值时可用内存 1024 MB"
        for sep in ("，", ", "):
            valid = dict(report, reasoning=f"{prefix}{sep}待分配容器 12 个")
            self.assertFalse(guard.check(valid, trace))
            # 1024 是同一行的内存值。即使数字来源合法，也不能借给容器数。
            for count in (99, 1024):
                with self.subTest(sep=sep, count=count):
                    bad = dict(report, reasoning=f"{prefix}{sep}待分配容器 {count} 个")
                    self.assertIn("伴随读数", " ".join(claims.conflicts(bad, trace)))
                    self.assertTrue(guard.check(bad, trace))

    async def test_service_before_queue_is_not_a_second_queue(self):
        ranking = await self.query(QUEUE, COLD, top_k=1)
        trace = [dict(tool=QUEUE, result=ranking)]
        answer = conclusion(ranking)
        text = "YARN-1 队列 root.etl 待分配内存峰值最高，为 49152.0 MB，当时可用内存为 1024.0 MB。"
        answer["root_cause"] = text
        answer["reasoning"] = "同时刻该队列可用内存仅为 1024.0 MB。"
        self.assertFalse(guard.check(answer, trace))
        for wrong in (text.replace("root.etl", "root.other"), text.replace("1024", "49152")):
            self.assertTrue(guard.check(dict(answer, root_cause=wrong), trace))
        self.assertTrue(guard.check(dict(answer, reasoning="同时刻可用内存仅为 49152 MB"), trace))

    async def test_peak_context_follows_the_named_queue_across_commas(self):
        result = await self.query(QUEUE, COLD)
        trace = [dict(tool=QUEUE, result=result)]
        report = conclusion(result)
        report["metric_observations"].extend(conclusion(result, 1)["metric_observations"])
        for text in (
            "root.etl，峰值时，可用内存 1024 MB，待分配容器 12 个",
            "root.etl 峰值时，待分配容器 12 个，root.interactive 峰值时可用内存 16384 MB",
        ):
            self.assertFalse(guard.check(dict(report, reasoning=text), trace), text)
        for text in (
            "root.fake 峰值时，待分配容器 12 个",
            "root.interactive 峰值时，可用内存 1024 MB",
            "root.etl 峰值时，待分配容器 12 个，可用内存 16384 MB",
        ):
            self.assertTrue(claims.conflicts(dict(report, reasoning=text), trace), text)

    async def test_ack_context_resets_for_an_independent_time_or_sentence(self):
        ranking = await self.query(DN)
        ack = await self.query(
            "cm_tsquery", entity_name="hdfs-DATANODE-12", metric="hdfs_ack_rtt_ms"
        )
        trace = [dict(tool=DN, result=ranking), dict(tool="cm_tsquery", result=ack)]
        report = conclusion(ranking)
        report["root_cause"] = "同一台 DataNode 有两项观测。"
        report["metric_observations"].extend(conclusion(ack)["metric_observations"])
        report["evidence"].append(ack["evidence_id"])
        prefix = "写块峰值时刻为 12:10，"
        for suffix in ("ACK 为 130 ms", "可见延迟, ACK 为 130 ms", "ACK 为 130 ms 后回落"):
            bad = dict(report, reasoning=prefix + suffix)
            self.assertIn("伴随读数", " ".join(guard.check(bad, trace)), suffix)
        for suffix in (
            "ACK 为 95 ms，之后 ACK 峰值为 130 ms",
            "ACK 为 95 ms，五分钟后 ACK 为 130 ms",
            "ACK 为 95 ms，全窗 ACK 峰值为 130 ms",
            "ACK 为 95 ms，ACK 全窗峰值为 130 ms",
            "ACK 为 95 ms，写块峰值时刻后 ACK 为 130 ms",
            "ACK 为 95 ms 五分钟后 ACK 为 130 ms",
            "ACK 为 95 ms，另外独立查询的 ACK 为 130 ms",
            "ACK 为 95 ms；ACK 为 130 ms",
            "ACK 为 95 ms。ACK 为 130 ms",
            "ACK 为 95 ms\nACK 为 130 ms",
        ):
            self.assertFalse(guard.check(dict(report, reasoning=prefix + suffix), trace), suffix)

    async def test_cited_non_root_queue_binds_by_full_name(self):
        self.insert_point("batch.team", YARN.primary, 4096, self.anchor, "QUEUE")
        result = await self.query(QUEUE)
        trace = [dict(tool=QUEUE, result=result)]
        report = conclusion(result)
        report["metric_observations"].extend(conclusion(result, 1)["metric_observations"])
        self.assertFalse(guard.check(dict(report, reasoning="BATCH.team 峰值为 4096 MB"), trace))
        for subject in ("batch.team", "batch.team2", "YARN 队列 batch.unknown"):
            bad = dict(report, reasoning=f"{subject} 峰值为 0 MB")
            self.assertTrue(claims.conflicts(bad, trace), subject)
