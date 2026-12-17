"""验证连接池配置传递、耗尽反馈和归还后的继续查询。"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool

from app.core.config import Settings
from app.store import session
from app.tools import ToolContext, registry


class DatabasePoolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(session, "_engine", None))
        self.enterContext(patch.object(session, "_SessionLocal", None))

    def test_mysql_engine_receives_finite_pool_options(self):
        for scheme in ("mysql+pymysql", "mariadb+pymysql"):
            with self.subTest(dialect=scheme):
                settings = Settings(
                    _env_file=None,
                    database_url=f"{scheme}://fixture/ops",
                    db_pool_size=3,
                    db_pool_timeout=0.7,
                )
                session.reset_engine()
                with patch.object(session, "get_settings", return_value=settings):
                    with patch.object(session, "create_engine") as factory:
                        self.assertIs(session.get_engine(), session.get_engine())
                factory.assert_called_once()
                self.assertEqual(factory.call_args.args[0].drivername, scheme)
                options = factory.call_args.kwargs
                self.assertEqual(options["pool_size"], 3)
                self.assertEqual(options["max_overflow"], 0)
                self.assertEqual(options["pool_timeout"], 0.7)
                if scheme == "mysql+pymysql":
                    self.assertTrue(options["pool_pre_ping"])
                    self.assertEqual(options["connect_args"]["read_timeout"], 8)
                    self.assertIn(
                        "max_execution_time = 3000", options["connect_args"]["init_command"]
                    )

    def test_in_memory_sqlite_still_works(self):
        settings = Settings(_env_file=None, database_url="sqlite://", db_pool_size=3)
        with patch.object(session, "get_settings", return_value=settings):
            engine = session.get_engine()
        self.addCleanup(engine.dispose)
        with engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT 1")), 1)

    async def test_exhausted_pool_returns_tool_error_and_recovers(self):
        engine = create_engine(
            "sqlite://",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=0.01,
        )
        self.addCleanup(engine.dispose)
        session._engine = engine
        ctx = ToolContext(allowed_clusters={"fixture"})
        with engine.connect():
            result = await registry.dispatch("cm_cluster_health", {"cluster": "fixture"}, ctx)
            self.assertEqual(result["code"], "DB_POOL_TIMEOUT")
            self.assertEqual(engine.pool.checkedout(), 1)
        self.assertEqual(engine.pool.checkedout(), 0)
        with session.session_scope() as db:
            self.assertEqual(db.scalar(text("SELECT 1")), 1)
        self.assertEqual(engine.pool.checkedout(), 0)
