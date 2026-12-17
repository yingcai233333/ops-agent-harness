"""针对护栏、SSRF 解析、评测判据与数据库连接池配置的同步回归测试。"""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.agent import guard  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.eval.runner import Outcome, judge, summarize  # noqa: E402
from app.eval.scenarios import Scenario  # noqa: E402
from app.store import session  # noqa: E402
from app.tools import web_tools  # noqa: E402


class GuardHardeningTests(unittest.TestCase):
    def test_rejects_fabricated_number_in_actions_and_allows_kb_number(self):
        trace = [
            {
                "tool": "kb_search",
                "result": {
                    "summary": "命中 1 段文档",
                    "evidence_id": "kb:hbase-guide:1",
                    "evidence_ids": ["kb:hbase-guide:1"],
                    "data": {"hits": [{"text": "建议 memstore 上限设为 256 MB"}]},
                },
            }
        ]
        bad = {
            "root_cause": "memstore 触发阻塞",
            "reasoning": "参考知识库处置方案",
            "actions": ["把 memstore 调到 4096 MB"],
            "evidence": ["kb:hbase-guide:1"],
        }
        problems = guard.check(bad, trace)
        self.assertTrue(any("4096" in p for p in problems), problems)

        good = dict(bad, actions=["按知识库建议将 memstore 上限调整到 256 MB"])
        self.assertEqual(guard.check(good, trace), [])

    def test_decimals_versions_ips_and_summary_timestamps_are_handled_cleanly(self):
        trace = [
            {
                "tool": "log_summary",
                "result": {
                    "summary": "2026-11-17T15:09 发现版本 2.4.0 在 192.0.2.11 命中比率 0.95",
                    "evidence_id": "logsum:demo-hot:1",
                    "data": {
                        "window_start": "2026-11-17T14:50:00+08:00",
                        "latest_sample_at": "2026-11-17T15:08:00+08:00",
                        "ratio": 0.95,
                        "entity": "hbase-REGIONSERVER-10",
                    },
                },
            }
        ]
        nums = guard.collect_numbers(trace)
        self.assertIn("0.95", nums)
        self.assertIn("10", nums)
        for leaked in ("2026", "11", "17", "15", "09", "2.4", "20", "95"):
            self.assertNotIn(leaked, nums, nums)

        fabricated_scale = {
            "root_cause": "错误率达到 95%",
            "reasoning": "版本 2.4.0 节点 192.0.2.11 上观测到异常",
            "evidence": ["logsum:demo-hot:1"],
        }
        problems = guard.check(fabricated_scale, trace)
        self.assertTrue(any("95" in p for p in problems), problems)

        valid = {
            "root_cause": "命中比率 0.95",
            "reasoning": "版本 2.4.0 节点 192.0.2.11 上观测到 10 号实例异常",
            "evidence": ["logsum:demo-hot:1"],
        }
        self.assertEqual(guard.check(valid, trace), [])


class WebSafetyHardeningTests(unittest.TestCase):
    def test_rejects_unspecified_ipv6_scope_and_mixed_dns_records(self):
        self.assertTrue(web_tools._is_private_host("0.0.0.0"))
        self.assertTrue(web_tools._is_private_host("::"))
        self.assertTrue(web_tools._is_private_host("fe80::1%12"))

        mixed = [
            (2, 1, 6, "", ("93.184.216.34", 0)),
            (2, 1, 6, "", ("127.0.0.1", 0)),
        ]
        with patch.object(web_tools.socket, "getaddrinfo", return_value=mixed):
            self.assertEqual(web_tools._resolve_public_ips("rebind.example"), [])
            self.assertTrue(web_tools._is_private_host("rebind.example"))

    def test_prefers_ipv4_when_both_public_ipv6_and_ipv4_exist(self):
        dual = [
            (23, 1, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", 0, 0, 0)),
            (2, 1, 6, "", ("93.184.216.34", 0)),
        ]
        with patch.object(web_tools.socket, "getaddrinfo", return_value=dual):
            ips = web_tools._resolve_public_ips("dual.example")
        self.assertEqual(ips[0], "93.184.216.34")
        self.assertEqual(len(ips), 2)


class EvalHardeningTests(unittest.TestCase):
    def test_checks_all_keywords_forbidden_keywords_and_attribution_summary(self):
        sc = Scenario(
            id="strict-case",
            category="hbase",
            question="检查 HDFS",
            must_call=["cm_service_metrics"],
            expect_keywords=["容量", "缺块"],
            expect_all_keywords=["HDFS"],
            forbid_keywords=["编造词"],
            expect_evidence=["svcmetric:"],
        )
        out = Outcome(
            sc.id, sc.category, sc.question, tools_called=["cm_service_metrics", "kb_search"]
        )
        trace = [
            {"step": 1, "tool": "cm_service_metrics", "result": {"evidence_id": "svcmetric:1"}},
            {"step": 1, "tool": "kb_search", "result": {"evidence_id": "kb:doc:1"}},
        ]
        missing_all = {"root_cause": "容量使用率 80%", "evidence": ["svcmetric:1"]}
        res1 = judge(sc, out, missing_all, ["svcmetric:1"], trace)
        self.assertFalse(res1.ok)
        self.assertTrue(any("必含关键词" in m for m in res1.failed_checks))

        out2 = Outcome(
            sc.id, sc.category, sc.question, tools_called=["cm_service_metrics", "kb_search"]
        )
        ok_but_unattributed = {"root_cause": "HDFS 容量使用率 80%", "evidence": ["svcmetric:1"]}
        res2 = judge(sc, out2, ok_but_unattributed, ["svcmetric:1"], trace)
        self.assertTrue(res2.ok)
        self.assertEqual(len(res2.attribution_warnings), 1)
        summary = summarize([res1, res2])
        self.assertEqual(summary["passed"], 1)
        self.assertEqual(summary["strict_passed"], 0)


class SessionPoolConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(session, "_engine", None))
        self.enterContext(patch.object(session, "_SessionLocal", None))

    def test_file_sqlite_sets_check_same_thread_false(self):
        settings = Settings(
            _env_file=None,
            database_url="sqlite:///fixture-pool.db",
            db_pool_size=2,
            db_pool_timeout=1.5,
        )
        with patch.object(session, "get_settings", return_value=settings):
            with patch.object(session, "create_engine") as factory:
                session.get_engine()
        self.assertEqual(
            factory.call_args.kwargs,
            {
                "future": True,
                "pool_size": 2,
                "max_overflow": 0,
                "pool_timeout": 1.5,
                "connect_args": {"check_same_thread": False},
            },
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
