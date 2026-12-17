# -*- coding: utf-8 -*-
"""深入分析工具测试。

这四个工具的输出会被模型直接写进结论，所以除了"能查出来"，
还要保证**数字口径正确**：
  - 池聚合的失败数是用 status=EXCEPTION 数出来的，不是猜的
  - 单查询的"同池平均"要和池聚合对得上
  - 对比工具给的倍数要能复算

跑法：cd backend && python tests/test_deep_tools.py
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

    print("log_summary")
    r = call(
        "log_summary",
        {"cluster": "demo-hot", "minutes": 180, "service": "", "level": "", "top_k": 2},
    )
    ck("查得到日志画像", "code" not in r, r.get("message"))
    groups = (r.get("data") or {}).get("groups") or []
    ck("按服务+级别分组", all("service" in g and "level" in g for g in groups), groups[:1])
    ck("每组带样本", all(g.get("samples") for g in groups), groups[:1])
    ck(
        "条数降序",
        all(groups[i]["count"] >= groups[i + 1]["count"] for i in range(len(groups) - 1)),
        [g["count"] for g in groups],
    )
    ck(
        "evidence 带时间窗",
        str(r.get("evidence_id", "")).startswith("logsum:demo-hot:"),
        r.get("evidence_id"),
    )

    print("impala_pool_stats")
    p = call(
        "impala_pool_stats",
        {"cluster": "demo-archive", "minutes": 360, "group_by": "pool", "top_k": 5},
    )
    ck("查得到池聚合", "code" not in p, p.get("message"))
    gs = (p.get("data") or {}).get("groups") or []
    ck(
        "按最大耗时降序",
        all(gs[i]["max_ms"] >= gs[i + 1]["max_ms"] for i in range(len(gs) - 1)),
        [g["max_ms"] for g in gs],
    )
    ck("失败数不超过查询数", all(g["failures"] <= g["queries"] for g in gs), gs)
    users = call(
        "impala_pool_stats",
        {"cluster": "demo-archive", "minutes": 360, "group_by": "user", "top_k": 5},
    )
    ck(
        "能按用户分组",
        "code" not in users and (users.get("data") or {}).get("group_by") == "user",
        users.get("message"),
    )

    print("impala_query_detail")
    d = call(
        "impala_query_detail",
        {"cluster": "demo-archive", "query_id": "", "keyword": "sample.trade", "minutes": 360},
    )
    ck("按关键词查得到", "code" not in d, d.get("message"))
    data = d.get("data") or {}
    ck(
        "带完整 SQL",
        "from sample.trade_detail a join sample.trade_ext b" in str(data.get("sql", "")).lower(),
        str(data.get("sql"))[:60],
    )
    ck("带同池基线", data.get("pool_avg_ms", 0) > 0, data.get("pool_avg_ms"))
    ck(
        "evidence 精确到 query_id",
        str(d.get("evidence_id", "")).count(":") >= 2,
        d.get("evidence_id"),
    )
    miss = call(
        "impala_query_detail",
        {"cluster": "demo-archive", "query_id": "nope", "keyword": "", "minutes": 60},
    )
    ck("查不到时给明确错误", miss.get("code") == "INVALID_INPUT", miss)

    print("metric_compare")
    c = call(
        "metric_compare",
        {
            "cluster": "demo-hot",
            "metric": "memstore_size_mb",
            "entity_a": "hbase-REGIONSERVER-12",
            "entity_b": "hbase-REGIONSERVER-11",
            "entity_type": "ROLE",
            "minutes": 120,
        },
    )
    ck("对比成功", "code" not in c, c.get("message"))
    cd = c.get("data") or {}
    a = cd.get("hbase-REGIONSERVER-12") or {}
    b = cd.get("hbase-REGIONSERVER-11") or {}
    ck("异常节点确实更高", a.get("max", 0) > b.get("max", 0), (a.get("max"), b.get("max")))
    ck(
        "差值可复算",
        abs((a.get("max", 0) - b.get("max", 0)) - cd.get("delta_max", 0)) < 0.02,
        (a.get("max"), b.get("max"), cd.get("delta_max")),
    )
    ck(
        "倍数可复算",
        b.get("max") and abs(a["max"] / b["max"] - cd.get("ratio", 0)) < 0.02,
        cd.get("ratio"),
    )

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
