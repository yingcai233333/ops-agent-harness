"""HTTP 验收：固定任务范围、时间窗与集群授权。"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.main import app
from app.store import session
from app.store.models import Base, Cluster, MetricPoint
from app.tools import registry

PATH = "/api/v1/skills/metric-rank"
BODY = {"cluster": "cdp-fixture", "metric": "memstore_size_mb", "minutes": 60}


class MetricRankSkillTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        self.enterContext(
            patch("app.core.auth.get_settings", return_value=SimpleNamespace(auth_mode="none"))
        )
        self.now = datetime.now()
        Base.metadata.create_all(engine)
        with session.session_scope() as db:
            db.add(Cluster(name=BODY["cluster"]))
            db.add(Cluster(name="other-fixture"))
            self.add_sample(db, "rs-high", 1980, -20)
            self.add_sample(db, "rs-low", 520, -1)
            self.add_sample(db, "rs-expired", 8900, -120)
            self.add_sample(db, "rs-future", 9000, 5)
            self.add_sample(db, "rs-old", 100, -120, metric="only_outside")
            self.add_sample(db, "rs-future", 110, 5, metric="only_outside")
        self.client = self.enterContext(TestClient(app))

    def add_sample(self, db, entity, value, offset_minutes, metric="memstore_size_mb"):
        db.add(
            MetricPoint(
                cluster_name=BODY["cluster"],
                metric=metric,
                entity_type="ROLE",
                entity_name=entity,
                ts=self.now + timedelta(minutes=offset_minutes),
                value=value,
            )
        )

    def test_queries_once_with_exact_window_and_reports_real_sample(self):
        with patch("app.api.skills.registry.dispatch", wraps=registry.dispatch) as dispatch:
            with patch("app.agent.loop.run") as agent:
                response = self.client.post(PATH, json=BODY)
        self.assertEqual(response.status_code, 200)
        dispatch.assert_awaited_once()
        tool, args, _ = dispatch.await_args.args
        self.assertEqual(tool, "cm_metric_rank")
        self.assertEqual(args["minutes"], 60)
        agent.assert_not_called()

        payload = response.json()
        self.assertEqual(payload["status"], "ok")
        start = datetime.fromisoformat(payload["window_start"])
        end = datetime.fromisoformat(payload["window_end"])
        self.assertEqual(end - start, timedelta(minutes=60))
        self.assertEqual(
            datetime.fromisoformat(payload["latest_sample_at"]),
            self.now - timedelta(minutes=1),
        )
        self.assertEqual(
            payload["ranking"],
            [
                {"entity": "rs-high", "max": 1980.0, "min": 1980.0},
                {"entity": "rs-low", "max": 520.0, "min": 520.0},
            ],
        )
        self.assertTrue(payload["evidence_id"].startswith("rank:cdp-fixture:memstore_size_mb:"))

    def test_empty_window_returns_no_data_and_does_not_retry(self):
        body = dict(BODY, metric="only_outside")
        with patch("app.api.skills.registry.dispatch", wraps=registry.dispatch) as dispatch:
            response = self.client.post(PATH, json=body)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "no_data")
        self.assertEqual(payload["minutes"], 60)
        self.assertIsNone(payload["latest_sample_at"])
        self.assertIsNone(payload["evidence_id"])
        self.assertEqual(payload["ranking"], [])
        dispatch.assert_awaited_once()

    def test_rejects_missing_key_and_forbidden_cluster_before_tool_call(self):
        keys = json.dumps({"fixture-key": {"user": "test", "clusters": ["other-fixture"]}})
        api_settings = SimpleNamespace(auth_mode="apikey", api_keys=keys)
        with patch("app.core.auth.get_settings", return_value=api_settings):
            with patch("app.api.skills.registry.dispatch") as dispatch:
                unauthorized = self.client.post(PATH, json=BODY)
                forbidden = self.client.post(PATH, json=BODY, headers={"X-API-Key": "fixture-key"})
        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(forbidden.status_code, 403)
        dispatch.assert_not_called()

    def test_rejects_out_of_range_window_before_tool_call(self):
        with patch("app.api.skills.registry.dispatch") as dispatch:
            response = self.client.post(PATH, json=dict(BODY, minutes=1440))
        self.assertEqual(response.status_code, 422)
        dispatch.assert_not_called()
