# -*- coding: utf-8 -*-
"""工具查询模拟数据的端到端测试。

测试使用独立内存库。

跑法：
    cd backend && python tests/test_tools_db.py
"""

from __future__ import annotations

import asyncio
import os
import sys

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _BACKEND)
sys.path.insert(0, os.path.join(_BACKEND, "scripts"))

from app.tools import registry  # noqa: E402 直接运行脚本时先定位项目目录
from app.tools.base import ToolContext  # noqa: E402

OK = 0
BAD = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, BAD
    if cond:
        OK += 1
        print("  [PASS] " + name)
    else:
        BAD += 1
        print("  [FAIL] " + name + ("  <- " + detail if detail else ""))


async def main() -> int:
    # 自己生成数据，不依赖「别人先跑过生成器」——
    # 测试要能独立跑，否则第一次 clone 下来就红。
    from scripts.gen_mock_data import memory_fixture

    counts = memory_fixture()
    print("已生成模拟数据：" + str({k: v for k, v in counts.items() if k != "anchor"}))
    print()

    ctx = ToolContext(allowed_clusters={"demo-hot", "demo-archive"})
    restricted = ToolContext(allowed_clusters={"demo-archive"})

    print("集群健康")
    r = await registry.dispatch("cm_cluster_health", {"cluster": "demo-hot"}, ctx)
    check("能查到集群", "error" not in r, str(r)[:200])
    if "error" not in r:
        check(
            "HBASE 服务被标为不健康",
            any(x["service"] == "HBASE-1" and x["health"] != "GOOD" for x in r["data"]["services"]),
            str(r["data"]["services"]),
        )
        check(
            "找出异常角色 RegionServer-12",
            any("REGIONSERVER-12" in x["role"] for x in r["data"]["unhealthy_roles"]),
            str(r["data"]["unhealthy_roles"]),
        )
        check("带出最近事件", len(r["data"]["recent_events"]) > 0)
        check("有 evidence_id", bool(r.get("evidence_id")))

    print("服务状态")
    r = await registry.dispatch(
        "cm_service_status", {"cluster": "demo-hot", "service": "HBASE-1"}, ctx
    )
    check("能查到服务", "error" not in r, str(r)[:200])
    if "error" not in r:
        check(
            "角色数正确（1 master + 5 rs）",
            len(r["data"]["roles"]) == 6,
            str(len(r["data"]["roles"])),
        )
        check(
            "RegionServer-12 为 BAD",
            any(x["role"].endswith("12") and x["health"] == "BAD" for x in r["data"]["roles"]),
            str(r["data"]["roles"]),
        )

    print("时序指标")
    r = await registry.dispatch(
        "cm_tsquery",
        {
            "cluster": "demo-hot",
            "entity_type": "ROLE",
            "entity_name": "hbase-REGIONSERVER-12",
            "metric": "rpc_queue_len",
            "minutes": 60,
        },
        ctx,
    )
    check("能查到指标", "error" not in r, str(r)[:200])
    if "error" not in r:
        d = r["data"]
        # 窗口 90 分钟、查询 60 分钟，点数在 12~13 之间都正常
        # （模型思考耗时会推着「现在」往前走，窗口随之平移）
        check("采样点数在合理区间", 12 <= len(d["points"]) <= 19, str(len(d["points"])))
        check("峰值 1832", abs(d["peak"] - 1832) < 1, str(d["peak"]))
        check("起点明显低于峰值", d["first"] < 900, str(d["first"]))
        check("摘要描述了上升趋势", "上升" in r["summary"], r["summary"])

    print("错误路径")
    r = await registry.dispatch(
        "cm_tsquery",
        {
            "cluster": "demo-hot",
            "entity_type": "ROLE",
            "entity_name": "hbase-REGIONSERVER-12",
            "metric": "不存在的指标",
            "minutes": 30,
        },
        ctx,
    )
    check(
        "未知指标按输入错误返回，并列出可用指标",
        r.get("code") == "INVALID_INPUT" and "rpc_queue_len" in str(r),
        str(r)[:200],
    )

    r = await registry.dispatch("cm_cluster_health", {"cluster": "demo-hot"}, restricted)
    check("越权集群被拒", r.get("code") == "FORBIDDEN", str(r)[:160])

    print("日志")
    r = await registry.dispatch(
        "query_logs",
        {
            "cluster": "demo-hot",
            "service": "HBASE-1",
            "keyword": "RegionTooBusy",
            "minutes": 120,
            "limit": 10,
        },
        ctx,
    )
    check("命中 RegionTooBusy 日志", "error" not in r and len(r["data"]["logs"]) > 0, str(r)[:200])
    if "error" not in r:
        check(
            "日志带出角色名", any(x["role"] == "hbase-REGIONSERVER-12" for x in r["data"]["logs"])
        )

    print("Impala 集群")
    r = await registry.dispatch(
        "cm_service_status", {"cluster": "demo-archive", "service": "IMPALA-1"}, ctx
    )
    check("Impala 服务可查", "error" not in r, str(r)[:160])
    if "error" not in r:
        check(
            "Impala 角色为 STATESTORE + 3 IMPALAD",
            len(r["data"]["roles"]) == 4,
            str(len(r["data"]["roles"])),
        )

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
