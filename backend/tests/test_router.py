# -*- coding: utf-8 -*-
"""意图路由测试。

路由判错一次，整轮就废了，而且很难从结果上看出来：
  - 把故障题判成知识题 -> 只查文档，答「无法确定」
  - 把知识题判成故障题 -> 白跑一堆集群工具
  - 把「你好 + 正事」判成闲聊 -> 直接聊过去，不查数据

这三类都真实发生过，所以固定下来。

跑法：cd backend && python tests/test_router.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.agent.router import classify, hint  # noqa: E402

OK = 0
BAD = 0


def ckb(name: str, cond: bool) -> None:
    """布尔断言。和 ck 分开，免得把 True 当成分类结果去比较。"""
    global OK, BAD
    if cond:
        OK += 1
        print("  [PASS] " + name)
    else:
        BAD += 1
        print("  [FAIL] " + name)


def ck(name: str, got: str, want: str) -> None:
    global OK, BAD
    if got == want:
        OK += 1
        print("  [PASS] " + name)
    else:
        BAD += 1
        print("  [FAIL] " + name + "：期望 " + want + "，实际 " + got)


def main() -> int:
    print("闲聊")
    ck("你好啊", classify("你好啊"), "chat")
    ck("谢谢", classify("谢谢"), "chat")
    ck("你能做什么", classify("你能做什么？"), "chat")
    ck("在吗", classify("在吗"), "chat")

    print("故障（不能被问候语带偏）")
    ck("问候 + 正事", classify("你好，demo-hot 的 HBase 怎么了？"), "fault")
    ck("写入变慢", classify("demo-hot 的 HBase 写入变慢"), "fault")
    ck("什么时候变慢", classify("demo-hot 的 HBase 写入是什么时候开始变慢的？"), "fault")
    ck("有没有事件", classify("demo-hot 最近有没有配置变更或者健康恶化的事件？"), "fault")
    ck("哪个角色不健康", classify("HBASE-1 服务下哪个角色不健康？"), "fault")

    print("知识")
    ck("HA 原理", classify("HDFS 的 HA 和 QJM 是怎么工作的？"), "knowledge")
    ck("预分区设计", classify("HBase 建表时预分区怎么设计"), "knowledge")
    ck("处置方案", classify("RegionTooBusy 报错官方推荐怎么处理"), "knowledge")

    print("无关")
    ck("写诗", classify("帮我写一首春天的诗"), "unknown")

    print("提示词")
    ckb("闲聊提示明确禁工具", "不要调用任何工具" in hint("你好啊"))
    ckb("单项查询直接用对应工具", "单项查询直接用对应工具" in hint("HBase 写入变慢"))
    ckb("知识题提示先查库", "kb_search" in hint("预分区怎么设计"))
    ckb("无关问题不给提示", hint("帮我写一首诗") == "")

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
