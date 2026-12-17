# -*- coding: utf-8 -*-
"""证据护栏的测试。

重点验证两件事：
  1. 编造的数字会被拦
  2. 时间戳、evidence_id 里的数字**不算**证据数字
     （不排除的话，「2026」「11」「13」这些随处都是，校验等于没做）

跑法：cd backend && python tests/test_guard.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.agent.guard import check, collect_numbers  # noqa: E402

OK = 0
BAD = 0


def ck(name: str, cond: bool, detail: str = "") -> None:
    global OK, BAD
    if cond:
        OK += 1
        print("  [PASS] " + name)
    else:
        BAD += 1
        print("  [FAIL] " + name + ("  <- " + str(detail)[:160]))


def main() -> int:
    # 实体名后缀可以被简写引用（REGIONSERVER-10 -> 10）
    suffix_trace = [
        {
            "tool": "cm_metric_rank",
            "result": {
                "summary": "ok",
                "data": {
                    "ranking": [
                        {"entity": "hbase-REGIONSERVER-10", "max": 503.8},
                        {"entity": "hbase-REGIONSERVER-9", "max": 493.3},
                    ]
                },
            },
        }
    ]
    suffix_nums = collect_numbers(suffix_trace)
    ck("实体名后缀被登记", "10" in suffix_nums and "9" in suffix_nums, sorted(suffix_nums))
    ck("没出现过的后缀不放行", "13" not in suffix_nums, sorted(suffix_nums))

    trace = [
        {
            "tool": "fixture",
            "result": {
                "summary": "峰值 1832，当前 1832",
                "evidence_id": "metric:demo-hot:RS-12:rpc_queue_len:2026-11-13T22:50~2026-11-13T23:50",
                "data": {"points": [{"ts": "2026-11-13T22:50", "value": 1832.0}], "peak": 1832},
            },
        }
    ]

    print("数字收集")
    nums = collect_numbers(trace)
    ck("收到真实指标值", "1832" in nums, nums)
    ck("时间戳不算证据数字", "2026" not in nums and "22" not in nums and "50" not in nums, nums)
    ck("evidence_id 里的标签不算", "12" not in nums, nums)

    print("判定")
    # 结论里的数字必须都在工具返回里出现过：1832 在，标识符里的 12 不该被当成数字
    good = {
        "evidence": ["metric:demo-hot:RS-12:rpc_queue_len:2026-11-13T22:50~2026-11-13T23:50"],
        "root_cause": "RS-12 的 rpc_queue_len 峰值 1832",
        "reasoning": "队列峰值 1832，当前 1832",
    }
    ck("真实数字通过", check(good, trace) == [], check(good, trace))

    bad = {
        "evidence": ["metric:demo-hot:RS-12:rpc_queue_len:2026-11-13T22:50~2026-11-13T23:50"],
        "root_cause": "RS-12 的 rpc_queue_len 峰值 9999",
        "reasoning": "队列涨到 9999",
    }
    probs = check(bad, trace)
    ck("编造数字被拦", any("9999" in p for p in probs), probs)

    print("时间戳不能算编造")
    # 模型在结论里引用时间窗口是**好事**，不能因为 15:09 里的 09 不在工具数据里就驳回
    with_ts = {
        "evidence": good["evidence"],
        "root_cause": "2026-11-14T15:09 时 rpc_queue_len 峰值 1832",
        "reasoning": "从 14:05 开始上涨，15:09 达到峰值",
    }
    probs_ts = check(with_ts, trace)
    ck("引用时间窗口不被驳回", probs_ts == [], probs_ts)

    print("证据 id 不算数字")
    ev_trace = [
        {
            "tool": "kb_search",
            "result": {
                "summary": "ok",
                "evidence_id": "kb:impala-admission:16",
                "evidence_ids": ["kb:impala-admission:16"],
                "data": {"hits": [{"evidence_id": "kb:impala-admission:16"}]},
            },
        }
    ]
    ev_final = {
        "evidence": ["kb:impala-admission:16"],
        "root_cause": "参考 kb:impala-admission:16 的建议",
        "reasoning": "（见 kb:impala-admission:16）调大 mem_limit",
    }
    ck("证据 id 里的数字不被当成断言", check(ev_final, ev_trace) == [], check(ev_final, ev_trace))

    print("近似值容差")
    approx_trace = [
        {
            "tool": "cm_metric_rank",
            "result": {
                "summary": "ok",
                "evidence_id": "rank:demo-hot:write_requests_rate:2026-11-14T14:00",
                "data": {"ranking": [{"entity": "rs-11", "max": 6411.7}]},
            },
        }
    ]
    approx_ok = {
        "evidence": ["rank:demo-hot:write_requests_rate:2026-11-14T14:00"],
        "root_cause": "其他节点约 6300",
        "reasoning": "差距明显",
    }
    ck("取整后的近似值放行", check(approx_ok, approx_trace) == [], check(approx_ok, approx_trace))
    far_off = {
        "evidence": ["rank:demo-hot:write_requests_rate:2026-11-14T14:00"],
        "root_cause": "其他节点约 9999",
        "reasoning": "差距明显",
    }
    ck("离谱的数字仍被拦", check(far_off, approx_trace) != [], check(far_off, approx_trace))

    fake_ev = {"evidence": ["metric:demo-hot:NOT-A-REAL-ID"], "root_cause": "x", "reasoning": "y"}
    ck("编造 evidence_id 被拦", any("evidence_id" in p for p in check(fake_ev, trace)))

    ck("空证据被拦", check({"evidence": []}, trace) != [])

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
