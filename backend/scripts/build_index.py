# -*- coding: utf-8 -*-
"""建向量索引，并做一次检索自测。

跑法（在 backend 目录下）：
    python scripts/build_index.py
    python scripts/build_index.py --reset      # 强制重建

做的事：
  1. 按标题切分 examples/kb 下的手册，可用 OPS_RAG_DOCS_DIR 指定其他目录
  2. 用配置的嵌入模型编码，写进 Chroma 或 Milvus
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
    "RegionTooBusyException MemStore",
    "Impala Broadcast Join Spill",
    "HDFS 写块峰值 ACK",
    "YARN 队列等待内存和待分配容器",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", action="store_true", help="强制重建（清空已有索引）")
    args = ap.parse_args()

    kb = get_kb()
    print("文档目录 " + str(kb.docs_dir))
    print("向量库后端 " + kb.backend)
    print("目标集合 " + kb.collection)
    print("切片总数 " + str(len(kb.chunks)))
    print()

    existing = 0 if args.reset else kb.store.count()
    if not existing:
        t0 = time.time()
        print("开始建索引（首次会下载模型，约 2.2GB）……")
        info = kb.build(reset=args.reset)
        print()
        print("完成：" + str(info) + "，耗时 " + str(round(time.time() - t0, 1)) + " 秒")
    else:
        print("已有索引 " + str(existing) + " 条，跳过（--reset 可强制重建）")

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
