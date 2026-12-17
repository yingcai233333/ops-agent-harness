# -*- coding: utf-8 -*-
"""建向量索引，并做一次检索自测。

跑法（在 backend 目录下）：
    python scripts/build_index.py
    python scripts/build_index.py --reset      # 强制重建

做的事：
  1. 切分 data/kb_docs 下所有文档（标题感知）
  2. 用 bge-m3 编码，写进向量库（本地 Chroma / 生产 Milvus，按配置）
  3. 跑几条典型查询，把混合检索的结果打出来，肉眼验证质量
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.rag.kb import get_kb  # noqa: E402

QUERIES = [
    "RegionTooBusy 怎么处理",
    "Impala 查询内存超限 spill",
    "HBase 预分区 热点",
    "RegionServer RPC 队列满",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="强制重建（清空已有索引）")
    args = ap.parse_args()

    kb = get_kb()
    print("文档目录 " + str(kb.docs_dir))
    print("向量库后端 " + kb.backend)
    print("切片总数 " + str(len(kb.chunks)))
    print()

    if args.reset or kb.store.count() == 0:
        t0 = time.time()
        print("开始建索引（首次会下载模型，约 2.2GB）……")
        info = kb.build()
        print()
        print("完成：" + str(info) + "，耗时 " + str(round(time.time() - t0, 1)) + " 秒")
    else:
        print("已有索引 " + str(kb.store.count()) + " 条，跳过（--reset 可强制重建）")

    print()
    print("=" * 66)
    for q in QUERIES:
        hits = kb.search(q, 3)
        print()
        print("问：" + q)
        for h in hits:
            loc = h.heading_path or h.title or h.chunk_id
            print(
                "  ["
                + h.channel.ljust(6)
                + "] rrf="
                + str(round(h.rrf, 4)).ljust(7)
                + " "
                + loc[:56]
            )
            print("         " + h.text[:90].replace(chr(10), " "))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
