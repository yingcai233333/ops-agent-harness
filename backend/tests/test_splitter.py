# -*- coding: utf-8 -*-
"""切分器的回归测试。

覆盖两个真实踩过的坑：

1. **整篇压成一行的文档**（HTML 转 markdown 常见）。
   行首是 # 但整行三万字，被当成标题塞进 heading_path，
   导致这篇后面每个切片的 embed_text 都变三万字，
   建索引时整批 padding 到上万 token，GPU 直接卡死（实测卡在 672 条）。

2. **超长块没有兜底**。原来只按行累积，遇到没有换行的巨块就落成一个
   三万字的切片。现在必须硬切到 MAX_CHUNK_CHARS 以内。

跑法：cd backend && python tests/test_splitter.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.rag.splitter import (  # noqa: E402
    HEADING_MAX_CHARS,
    MAX_CHUNK_CHARS,
    OVERLAP_CHARS,
    split_markdown,
)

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


def main() -> int:
    print("超长单行文档")
    giant = "# HBASE Changelog<br/><br/>" + ("内容" * 10000) + " ## Release 2.4.0"
    doc = "---\ntitle: 测试文档\nsource: x\n---\n\n" + giant + "\n"
    cs = split_markdown(doc, "t1")
    ck(
        "巨行没有被当成标题",
        all(len(c.heading_path) <= HEADING_MAX_CHARS for c in cs),
        max((len(c.heading_path) for c in cs), default=0),
    )
    ck("巨行没有被丢弃", sum(len(c.text) for c in cs) > 20000, sum(len(c.text) for c in cs))
    ck(
        "每片都不超硬上限",
        all(len(c.text) <= MAX_CHUNK_CHARS for c in cs),
        max((len(c.text) for c in cs), default=0),
    )
    ck(
        "每片 embed_text 可控",
        all(len(c.embed_text) < MAX_CHUNK_CHARS + 500 for c in cs),
        max((len(c.embed_text) for c in cs), default=0),
    )

    print("正常文档")
    normal = (
        "---\ntitle: HBase 手册\nsource: doc\n---\n\n"
        "# 第一章\n\n" + ("这是正文。" * 60) + "\n\n## 1.1 小节\n\n" + ("小节内容。" * 60) + "\n"
    )
    cs2 = split_markdown(normal, "t2")
    ck("切出多片", len(cs2) >= 2, len(cs2))
    ck(
        "heading_path 带章节",
        any("第一章" in c.heading_path for c in cs2),
        [c.heading_path for c in cs2],
    )
    ck("标题成了 title", cs2[0].title == "HBase 手册", cs2[0].title)

    print("超长标题行")
    long_heading = "# " + ("很长" * 100) + "\n\n正文正文。" * 1
    cs3 = split_markdown("---\ntitle: x\n---\n\n" + long_heading, "t3")
    ck(
        "超长标题不进军 heading_path",
        all(len(h) <= HEADING_MAX_CHARS for h in (c.heading_path for c in cs3)),
    )

    print("独立索引切分版本")
    first = ("告警背景" * 182) + "若写队列持续上升，"
    second = "应检查 RegionServer 压力。"
    body = "\n".join(("## 处置", first, second, "## 短告警", "ALM-19033 表示读队列积压。"))
    old = split_markdown(body, "fixture")
    new = split_markdown(body, "fixture", version=2)
    ck("v1 保留既有切片编号", [item.chunk_id for item in old] == ["fixture:0"])
    ck("短告警和标题保留", new[2].text.startswith("ALM-19033") and new[2].heading_path == "短告警")
    ck("条件尾部和下一步在一块", new[1].text == first[-OVERLAP_CHARS:] + "\n" + second)
    ck("标题边界清除重叠", second not in new[2].text)
    revised = split_markdown(body.replace("ALM-19033", "ALM-19034"), "fixture", version=2)
    ck("正文变化产生新编号", new[2].chunk_id != revised[2].chunk_id)
    ck("未修改切片保留原编号", new[0].chunk_id == revised[0].chunk_id)
    ck("重叠没有单独生成冗余切片", len(split_markdown(first, "one", version=2)) == 1)

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
