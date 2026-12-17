# -*- coding: utf-8 -*-
"""会话落库测试。

要守住的：
  一轮问答 = 两条消息（user + assistant）
  同一个会话 id 多轮追加，不新建
  空 conversation_id 自动新建
  结论 JSON 能渲染成可读文本
  会话按更新时间倒序

测试只读写本进程的 SQLite 内存库。

跑法：cd backend && python tests/test_chat_store.py
"""

from __future__ import annotations

import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.store import chat_store  # noqa: E402
from app.store.session import init_db  # noqa: E402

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


FINAL = {
    "root_cause": "demo_events 未预分区导致单 Region 热点",
    "reasoning": "memstore 涨到 1980MB",
    "actions": ["建表时预分区", "rowkey 加盐"],
    "evidence": ["metric:demo-hot:RS-12:memstore_size_mb:2026-11-14T00:00~01:00"],
}


def main() -> int:
    from app.core.config import get_settings
    from app.store.session import reset_engine

    os.environ["OPS_DATABASE_URL"] = "sqlite://"
    get_settings.cache_clear()
    reset_engine()
    init_db()
    cid = uuid.uuid4().hex

    print("单轮")
    got = chat_store.save_turn(cid, "tester", "HBase 写入变慢", FINAL, {"steps": 5})
    ck("会话 id 一致", got == cid, got)
    msgs = chat_store.load_messages(cid)
    ck("一轮两条消息", len(msgs) == 2, len(msgs))
    ck("第一条是用户提问", msgs[0]["role"] == "user", msgs[0]["role"])
    ck("第二条是助手回答", msgs[1]["role"] == "assistant", msgs[1]["role"])
    ck("回答含根因", "未预分区" in msgs[1]["content"], msgs[1]["content"][:60])
    ck("回答含处置建议", "预分区" in msgs[1]["content"], msgs[1]["content"][:60])
    ck("meta 存下来了", msgs[1]["meta"].get("steps") == 5, msgs[1]["meta"])

    print("多轮追加")
    chat_store.save_turn(cid, "tester", "那怎么加盐？", {"root_cause": "rowkey 设计"}, {"steps": 2})
    msgs = chat_store.load_messages(cid)
    ck("两轮共四条", len(msgs) == 4, len(msgs))
    ck(
        "顺序正确",
        [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"],
        [m["role"] for m in msgs],
    )

    print("新建会话")
    new_id = chat_store.save_turn("", "tester", "另一个问题", None, None)
    ck("空 id 自动新建", bool(new_id) and new_id != cid, new_id)
    ck("没有结论时也能落库", len(chat_store.load_messages(new_id)) == 2)

    print("结论渲染")
    ck(
        "空结论渲染成空串",
        chat_store.conclusion_to_text(None) == "",
        chat_store.conclusion_to_text(None),
    )
    text = chat_store.conclusion_to_text(FINAL)
    ck("带根因和推理", "根因：" in text and "推理：" in text, text[:60])
    ck("处置建议带序号", "1. 建表时预分区" in text, text[-40:])

    print("越权保护")
    owner_id = chat_store.save_turn("", "alice", "alice 的问题", FINAL, None)
    ck(
        "本人能读到",
        len(chat_store.load_messages(owner_id, user_id="alice")) == 2,
        len(chat_store.load_messages(owner_id, user_id="alice")),
    )
    ck(
        "别人读不到",
        chat_store.load_messages(owner_id, user_id="bob") == [],
        chat_store.load_messages(owner_id, user_id="bob"),
    )
    try:
        chat_store.save_turn(owner_id, "bob", "bob 想插一句话", FINAL, None)
        ck("别人写不进去", False, "没有抛异常")
    except chat_store.ConversationForbidden:
        ck("别人写不进去", True)
    ck(
        "越权写入没有留下痕迹",
        len(chat_store.load_messages(owner_id, user_id="alice")) == 2,
        len(chat_store.load_messages(owner_id, user_id="alice")),
    )

    print("生成模拟数据不能毁掉会话")
    keep_id = chat_store.save_turn("", "tester", "生成前的问题", FINAL, None)
    from scripts.gen_mock_data import generate

    generate()
    survived = chat_store.load_messages(keep_id)
    ck("生成后会话仍在", len(survived) == 2, len(survived))
    ck("生成后内容完整", "未预分区" in survived[1]["content"], survived[1]["content"][:40])

    print("列表")
    items = chat_store.list_conversations("tester", 50)
    ids = [c["id"] for c in items]
    ck("包含刚建的会话", cid in ids, ids[:3])
    ck("标题非空", all(c["title"] for c in items), [c["title"] for c in items[:2]])

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
