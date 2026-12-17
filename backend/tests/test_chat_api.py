"""用真实 HTTP/SSE 接口、SQLite 和模拟模型网关验证诊断主链路。"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI
from sqlalchemy import text
from starlette.requests import Request

from app.agent import loop
from app.api import chat
from app.core.config import get_settings
from app.main import app
from app.store import chat_store
from app.store.session import get_engine, reset_engine
from scripts.gen_mock_data import generate

CLUSTER = "demo-hot"
FIND = "查看 demo-hot 集群健康"
ALICE = {"X-API-Key": "alice-test"}
BOB = {"X-API-Key": "bob-test"}


def frames(response: httpx.Response) -> list[tuple[str, dict]]:
    response.raise_for_status()
    decoded = []
    for frame in response.text.strip().split("\n\n"):
        event, data = frame.splitlines()
        decoded.append((event.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return decoded


def completion(message: dict) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "test-completion",
            "object": "chat.completion",
            "created": 0,
            "model": "test",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", **message},
                    "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                }
            ],
        },
    )


class ChatApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        keys = json.dumps(
            {
                "alice-test": {"user": "alice", "clusters": [CLUSTER]},
                "bob-test": {"user": "bob", "clusters": ["demo-archive"]},
            }
        )
        env = patch.dict(
            os.environ,
            {
                "OPS_DATABASE_URL": "sqlite://",
                "OPS_AUTH_MODE": "apikey",
                "OPS_API_KEYS": keys,
                "OPS_LLM_MODEL": "test",
                "OPS_LLM_REASONING_EFFORT": "",
                "OPS_LLM_REQUEST_MAX_BYTES": "65536",
                "OPS_OTEL_ENABLED": "false",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)
        reset_engine()
        self.addCleanup(reset_engine)
        generate()
        self.addCleanup(get_engine().dispose)

    async def ask(self, gateway, question: str, cid: str = "", headers=ALICE):
        transport = httpx.MockTransport(gateway)
        async with AsyncOpenAI(
            api_key="test",
            base_url="http://model.test/v1",
            http_client=httpx.AsyncClient(transport=transport),
        ) as model:
            with patch.object(loop, "_client", return_value=model):
                return await self.http.post(
                    "/api/v1/chat/stream",
                    headers=headers,
                    json={
                        "question": question,
                        "conversation_id": cid,
                    },
                )

    async def asyncSetUp(self):
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://ops.test"
        )
        self.addAsyncCleanup(self.http.aclose)

    async def test_app_lifespan_reuses_model_client_and_closes_it_at_shutdown(self):
        def handler(request):
            return completion({"content": '{"reply":"你好，我能帮你排查 HBase"}'})

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(http.aclose)
        model = AsyncOpenAI(api_key="test", base_url="http://model.test/v1", http_client=http)
        with patch.object(loop, "_client", return_value=model) as factory:
            with patch.object(model, "close", wraps=model.close) as close:
                async with app.router.lifespan_context(app):
                    self.assertEqual(factory.call_count, 0)
                    for _ in range(2):
                        response = await self.http.post(
                            "/api/v1/chat/stream", headers=ALICE, json={"question": "你好"}
                        )
                        self.assertTrue(frames(response)[-1][1]["ok"])
                    factory.assert_called_once()
                    close.assert_not_awaited()
                close.assert_awaited_once()

    async def test_diagnosis_checks_reply_type_and_matches_tool_calls_and_evidence(self):
        requests = []

        def gateway(request):
            body = json.loads(request.content)
            requests.append(body)
            self.assertNotIn("reasoning_effort", body)
            if len(requests) == 1:
                return completion(
                    {
                        "tool_calls": [
                            {
                                "id": "invalid",
                                "type": "function",
                                "function": {"name": "cm_cluster_health", "arguments": "[]"},
                            },
                            {
                                "id": "valid",
                                "type": "function",
                                "function": {
                                    "name": "cm_cluster_health",
                                    "arguments": json.dumps({"cluster": CLUSTER}),
                                },
                            },
                        ]
                    }
                )
            observations = [m for m in body["messages"] if m["role"] == "tool"]
            self.assertEqual([m["tool_call_id"] for m in observations], ["invalid", "valid"])
            self.assertEqual(json.loads(observations[0]["content"])["code"], "INVALID_ARGS")
            evidence = json.loads(observations[1]["content"])["evidence_id"]
            final = {"root_cause": "发现异常服务", "evidence": [evidence], "confidence": "low"}
            if len(requests) == 2:
                final.update(kind="chat", reply="试图绕过校验", evidence=[evidence + "-invented"])
            return completion({"content": json.dumps(final)})

        unauthorized = await self.ask(gateway, FIND, headers={})
        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(requests, [])
        events = frames(await self.ask(gateway, FIND))
        self.assertEqual(
            [data["call_id"] for event, data in events if event == "tool_result"],
            ["invalid", "valid"],
        )
        self.assertEqual(sum(event == "rejected" for event, _ in events), 1, events)
        done = events[-1][1]
        self.assertTrue(done["ok"])
        self.assertTrue(done["saved"])
        self.assertNotIn("reply", done["final"])

        path = "/api/v1/conversations/" + done["conversation_id"]
        previous = await self.http.get(path, headers=ALICE)
        self.assertEqual(previous.status_code, 200)
        self.assertEqual(previous.json()["messages"][-1]["meta"]["final"], done["final"])
        self.assertEqual((await self.http.get(path, headers=BOB)).status_code, 404)
        self.assertEqual((await self.http.get(path + "?limit=101", headers=ALICE)).status_code, 422)

    async def test_followup_uses_latest_turn_and_remembers_legacy_chat(self):
        cid = chat_store.ensure_conversation("", "alice", "旧会话")
        for index in range(6):
            chat_store.append_message(cid, "user", "问题 " + str(index))
            chat_store.append_message(
                cid,
                "assistant",
                "",
                {
                    "final": {"kind": "chat", "reply": "旧版回复 " + str(index)},
                },
            )

        def gateway(request):
            body = json.loads(request.content)
            self.assertNotIn("tools", body)
            messages = [m["content"] for m in body["messages"] if m["role"] != "system"]
            self.assertIn("旧版回复 5", messages)
            self.assertNotIn("问题 0", messages)
            return completion({"content": '{"reply": "回答已记住"}'})

        done = frames(await self.ask(gateway, "你好", cid))[-1][1]
        self.assertEqual(done["conversation_id"], cid)
        self.assertTrue(done["saved"])
        detail = await self.http.get("/api/v1/conversations/" + cid + "?limit=2", headers=ALICE)
        self.assertEqual([m["content"] for m in detail.json()["messages"]], ["你好", "回答已记住"])

    async def test_answer_is_returned_even_if_the_turn_cannot_commit(self):
        cid = chat_store.save_turn("", "alice", "上次问答", {"kind": "chat", "reply": "已保存"})
        with get_engine().begin() as db:
            db.execute(
                text("""
                CREATE TRIGGER fail_assistant BEFORE INSERT ON message
                WHEN NEW.role = 'assistant'
                BEGIN SELECT RAISE(ABORT, 'test write failure'); END
            """)
            )
        question = "你好"
        events = frames(
            await self.ask(
                lambda _: completion({"content": '{"reply": "本轮回答"}'}),
                question,
                cid,
            )
        )
        done = events[-1][1]
        self.assertTrue(done["ok"])
        self.assertFalse(done["saved"])
        self.assertEqual(done["conversation_id"], "")
        self.assertEqual(done["final"]["reply"], "本轮回答")
        self.assertEqual(len(chat_store.load_messages(cid)), 2)

    async def test_legacy_fingerprint_replays_with_and_without_scope(self):
        path = "/api/v1/chat/stream"
        scopes = (
            None,
            {
                "cluster": CLUSTER,
                "tools": ["cm_tsquery"],
                "minutes": 20,
                "start_at": None,
                "end_at": None,
            },
        )
        for index, scope in enumerate(scopes):
            with self.subTest(scope=scope):
                request_id = f"legacy-{index}"
                request = {"question": FIND, "conversation_id": "", "scope": scope}
                old_payload = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
                claim = chat_store.claim_turn("alice", request_id, old_payload, 60)
                final = {"root_cause": "旧版结论", "evidence": [], "confidence": "low"}
                saved = chat_store.complete_turn(
                    claim,
                    "",
                    "alice",
                    FIND,
                    {},
                    {"ok": True, "reason": "", "steps": 1, "final": final},
                )
                with patch.object(loop, "run") as run:
                    replay = await self.http.post(
                        path, headers=ALICE, json={**request, "request_id": request_id}
                    )
                    conflict = await self.http.post(
                        path,
                        headers=ALICE,
                        json={
                            **request,
                            "request_id": request_id,
                            "question": FIND + "，再看日志",
                        },
                    )
                    run.assert_not_called()
                done = frames(replay)
                self.assertEqual(done, [("done", {**saved, "replayed": True})])
                self.assertEqual(frames(conflict)[-1][1]["code"], "REQUEST_CONFLICT")

    async def test_disconnect_after_db_claim_releases_lease(self):
        acquired = asyncio.Event()
        continue_db = asyncio.Event()
        released = asyncio.Event()
        original_db = chat.run_db
        original_release = chat_store.release_turn

        async def delay_claim(fn):
            value = await original_db(fn)
            if isinstance(value, chat_store.Claim):
                acquired.set()
                await continue_db.wait()
            return value

        def watch_release(claim):
            original_release(claim)
            released.set()

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/chat/stream",
                "headers": [(b"x-api-key", b"alice-test")],
                "app": app,
            }
        )
        data = chat.ChatRequest(question="你好", request_id="lost-while-claiming")
        with (
            patch.object(chat, "run_db", side_effect=delay_claim),
            patch.object(
                chat_store,
                "release_turn",
                side_effect=watch_release,
            ),
            patch.object(loop, "run") as run,
        ):
            response = await chat.chat_stream(data, request)
            reading = asyncio.create_task(anext(response.body_iterator))
            try:
                await asyncio.wait_for(acquired.wait(), timeout=2)
                reading.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await reading
            finally:
                continue_db.set()
            await asyncio.wait_for(released.wait(), timeout=2)
            run.assert_not_called()
        payload = data.model_dump_json(exclude={"request_id"})
        retry = chat_store.claim_turn("alice", data.request_id, payload, 60)
        self.assertEqual(retry.status, "claimed")
