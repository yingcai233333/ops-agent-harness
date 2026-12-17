"""捕获 OpenAI SDK 的 HTTP 请求体，核对上限与工具回填。"""

from __future__ import annotations

import json
import unittest
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI
from sqlalchemy import create_engine

from app.agent import context_budget, loop
from app.agent.context_budget import fit_request, tool_content
from app.core.config import Settings
from app.rag.types import Hit
from app.store import session
from app.store.models import LogEntry
from app.tools import ToolContext, kb_tool, registry
from scripts.gen_mock_data import generate

CLUSTER = "demo-hot"
ROLE = "hbase-REGIONSERVER-12"
QUESTION = "排查 HBase 写入变慢。请检查指标和日志。"


def size(body):
    return len(httpx.Request("POST", "https://fixture.invalid", json=body).content)


def call(identifier, name, args):
    return {
        "id": identifier,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def reply(message):
    finish = "tool_calls" if message.get("tool_calls") else "stop"
    return httpx.Response(
        200,
        json={
            "id": "fixture",
            "object": "chat.completion",
            "created": 0,
            "model": "fixture",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        },
    )


def reading(result, kind="peak"):
    data = result["data"]
    fields = ("cluster", "entity_type", "entity", "metric", "window_start", "window_end")
    scope = {key: data[key] for key in fields}
    value_key, time_key = ("peak", "peak_at") if kind == "peak" else ("last", "latest_sample_at")
    return dict(
        scope,
        evidence_id=result["evidence_id"],
        kind=kind,
        observed_at=data[time_key],
        value=data[value_key],
    )


class ContextBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = ToolContext(allowed_clusters={CLUSTER}, user_id="fixture")
        self.enterContext(patch.object(loop, "_ensure_tracing"))

    async def run_with_gateway(self, limit, handler, history=None, *, max_reject=3):
        settings = Settings(_env_file=None, llm_model="fixture", llm_request_max_bytes=limit)
        async with AsyncOpenAI(
            api_key="fixture-token",
            base_url="https://fixture.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ) as client:
            with (
                patch.object(loop, "_client", return_value=client),
                patch.object(loop, "get_settings", return_value=settings),
            ):
                return await loop.run(
                    QUESTION,
                    ctx=self.ctx,
                    clusters=[CLUSTER],
                    history=history,
                    max_reject=max_reject,
                )

    def test_history_removed_as_one_group_at_exact_byte_limit(self):
        messages = [
            {"role": "system", "content": "系统"},
            {"role": "user", "content": "很早的提问"},
            {"role": "assistant", "content": "很早的回答：“检索 \\ 日志”"},
            {"role": "user", "content": "上一问"},
            {"role": "assistant", "content": "上一答"},
            {"role": "user", "content": "这一问"},
            {"role": "system", "content": "本轮提示"},
        ]
        body = {"messages": messages, "tools": [{"description": "查日志"}], "max_tokens": 4000}
        expected = messages[:1] + messages[3:]
        limit = size(dict(body, messages=expected))
        self.assertEqual(fit_request(body, history_end=5, limit=limit), 3)
        self.assertEqual(body["messages"], expected)
        self.assertEqual(size(body), limit)

    def test_compacted_no_data_has_complete_error_and_window(self):
        no_data = {
            "code": "INVALID_INPUT",
            "message": "窗口内无指标",
            "reason": "no_data",
            "hint": "请核对事故窗口",
            "data": {
                "window_start": "2026-11-16T16:00:00+08:00",
                "available_metrics": ["rpc_queue_len"],
                "debug": "过长明细 " * 3000,
            },
        }
        body = {
            "messages": [
                {"role": "system", "content": "系统提示"},
                {"role": "user", "content": QUESTION},
                {"role": "assistant", "tool_calls": [call("empty", "cm_tsquery", {})]},
                {"role": "tool", "tool_call_id": "empty", "content": tool_content(no_data)},
            ]
        }
        fit_request(body, history_end=1, limit=2000)
        self.assertLessEqual(size(body), 2000)
        message = body["messages"][-1]
        content = json.loads(message["content"])
        self.assertEqual(message["tool_call_id"], "empty")
        for field in ("code", "message", "reason", "hint"):
            self.assertEqual(content[field], no_data[field])
        self.assertEqual(content["data"]["window_start"], no_data["data"]["window_start"])
        self.assertTrue(content["truncated"])
        self.assertNotIn("debug", content["data"])

    async def test_fixed_request_over_budget_never_calls_gateway(self):
        def handler(_request):
            self.fail("必需内容超出预算时不应发送模型请求")

        result = await self.run_with_gateway(16000, handler)
        self.assertEqual(result.reason, "context_limit")
        self.assertIn("16000", result.problems[0])
        self.assertEqual(result.trace, [])

    async def test_bounded_kb_excerpt_keeps_source_visible_on_the_wire(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        anchor = generate()["anchor"]
        window = {
            "start_at": (anchor - timedelta(minutes=20)).astimezone().isoformat(),
            "end_at": (anchor + timedelta(seconds=1)).astimezone().isoformat(),
        }
        hits = [
            Hit(
                chunk_id="best:0",
                title="HBase 溢出",
                source="fixture/best.md",
                text="检查指标 964271。" + "原文描述" * 185 + "被裁数字 875499",
            ),
            Hit(
                chunk_id="next:0",
                title="另一场景",
                source="fixture/next.md",
                text="另一个阈值 912867。" + "低排名候选" * 150,
            ),
        ]
        for index in range(3):
            hits.append(
                Hit(
                    chunk_id=f"extra:{index}",
                    title="噪声",
                    source="fixture/extra.md",
                    text="更多告警噪声" * 130,
                )
            )
        self.enterContext(
            patch.object(kb_tool, "get_kb", return_value=SimpleNamespace(search=lambda *_: hits))
        )
        actual_compactor = context_budget._compact_tool_message

        def old_compactor(message, *, keep_excerpt):
            payload = json.loads(message["content"])
            if (payload.get("data") or {}).get("hits"):
                payload["data"] = {}
                payload["truncated"] = True
                return dict(message, content=tool_content(payload))
            return actual_compactor(message, keep_excerpt=keep_excerpt)

        async def replay(use_old):
            sent = []

            def handler(request):
                sent.append(len(request.content))
                self.assertLessEqual(len(request.content), 27000)
                messages = json.loads(request.content)["messages"]
                if len(sent) == 1:
                    return reply(
                        {
                            "role": "assistant",
                            "tool_calls": [
                                call(
                                    "metric",
                                    "cm_tsquery",
                                    dict(
                                        window,
                                        cluster=CLUSTER,
                                        entity_type="ROLE",
                                        entity_name=ROLE,
                                        metric="memstore_size_mb",
                                    ),
                                ),
                                call("kb", "kb_search", {"query": "HBase 写入变慢", "top_k": 5}),
                            ],
                        }
                    )
                tools = {
                    msg["tool_call_id"]: json.loads(msg["content"])
                    for msg in messages
                    if msg["role"] == "tool"
                }
                kb, metric = tools["kb"], tools["metric"]
                self.assertTrue(kb["truncated"])
                if use_old:
                    self.assertNotIn("hits", kb["data"])
                    self.assertIn("kb:next:0", kb["evidence_ids"])
                else:
                    self.assertEqual(kb["evidence_ids"], ["kb:best:0"])
                    self.assertEqual(kb["data"]["hits"][0]["source"], "fixture/best.md")
                    self.assertIn("964271", kb["data"]["hits"][0]["text"])
                    self.assertNotIn("875499", tool_content(kb))
                    self.assertNotIn("912867", tool_content(kb))
                draft = {
                    "evidence": [metric["evidence_id"], "kb:best:0"],
                    "metric_observations": [reading(metric)],
                    "root_cause": "运维文档提供指标 964271",
                }
                return reply({"role": "assistant", "content": json.dumps(draft)})

            with patch.object(
                context_budget,
                "_compact_tool_message",
                side_effect=old_compactor if use_old else actual_compactor,
            ):
                result = await self.run_with_gateway(27000, handler, max_reject=0)
            self.assertGreaterEqual(len(sent), 2, (result.reason, result.problems))
            return result

        before, after = await replay(True), await replay(False)
        self.assertFalse(before.ok)
        self.assertIn("964271", before.problems[0])
        self.assertTrue(after.ok, after.problems)
        self.assertEqual(after.steps, 2)
        self.assertEqual(after.compacted_requests, 1)

    def test_tighter_budget_removes_excerpt_and_its_reference(self):
        hit = {
            "evidence_id": "kb:story:0",
            "source": "fixture.md",
            "text": "知识" * 400,
            "title": "HBase",
            "heading_path": "排查",
        }
        payload = {
            "summary": "命中",
            "data": {"hits": [hit]},
            "evidence_id": "kb:story:0",
            "evidence_ids": ["kb:story:0"],
        }
        body = {
            "messages": [
                {"role": "system", "content": "诊断"},
                {"role": "user", "content": "查询"},
                {"role": "assistant", "tool_calls": [call("kb", "kb_search", {"query": "HBase"})]},
                {"role": "tool", "tool_call_id": "kb", "content": tool_content(payload)},
            ]
        }
        fit_request(body, history_end=1, limit=600)
        fitted = json.loads(body["messages"][-1]["content"])
        self.assertTrue(fitted["truncated"])
        self.assertEqual(fitted["data"], {})
        self.assertNotIn("evidence_id", fitted)
        self.assertNotIn("evidence_ids", fitted)
        self.assertEqual(body["messages"][-1]["tool_call_id"], "kb")

    async def test_kb_returns_sparse_evidence_before_slow_dense_work_finishes(self):
        release = Event()
        hit = Hit(
            chunk_id="fallback:0", title="HBase", text="RegionTooBusy 检查写队列", channel="sparse"
        )

        def slow_search(query, top_k):
            release.wait(2)
            return []

        kb = SimpleNamespace(search=slow_search, search_sparse=lambda *_: [hit])
        try:
            with (
                patch.object(kb_tool, "get_kb", return_value=kb),
                patch.object(kb_tool, "HYBRID_BUDGET_SECONDS", 0.05),
            ):
                result = await registry.dispatch("kb_search", {"query": "RegionTooBusy"}, self.ctx)
            self.assertNotIn("code", result)
            self.assertIn("已返回关键词检索", result["summary"])
            self.assertEqual(result["evidence_ids"], ["kb:fallback:0"])
            self.assertEqual(result["data"]["hits"][0]["text"], hit.text)
        finally:
            release.set()

    async def test_multi_round_real_tools_keep_evidence_and_reject_hidden_detail(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        anchor = generate()["anchor"]
        first_error_at = anchor - timedelta(seconds=50)
        with session.session_scope() as db:
            for offset, level in enumerate(("ERROR", "WARN", "WARN", "ERROR")):
                text = ("RegionTooBusy 标签 " if offset == 0 else "重复告警 987654 ") + "详情" * 200
                db.add(
                    LogEntry(
                        cluster_name=CLUSTER,
                        service_name="HBASE-1",
                        role_name=ROLE,
                        ts=first_error_at + timedelta(seconds=offset),
                        level=level,
                        message=text,
                    )
                )

        window = {
            "start_at": (anchor - timedelta(minutes=1)).astimezone().isoformat(),
            "end_at": (anchor + timedelta(minutes=1)).astimezone().isoformat(),
        }
        limit = 24700
        requests = []
        log_ref = ""

        def handler(request):
            nonlocal log_ref
            self.assertLessEqual(len(request.content), limit)
            body = json.loads(request.content)
            requests.append(len(request.content))
            messages = body["messages"]
            self.assertEqual(body["max_tokens"], 4000)
            self.assertGreater(len(body["tools"]), 1)
            user_prompts = [msg["content"] for msg in messages if msg["role"] == "user"]
            self.assertEqual(user_prompts, [QUESTION])
            if len(requests) == 1:
                return reply(
                    {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "步骤一",
                        "tool_calls": [
                            call(
                                "logs",
                                "log_summary",
                                dict(window, cluster=CLUSTER, service="HBASE-1", role=ROLE),
                            ),
                            call(
                                "metric",
                                "cm_tsquery",
                                dict(
                                    window,
                                    cluster=CLUSTER,
                                    metric="memstore_size_mb",
                                    entity_type="ROLE",
                                    entity_name=ROLE,
                                ),
                            ),
                        ],
                    }
                )

            assistant = next(msg for msg in messages if msg.get("tool_calls"))
            self.assertEqual(assistant["reasoning_content"], "步骤一")
            after_calls = messages[messages.index(assistant) + 1 :]
            self.assertEqual([msg["tool_call_id"] for msg in after_calls[:2]], ["logs", "metric"])
            logs = json.loads(after_calls[0]["content"])
            metric = json.loads(after_calls[1]["content"])
            self.assertTrue(logs["truncated"])
            self.assertNotIn("groups", logs["data"])
            self.assertNotIn("987654", after_calls[0]["content"])
            self.assertEqual(logs["data"]["total"], 4)
            log_ref = logs["data"]["first_critical"]["evidence_id"]
            self.assertEqual(logs["evidence_ids"], [log_ref])
            self.assertIn("RegionTooBusy", logs["data"]["first_critical"]["message"])
            self.assertEqual(metric["data"]["window_start"], logs["data"]["window_start"])
            self.assertEqual(metric["data"]["peak"], 1980)
            conclusion = {
                "evidence": [log_ref, metric["evidence_id"]],
                "metric_observations": [reading(metric)],
            }
            if len(requests) == 2:
                conclusion["root_cause"] = "使用已经裁掉的数字 987654"
                return reply(
                    {
                        "role": "assistant",
                        "content": json.dumps(conclusion),
                        "reasoning_content": "步骤二",
                    }
                )

            self.assertEqual(len(requests), 3)
            self.assertEqual(messages[-2]["reasoning_content"], "步骤二")
            self.assertIn("987654", messages[-1]["content"])
            conclusion["root_cause"] = "观测到 RegionTooBusy 与 memstore 升高"
            return reply({"role": "assistant", "content": json.dumps(conclusion)})

        history = [
            {"role": "user", "content": "旧问题" * 400},
            {"role": "assistant", "content": "旧回答" * 400},
        ]
        result = await self.run_with_gateway(limit, handler, history=history)
        self.assertEqual(len(requests), 3, (requests, result.reason, result.problems))
        self.assertTrue(result.ok, result.problems)
        self.assertEqual(result.final["evidence"][0], log_ref)
        self.assertEqual(result.final["metric_observations"][0]["value"], 1980)
        self.assertIn("987654", tool_content(result.trace[0]["result"]))
        self.assertGreater(len(result.trace[0]["result"]["evidence_ids"]), 1)
        self.assertNotIn("987654", result.final["root_cause"])
