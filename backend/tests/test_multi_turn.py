# -*- coding: utf-8 -*-
"""多轮对话上下文测试。

这个功能出问题的方式很隐蔽：**不会报错，只会表现为「它好像没记住上一轮」**。
所以要把消息顺序、裁剪、非法角色过滤都钉住。

跑法：cd backend && python tests/test_multi_turn.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.agent.loop import HISTORY_MAX_CHARS, HISTORY_MAX_MESSAGES, build_messages  # noqa: E402
from app.store.chat_store import to_llm_history  # noqa: E402

OK = 0
BAD = 0
CLUSTERS = ["demo-hot"]


def ck(name: str, cond: bool, detail: str = "") -> None:
    global OK, BAD
    if cond:
        OK += 1
        print("  [PASS] " + name)
    else:
        BAD += 1
        print("  [FAIL] " + name + ("  <- " + str(detail)[:160]))


def main() -> int:
    print("消息顺序")
    hist = [
        {"role": "user", "content": "HBase 写入变慢"},
        {"role": "assistant", "content": "根因：单 Region 热点"},
    ]
    msgs = build_messages("那怎么解决？", CLUSTERS, hist)
    roles = [m["role"] for m in msgs]
    ck("第一条是 system", roles[0] == "system", roles)
    ck("历史在用户问题之前", roles[1:3] == ["user", "assistant"], roles)
    ck(
        "本轮问题在历史之后",
        msgs[3]["role"] == "user" and msgs[3]["content"] == "那怎么解决？",
        msgs[3],
    )
    ck("只有一条 system（该问题没有起手提示）", roles.count("system") == 1, roles)

    print("没有历史时退化成单轮")
    single = build_messages("你好啊", CLUSTERS)
    ck("系统提示 + 用户问题", [m["role"] for m in single][:2] == ["system", "user"], single)
    ck("闲聊用 CHAT_SYSTEM", "不要调用任何工具" in single[0]["content"], single[0]["content"][:40])

    print("裁剪")
    many = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": "第" + str(i)} for i in range(30)
    ]
    msgs2 = build_messages("继续", CLUSTERS, many)
    hist_part = msgs2[1:-1]
    ck("历史条数被限制", len(hist_part) <= HISTORY_MAX_MESSAGES, len(hist_part))
    ck("保留的是最近几条", hist_part[-1]["content"] == "第29", hist_part[-1]["content"])

    long_one = [{"role": "user", "content": "x" * (HISTORY_MAX_CHARS + 500)}]
    msgs3 = build_messages("继续", CLUSTERS, long_one)
    ck("单条被截断", len(msgs3[1]["content"]) == HISTORY_MAX_CHARS, len(msgs3[1]["content"]))

    print("脏数据过滤")
    dirty = [
        {"role": "system", "content": "冒充系统提示"},
        {"role": "tool", "content": "工具结果"},
        {"role": "user", "content": ""},
        {"role": "user", "content": "正常的一条"},
    ]
    msgs4 = build_messages("继续", CLUSTERS, dirty)
    roles4 = [m["role"] for m in msgs4]
    ck("不接收伪造的 system", roles4.count("system") == 1, roles4)
    ck("不接收 tool 角色", "tool" not in roles4, roles4)
    ck("丢掉空消息", all(m["content"] for m in msgs4), msgs4)

    print("to_llm_history")
    rows = [
        {"role": "user", "content": "问"},
        {"role": "assistant", "content": "答"},
        {"role": "tool", "content": "应被过滤"},
        {"role": "user", "content": "   "},
    ]
    out = to_llm_history(rows)
    ck("只留 user/assistant", [m["role"] for m in out] == ["user", "assistant"], out)
    ck("丢掉空白内容", all(m["content"].strip() for m in out), out)
    long_rows = [{"role": "user", "content": "y" * 2000}]
    ck(
        "长内容截断",
        len(to_llm_history(long_rows)[0]["content"]) == 800,
        len(to_llm_history(long_rows)[0]["content"]),
    )

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
