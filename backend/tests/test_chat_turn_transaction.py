"""用真实 SQLite 写入错误校验整轮回滚。"""

from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError

from app.store import chat_store, session
from app.store.models import Conversation, Message
from scripts.gen_mock_data import generate

USER = "transaction-fixture"
QUESTION = "fixture rollback question"
REJECTED_FINAL = {"root_cause": "fixture rejected answer"}


class ChatTurnTransactionTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(session, "_engine", engine))
        self.enterContext(patch.object(session, "_SessionLocal", None))
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys = ON")
        generate()
        with engine.begin() as connection:
            connection.exec_driver_sql("""
                CREATE TRIGGER reject_fixture_answer
                BEFORE INSERT ON message
                WHEN NEW.role = 'assistant'
                     AND instr(NEW.content, 'fixture rejected answer') > 0
                BEGIN
                    SELECT CASE WHEN EXISTS (
                        SELECT 1 FROM message
                        WHERE conversation_id = NEW.conversation_id
                          AND role = 'user'
                          AND content = 'fixture rollback question'
                    ) THEN RAISE(ABORT, 'fixture assistant insert rejected after user insert')
                    ELSE RAISE(ABORT, 'fixture assistant reached before user insert')
                    END;
                END
            """)

    def reject_turn(self, cid):
        with self.assertRaisesRegex(
            IntegrityError, "fixture assistant insert rejected after user insert"
        ):
            chat_store.save_turn(cid, USER, QUESTION, REJECTED_FINAL, {"steps": 3})

    def test_existing_turn_rolls_back_messages_and_timestamp_then_can_retry(self):
        cid = chat_store.save_turn("", USER, "之前的问题", {"root_cause": "之前的回答"})
        old_timestamp = datetime(2025, 1, 1, 8)
        with session.session_scope() as db:
            db.get(Conversation, cid).updated_at = old_timestamp
        before = chat_store.load_messages(cid, user_id=USER)

        self.reject_turn(cid)
        self.assertEqual(chat_store.load_messages(cid, user_id=USER), before)
        with session.session_scope() as db:
            self.assertEqual(db.get(Conversation, cid).updated_at, old_timestamp)

        result = chat_store.save_turn(cid, USER, QUESTION, {"root_cause": "正常回答"}, {"steps": 3})
        self.assertEqual(result, cid)
        after = chat_store.load_messages(cid, user_id=USER)
        self.assertEqual(after[:2], before)
        self.assertEqual([item["role"] for item in after[2:]], ["user", "assistant"])
        self.assertEqual(after[2]["content"], QUESTION)
        self.assertIn("正常回答", after[3]["content"])
        self.assertEqual(after[3]["meta"], {"steps": 3})
        with session.session_scope() as db:
            self.assertGreater(db.get(Conversation, cid).updated_at, old_timestamp)

    def test_new_turn_leaves_no_conversation_or_message_on_failure(self):
        for cid in ("", "fixture-provided-id"):
            with self.subTest(conversation_id=cid):
                self.reject_turn(cid)
                self.assertEqual(chat_store.list_conversations(USER), [])
                with session.session_scope() as db:
                    self.assertEqual(db.scalars(select(Message)).all(), [])
