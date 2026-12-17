"""验证上下文裁剪后护栏不误杀、IP 固定防 DNS Rebinding、异步卸载与窗口统一。"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI
from sqlalchemy import create_engine

from app.agent import loop
from app.core.config import Settings
from app.rag.types import Hit
from app.store import session
from app.store.models import LogEntry
from app.tools import ToolContext, registry, web_tools
from scripts.gen_mock_data import generate


def _call(identifier: str, name: str, args: dict) -> dict:
    return {
        "id": identifier,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def _reply(message: dict) -> httpx.Response:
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


class ContextAndGuardAsyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(loop, "_ensure_tracing"))

    async def test_guard_keeps_details_model_saw_before_later_step_compaction(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        anchor = generate()["anchor"]
        with session.session_scope() as db:
            for offset in range(5):
                db.add(
                    LogEntry(
                        cluster_name="demo-hot",
                        service_name="HBASE-1",
                        role_name="hbase-REGIONSERVER-12",
                        ts=anchor - timedelta(minutes=1, seconds=offset),
                        level="WARN",
                        message=("RegionTooBusy 细节 " + "x" * 600),
                    )
                )

        win = {
            "start_at": (anchor - timedelta(minutes=20)).astimezone().isoformat(),
            "end_at": (anchor + timedelta(seconds=1)).astimezone().isoformat(),
        }
        ctx = ToolContext(allowed_clusters={"demo-hot"}, user_id="fixture")
        step_sizes = []
        observed_ranking_in_step2 = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal observed_ranking_in_step2
            body = json.loads(request.content)
            step_sizes.append(len(request.content))
            messages = body["messages"]
            if len(step_sizes) == 1:
                return _reply(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            _call(
                                "c1",
                                "cm_metric_rank",
                                {
                                    "cluster": "demo-hot",
                                    "metric": "rpc_queue_len",
                                    "entity_type": "ROLE",
                                    "start_at": win["start_at"],
                                    "end_at": win["end_at"],
                                },
                            )
                        ],
                    }
                )
            if len(step_sizes) == 2:
                tool_msg = next(m for m in messages if m["role"] == "tool")
                payload = json.loads(tool_msg["content"])
                # 第 2 步模型真实看到了 ranking 里的 1832
                observed_ranking_in_step2 = bool(payload["data"].get("ranking"))
                return _reply(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            _call(
                                "c2",
                                "query_logs",
                                {
                                    "cluster": "demo-hot",
                                    "service": "HBASE-1",
                                    "start_at": win["start_at"],
                                    "end_at": win["end_at"],
                                    "limit": 10,
                                },
                            )
                        ],
                    }
                )
            # 第 3 步被 fit_request 压缩了旧工具消息，ranking 被删掉，但模型第 2 步已看过 1832
            first_tool = next(m for m in messages if m["role"] == "tool")
            first_payload = json.loads(first_tool["content"])
            self.assertTrue(first_payload.get("truncated"))
            self.assertNotIn("ranking", first_payload["data"])
            return _reply(
                {
                    "role": "assistant",
                    "content": json.dumps(
                        {
                            "root_cause": "hbase-REGIONSERVER-12 的 rpc_queue_len 峰值达到 1832",
                            "reasoning": "第 1 步排名确认 1832 最高",
                            "actions": ["按规范检查写入热点"],
                            "evidence": [first_payload["evidence_id"]],
                            "confidence": "high",
                        }
                    ),
                }
            )

        # 第 2 步加上 query_logs 后会超限并压缩第 1 个工具的 ranking，确保模型第 2 步看过的 1832 仍被护栏放行
        base_settings = Settings(_env_file=None, llm_model="fixture", llm_request_max_bytes=22500)
        async with AsyncOpenAI(
            api_key="fixture",
            base_url="https://fixture.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        ) as client:
            with (
                patch.object(loop, "_client", return_value=client),
                patch.object(loop, "get_settings", return_value=base_settings),
            ):
                result = await loop.run("排查 RPC 队列与日志", ctx=ctx, clusters=["demo-hot"])

        self.assertTrue(observed_ranking_in_step2)
        self.assertTrue(result.ok, result.problems)
        self.assertEqual(len(step_sizes), 3)


class WebRebindingAndOffloadAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_safe_get_pins_resolved_public_ip_and_blocks_credentials(self):
        seen_requests = []

        class FakeTransport(httpx.AsyncHTTPTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                seen_requests.append(request)
                return httpx.Response(200, text="ok")

        calls = 0

        def fake_getaddrinfo(_host, _port):
            nonlocal calls
            calls += 1
            if calls == 1:
                return [(2, 1, 6, "", ("93.184.216.34", 0))]
            # 模拟第二次解析发生 DNS Rebinding 指向内网
            return [(2, 1, 6, "", ("127.0.0.1", 0))]

        with patch.object(web_tools.socket, "getaddrinfo", side_effect=fake_getaddrinfo):
            with patch.object(web_tools, "_proxy", return_value=None):
                async with httpx.AsyncClient(transport=FakeTransport()) as client:
                    resp, final_url = await web_tools._safe_get(
                        client, "https://example.com/docs?a=1"
                    )
                    with self.assertRaises(web_tools.ToolInputError):
                        await web_tools._safe_get(client, "https://user:pass@example.com/")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(final_url, "https://example.com/docs?a=1")
        self.assertEqual(calls, 1)
        self.assertEqual(seen_requests[0].url.host, "93.184.216.34")
        self.assertEqual(seen_requests[0].headers["host"], "example.com")
        self.assertEqual(seen_requests[0].extensions.get("sni_hostname"), "example.com")

    async def test_kb_search_runs_off_event_loop_thread(self):
        main_thread = threading.get_ident()
        worker_threads = []

        class StubKB:
            def search(self, _query, _top_k):
                worker_threads.append(threading.get_ident())
                return [
                    Hit(
                        chunk_id="d:0",
                        text="memstore flush",
                        heading_path="HBase",
                        source="doc",
                        title="HBase",
                        score=0.9,
                    )
                ]

        with patch("app.tools.kb_tool.get_kb", return_value=StubKB()):
            res = await registry.dispatch("kb_search", {"query": "memstore"}, ToolContext())

        self.assertEqual(res["evidence_id"], "kb:d:0")
        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], main_thread)


class UnifiedWindowAndFileSqliteTests(unittest.IsolatedAsyncioTestCase):
    async def test_file_sqlite_tools_offload_and_unify_window_and_nodata(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "offload.db"
            settings = Settings(
                _env_file=None,
                database_url="sqlite:///" + db_path.as_posix(),
                db_pool_size=2,
                db_pool_timeout=2.0,
            )
            session.reset_engine()
            self.addCleanup(session.reset_engine)
            with patch.object(session, "get_settings", return_value=settings):
                anchor = generate()["anchor"]
                start_at = (anchor - timedelta(minutes=20)).astimezone().isoformat()
                end_at = (anchor + timedelta(seconds=1)).astimezone().isoformat()
                future_start = (anchor + timedelta(hours=2)).astimezone(timezone.utc).isoformat()
                future_end = (anchor + timedelta(hours=3)).astimezone(timezone.utc).isoformat()
                ctx = ToolContext(allowed_clusters={"demo-hot", "demo-archive"})

                main_thread = threading.get_ident()
                ran_threads = []
                orig_to_thread = session.asyncio.to_thread

                async def spy_to_thread(fn, /, *args, **kwargs):
                    def wrapped():
                        ran_threads.append(threading.get_ident())
                        return fn(*args, **kwargs)

                    return await orig_to_thread(wrapped)

                with patch.object(session.asyncio, "to_thread", side_effect=spy_to_thread):
                    svc_ok = await registry.dispatch(
                        "cm_service_metrics",
                        {
                            "cluster": "demo-hot",
                            "start_at": start_at,
                            "end_at": end_at,
                        },
                        ctx,
                    )
                    bal_ok = await registry.dispatch(
                        "hbase_region_balance",
                        {
                            "cluster": "demo-hot",
                            "start_at": start_at,
                            "end_at": end_at,
                        },
                        ctx,
                    )
                    evt_ok = await registry.dispatch(
                        "cm_events",
                        {
                            "cluster": "demo-hot",
                            "start_at": start_at,
                            "end_at": end_at,
                        },
                        ctx,
                    )
                    cmp_ok = await registry.dispatch(
                        "metric_compare",
                        {
                            "cluster": "demo-hot",
                            "metric": "memstore_size_mb",
                            "entity_a": "hbase-REGIONSERVER-12",
                            "entity_b": "hbase-REGIONSERVER-11",
                            "start_at": start_at,
                            "end_at": end_at,
                        },
                        ctx,
                    )
                    slow_empty = await registry.dispatch(
                        "impala_slow_queries",
                        {
                            "cluster": "demo-archive",
                            "start_at": future_start,
                            "end_at": future_end,
                        },
                        ctx,
                    )
                    pool_empty = await registry.dispatch(
                        "impala_pool_stats",
                        {
                            "cluster": "demo-archive",
                            "start_at": future_start,
                            "end_at": future_end,
                        },
                        ctx,
                    )

                self.assertIn("latest_sample_at", svc_ok["data"])
                self.assertIn("latest_sample_at", bal_ok["data"])
                self.assertIn("latest_sample_at", evt_ok["data"])
                self.assertIn("latest_sample_at", cmp_ok["data"])
                self.assertEqual(slow_empty.get("reason"), "no_data")
                self.assertEqual(pool_empty.get("reason"), "no_data")
                self.assertTrue(all(tid != main_thread for tid in ran_threads), ran_threads)
                session.get_engine().dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
