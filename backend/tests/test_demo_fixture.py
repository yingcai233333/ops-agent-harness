"""Fixture commands must never refresh a database supplied by the operator."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.core.config import get_settings
from app.store import session
from scripts.gen_mock_data import create_fixture, generate, memory_fixture


class FixtureTests(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, OPS_DATABASE_URL="sqlite:///unrelated.db"))
        self.enterContext(patch.object(session, "_engine", None))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.addCleanup(get_settings.cache_clear)
        self.addCleanup(session.reset_engine)

    def test_refuse_existing_file_before_connecting(self):
        file = self.directory / "existing.db"
        file.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            create_fixture(file)
        self.assertEqual(file.read_bytes(), b"existing")
        self.assertIsNone(session._engine)

    def test_memory_does_not_reuse_configured_db(self):
        self.assertEqual(memory_fixture()["cluster"], 2)
        self.assertIsNone(session.get_engine().url.database)
        with self.assertRaisesRegex(ValueError, "已有监控数据"):
            generate()

    def test_explicit_new_file(self):
        file = self.directory / "new.db"
        self.assertEqual(create_fixture(file)["cluster"], 2)
        self.assertEqual(Path(session.get_engine().url.database), file)
