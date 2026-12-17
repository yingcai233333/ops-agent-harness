"""在独立模拟库用真实工具对齐指标、日志和事件时间。"""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine

from app.store import session
from app.store.models import LogEntry, MetricPoint
from app.tools import ToolContext, registry
from app.tools.time_window import storage_time
from scripts.gen_mock_data import generate

CLUSTER = "demo-hot"
ROLE = "metric-window-fixture"


class MetricWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        generate()
        self.ctx = ToolContext(allowed_clusters={CLUSTER}, user_id="fixture")
        self.start = datetime.now(timezone.utc) - timedelta(minutes=50)
        self.end = self.start + timedelta(minutes=20)
        self.metric_args = {
            "cluster": CLUSTER,
            "entity_type": "ROLE",
            "entity_name": ROLE,
            "metric": "memstore_size_mb",
            "start_at": self.start.isoformat(),
            "end_at": self.end.isoformat(),
        }

    def point(self, timestamp, value, metric="memstore_size_mb"):
        return MetricPoint(
            cluster_name=CLUSTER,
            entity_type="ROLE",
            entity_name=ROLE,
            metric=metric,
            ts=storage_time(timestamp),
            value=value,
        )

    def dispatch(self, name, args):
        return asyncio.run(registry.dispatch(name, args, self.ctx))

    def test_logs_and_metrics_use_identical_boundaries(self):
        peak_at = self.start + timedelta(minutes=10)
        error_at = self.start + timedelta(minutes=12)
        last_sample = self.start + timedelta(minutes=15)
        with session.session_scope() as db:
            for metric in ("memstore_size_mb", "rpc_queue_len"):
                db.add(self.point(self.start - timedelta(seconds=1), 9500, metric))
                db.add(self.point(self.start, 341, metric))
                db.add(self.point(peak_at, 1980, metric))
                db.add(self.point(last_sample, 530, metric))
                db.add(self.point(self.end, 9999, metric))
            db.add(
                LogEntry(
                    cluster_name=CLUSTER,
                    service_name="HBASE-1",
                    role_name=ROLE,
                    ts=storage_time(error_at),
                    level="ERROR",
                    message="RegionTooBusy",
                )
            )
            db.add(
                LogEntry(
                    cluster_name=CLUSTER,
                    service_name="HBASE-1",
                    role_name=ROLE,
                    ts=storage_time(self.end),
                    level="ERROR",
                    message="outside at end",
                )
            )

        zone = timezone(timedelta(hours=5, minutes=30))
        logs = self.dispatch(
            "log_summary",
            {
                "cluster": CLUSTER,
                "service": "HBASE-1",
                "role": ROLE,
                "start_at": self.start.astimezone(zone).isoformat(),
                "end_at": self.end.astimezone(zone).isoformat(),
            },
        )["data"]
        self.assertEqual(logs["total"], 1)
        self.assertEqual(datetime.fromisoformat(logs["first_critical"]["ts"]), error_at)

        for metric in ("memstore_size_mb", "rpc_queue_len"):
            with self.subTest(metric=metric):
                outcome = self.dispatch("cm_tsquery", dict(self.metric_args, metric=metric))
                data = outcome["data"]
                self.assertTrue(outcome["evidence_id"].startswith("metric:"))
                self.assertEqual(data["window_start"], logs["window_start"])
                self.assertEqual(data["window_end"], logs["window_end"])
                self.assertEqual(data["sample_count"], 3)
                self.assertEqual(data["first"], 341)
                self.assertEqual(data["last"], 530)
                self.assertEqual(data["peak"], 1980)
                self.assertEqual(datetime.fromisoformat(data["peak_at"]), peak_at)
                self.assertEqual(datetime.fromisoformat(data["latest_sample_at"]), last_sample)
                self.assertNotIn("当前", outcome["summary"])

    def test_dense_window_keeps_actual_peak_in_preview(self):
        peak_at = self.start + timedelta(seconds=35)
        with session.session_scope() as db:
            for offset in range(70):
                timestamp = self.start + timedelta(seconds=offset)
                value = 5000 if offset == 35 else offset
                db.add(self.point(timestamp, value))

        outcome = self.dispatch("cm_tsquery", self.metric_args)
        data = outcome["data"]
        self.assertEqual(data["sample_count"], 70)
        self.assertLessEqual(len(data["points"]), 25)
        self.assertTrue(data["points_truncated"])
        self.assertEqual(data["first"], 0)
        self.assertEqual(data["last"], 69)
        self.assertEqual(data["peak"], 5000)
        self.assertEqual(datetime.fromisoformat(data["peak_at"]), peak_at)
        values = [point["value"] for point in data["points"]]
        self.assertIn(5000, values)

    def test_empty_window_returns_scope_without_fake_evidence(self):
        result = self.dispatch("cm_tsquery", self.metric_args)
        self.assertEqual(result["reason"], "no_data")
        self.assertEqual(result["data"]["sample_count"], 0)
        self.assertEqual(datetime.fromisoformat(result["data"]["window_end"]), self.end)
        self.assertNotIn("evidence_id", result)

    def test_absolute_window_must_be_zoned_and_fit_metric_limit(self):
        invalid = (
            {"end_at": None},
            {"start_at": self.start.replace(tzinfo=None).isoformat()},
            {"end_at": (self.start + timedelta(minutes=121)).isoformat()},
        )
        for override in invalid:
            with self.subTest(override=override):
                args = dict(self.metric_args)
                args.update(override)
                result = self.dispatch("cm_tsquery", args)
                self.assertEqual(result["code"], "INVALID_INPUT")
                self.assertNotIn("reason", result)
