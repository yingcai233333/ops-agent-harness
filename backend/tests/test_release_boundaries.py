"""回归结构化范围、诊断时限、会话并发、CM 采集和共享 MCP。"""

import asyncio
import json
import os
import ssl
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
from threading import Event
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from openai import AsyncOpenAI
from sqlalchemy import func, select

from app.agent import loop
from app.agent.context_budget import fit_request
from app.agent.scope import DiagnosisScope
from app.clients.cm import CMClient, CMError
from app.clients.collector import MetricMapping, collect
from app.core.config import get_settings
from app.core.egress import check_origin
from app.store import chat_store
from app.store.models import CollectionState, MetricPoint
from app.store.session import get_engine, reset_engine, session_scope
from app.tools import registry
from app.tools.base import ToolContext, ToolResult
from scripts.gen_mock_data import generate
from tests.test_chat_api import CLUSTER, completion, frames


class FileFixture:
    def setUp(self):
        data = Path(__file__).resolve().parents[2] / "data"
        data.mkdir(exist_ok=True)
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=data))
        path = (Path(folder) / "release.db").as_posix()
        self.env = self.enterContext(
            patch.dict(
                os.environ,
                {
                    "OPS_DATABASE_URL": f"sqlite:///{path}",
                    "OPS_AUTH_MODE": "none",
                    "OPS_SHARED_DEPLOYMENT": "false",
                    "OPS_LLM_MODEL": "fixture",
                    "OPS_LLM_REASONING_EFFORT": "",
                    "OPS_OTEL_ENABLED": "false",
                },
            )
        )
        get_settings.cache_clear()
        reset_engine()
        generate()
        self.addCleanup(get_settings.cache_clear)
        self.addCleanup(reset_engine)
        self.addCleanup(get_engine().dispose)


class ReleaseTests(FileFixture, unittest.IsolatedAsyncioTestCase):
    async def test_scope_and_deadline_keep_late_result_out(self):
        end = datetime.now(timezone.utc)
        scope = DiagnosisScope(
            cluster=CLUSTER, tools=["cm_tsquery"], start_at=end - timedelta(minutes=30), end_at=end
        )
        ctx = ToolContext(allowed_clusters={CLUSTER, "demo-archive"}, scope=scope)
        args = {
            "cluster": CLUSTER,
            "entity_name": "hbase-REGIONSERVER-12",
            "metric": "memstore_size_mb",
        }
        with patch.object(registry.get("cm_tsquery"), "fn") as handler:
            assert (await registry.dispatch("cm_tsquery", args, ctx))["code"] == "OUT_OF_SCOPE"
            wrong = {
                **args,
                "cluster": "demo-archive",
                "start_at": scope.start_at,
                "end_at": scope.end_at,
            }
            assert (await registry.dispatch("cm_tsquery", wrong, ctx))["code"] == "OUT_OF_SCOPE"
            assert (await registry.dispatch("cm_cluster_health", args, ctx))[
                "code"
            ] == "TOOL_FORBIDDEN"
            handler.assert_not_called()
        dispatched = asyncio.Event()
        release = asyncio.Event()

        async def slow(request):
            dispatched.set()
            await release.wait()
            return completion({"content": "{}"})

        async with AsyncOpenAI(
            api_key="fixture",
            base_url="http://fixture.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(slow)),
        ) as client:
            with patch.object(loop, "_client", return_value=client):
                cutoff = asyncio.get_running_loop().time() + 0.2
                result = await loop.run("HBase", ctx=ctx, clusters=[CLUSTER], deadline=cutoff)
        release.set()
        self.assertTrue(dispatched.is_set())
        self.assertEqual(result.reason, "run_timeout")
        self.assertIsNone(result.final)
        self.assertEqual(result.trace, [])

        worker_started, worker_release, worker_finished = Event(), Event(), Event()
        valid = {**args, "start_at": scope.start_at.isoformat(), "end_at": scope.end_at.isoformat()}

        def late_read():
            worker_started.set()
            worker_release.wait(timeout=3)
            worker_finished.set()
            return ToolResult(summary="deadline 后的结果", evidence_id="late")

        async def late_tool(**kwargs):
            return await asyncio.to_thread(late_read)

        action = {
            "tool_calls": [
                {
                    "id": "late",
                    "type": "function",
                    "function": {
                        "name": "cm_tsquery",
                        "arguments": json.dumps(valid),
                    },
                }
            ]
        }
        transport = httpx.MockTransport(lambda request: completion(action))
        try:
            async with AsyncOpenAI(
                api_key="fixture",
                base_url="http://fixture.invalid/v1",
                http_client=httpx.AsyncClient(transport=transport),
            ) as client:
                with (
                    patch.object(loop, "_client", return_value=client),
                    patch.object(
                        registry.get("cm_tsquery"),
                        "fn",
                        side_effect=late_tool,
                    ),
                ):
                    cutoff = asyncio.get_running_loop().time() + 0.3
                    late = await loop.run("HBase", ctx=ctx, clusters=[CLUSTER], deadline=cutoff)
                    self.assertEqual(late.reason, "run_timeout")
                    self.assertTrue(worker_started.is_set())
        finally:
            worker_release.set()
        self.assertTrue(await asyncio.to_thread(worker_finished.wait, 1))
        self.assertEqual(late.trace, [])
        with patch.object(
            loop,
            "_client",
            side_effect=lambda: AsyncOpenAI(
                api_key="fixture",
                base_url="http://fixture.invalid/v1",
                http_client=httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda request: completion({"content": '{"reply":"你好"}'}),
                    )
                ),
            ),
        ):
            followup = await loop.run("你好", ctx=ToolContext(), clusters=[])
        self.assertTrue(followup.ok)

    async def test_sse_retries_replay_and_history_paginates(self):
        from app.main import app

        calls = []

        def model(request):
            calls.append(request)
            return completion({"content": '{"reply":"你好"}'})

        client = AsyncOpenAI(
            api_key="fixture",
            base_url="http://fixture.invalid/v1",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(model)),
        )
        async with (
            client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://ops.test"
            ) as http,
        ):
            with (
                patch.object(loop, "_client", return_value=client),
                patch.object(
                    loop.ModelGateway,
                    "close",
                    return_value=None,
                ),
            ):
                path = "/api/v1/chat/stream"
                request = {"question": "你好", "request_id": "request-1"}
                first = frames(await http.post(path, json=request))[-1][1]
                retry = frames(await http.post(path, json=request))[-1][1]
                conflict = frames(await http.post(path, json={**request, "question": "你是谁"}))[
                    -1
                ][1]
        self.assertEqual(len(calls), 1)
        self.assertEqual(first["conversation_id"], retry["conversation_id"])
        self.assertTrue(retry["replayed"])
        self.assertEqual(conflict["code"], "REQUEST_CONFLICT")
        cid = first["conversation_id"]

        def write(index):
            name = str(index)
            chat_store.save_turn(cid, "local", name, {"kind": "chat", "reply": name})

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(write, range(10)))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://ops.test"
        ) as http:
            page = (await http.get(f"/api/v1/conversations/{cid}", params={"limit": 8})).json()
            before = page["next_before"]
            previous = (
                await http.get(
                    f"/api/v1/conversations/{cid}", params={"before": before, "limit": 8}
                )
            ).json()
        self.assertLess(previous["messages"][-1]["id"], page["messages"][0]["id"])
        messages = chat_store.load_messages(cid, user_id="local")
        self.assertEqual(len(messages), 22)
        for left, right in zip(messages[::2], messages[1::2]):
            self.assertEqual(left["content"], right["content"])

    async def test_cm_status_and_incremental_collection_resume(self):
        end = datetime.now(timezone.utc).replace(microsecond=0)
        sample_at = end - timedelta(minutes=8)
        offline = False
        paths = []

        def mock(request):
            path = request.url.path
            paths.append(path)
            self.assertEqual(request.method, "GET")
            if path.endswith("/clusters"):
                return httpx.Response(
                    200, json={"items": [{"name": "fixture", "fullVersion": "7.1.9"}]}
                )
            if path.endswith("/cm/version"):
                return httpx.Response(200, json={"version": "7.6.1"})
            if path.endswith("/services"):
                return httpx.Response(200, json={"items": [{"name": "HBASE-1", "type": "HBASE"}]})
            if path.endswith("/roles"):
                return httpx.Response(
                    200, json={"items": [{"name": "rs-1", "type": "REGIONSERVER"}]}
                )
            if offline:
                return httpx.Response(503, json={})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "timeSeries": [
                                {
                                    "metadata": {
                                        "metricName": "metric_source",
                                        "entityName": "显示名称",
                                        "attributes": {"entityName": "rs-1"},
                                    },
                                    "data": [{"timestamp": sample_at.isoformat(), "value": 123.0}],
                                }
                            ]
                        }
                    ]
                },
            )

        cm = CMClient(
            "https://cm.fixture.invalid", "reader", "fixture", transport=httpx.MockTransport(mock)
        )
        mapping = MetricMapping(
            source="metric_source", target="memstore_size_mb", role_type="REGIONSERVER", scale=2
        )
        first = await collect(cm, "fixture", [mapping], end_at=end)
        offline = True
        with self.assertRaises(CMError):
            await collect(cm, "fixture", [mapping], end_at=end + timedelta(minutes=1))
        with session_scope() as db:
            state = db.get(CollectionState, "fixture")
            self.assertEqual(state.status, "failed")
            self.assertEqual(state.batch_id, first["batch_id"])
            self.assertEqual(state.window_end, end.replace(tzinfo=None))
        offline = False
        third = await collect(cm, "fixture", [mapping], end_at=end + timedelta(minutes=1))
        with session_scope() as db:
            self.assertEqual(
                db.scalar(
                    select(func.count())
                    .select_from(MetricPoint)
                    .where(
                        MetricPoint.cluster_name == "fixture",
                    )
                ),
                1,
            )
            sample = db.scalar(select(MetricPoint).where(MetricPoint.cluster_name == "fixture"))
            self.assertEqual(sample.value, 246)
        self.assertEqual(third["new_points"], 0)
        self.assertTrue(paths)

    async def test_cm_verifies_internal_ca_and_hostname(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture-ca")])
        now = datetime.now(timezone.utc)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        root = Path(get_engine().url.database).parent
        certificate_path, key_path = root / "cm.pem", root / "cm.key"
        certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(certificate_path, key_path)

        async def serve(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                body = b'{"version":"7.6.1"}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=tls)
        async with server:
            port = server.sockets[0].getsockname()[1]
            allowed = CMClient(
                f"https://127.0.0.1:{port}", "reader", "fixture", ca_file=str(certificate_path)
            )
            self.assertEqual(await allowed.version(), "7.6.1")
            wrong_name = CMClient(
                f"https://localhost:{port}", "reader", "fixture", ca_file=str(certificate_path)
            )
            with self.assertRaises(httpx.ConnectError):
                await wrong_name.version()


class SharedReleaseTests(FileFixture, unittest.TestCase):
    def test_two_mcp_identities_and_origin_policy(self):
        from app.mcp.server import shared_app

        alice, bob = "fixture-a-0123456789", "fixture-b-0123456789"
        self.env.update(
            OPS_SHARED_DEPLOYMENT="true",
            OPS_SHARED_MCP_ENABLED="true",
            OPS_AUTH_MODE="apikey",
            OPS_SHARED_TOOLS="cm_cluster_health,cm_service_status,web_fetch",
            OPS_API_KEYS=json.dumps(
                {
                    alice: {
                        "user": "fixture",
                        "clusters": [CLUSTER],
                        "tools": ["cm_cluster_health", "web_fetch"],
                    },
                    bob: {
                        "user": "fixture",
                        "clusters": ["demo-archive"],
                        "tools": ["cm_service_status"],
                    },
                }
            ),
        )
        get_settings.cache_clear()
        with TestClient(shared_app(), base_url="http://127.0.0.1:8250") as http:

            def rpc(key, method, params=None):
                headers = {
                    "Accept": "application/json, text/event-stream",
                    "X-API-Key": key,
                    "MCP-Protocol-Version": "2025-11-25",
                }
                return http.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": method,
                        "params": params or {},
                    },
                )

            self.assertEqual(rpc("", "tools/list").status_code, 401)
            alist = rpc(alice, "tools/list").json()["result"]["tools"]
            blist = rpc(bob, "tools/list").json()["result"]["tools"]
            self.assertEqual([item["name"] for item in alist], ["cm_cluster_health"])
            self.assertEqual([item["name"] for item in blist], ["cm_service_status"])
            result = rpc(
                alice,
                "tools/call",
                {
                    "name": "cm_cluster_health",
                    "arguments": {
                        "cluster": "demo-archive",
                    },
                },
            ).json()["result"]
            self.assertEqual(result["structuredContent"]["code"], "FORBIDDEN")
        check_origin("https://a.example/v1", "https://a.example")
        with self.assertRaises(ValueError):
            check_origin("https://b.example/v1", "https://a.example")

    def test_token_limit_removes_old_turn_without_breaking_tool_pair(self):
        request = {
            "messages": [
                {"role": "system", "content": "S"},
                {"role": "user", "content": "old" * 100},
                {"role": "assistant", "content": "answer" * 100},
                {"role": "user", "content": "now"},
                {"role": "assistant", "tool_calls": [{"id": "check"}]},
                {"role": "tool", "tool_call_id": "check", "content": "{}"},
            ]
        }
        cursor = fit_request(
            request,
            history_end=3,
            limit=4096,
            token_limit=300,
            count_tokens=lambda body: len(json.dumps(body)),
        )
        self.assertEqual(cursor, 1)
        self.assertEqual(
            request["messages"][-2]["tool_calls"][0]["id"], request["messages"][-1]["tool_call_id"]
        )
