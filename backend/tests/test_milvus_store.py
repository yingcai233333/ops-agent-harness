# -*- coding: utf-8 -*-
"""MilvusStore 的契约测试（需要 Milvus 在跑）。

重点验证三件事，都是实际踩过的：
  1. 检索回来的 chunk_id 不能是 None
     —— 曾经写成 row.get("id")，而 Milvus 按字段名返回 chunk_id，
        拿到 None 后 evidence_id 变成 kb:None，证据护栏直接拒。
  2. flush 之后要能立刻查到（含预加载）
  3. reset 是幂等的：重复执行不会把集合搞坏

前置：OPS_MILVUS_URI 指向演示实例，测试使用独立的随机集合。
跑法：cd backend && python tests/test_milvus_store.py
"""

from __future__ import annotations

import os
import sys
from uuid import uuid4

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402

from app.rag.store import MilvusStore  # noqa: E402
from app.rag.types import Chunk  # noqa: E402

URI = os.environ.get("OPS_MILVUS_URI", "http://127.0.0.1:19530")
COLL = "kb_test_" + uuid4().hex
OK = 0
BAD = 0


def ck(name: str, cond: bool, detail: str = "") -> None:
    global OK, BAD
    if cond:
        OK += 1
        print("  [PASS] " + name)
    else:
        BAD += 1
        print("  [FAIL] " + name + ("  <- " + str(detail)[:200]))


def vec(seed: float) -> np.ndarray:
    return np.full(1024, seed, dtype="float32")


def main() -> int:
    try:
        store = MilvusStore(URI, collection=COLL)
    except Exception as exc:  # noqa: BLE001
        print("Milvus 不可用：" + type(exc).__name__)
        return 1

    print("写入与检索")
    store.reset()
    ck("reset 后为空", store.count() == 0, store.count())

    chunks = [
        Chunk(
            chunk_id="t:0",
            doc_id="t",
            seq=0,
            heading_path="A/一",
            text="RegionTooBusy 是 Region 写入过快",
            source="s",
            title="T",
        ),
        Chunk(
            chunk_id="t:1",
            doc_id="t",
            seq=1,
            heading_path="A/二",
            text="memstore 达到上限时触发 flush",
            source="s",
            title="T",
        ),
        Chunk(
            chunk_id="t:2",
            doc_id="t",
            seq=2,
            heading_path="B/一",
            text="Impala 的 spill 会写磁盘",
            source="s",
            title="T",
        ),
    ]
    vectors = np.stack([vec(0.10), vec(0.11), vec(0.9)])
    store.add(chunks, vectors)
    store.flush()
    ck("写入 3 条", store.count() == 3, store.count())

    hits = store.search(vec(0.10), 2)
    ck("检索返回结果", len(hits) == 2, len(hits))
    ck("chunk_id 不为空", all(h.chunk_id for h in hits), [h.chunk_id for h in hits])
    ck("chunk_id 与写入一致", hits[0].chunk_id in {"t:0", "t:1"}, hits[0].chunk_id)
    ck(
        "正文能取回",
        "memstore" in hits[0].text or "RegionTooBusy" in hits[0].text,
        hits[0].text[:60],
    )
    ck("heading_path 能取回", bool(hits[0].heading_path), hits[0].heading_path)
    ck("相似度在合理区间", -1.01 <= hits[0].score <= 1.01, hits[0].score)

    print("幂等性")
    store.reset()
    ck("重复 reset 后为空", store.count() == 0, store.count())
    store.add(chunks[:1], np.stack([vec(0.2)]))
    store.flush()
    ck("reset 后还能正常写", store.count() == 1, store.count())

    store.reset()
    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
