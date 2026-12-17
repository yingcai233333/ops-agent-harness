"""同一执行循环切换到构建任务，不使用集群工具或 CDP 结论规则。"""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from app.agent import cdp, loop
from app.core.config import Settings
from app.tools import registry
from scripts.replay_build import CASES, BuildGateway, BuildPolicy, replay


class BuildReplayTests(IsolatedAsyncioTestCase):
    async def test_all_build_cases_are_independent_of_cdp(self):
        before = registry.names()
        with (
            patch.object(cdp, "prepare", side_effect=AssertionError("不应进入 CDP 诊断")),
            patch.object(registry, "dispatch", side_effect=AssertionError("不应借用全局工具")),
            patch.object(cdp.guard, "check", side_effect=AssertionError("不应调用指标检查")),
        ):
            results = {}
            for case in CASES:
                with self.subTest(case=case):
                    row = await replay(case)
                    results[case] = row
                    self.assertTrue(row["passed"], row)
        self.assertEqual(registry.names(), before)
        self.assertEqual(results["unknown_tool"]["decisions"], ["succeeded", "rejected"])
        self.assertEqual(results["other_build"]["decisions"], ["succeeded", "failed"])
        self.assertLess(results["compact"]["request_bytes"][1], results["ok"]["request_bytes"][1])
        self.assertEqual(results["rewrite"]["reads"], results["ok"]["reads"])

    async def test_shared_plan_does_not_share_round_state(self):
        policy = BuildPolicy()
        plan = policy.plan()
        settings = Settings(
            _env_file=None,
            llm_model="test",
            llm_context_tokens=0,
            llm_json_with_tools=False,
            llm_single_system_message=True,
            llm_request_max_bytes=16384,
        )
        with patch.object(loop, "_ensure_tracing"):
            good, bad = await asyncio.gather(
                loop.run_plan(plan, settings=settings, gateway=BuildGateway("ok")),
                loop.run_plan(
                    plan, settings=settings, gateway=BuildGateway("bad_reference"), max_reject=0
                ),
            )
        self.assertEqual(len(plan.messages), 2)
        self.assertTrue(good.ok)
        self.assertIsNone(good.last_rejected)
        self.assertEqual(bad.reason, "rejected")
        self.assertIsNone(bad.final)
        self.assertEqual(len(good.trace), 2)
        self.assertEqual(len(bad.trace), 2)
        self.assertEqual(policy.reads, 4)
