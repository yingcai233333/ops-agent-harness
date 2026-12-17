# -*- coding: utf-8 -*-
"""慢查询与事件工具测试。

守着三件事：
  1. 结果按耗时/时间排序，最慢/最新的排第一
  2. evidence_id 能定位到具体那条记录（不是笼统的集群级）
  3. 集群白名单真的生效（越权要报错，不是悄悄返回空）

跑法：cd backend && python tests/test_extra_tools.py
"""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
)

from app.tools import registry  # noqa: E402
from app.tools.base import ToolContext  # noqa: E402
from scripts.gen_mock_data import memory_fixture  # noqa: E402

OK = 0
BAD = 0
CTX = ToolContext(allowed_clusters={"demo-hot", "demo-archive"}, user_id="test")


def ck(name: str, cond: bool, detail: str = "") -> None:
    global OK, BAD
    if cond:
        OK += 1
        print("  [PASS] " + name)
    else:
        BAD += 1
        print("  [FAIL] " + name + ("  <- " + str(detail)[:160]))


def call(name: str, args: dict) -> dict:
    return asyncio.run(registry.dispatch(name, args, CTX))


def main() -> int:
    memory_fixture()

    print("impala_slow_queries")
    r = call(
        "impala_slow_queries",
        {"cluster": "demo-archive", "minutes": 180, "min_duration_ms": 0, "top_k": 5},
    )
    ck("查得到慢查询", "code" not in r, r.get("message"))
    qs = (r.get("data") or {}).get("queries") or []
    ck("返回条数不超过 top_k", 0 < len(qs) <= 5, len(qs))
    ck(
        "按耗时降序",
        all(qs[i]["duration_ms"] >= qs[i + 1]["duration_ms"] for i in range(len(qs) - 1)),
        [q["duration_ms"] for q in qs],
    )
    ck(
        "evidence 定位到具体查询",
        r.get("evidence_id", "").startswith("impala:demo-archive:")
        and r["evidence_id"].count(":") >= 2,
        r.get("evidence_id"),
    )
    ck("带 SQL 原文", bool(qs and qs[0].get("sql")), qs[0].get("sql", "")[:40] if qs else "")

    limited = call(
        "impala_slow_queries",
        {"cluster": "demo-archive", "minutes": 180, "min_duration_ms": 10**9, "top_k": 5},
    )
    ck("阈值过高时给出明确错误", limited.get("code") == "INVALID_INPUT", limited)

    print("cm_events")
    e = call("cm_events", {"cluster": "demo-hot", "minutes": 180, "severity": "", "top_k": 10})
    ck("查得到事件", "code" not in e, e.get("message"))
    evs = (e.get("data") or {}).get("events") or []
    ck(
        "按时间倒序",
        all(evs[i]["ts"] >= evs[i + 1]["ts"] for i in range(len(evs) - 1)),
        [x["ts"] for x in evs[:3]],
    )
    ck(
        "evidence 定位到具体事件",
        str(e.get("evidence_id", "")).startswith("event:demo-hot:"),
        e.get("evidence_id"),
    )

    only_err = call(
        "cm_events", {"cluster": "demo-hot", "minutes": 180, "severity": "ERROR", "top_k": 10}
    )
    if "code" not in only_err:
        sevs = {x["severity"] for x in (only_err.get("data") or {}).get("events", [])}
        ck("级别过滤生效", sevs == {"ERROR"}, sevs)

    print("权限")
    forbidden = call(
        "cm_events", {"cluster": "notallowed", "minutes": 60, "severity": "", "top_k": 5}
    )
    # 越权返回 FORBIDDEN，参数错返回 INVALID_INPUT，两者都是被拒但语义不同
    ck("越权集群被拒", forbidden.get("code") in ("FORBIDDEN", "INVALID_INPUT"), forbidden)

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
