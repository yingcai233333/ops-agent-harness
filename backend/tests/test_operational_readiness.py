"""生产边界用例，使用独立模拟数据。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from openai import AsyncOpenAI
from sqlalchemy import create_engine

from app.agent import loop
from app.api import health
from app.core.config import Settings
from app.obs import tracing
from app.store import session
from app.store.models import MetricPoint
from app.tools import ToolContext, registry
from scripts.bench_tool_batch import tool_args
from scripts.gen_mock_data import generate
from tests.test_context_budget import CLUSTER, ROLE, call, reading, reply


class OperationalReadinessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        self.enterContext(patch.object(session, "_engine", self.engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        self.settings = Settings(_env_file=None, llm_model="fixture", readiness_timeout=0.05)
        self.enterContext(patch.object(health, "get_settings", return_value=self.settings))
        app = FastAPI()
        app.include_router(health.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture"
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_liveness_and_readiness_show_distinct_failures(self):
        self.assertEqual((await self.client.get("/health")).status_code, 200)
        missing = await self.client.get("/ready")
        self.assertEqual(missing.status_code, 503)
        self.assertEqual(missing.json()["checks"]["storage"], "schema_unavailable")

        session.init_db()
        empty = await self.client.get("/ready")
        self.assertEqual(empty.json()["checks"]["storage"], "no_clusters")
        generate()
        self.settings.auth_mode = "apikey"
        self.settings.api_keys = "[]"
        self.assertEqual((await self.client.get("/ready")).json()["checks"]["auth"], "invalid")
        self.settings.api_keys = (
            '{"private-fixture-key": {"user": "fixture", "clusters": ["demo-hot"]}}'
        )
        self.settings.llm_model = ""
        self.assertEqual(
            (await self.client.get("/ready")).json()["checks"]["model_config"], "missing"
        )
        self.settings.llm_model = "fixture"
        ready = await self.client.get("/ready")
        self.assertEqual(ready.status_code, 200)
        self.assertEqual(ready.json()["checks"]["auth"], "configured")
        self.assertNotIn("private-fixture-key", ready.text)

    async def test_concurrent_probes_do_not_repeat_storage_work_after_timeout(self):
        generate()
        release = asyncio.Event()

        async def wait_for_storage():
            await release.wait()
            return "ready"

        with patch.object(health, "_check_storage", side_effect=wait_for_storage) as check:
            try:
                results = await asyncio.gather(self.client.get("/ready"), self.client.get("/ready"))
                results.append(await self.client.get("/ready"))
                self.assertEqual([item.status_code for item in results], [503, 503, 503])
                self.assertTrue(
                    all(item.json()["checks"]["storage"] == "timeout" for item in results)
                )
                self.assertEqual(check.await_count, 1)
            finally:
                release.set()

    async def test_readiness_reports_exhausted_local_pool(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "readiness.db"
            engine = create_engine(
                "sqlite:///" + database.as_posix(), pool_size=1, max_overflow=0, pool_timeout=0.05
            )
            try:
                self.settings.readiness_timeout = 1
                with (
                    patch.object(session, "_engine", engine),
                    patch.object(session, "_SessionLocal", None),
                ):
                    generate()
                    with engine.connect():
                        busy = await self.client.get("/ready")
                        self.assertEqual(busy.status_code, 503)
                        self.assertEqual(busy.json()["checks"]["storage"], "pool_busy")
                    self.assertEqual((await self.client.get("/ready")).status_code, 200)
            finally:
                engine.dispose()

    async def test_sampling_and_trace_keep_timing_without_recording_private_input(self):
        try:
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
            from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        except ImportError:
            self.skipTest("OpenTelemetry SDK 未安装")
        tracer_provider = TracerProvider()
        self.addCleanup(tracer_provider.shutdown)
        exporter = InMemorySpanExporter()
        tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
        self.enterContext(patch.object(tracing, "_ENABLED", True))
        self.enterContext(patch.object(tracing, "_TRACER", tracer_provider.get_tracer("fixture")))
        self.enterContext(patch.object(loop, "_ensure_tracing"))
        anchor = generate()["anchor"]
        metric, _ = tool_args(anchor)
        delayed = "readiness-delayed-role"
        absent = "readiness-absent-role"
        with session.session_scope() as db:
            db.add(
                MetricPoint(
                    cluster_name=CLUSTER,
                    entity_type="ROLE",
                    entity_name=delayed,
                    metric=metric["metric"],
                    ts=anchor - timedelta(minutes=18),
                    value=520,
                )
            )
        ctx = ToolContext(allowed_clusters={CLUSTER}, user_id="fixture")
        self.assertEqual(
            (await registry.dispatch("cm_tsquery", metric, ctx))["data"]["sampling"]["status"],
            "within_gap",
        )
        lagged_args = dict(metric, entity_name=delayed)
        missing_args = dict(metric, entity_name=absent)
        self.settings.llm_provider_name = "test_gateway"

        def handler(request):
            messages = json.loads(request.content)["messages"]
            received = [json.loads(msg["content"]) for msg in messages if msg["role"] == "tool"]
            if not received:
                return reply(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            call("delayed", "cm_tsquery", lagged_args),
                            call("absent", "cm_tsquery", missing_args),
                        ],
                    }
                )
            lagged, missing = received
            self.assertEqual(lagged["data"]["sampling"]["status"], "lagging")
            self.assertEqual(lagged["data"]["sampling"]["gap_seconds"], 1081)
            self.assertEqual(missing["data"]["sampling"]["status"], "missing")
            final = {
                "evidence": [lagged["evidence_id"]],
                "metric_observations": [reading(lagged)],
                "root_cause": "近期状态待核实",
            }
            return reply({"role": "assistant", "content": json.dumps(final, ensure_ascii=False)})

        async with AsyncOpenAI(
            api_key="fixture-token",
            base_url="https://fixture.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ) as client:
            with (
                patch.object(loop, "_client", return_value=client),
                patch.object(loop, "get_settings", return_value=self.settings),
            ):
                result = await loop.run(
                    "排查 HBase private-incident-text", ctx=ctx, clusters=[CLUSTER]
                )

        self.assertTrue(result.ok, (result.reason, result.problems))
        self.assertEqual(result.final["metric_observations"][0]["sampling"]["status"], "lagging")
        self.assertEqual(result.final["metric_no_data"][0]["entity"], absent)
        spans = exporter.get_finished_spans()
        parents = [span for span in spans if span.name == "invoke_agent"]
        self.assertEqual(len(parents), 1)
        parent = parents[0]
        self.assertEqual(parent.attributes["ops_agent.outcome"], "ok")
        self.assertEqual(parent.attributes["ops_agent.tool_calls"], 2)
        children = [span for span in spans if span.name != "invoke_agent"]
        self.assertEqual(
            sorted(span.name for span in children), ["chat", "chat", "execute_tool", "execute_tool"]
        )
        self.assertTrue(all(span.parent.span_id == parent.context.span_id for span in children))
        self.assertTrue(all(span.context.trace_id == parent.context.trace_id for span in children))
        self.assertEqual(
            {
                span.attributes.get("ops_agent.sampling_status")
                for span in children
                if span.name == "execute_tool"
            },
            {"lagging", "missing"},
        )
        for span in spans:
            exported = span.to_json()
            for private in ("private-incident-text", ROLE, delayed, absent):
                self.assertNotIn(private, exported)
