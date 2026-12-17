"""检索可见性和 Office 导入的可重复验证。"""

import importlib.util
import unittest
from datetime import date, datetime
from io import BytesIO
from unittest.mock import patch
from zipfile import ZipFile

from sqlalchemy import select

from app.api import alerts
from app.core.auth import AuthContext
from app.knowledge.draft import decode_file
from app.rag.archive_metadata import ArchiveMetadata, excluded_versions, rank_by_recency
from app.rag.types import Hit
from app.store.starrocks import ReadConnection
from tests.test_alert_workflow import WorkflowFixture


class ArchiveWorkflowTests(WorkflowFixture):
    async def test_file_draft_original_review_versions_and_hidden_scope(self):
        raw = "HBase 写入手册\n\n遇到阻塞先核对日志。".encode("utf-8")
        response = await self.client.post(
            "/knowledge/uploads?filename=HBase.md&assist=false", content=raw
        )
        self.assertEqual(response.status_code, 201, response.text)
        first = response.json()
        url = "/knowledge/versions/" + first["id"]
        self.assertEqual((await self.client.get(url + "/original")).content, raw)
        edit = {
            key: first[key]
            for key in ("title", "category", "component", "effective_on", "body", "revision")
        }
        edit.update(component="HBASE", component_version="2.4.0", effective_on="2026-11-01")
        self.assertEqual((await self.client.put(url, json=edit)).json()["revision"], 2)
        self.assertEqual(
            (await self.client.post(url + "/approve", json={"revision": 1})).status_code, 409
        )
        self.assertEqual(
            (await self.client.post(url + "/approve", json={"revision": 2})).status_code, 200
        )
        newer = (await self.client.post(url + "/revise")).json()
        self.assertEqual((newer["version"], newer["doc_key"]), (2, first["doc_key"]))
        self.assertEqual((await self.client.post(url + "/revise")).status_code, 409)
        new_url = "/knowledge/versions/" + newer["id"]
        self.assertEqual((await self.client.get(new_url + "/original")).content, raw)
        self.assertEqual(
            (await self.client.post(new_url + "/approve", json={"revision": 1})).status_code, 200
        )
        other_scope = AuthContext(
            "other", self.operator.clusters, document_scope="other-scope", shared=True
        )
        with patch.object(alerts, "resolve", return_value=other_scope):
            self.assertEqual((await self.client.get(new_url)).status_code, 404)
            self.assertEqual((await self.client.get(new_url + "/original")).status_code, 404)

    async def test_paste_and_owned_conversation_drafts(self):
        from app.store import chat_store

        message = "用户原文留待复查。"
        saved = await self.client.post("/knowledge/drafts", json={"text": message, "assist": False})
        url = "/knowledge/versions/" + saved.json()["id"]
        self.assertEqual((await self.client.get(url + "/original")).content.decode(), message)
        cid = chat_store.save_turn(
            "", self.operator.user_id, "为什么写入变慢？", {"root_cause": "证据不足"}
        )
        conversation = await self.client.post(
            "/knowledge/drafts", json={"conversation_id": cid, "assist": False}
        )
        self.assertIn("为什么写入变慢", conversation.json()["body"])
        other = chat_store.save_turn("", "another-user", "私有内容", None)
        denied = await self.client.post("/knowledge/drafts", json={"conversation_id": other})
        self.assertEqual(denied.status_code, 404)


class ArchiveFilterTests(unittest.TestCase):
    def meta(
        self, key, version, effective, *, clusters=(), component="HBASE", component_version=""
    ):
        return ArchiveMetadata(
            doc_key=key * 32,
            version=version,
            category="incident",
            component=component,
            component_version=component_version,
            effective_on=date.fromisoformat(effective),
            clusters=list(clusters),
        )

    def test_current_history_and_cluster_are_filtered_before_retrieval(self):
        records = {
            "first": self.meta("a", 1, "2026-01-01", clusters=["allowed"], component_version="2.4"),
            "new": self.meta("a", 2, "2026-06-01", clusters=["allowed"], component_version="2.4"),
            "wrong_component": self.meta("b", 1, "2026-09-01", component="IMPALA"),
            "private": self.meta("c", 1, "2026-10-01", clusters=["other"]),
        }
        args = {"clusters": ["allowed"], "component": "HBASE", "component_version": "2.4"}
        self.assertEqual(
            excluded_versions(records, **args, as_of=date(2026, 11, 1)),
            ["first", "private", "wrong_component"],
        )
        self.assertEqual(
            excluded_versions(records, **args, as_of=date(2026, 4, 1)),
            ["new", "private", "wrong_component"],
        )

    def test_newer_case_only_overtakes_close_relevance(self):
        old = self.meta("a", 1, "2026-01-01")
        new = self.meta("b", 1, "2026-07-01")
        low = self.meta("c", 1, "2026-10-01")
        archives = {"old": old, "new": new, "low": low}
        hits = [
            Hit(key, key, rrf=score, extra={"doc_id": key})
            for key, score in [("old", 0.031), ("new", 0.0305), ("low", 0.019)]
        ]
        actual = rank_by_recency(hits, archives)
        self.assertEqual([item.chunk_id for item in actual], ["new", "old", "low"])
        self.assertEqual(actual[0].to_public()["archive"]["effective_on"], "2026-07-01")

    @unittest.skipUnless(importlib.util.find_spec("mammoth"), "需要 documents 扩展校验 Word")
    def test_word_uses_local_stream(self):
        raw = BytesIO()
        with ZipFile(raw, "w") as package:
            package.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>HBase Word 回查验证</w:t></w:r></w:p></w:body></w:document>",
            )
        self.assertIn("HBase Word 回查验证", decode_file("runbook.docx", raw.getvalue()))

    @unittest.skipUnless(importlib.util.find_spec("pptx"), "需要 documents 扩展校验 PowerPoint")
    def test_powerpoint_uses_local_stream(self):
        from pptx import Presentation

        pitch = Presentation()
        slide = pitch.slides.add_slide(pitch.slide_layouts[0])
        slide.shapes.title.text = "Impala PPT 回查验证"
        raw = BytesIO()
        pitch.save(raw)
        self.assertIn("Impala PPT 回查验证", decode_file("runbook.pptx", raw.getvalue()))


class StarRocksReadTests(unittest.TestCase):
    def test_parameter_binding_and_temporal_rows(self):
        from datetime import timezone
        from unittest.mock import MagicMock

        from app.alerts.source import FEED
        from app.store.models import LogEntry

        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.description = [("id",), ("ts",)]
        occurred = datetime(2026, 11, 25, 7, 0)
        cursor.fetchall.return_value = [(42, occurred)]
        reader = ReadConnection(connection, datetime_as_utc=True)
        statement = (
            select(LogEntry.id, LogEntry.ts)
            .where(
                LogEntry.cluster_name == "fixture-cluster",
                LogEntry.role_name == "fixture-role",
                LogEntry.ts >= occurred,
            )
            .limit(2)
        )
        result = reader.execute(statement).one()
        sql, params = cursor.execute.call_args.args
        self.assertNotIn("fixture-role", sql)
        self.assertIn("fixture-role", params.values())
        self.assertIn("fixture-cluster", params.values())
        self.assertIn(occurred, params.values())
        self.assertEqual(result.ts, occurred.replace(tzinfo=timezone.utc))
        with self.assertRaisesRegex(ValueError, "只执行 SELECT"):
            reader.execute(FEED.delete())
