"""用真实 HBase 查询结果对比旧检查和新的指标归属检查。"""

from __future__ import annotations

import json
import unittest
from datetime import timedelta
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI
from sqlalchemy import create_engine

from app.agent import guard, loop, metric_evidence
from app.agent.context_budget import fit_request, tool_content
from app.core.config import Settings
from app.eval.runner import Outcome, judge
from app.eval.scenarios import SCENARIOS
from app.store import chat_store, session
from app.tools import ToolContext
from scripts.gen_mock_data import generate
from tests.test_context_budget import CLUSTER, ROLE, call, reading, reply

PEER = "hbase-REGIONSERVER-11"
METRIC = "memstore_size_mb"


class MetricEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        self.enterContext(patch.object(loop, "_ensure_tracing"))
        self.anchor = generate()["anchor"]

    def window(self, start, end):
        return {
            "start_at": (self.anchor + start).astimezone().isoformat(),
            "end_at": (self.anchor + end).astimezone().isoformat(),
        }

    async def test_hbase_evidence_rejects_mixed_node_window_and_no_data(self):
        incident = self.window(-timedelta(minutes=20), timedelta(seconds=1))
        broader = self.window(-timedelta(minutes=21), timedelta(seconds=1))
        empty = self.window(timedelta(seconds=1), timedelta(minutes=1))
        metric_args = dict(cluster=CLUSTER, entity_type="ROLE", metric=METRIC)
        logs_args = dict(incident, cluster=CLUSTER, service="HBASE-1", role=ROLE)
        trace = []
        drafts = []
        events = []
        observed = {}
        round_number = 0

        async def emit(event, payload):
            events.append((event, payload))

        def handler(request):
            nonlocal round_number
            round_number += 1
            messages = json.loads(request.content)["messages"]
            if round_number == 1:
                return reply(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            call(
                                "hot", "cm_tsquery", dict(incident, **metric_args, entity_name=ROLE)
                            ),
                            call(
                                "peer",
                                "cm_tsquery",
                                dict(incident, **metric_args, entity_name=PEER),
                            ),
                            call(
                                "broader",
                                "cm_tsquery",
                                dict(broader, **metric_args, entity_name=ROLE),
                            ),
                            call(
                                "empty", "cm_tsquery", dict(empty, **metric_args, entity_name=ROLE)
                            ),
                            call("logs", "log_summary", logs_args),
                        ],
                    }
                )

            if round_number == 2:
                for message in messages:
                    if message["role"] == "tool":
                        observed[message["tool_call_id"]] = json.loads(message["content"])
                self.assertEqual(observed["hot"]["data"]["peak"], 1980)
                self.assertLess(observed["peer"]["data"]["peak"], 600)
                self.assertEqual(
                    observed["hot"]["data"]["points"], observed["broader"]["data"]["points"]
                )
                self.assertNotEqual(
                    observed["hot"]["evidence_id"], observed["broader"]["evidence_id"]
                )
                self.assertEqual(observed["empty"]["reason"], "no_data")
                self.assertNotIn("evidence_id", observed["empty"])
                metric = observed["hot"]
                body = {
                    "messages": [
                        {"role": "system", "content": "测试"},
                        {"role": "user", "content": "查事故窗口"},
                        {"role": "tool", "tool_call_id": "hot", "content": tool_content(metric)},
                    ]
                }
                limit = len(tool_content(body).encode("utf-8")) - 250
                fit_request(body, history_end=1, limit=limit)
                compact = json.loads(body["messages"][-1]["content"])
                self.assertTrue(compact["truncated"])
                self.assertNotIn("points", compact["data"])
                self.assertEqual(reading(compact), reading(metric))
                logs = observed["logs"]["data"]
                self.assertEqual(logs["window_start"], observed["hot"]["data"]["window_start"])
                self.assertEqual(logs["window_end"], observed["hot"]["data"]["window_end"])
                self.assertEqual(logs["total"], 7)
                first = logs["first_critical"]
                return reply(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            call(
                                "log",
                                "query_logs",
                                dict(logs_args, evidence_id=first["evidence_id"]),
                            ),
                        ],
                    }
                )

            if round_number == 3:
                detail = json.loads(messages[-1]["content"])
                log = detail["data"]["logs"][0]
                self.assertEqual(
                    log["evidence_id"], observed["logs"]["data"]["first_critical"]["evidence_id"]
                )
                self.assertIn("dropping requests", log["message"])
                hot = reading(observed["hot"])
                peer = reading(observed["peer"])
                wrong_node = dict(peer, value=hot["value"])
                wrong_window = dict(hot, window_start=reading(observed["broader"])["window_start"])
                no_sample = dict(
                    hot,
                    window_start=observed["empty"]["data"]["window_start"],
                    window_end=observed["empty"]["data"]["window_end"],
                )
                for claim in (wrong_node, wrong_window, no_sample):
                    drafts.append(
                        {
                            "root_cause": f"{claim['entity']} 的窗口峰值达到 {claim['value']}",
                            "metric_observations": [claim],
                            "evidence": [claim["evidence_id"]],
                        }
                    )
                drafts.append(
                    {
                        "root_cause": "异常节点在事故窗口内出现内存和队列压力",
                        "reasoning": "同窗日志显示有请求被丢弃。写入热点可作为待验证原因。",
                        "actions": [],
                        "confidence": "medium",
                        "evidence": [hot["evidence_id"], peer["evidence_id"], log["evidence_id"]],
                        "metric_observations": [hot, reading(observed["peer"], "last_sample")],
                        "metric_no_data": ["模型自行填写的无效内容"],
                    }
                )
                for key in ("hot", "peer", "broader", "empty"):
                    trace.append({"tool": "cm_tsquery", "result": observed[key]})
                # 单独停用结构校验时，新的正文检查仍能发现第一份错峰值。
                with patch.object(metric_evidence, "check", return_value=[]):
                    self.assertIn("正文峰值", guard.check(drafts[0], trace)[0])
                    # 数字只从引用的结果收集时，跨节点借用 1980 仍会失败。错窗口还要靠逐字段核对。
                    with patch.object(guard.claims, "conflicts", side_effect=lambda *_: []):
                        self.assertIn("1980", guard.check(drafts[0], trace)[0])
                        self.assertEqual(
                            [guard.check(draft, trace) for draft in drafts[1:3]], [[], []]
                        )
                        # 旧基线会把整个轨迹中的数字混在一起。只在这个对照里模拟该行为。
                        with patch.object(
                            guard, "collect_numbers", return_value=guard.collect_numbers(trace)
                        ):
                            self.assertEqual(
                                [guard.check(draft, trace) for draft in drafts[:3]], [[], [], []]
                            )
                missing_fact = dict(drafts[0], metric_observations=[])
                self.assertIn("缺少对应", guard.check(missing_fact, trace)[0])
                self.assertTrue(guard.check(drafts[0], [trace[3]]))
                self.assertTrue(guard.check(dict(drafts[0], metric_observations=None), trace))
            else:
                self.assertIn("与所引 cm_tsquery 返回不符", messages[-1]["content"])

            return reply(
                {
                    "role": "assistant",
                    "content": json.dumps(drafts[round_number - 3], ensure_ascii=False),
                }
            )

        settings = Settings(_env_file=None, llm_model="fixture")
        async with AsyncOpenAI(
            api_key="fixture-token",
            base_url="https://fixture.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ) as client:
            with (
                patch.object(loop, "_client", return_value=client),
                patch.object(loop, "get_settings", return_value=settings),
            ):
                result = await loop.run(
                    "核对 demo-hot HBase 故障窗口。比较两台角色的指标并回查首条错误日志。",
                    ctx=ToolContext(allowed_clusters={CLUSTER}, user_id="fixture"),
                    clusters=[CLUSTER],
                    emit=emit,
                )

        self.assertTrue(result.ok, (result.reason, result.problems))
        self.assertEqual(round_number, 6)
        self.assertEqual([event for event, _ in events].count("rejected"), 3)
        self.assertEqual(result.final["metric_observations"][0]["value"], 1980)
        self.assertEqual(result.final["metric_observations"][1]["kind"], "last_sample")
        gaps = result.final["metric_no_data"]
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["window_end"], observed["empty"]["data"]["window_end"])
        self.assertNotIn("value", gaps[0])

        cid = chat_store.save_turn(
            "", "fixture", "HBase 复现", result.final, {"final": result.final}
        )
        replay = chat_store.load_messages(cid, user_id="fixture")[-1]
        self.assertEqual(replay["meta"]["final"], result.final)
        self.assertIn("窗口峰值 1980", replay["content"])
        self.assertIn("缺少样本", replay["content"])
        scenario = next(item for item in SCENARIOS if item.id == "hbase-slow-write")
        outcome = Outcome(scenario.id, scenario.category, scenario.question)
        evaluated = judge(scenario, outcome, result.final, result.final["evidence"], result.trace)
        self.assertTrue(evaluated.ok, evaluated.failed_checks)
