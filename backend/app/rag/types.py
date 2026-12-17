# -*- coding: utf-8 -*-
"""RAG 的数据结构。

chunk_id 的格式刻意设计成可回溯的：doc_id:seq。
这样它既能当向量库主键，又能直接嵌进 evidence_id（kb:doc_id:seq），
护栏校验引用时不需要再查库。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Chunk:
    """一个切片。"""

    chunk_id: str  # doc_id:seq
    doc_id: str  # 文件名去扩展名
    seq: int  # 文档内顺序
    heading_path: str  # 例如 HBase/常见问题/RegionTooBusy
    text: str  # 正文
    contextual: str = ""  # 上下文前缀（检索用，展示时可选）
    source: str = ""  # 来源 URL 或路径
    title: str = ""

    @property
    def embed_text(self) -> str:
        """真正送进向量模型和 BM25 的文本。

        为什么要把标题路径拼进去：一个切片脱离文档后往往失去主语
        （比如「配置项超过阈值时会触发 flush」——哪个组件？）。
        拼上 heading_path 等于给每段加了一句「这段在讲什么」，
        这是 contextual retrieval 的廉价版（不调 LLM，纯模板）。
        """
        parts = []
        if self.title:
            parts.append(self.title)
        if self.heading_path:
            parts.append(self.heading_path)
        if self.contextual:
            parts.append(self.contextual)
        parts.append(self.text)
        return chr(10).join(p for p in parts if p)


@dataclass
class Hit:
    """一条检索结果。两路召回各自带 score，融合后另有 rrf。"""

    chunk_id: str
    text: str
    heading_path: str = ""
    source: str = ""
    title: str = ""
    score: float = 0.0
    rrf: float = 0.0
    channel: str = ""  # dense / sparse / hybrid
    extra: dict = field(default_factory=dict)

    def to_public(self) -> dict:
        """给工具层和前端看的形状。

        注意 evidence_id 这个字段：模型是从这里抄引用字符串的。
        以前只给 chunk_id（zh-web-1:1），模型就照着抄，可护栏认的是
        kb:zh-web-1:1 —— 差了前缀，一整轮结论被驳回三次直接失败。
        把可直接复制粘贴的完整 id 摆出来，比在提示词里反复强调有效。
        """
        value = {
            "evidence_id": "kb:" + self.chunk_id,
            "chunk_id": self.chunk_id,
            "title": self.title,
            "heading_path": self.heading_path,
            "source": self.source,
            "score": round(self.score, 4),
            "rrf": round(self.rrf, 4),
            "channel": self.channel,
            "text": self.text[:800],
        }
        if "archive" in self.extra:
            value["archive"] = self.extra["archive"]
        return value
