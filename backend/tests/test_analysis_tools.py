# -*- coding: utf-8 -*-
"""横向对比工具测试。

这三个工具的坑不在计算，在**结论边界**：
  - 排名要真的按窗口内极值排，不是拿最后一个点
  - 服务级指标要按服务分组，不能混成一张表
  - Region 数均衡时**必须**给出「均衡不等于没热点」的提示，
    否则模型会据此排除热点，得出相反结论

跑法：cd backend && python tests/test_analysis_tools.py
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

    print("cm_metric_rank")
    r = call(
        "cm_metric_rank",
        {
            "cluster": "demo-hot",
            "metric": "memstore_size_mb",
            "entity_type": "ROLE",
            "minutes": 120,
            "top_k": 3,
            "order": "desc",
        },
    )
    ck("查得到排名", "code" not in r, r.get("message"))
    rank = (r.get("data") or {}).get("ranking") or []
    ck(
        "按值降序",
        all(rank[i]["max"] >= rank[i + 1]["max"] for i in range(len(rank) - 1)),
        [x["max"] for x in rank],
    )
    ck("第一名是极值本身", rank and rank[0]["max"] >= max(x["max"] for x in rank), rank[:1])
    ck("evidence 带指标名", "memstore_size_mb" in r.get("evidence_id", ""), r.get("evidence_id"))

    asc = call(
        "cm_metric_rank",
        {
            "cluster": "demo-hot",
            "metric": "memstore_size_mb",
            "entity_type": "ROLE",
            "minutes": 120,
            "top_k": 3,
            "order": "asc",
        },
    )
    a = (asc.get("data") or {}).get("ranking") or []
    ck(
        "asc 是升序",
        all(a[i]["max"] <= a[i + 1]["max"] for i in range(len(a) - 1)),
        [x["max"] for x in a],
    )

    bad = call(
        "cm_metric_rank",
        {
            "cluster": "demo-hot",
            "metric": "no_such_metric",
            "entity_type": "ROLE",
            "minutes": 60,
            "top_k": 3,
            "order": "desc",
        },
    )
    ck(
        "不存在的指标给可用列表",
        bad.get("code") == "INVALID_INPUT" and "可用指标" in str(bad.get("message")),
        bad.get("message"),
    )

    print("cm_service_metrics")
    s = call("cm_service_metrics", {"cluster": "demo-hot", "minutes": 120})
    ck("查得到服务指标", "code" not in s, s.get("message"))
    services = (s.get("data") or {}).get("services") or {}
    ck("按服务分组", all(isinstance(v, dict) for v in services.values()), list(services)[:3])
    ck(
        "HDFS 有容量指标",
        any("dfs_capacity_used_pct" in m for m in services.values()),
        list(services)[:2],
    )

    print("hbase_region_balance")
    b = call("hbase_region_balance", {"cluster": "demo-hot", "minutes": 120, "top_k": 10})
    ck("查得到分布", "code" not in b, b.get("message"))
    data = b.get("data") or {}
    ck("给出均衡判定", isinstance(data.get("balanced"), bool), data.get("balanced"))
    ck("给出比值", isinstance(data.get("max_over_avg"), (int, float)), data.get("max_over_avg"))
    ck("必须提示『均衡不等于没热点』", "数据倾斜" in str(data.get("note", "")), data.get("note"))

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
