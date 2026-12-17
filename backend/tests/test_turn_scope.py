"""固定模型逐步检查真正发出的工具列表、范围提示和 JSON 收尾。"""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from sqlalchemy import create_engine

from app.agent import loop, router
from app.agent.scope import DiagnosisScope
from app.api.chat import ChatRequest, _legacy_payload, _request_payload
from app.core.config import Settings
from app.store import session
from app.store.chat_store import turn_metadata
from app.tools import ToolContext
from scripts.gen_mock_data import generate
from scripts.replay_harness import CLUSTER, FixedGateway

RANK = "cm_metric_rank"
HEALTH = "cm_cluster_health"


class TurnScopeTests(IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        self.end = generate()["anchor"].astimezone() + timedelta(seconds=1)
        self.window = dict(
            cluster=CLUSTER,
            start_at=(self.end - timedelta(hours=1)).isoformat(),
            end_at=self.end.isoformat(),
        )
        self.args = dict(self.window, metric="memstore_size_mb")
        self.ctx = ToolContext(allowed_clusters={CLUSTER})
        self.settings = Settings(
            _env_file=None,
            llm_model="fixture",
            llm_json_with_tools=False,
            llm_json_mode=True,
            llm_context_tokens=0,
            llm_request_max_bytes=65536,
        )
        self.enterContext(patch.object(loop, "_ensure_tracing"))
        self.enterContext(patch.object(loop, "get_settings", return_value=self.settings))
        self.requests = []

    async def exercise(self, tools, calls, **scope_args):
        self.ctx.scope = DiagnosisScope(**{**self.window, "tools": tools, **scope_args})
        gateway = FixedGateway([])

        async def send(**kwargs):
            request = [item["function"]["name"] for item in kwargs.get("tools", [])]
            self.requests.append(
                (request, kwargs.get("response_format"), kwargs["messages"][0]["content"])
            )
            if len(self.requests) <= len(calls):
                name, args = calls[len(self.requests) - 1]
                fn = SimpleNamespace(name=name, arguments=json.dumps(args))
                tc = SimpleNamespace(id="call-" + str(len(self.requests)), function=fn)
                msg = SimpleNamespace(content="", tool_calls=[tc])
            else:
                results = [
                    json.loads(item["content"])
                    for item in kwargs["messages"]
                    if item["role"] == "tool"
                ]
                evidence = [item["evidence_id"] for item in results if "evidence_id" in item]
                final = dict(root_cause="请对照指定窗口核查", confidence="low", evidence=evidence)
                msg = SimpleNamespace(content=json.dumps(final), tool_calls=[])
            reason = "tool_calls" if msg.tool_calls else "stop"
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=reason)])

        gateway.create = send
        return await loop.run(
            "查 HBase", ctx=self.ctx, clusters=[CLUSTER], gateway=gateway, max_steps=len(calls) + 1
        )

    async def test_effective_scope_in_prompt_tools_and_json_exit(self):
        with patch.object(router, "classify", wraps=router.classify) as classify:
            result = await self.exercise([RANK, HEALTH], [(RANK, self.args)])
        self.assertTrue(result.ok)
        self.assertEqual(self.requests[0][0], [RANK])
        self.assertEqual(self.requests[1][:2], ([], {"type": "json_object"}))
        self.assertNotIn('"' + HEALTH + '"', self.requests[0][2].split("调用者的诊断范围：")[-1])
        self.assertEqual(self.ctx.scope.tools, [RANK, HEALTH])
        self.assertEqual(classify.call_count, 1)
        saved = turn_metadata(result)["step_records"][0]
        self.assertEqual(saved["callId"], "call-1")
        self.assertEqual(saved["execution"], "succeeded")
        self.assertGreaterEqual(saved["latencyMs"], 0)
        self.assertNotIn("data", saved)

    def test_queue_changes_request_identity_but_absent_queue_preserves_old_shape(self):
        old = ChatRequest(question="查询", scope=DiagnosisScope(**self.window))
        self.assertNotIn("queue", json.loads(_request_payload(old))["scope"])
        payloads = set()
        for target in ("root.etl", "root.batch"):
            scope = DiagnosisScope(**self.window, service="YARN-1", queue=target)
            request = ChatRequest(question="查询", scope=scope)
            self.assertIsNone(_legacy_payload(request))
            payloads.add(_request_payload(request))
        self.assertEqual(len(payloads), 2)

    async def test_single_tool_invalid_text_retries_once_without_executing_it(self):
        self.settings.llm_single_system_message = True
        self.ctx.scope = DiagnosisScope(**self.window, tools=[RANK])
        gateway = FixedGateway([])
        calls = []

        async def respond(**request):
            calls.append(request["messages"][0]["content"])
            message = SimpleNamespace(
                content='```json\n{"tool":"cm_metric_rank"}\n```', tool_calls=[]
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])

        gateway.create = respond
        result = await loop.run("查指标排名", ctx=self.ctx, clusters=[CLUSTER], gateway=gateway)
        self.assertEqual(result.reason, "invalid_action")
        self.assertEqual(len(calls), 2)
        self.assertFalse(result.trace)
        self.assertNotIn("结论必须是一个 JSON 对象", calls[0])

    async def test_explicit_unknown_cluster_stops_before_model_or_tool(self):
        for question in ("查 notexist-prod 集群的写块", "集群名为 cdp-unknown 的队列"):
            with patch.object(loop, "_client", side_effect=AssertionError("不应访问模型")):
                result = await loop.run(question, ctx=self.ctx, clusters=[CLUSTER])
            self.assertTrue(result.ok)
            self.assertEqual((result.steps, result.trace), (0, []))
            self.assertEqual(result.final["confidence"], "low")
            self.assertEqual(result.final["evidence"], [])
        self.assertIsNone(router.named_cluster("HDFS 集群怎么查写块？"))
        self.assertIsNone(router.named_cluster("比较 cdp-east 集群与 cdp-west 集群"))

    async def test_empty_effective_scope_stops_before_model_or_tool(self):
        for tools, options in (
            ([HEALTH], {}),
            (["cm_tsquery"], {"start_at": self.end - timedelta(hours=3)}),
            ([RANK], {"role": "hbase-REGIONSERVER-12", "service": "HBASE-1"}),
        ):
            result = await self.exercise(tools, [], **options)
            self.assertEqual(result.reason, "no_available_tools")
            self.assertFalse(self.requests)
            self.assertFalse(result.trace)
        self.ctx.allowed_tools = frozenset()
        result = await self.exercise([RANK], [])
        self.assertEqual(result.reason, "no_available_tools")
        self.assertFalse(self.requests)

    async def test_hidden_tool_cannot_run_and_failed_attempt_can_retry(self):
        self.ctx.allowed_tools = frozenset({RANK})
        calls = [
            ("log_summary", self.window),
            (RANK, dict(self.args, top_k=100)),
            (RANK, self.args),
        ]
        result = await self.exercise([RANK, "log_summary"], calls)
        self.assertTrue(result.ok)
        self.assertEqual(result.trace[0]["result"]["code"], "TOOL_FORBIDDEN")
        self.assertEqual(result.trace[1]["result"]["code"], "INVALID_ARGS")
        self.assertEqual([request[0] for request in self.requests], [[RANK], [RANK], [RANK], []])

    async def test_missing_samples_finish_without_requery(self):
        result = await self.exercise(
            [RANK, HEALTH], [(RANK, dict(self.args, metric="test_absent"))]
        )
        self.assertEqual(result.trace[0]["result"]["reason"], "no_data")
        self.assertEqual(self.requests[1][:2], ([], {"type": "json_object"}))

    async def test_no_forced_json_phase_when_json_mode_disabled(self):
        self.settings.llm_json_mode = False
        result = await self.exercise([RANK], [(RANK, self.args)])
        self.assertTrue(result.ok)
        self.assertEqual(self.requests[1][:2], ([RANK], None))

    async def test_incident_detail_only_needed_for_a_critical_row(self):
        self.ctx.evidence_source = "fixture"
        tools = ["log_summary", "query_logs", "kb_search"]
        for service, needs_detail in (("HBASE-1", True), ("absent", False)):
            self.requests.clear()
            await self.exercise(tools, [("log_summary", dict(self.window, service=service))])
            self.assertEqual("query_logs" in self.requests[1][0], needs_detail)
            self.assertIn("kb_search", self.requests[0][0])
