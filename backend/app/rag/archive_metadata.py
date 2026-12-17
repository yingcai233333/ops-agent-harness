"""归档版本在混合检索中的可见性、适用性和时效。"""

from collections.abc import Collection
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

from app.rag.types import Hit

Component = Literal["HBASE", "IMPALA", "HDFS", "YARN", "GENERAL"]


class ArchiveMetadata(BaseModel):
    doc_key: str = Field(pattern=r"^[0-9a-f]{32}$")
    version: int = Field(ge=1)
    category: Literal["incident", "runbook", "configuration"]
    component: Component
    component_version: str = ""
    effective_on: date
    clusters: list[str] = Field(default_factory=list)


def excluded_versions(
    archives: dict[str, ArchiveMetadata],
    *,
    clusters: Collection[str],
    component: str,
    component_version: str,
    as_of: date,
) -> list[str]:
    # 按权限、适用组件和生效日期筛过后，同一文档只留下当时适用的一版。
    chosen: dict[str, str] = {}
    allowed = set(clusters)
    for key, meta in archives.items():
        if meta.effective_on > as_of or not set(meta.clusters) <= allowed:
            continue
        if component and meta.component not in {component, "GENERAL"}:
            continue
        if meta.component_version and (
            meta.component != component or meta.component_version != component_version
        ):
            continue
        prior = archives[chosen[meta.doc_key]] if meta.doc_key in chosen else None
        if prior is None or (meta.effective_on, meta.version) > (prior.effective_on, prior.version):
            chosen[meta.doc_key] = key
    return sorted(archives.keys() - set(chosen.values()))


def rank_by_recency(hits: list[Hit], archives: dict[str, ArchiveMetadata]) -> list[Hit]:
    # 把相近分数（最高分差 3%）分在一组，组内只移动同类型、同适用范围的文档。
    index = 0
    while index < len(hits):
        edge = index + 1
        floor = hits[index].rrf * 0.97
        while edge < len(hits) and hits[edge].rrf >= floor:
            edge += 1
        groups: dict[tuple, list[int]] = {}
        for item in range(index, edge):
            hit = hits[item]
            meta = archives.get(hit.extra["doc_id"])
            if meta is not None:
                hit.extra["archive"] = meta.model_dump(mode="json", exclude={"clusters", "doc_key"})
                group = (meta.category, meta.component, meta.component_version)
                groups.setdefault(group, []).append(item)
        for positions in groups.values():
            newer = sorted(
                (hits[pos] for pos in positions),
                key=lambda hit: archives[hit.extra["doc_id"]].effective_on,
                reverse=True,
            )
            for pos, hit in zip(positions, newer, strict=True):
                hits[pos] = hit
        index = edge
    return hits
