"""以独立数据库验证真实日志查询、截取和证据回查。"""

from __future__ import annotations

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine

from app.store import session
from app.store.models import LogEntry
from app.tools import ToolContext, registry
from scripts.gen_mock_data import generate

CLUSTER = "demo-hot"
SERVICE = "incident-fixture"
ROLE = "fixture-rs"


class IncidentLogTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        generate()
        self.ctx = ToolContext(allowed_clusters={CLUSTER}, user_id="fixture")
        self.start = datetime.now(timezone.utc) - timedelta(minutes=30)
        self.end = self.start + timedelta(minutes=20)
        zone = timezone(timedelta(hours=5, minutes=30))
        self.filters = {
            "cluster": CLUSTER,
            "service": SERVICE,
            "role": ROLE,
            "start_at": self.start.astimezone(zone).isoformat(),
            "end_at": self.end.astimezone(zone).isoformat(),
        }

    def entry(self, ts, level, message, cluster=CLUSTER, role=ROLE):
        return LogEntry(
            cluster_name=cluster,
            service_name=SERVICE,
            role_name=role,
            level=level,
            ts=ts.astimezone().replace(tzinfo=None),
            message=message,
        )

    def dispatch(self, tool_name, args):
        return asyncio.run(registry.dispatch(tool_name, args, self.ctx))

    def test_full_count_and_earliest_error_survive_warning_burst(self):
        with session.session_scope() as db:
            db.add(self.entry(self.start, "ERROR", "RegionTooBusy: initial error"))
            for _ in range(2000):
                db.add(self.entry(self.start + timedelta(minutes=10), "WARN", "repeated retry"))
            db.add(self.entry(self.end, "ERROR", "exactly at window end"))
            db.add(self.entry(self.start - timedelta(seconds=1), "ERROR", "before window"))
            db.add(self.entry(self.start, "ERROR", "wrong role", role="other-role"))
            db.add(self.entry(self.start, "ERROR", "wrong cluster", cluster="demo-archive"))

        result = self.dispatch("log_summary", self.filters)
        data = result["data"]
        self.assertEqual(data["total"], 2001)
        self.assertEqual(data["count_scope"], "all_matches")
        self.assertEqual([group["count"] for group in data["groups"]], [2000, 1])
        retained = data["first_critical"]
        self.assertEqual(retained["message"], "RegionTooBusy: initial error")
        self.assertEqual(datetime.fromisoformat(retained["ts"]), self.start)
        self.assertIn(retained["evidence_id"], result["evidence_ids"])
        detail = self.dispatch(
            "query_logs", {"cluster": CLUSTER, "evidence_id": retained["evidence_id"]}
        )
        self.assertEqual(detail["data"]["logs"][0]["message"], retained["message"])
        self.assertEqual(detail["evidence_id"], retained["evidence_id"])
        self.assertFalse(detail["data"]["has_more"])

    def test_group_limit_keeps_first_critical_sample(self):
        with session.session_scope() as db:
            db.add(self.entry(self.start, "ERROR", "rare error"))
            for level in ("INFO", "WARN", "DEBUG", "TRACE", "NOTICE", "SEVERE"):
                db.add(self.entry(self.start + timedelta(seconds=2), level, level))
                db.add(self.entry(self.start + timedelta(seconds=3), level, level))
        data = self.dispatch("log_summary", self.filters)["data"]
        self.assertEqual(data["total"], 13)
        self.assertEqual(len(data["groups"]), 5)
        self.assertTrue(data["groups_truncated"])
        self.assertEqual(data["first_critical"]["message"], "rare error")

    def test_large_log_text_leaves_a_complete_tool_result(self):
        with session.session_scope() as db:
            for _ in range(20):
                db.add(self.entry(self.start, "WARN", '"\\' * 1000))
        args = dict(self.filters, limit=50, level="warn")
        result = self.dispatch("query_logs", args)
        text = json.dumps(result, ensure_ascii=False)
        self.assertLess(len(text), 6000)
        self.assertFalse(result["truncated"])
        self.assertTrue(result["data"]["has_more"])
        self.assertTrue(result["data"]["logs"][0]["message_truncated"])
        self.assertEqual(result["data"]["returned_count"], len(result["data"]["logs"]))

        ref = result["evidence_ids"][0]
        detail = self.dispatch("query_logs", {"cluster": CLUSTER, "evidence_id": ref})
        self.assertLess(len(json.dumps(detail, ensure_ascii=False)), 6000)
        self.assertTrue(detail["data"]["logs"][0]["message_truncated"])

    def test_empty_window_and_invalid_parameters_are_distinct(self):
        empty = self.dispatch("log_summary", self.filters)
        self.assertEqual(empty["reason"], "no_data")
        self.assertEqual(empty["data"]["total"], 0)
        naive = self.start.replace(tzinfo=None).isoformat()
        too_long = (self.start + timedelta(hours=25)).isoformat()
        cases = (
            {"start_at": naive},
            {"end_at": None},
            {"end_at": too_long},
        )
        for values in cases:
            with self.subTest(values=values):
                args = dict(self.filters)
                args.update(values)
                bad = self.dispatch("log_summary", args)
                self.assertEqual(bad["code"], "INVALID_INPUT")
                self.assertNotIn("reason", bad)

    def test_cross_cluster_evidence_lookup_respects_permissions(self):
        with session.session_scope() as db:
            db.add(self.entry(self.start, "ERROR", "secret fixture", cluster="demo-archive"))
        forbidden = self.dispatch("log_summary", dict(self.filters, cluster="demo-archive"))
        self.assertEqual(forbidden["code"], "FORBIDDEN")

        privileged = ToolContext(allowed_clusters={"demo-archive"})
        foreign_args = dict(self.filters, cluster="demo-archive")
        result = asyncio.run(registry.dispatch("log_summary", foreign_args, privileged))
        ref = result["data"]["first_critical"]["evidence_id"]
        detail = self.dispatch("query_logs", {"cluster": CLUSTER, "evidence_id": ref})
        self.assertEqual(detail["reason"], "no_data")
        self.assertNotIn("secret fixture", str(detail))

    def test_legacy_relative_keyword_lookup_still_works(self):
        args = {
            "cluster": CLUSTER,
            "service": "HBASE-1",
            "keyword": "RegionTooBusy",
            "minutes": 120,
        }
        result = self.dispatch("query_logs", args)
        self.assertTrue(result["evidence_id"].startswith("log:"))
        self.assertIn("RegionTooBusy", result["data"]["logs"][0]["message"])
