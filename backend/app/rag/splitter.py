# -*- coding: utf-8 -*-
"""标题感知切分。

为什么不用固定窗口切分：
运维文档的价值高度依赖结构——「RegionTooBusy 的处理步骤」必须整段在一起。
按字数硬切会把一张步骤表劈成两半，检索到前半段等于没检索到。

所以顺序是：先按标题切节，节内再按段落累计到目标长度，超长段落才硬切。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from app.rag.types import Chunk

TARGET_CHARS = 700  # 单个切片目标长度
OVERLAP_CHARS = 120  # 相邻切片重叠，避免边界处的信息被切断
MIN_CHARS = 80  # v1 过滤短片段。v2 保留内容完整的短段落。
# 单片硬上限。超过就按窗口硬切，防止出现三万字的巨块。
MAX_CHUNK_CHARS = 1600

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
# 标题长度上限。真实标题不会超过一行短句；
# 超过这个长度说明页面被压成了一行（HTML 转 markdown 常见），
# 那不是标题，是正文。不设这个上限，3 万字的一行会被当标题塞进
# heading_path，然后该文档每个切片的 embed_text 都变成 3 万字。
HEADING_MAX_CHARS = 120
# 用 chr(96) 拼三个反引号，避免在源码里写围栏字符
FENCE_RE = re.compile("^" + chr(96) * 3)
NAV_RUN = 5  # 连续这么多行都是链接，才判定是导航而不是正文里的链接列表


def _is_link_line(line: str) -> bool:
    """判断一行是不是纯链接列表项（- [标题](../x.html)）。

    故意不用正则：这个判据很简单，用字符串操作反而不会踩转义和嵌套字符集的坑。
    """
    s = line.strip()
    if not s or s[0] not in "+*-":
        return False
    return s.count("](") == 1 and s.rstrip().endswith(")")


def _parse_front_matter(text: str) -> tuple[dict, str]:
    """解析开头的 front-matter（title/source）。"""
    if not text.startswith("---"):
        return {}, text
    end = text.find(chr(10) + "---", 3)
    if end < 0:
        return {}, text
    head = text[3:end]
    meta = {}
    for line in head.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip().strip('"')
    return meta, text[end + 4 :].lstrip(chr(10))


def _strip_nav(body: str) -> str:
    """去掉网页导航块。

    为什么要做：markitdown 从 HTML 转换时会把页面侧边栏一起带进来，
    一篇文档开头可能有几十行 [xxx](../topics/xxx.html)。
    这些内容进索引后，任何查询都可能召回「导航条」这种毫无信息量的切片。

    判据是「连续多行都是纯链接」，正文里零散出现的链接列表要保留。
    """
    out: list[str] = []
    buf: list[str] = []
    for line in body.splitlines():
        if _is_link_line(line):
            buf.append(line)
            continue
        if buf:
            if len(buf) < NAV_RUN:
                out.extend(buf)
            buf = []
        out.append(line)
    if buf and len(buf) < NAV_RUN:
        out.extend(buf)
    return chr(10).join(out)


def _hard_split(text: str, size: int, overlap: int) -> list[str]:
    """按字符窗口硬切。

    为什么需要：正常切片靠「行」累积，遇到一行三万字的文档
    （HTML 转 markdown 后经常这样，整页压成一行）就没有切分点了，
    会落成一个三万字巨块。这种块在向量化时会把整批 padding 到上万 token，
    拖慢整批编码。
    """
    pieces = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + size, n)
        pieces.append(text[start:end])
        if end >= n:
            break
        start = end - overlap
    return pieces


def split_markdown(text: str, doc_id: str, *, version: int = 1) -> list[Chunk]:
    """切分 Markdown。新集合用 v2，已有向量索引仍按原编号读取。"""
    if version not in (1, 2):
        raise ValueError("未知的切分版本")
    meta, body = _parse_front_matter(text)
    body = _strip_nav(body)
    title = meta.get("title", doc_id)
    source = meta.get("source", doc_id)

    chunks: list[Chunk] = []
    heading_stack: list[tuple[int, str]] = []
    buf: list[str] = []
    overlap = ""
    in_fence = False

    def emit(part: str) -> None:
        """落一片。"""
        path = "/".join(name for _, name in heading_stack)
        chunk_id = f"{doc_id}:{len(chunks)}"
        if version == 2:
            # 同一个位置的正文或来源有改动时，编号也改，旧证据不会误指新正文。
            content = json.dumps([title, source, path, part], ensure_ascii=False)
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:20]
            chunk_id += ":" + digest
        chunks.append(
            Chunk(
                chunk_id=chunk_id,
                doc_id=doc_id,
                seq=len(chunks),
                heading_path=path,
                text=part,
                source=source,
                title=title,
            )
        )

    def flush(*, keep_tail: bool = False) -> None:
        """把缓冲区落成切片；超长就硬切，保证单片不超过 MAX_CHUNK_CHARS。"""
        nonlocal overlap
        new_text = chr(10).join(buf).strip()
        buf.clear()
        prior, overlap = overlap, ""
        # 没有新正文就结束。上一片留下的尾巴单独存在时，不再生成一片。
        if not new_text:
            return
        raw = prior + chr(10) + new_text if prior else new_text
        if version == 1 and len(raw) < MIN_CHARS:
            return
        if version == 2 and keep_tail:
            overlap = raw[-OVERLAP_CHARS:]
        if len(raw) <= MAX_CHUNK_CHARS:
            emit(raw)
            return
        for piece in _hard_split(raw, TARGET_CHARS, OVERLAP_CHARS):
            if version == 2 or len(piece) >= MIN_CHARS:
                emit(piece)

    for line in body.splitlines():
        if FENCE_RE.match(line.strip()):
            in_fence = not in_fence
            buf.append(line)
            continue
        m = None if in_fence else HEADING_RE.match(line)
        # 只有「看起来像标题、而且确实短」才当标题；否则当正文往下走，
        # 由后面的超长硬切逻辑处理。
        if m is not None and len(m.group(2).strip()) <= HEADING_MAX_CHARS:
            flush()
            level = len(m.group(1))
            name = m.group(2).strip()
            # 维护标题栈：遇到同级或更高级标题就回退
            if version == 2:
                # 比较实际标题级别，例如从 h2 跳到 h4 时，栈的位置已经不等于标题级别。
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
            else:
                del heading_stack[level - 1 :]
            heading_stack.append((level, name))
            continue
        buf.append(line)
        if sum(len(x) + 1 for x in buf) + len(overlap) >= TARGET_CHARS:
            flush(keep_tail=True)

    flush()
    return chunks


def split_all(docs_dir: Path, *, version: int = 1) -> list[Chunk]:
    """把一个目录下的所有 .md 切完。"""
    out: list[Chunk] = []
    for f in sorted(docs_dir.glob("*.md")):
        out.extend(split_markdown(f.read_text(encoding="utf-8"), f.stem, version=version))
    return out
