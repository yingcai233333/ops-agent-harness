"""完整告警场景用真实工具和存储，模型回复用可重复的 HTTP 夹具。"""

import json
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from openai import AsyncOpenAI
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.engine import URL

from app.agent import loop
from app.alerts import notify, policy, source, store, worker
from app.api import alerts, chat, conversations, knowledge
from app.core import auth
from app.core.config import Settings
from app.knowledge import draft, service
from app.store import chat_store, session
from app.store.models import AlertJob, Conversation, LogEntry
from scripts.gen_alert_fixture import CLUSTER, seed_recovery, write_feed
from scripts.gen_mock_data import generate
from tests.test_context_budget import call, reading, reply


class WorkflowFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.engine = create_engine(URL.create("sqlite", database=str(root / "app.db")))
        self.addCleanup(self.engine.dispose)
        self.enterContext(patch.object(session, "_engine", self.engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        self.settings = Settings(
            _env_file=None,
            alert_enabled=True,
            alert_clusters=CLUSTER,
            llm_model="fixture",
            alert_max_attempts=2,
        )
        for module in (auth, alerts, chat, knowledge, draft, loop):
            self.enterContext(patch.object(module, "get_settings", return_value=self.settings))
        self.enterContext(patch.object(loop, "_ensure_tracing"))
        anchor = generate(anchor=datetime.now() - timedelta(minutes=12))["anchor"]
        acted, verified = seed_recovery(anchor)
        self.acted_at = acted.astimezone().isoformat()
        self.recovery_end = verified.astimezone().isoformat()
        self.feed = create_engine(URL.create("sqlite", database=str(root / "feed.db")))
        self.addCleanup(self.feed.dispose)
        write_feed(root / "feed.db", anchor)
        self.operator = auth.resolve("")
        self.model_calls = 0
        self.app = FastAPI()
        for route in (alerts, chat, conversations, knowledge):
            self.app.include_router(route.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://fixture"
        )
        self.addAsyncCleanup(self.client.aclose)


class AlertWorkflowTests(WorkflowFixture):
    async def ingest(self):
        stats = await worker.poll(self.operator, self.settings, self.feed)
        self.assertEqual(
            (stats["queued"], stats["duplicates"], stats["recovered"], stats["ignored"]),
            (1, 1, 1, 1),
        )
        self.assertEqual(self.model_calls, 0)
        self.assertEqual(store.cursor_for(self.settings), 4)
        self.assertEqual((await worker.poll(self.operator, self.settings, self.feed))["read"], 0)
        with session.session_scope() as db:
            return db.scalars(select(AlertJob)).one()

    @asynccontextmanager
    async def gateway(self, job, *, missing=False, interrupted=False):
        scope = policy.scope_for(job)
        window = {
            "cluster": job.cluster,
            "start_at": scope.start_at.isoformat(),
            "end_at": scope.end_at.isoformat(),
        }
        metric = dict(window, entity_type="ROLE", entity_name=job.role, metric=policy.METRIC)
        logs = dict(window, service=job.service, role=job.role)

        def handle(request):
            body = json.loads(request.content)
            messages = body["messages"]
            self.model_calls += 1
            if not body.get("tools"):
                self.assertIn("实际处置", messages[1]["content"])
                self.assertEqual(body["reasoning_effort"], self.settings.llm_reasoning_effort)
                return reply(
                    {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "title": "HBase 写入压力处置",
                                "category": "incident",
                                "component": "HBASE",
                                "body": "HBASE-CASE-210\n\n观察到写入压力。值班人员记录了限流操作和核验结果。",
                            }
                        ),
                    }
                )
            payloads = [json.loads(item["content"]) for item in messages if item["role"] == "tool"]
            if not payloads:
                new_questions = [msg["content"] for msg in messages if msg["role"] == "user"]
                if "再查同窗" in new_questions:
                    self.assertIn("监控告警", new_questions[0])
                return reply(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            call(
                                "wrong-role",
                                "cm_tsquery",
                                dict(metric, entity_name="hbase-REGIONSERVER-11"),
                            ),
                            call("metric", "cm_tsquery", metric),
                            call("logs", "log_summary", logs),
                        ],
                    }
                )
            wrong, metric_data, summary = payloads[:3]
            self.assertEqual(wrong["code"], "OUT_OF_SCOPE")
            if interrupted:
                raise httpx.ReadError("fixture gateway disconnected")
            if missing:
                self.assertEqual(summary["reason"], "no_data")
                evidence = [metric_data["evidence_id"]]
            elif len(payloads) == 3:
                first = summary["data"]["first_critical"]["evidence_id"]
                return reply(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [call("detail", "query_logs", dict(logs, evidence_id=first))],
                    }
                )
            else:
                detail = payloads[3]
                self.assertEqual(
                    detail["data"]["logs"][0]["evidence_id"],
                    summary["data"]["first_critical"]["evidence_id"],
                )
                evidence = [
                    metric_data["evidence_id"],
                    summary["evidence_id"],
                    detail["evidence_id"],
                ]
            final = {
                "root_cause": "写入压力需要人工核查",
                "confidence": "low",
                "evidence": evidence,
                "metric_observations": [reading(metric_data)],
                "actions": [],
            }
            return reply({"role": "assistant", "content": json.dumps(final)})

        async with AsyncOpenAI(
            api_key="fixture",
            base_url="https://fixture.invalid/v1",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        ) as sdk:
            with patch.object(loop, "_client", return_value=sdk):
                gateway = loop.ModelGateway()
                self.app.state.model_gateway = gateway
                yield gateway

    async def test_background_report_replay_followup_and_recovery_archive(self):
        queued = await self.ingest()
        url = "/alerts/" + queued.id
        self.assertIsNone((await self.client.get(url)).json()["conversation_id"])
        async with self.gateway(queued) as gateway:
            self.assertEqual(
                await worker.process_next(self.operator, self.settings, gateway, {}), "reported"
            )
            self.assertEqual(self.model_calls, 3)
            self.assertIsNone(await worker.process_next(self.operator, self.settings, gateway, {}))
            self.assertEqual(self.model_calls, 3)
            detail = (await self.client.get(url)).json()
            self.assertEqual(detail["monitor_state"], "recovered")
            self.assertEqual(detail["report"]["checks"]["metric"]["peak"], 1980.0)
            self.assertEqual(detail["report"]["checks"]["log_detail"]["state"], "ok")
            cid = detail["conversation_id"]
            self.assertEqual((await self.client.get("/conversations/" + cid)).status_code, 404)
            replay = await self.client.get("/conversations/" + cid, params={"alert_id": queued.id})
            self.assertEqual([m["role"] for m in replay.json()["messages"]], ["user", "assistant"])
            followup = {
                "alert_id": queued.id,
                "question": "再查同窗",
                "request_id": "scope-followup",
            }
            conflict = await self.client.post(
                "/chat/stream", json={**followup, "scope": {"cluster": CLUSTER}}
            )
            self.assertEqual(conflict.status_code, 422)
            turn = await self.client.post("/chat/stream", json=followup)
            self.assertIn('"saved": true', turn.text)
            after = await self.client.get("/conversations/" + cid, params={"alert_id": queued.id})
            self.assertEqual(len(after.json()["messages"]), 4)

            early = await self.client.post("/knowledge/drafts", json={"alert_id": queued.id})
            self.assertEqual(early.status_code, 409)
            action = {
                "decision": "先限流",
                "action": "值班人员在模拟环境降低写入并发",
                "acted_at": self.acted_at,
            }
            self.assertEqual(
                (await self.client.post(url + "/actions", json=action)).status_code, 201
            )
            bad = await self.client.post(
                url + "/recovery",
                json={
                    "start_at": self.acted_at,
                    "end_at": self.acted_at,
                },
            )
            self.assertEqual(bad.status_code, 422)
            too_short = datetime.fromisoformat(self.acted_at) + timedelta(minutes=2)
            partial = await self.client.post(
                url + "/recovery",
                json={
                    "start_at": self.acted_at,
                    "end_at": too_short.isoformat(),
                },
            )
            self.assertEqual(partial.json()["state"], "insufficient_samples")
            denied = await self.client.post(
                url + "/close", json={"recovery_id": partial.json()["id"]}
            )
            self.assertEqual(denied.status_code, 409)
            recovery = await self.client.post(
                url + "/recovery",
                json={
                    "start_at": self.acted_at,
                    "end_at": self.recovery_end,
                },
            )
            self.assertEqual(
                (recovery.json()["passed"], recovery.json()["peak"], recovery.json()["samples"]),
                (True, 200, 3),
            )
            self.assertEqual(
                (
                    await self.client.post(
                        url + "/close", json={"recovery_id": recovery.json()["id"]}
                    )
                ).status_code,
                200,
            )
            archived = await self.client.post("/knowledge/drafts", json={"alert_id": queued.id})
            self.assertEqual(archived.status_code, 201, archived.text)
        doc = archived.json()
        self.assertTrue(doc["ai_generated"])
        self.assertIn("降低写入并发", doc["confirmed_source"])
        self.assertIn(recovery.json()["evidence_id"], doc["confirmed_source"])
        self.assertEqual(service.approved("default"), {})
        self.assertEqual(
            (
                await self.client.post(
                    f"/knowledge/versions/{doc['id']}/approve", json={"revision": 1}
                )
            ).status_code,
            200,
        )
        published, meta = service.approved("default")[doc["doc_id"]]
        self.assertIn("HBASE-CASE-210", published)
        self.assertIn("关键日志摘录", published)
        self.assertEqual(meta.clusters, [CLUSTER])

    async def test_missing_logs_retains_metric_and_rejects_unauthorized_access(self):
        job = await self.ingest()
        with session.session_scope() as db:
            db.execute(delete(LogEntry).where(LogEntry.cluster_name == CLUSTER))
        async with self.gateway(job, missing=True) as gateway:
            self.assertEqual(
                await worker.process_next(self.operator, self.settings, gateway, {}), "needs_review"
            )
        view = (await self.client.get("/alerts/" + job.id)).json()
        self.assertEqual(view["report"]["checks"]["logs"]["state"], "missing")
        self.assertEqual(view["report"]["checks"]["metric"]["peak"], 1980)
        tools = frozenset(policy.TOOLS)
        wrong = auth.AuthContext("other", ["other-cluster"], "apikey", tools, "default", True)
        with patch.object(alerts, "resolve", return_value=wrong):
            self.assertEqual((await self.client.get("/alerts/" + job.id)).status_code, 404)
            self.assertEqual((await self.client.get("/alerts")).json()["items"], [])
        viewer = auth.AuthContext("viewer", [CLUSTER], "apikey", tools, "default", True)
        with patch.object(alerts, "resolve", return_value=viewer):
            result = await self.client.post(
                "/alerts/" + job.id + "/actions",
                json={
                    "action": "无权限",
                    "decision": "无权限",
                    "acted_at": self.acted_at,
                },
            )
            self.assertEqual(result.status_code, 403)

    async def test_model_disconnect_keeps_evidence_already_read_from_database(self):
        job = await self.ingest()
        async with self.gateway(job, interrupted=True) as gateway:
            self.assertEqual(
                await worker.process_next(self.operator, self.settings, gateway, {}), "needs_review"
            )
        detail = (await self.client.get("/alerts/" + job.id)).json()
        self.assertEqual(detail["report"]["reason"], "model_unavailable")
        self.assertEqual(detail["report"]["checks"]["metric"]["peak"], 1980)
        self.assertEqual(detail["report"]["checks"]["logs"]["total"], 7)
        self.assertEqual(detail["attempts"], 1)

    async def test_restarted_worker_can_take_over_and_expired_writer_cannot_commit(self):
        job = await self.ingest()
        first = store.claim({CLUSTER}, self.settings)
        future = first.available_at + timedelta(microseconds=1)
        self.assertFalse(
            store.finish(first, status="reported", report={}, question="迟到报告", now=future)
        )
        second = store.claim({CLUSTER}, self.settings, now=future)
        self.assertNotEqual(first.lease_token, second.lease_token)
        self.assertTrue(
            store.finish(second, status="reported", report={}, question="恢复后的报告", now=future)
        )
        self.assertFalse(
            store.finish(first, status="reported", report={}, question="旧报告", now=future)
        )
        replay = store.get_job(job.id, {CLUSTER})
        self.assertEqual(replay.attempts, 2)
        self.assertEqual(
            chat_store.load_messages(replay.conversation_id)[0]["content"], "恢复后的报告"
        )
        with session.session_scope() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(Conversation)), 1)

    async def test_stale_cursor_and_invalid_order_preserve_watermark(self):
        after = store.cursor_for(self.settings)
        rows = source.read_page(after, 10, self.feed)
        with self.assertRaisesRegex(ValueError, "严格递增"):
            store.accept_page([rows[1], rows[0]], after, {CLUSTER}, self.settings, "fixture")
        self.assertEqual(store.cursor_for(self.settings), 0)
        await self.ingest()
        stale = store.accept_page(rows, after, {CLUSTER}, self.settings, "fixture")
        self.assertTrue(stale["stale_cursor"])
        self.assertEqual(store.cursor_for(self.settings), 4)

    async def test_partial_worker_permissions_cannot_advance_shared_feed(self):
        self.settings.alert_clusters += ",restricted-fixture"
        with patch.object(source, "read_page", wraps=source.read_page) as read:
            with self.assertRaisesRegex(ValueError, "全部配置集群"):
                await worker.poll(self.operator, self.settings, self.feed)
            read.assert_not_called()
        self.assertEqual(store.cursor_for(self.settings), 0)
        self.operator.clusters.append("restricted-fixture")
        stats = await worker.poll(self.operator, self.settings, self.feed)
        self.assertEqual((stats["read"], stats["queued"]), (4, 1))
        self.assertEqual(store.cursor_for(self.settings), 4)

    def test_wecom_destination_is_fixed_and_config_can_be_empty(self):
        self.assertEqual(notify.destinations(self.settings), {})
        self.settings.alert_ui_url = "https://ops.example/ui/"
        self.settings.alert_wecom_webhooks = (
            '{"demo-hot":"https://qyapi.weixin.qq.com.example/cgi-bin/webhook/send?key=x"}'
        )
        with self.assertRaisesRegex(ValueError, "官方地址"):
            notify.destinations(self.settings)

    async def test_wecom_notification_uses_the_alert_detail_link(self):
        key = "a" * 64
        url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fixture"
        ui = "https://ops.example/ui/"
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"errcode": 0})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch.object(notify.httpx, "AsyncClient", return_value=client):
            self.assertEqual(await notify.send(url, ui, key), "sent")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["msgtype"], "markdown")
        self.assertIn(ui + "?alert=" + key, requests[0]["markdown"]["content"])
