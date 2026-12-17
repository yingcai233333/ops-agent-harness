"""以不可变的 Milvus 集合发布知识库。清理只作用于已退役的发布集合。"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from uuid import uuid4

from filelock import FileLock
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.rag.archive_metadata import ArchiveMetadata, excluded_versions, rank_by_recency
from app.rag.embedder import Embedder
from app.rag.fusion import rrf

COLLECTION = r"ops_kb_[a-f0-9]{32}"
SCOPE = r"[A-Za-z0-9_-]{1,64}"


class Release(BaseModel):
    collection: str = Field(pattern="^" + COLLECTION + "$")
    scope: str = Field(pattern="^" + SCOPE + "$")
    rows: int = Field(gt=0)
    embedding: str
    dense_min: float = Field(ge=0, le=1)
    archives: dict[str, ArchiveMetadata] = Field(default_factory=dict, max_length=500)


def read_manifest(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"active": {}, "previous": {}, "retired": {}}


def active_release(path: Path, scope: str) -> Release | None:
    value = read_manifest(path)["active"].get(scope)
    if value is None:
        return None
    release = Release.model_validate(value)
    if release.scope != scope:
        raise ValueError("文档范围与发布记录不匹配")
    return release


def _write(path: Path, manifest: dict) -> None:
    # 读请求会直接打开清单。先写好临时文件再整体替换，让每次读取都能拿到完整的一版。
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(manifest, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def promote(path: Path, release: Release, *, expected_collection: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=15):
        state = read_manifest(path)
        scope = release.scope
        current = state["active"].get(scope) or {}
        if expected_collection is not None and current.get("collection", "") != expected_collection:
            raise ValueError("发布期间检索指针发生变动，请重新生成候选版本")
        # 每个范围留一个回滚版本。更旧的版本进入退役清单，等宽限期后单独清理。
        if scope in state["previous"]:
            old = state["previous"].pop(scope)
            state["retired"][old["collection"]] = time.time()
        if scope in state["active"]:
            state["previous"][scope] = state["active"][scope]
        state["active"][scope] = release.model_dump(mode="json")
        _write(path, state)


def rollback(path: Path, scope: str) -> Release:
    with FileLock(str(path) + ".lock", timeout=15):
        state = read_manifest(path)
        previous = Release.model_validate(state["previous"][scope])
        if previous.scope != scope:
            raise ValueError("回滚范围与发布记录不匹配")
        state["active"][scope], state["previous"][scope] = (
            state["previous"][scope],
            state["active"][scope],
        )
        _write(path, state)
        return previous


def clean_retired(path: Path, client, *, grace_seconds: int) -> list[str]:
    if grace_seconds < 60:
        raise ValueError("至少留 60 秒等待已在运行的检索结束")
    deleted = []
    with FileLock(str(path) + ".lock", timeout=15):
        state = read_manifest(path)
        protected = {
            release["collection"]
            for group in ("active", "previous")
            for release in state[group].values()
        }
        for name, retired_at in list(state["retired"].items()):
            if (
                name in protected
                or not re.fullmatch(COLLECTION, name)
                or time.time() - retired_at < grace_seconds
            ):
                continue
            if client.has_collection(name, timeout=10):
                client.drop_collection(name, timeout=10)
            del state["retired"][name]
            _write(path, state)
            deleted.append(name)
    return deleted


@contextmanager
def milvus_client():
    from pymilvus import MilvusClient

    settings = get_settings()
    if settings.shared_deployment and not settings.milvus_uri:
        raise ValueError("共享检索需要配置 Milvus 地址")
    client = MilvusClient(uri=settings.milvus_uri or "http://127.0.0.1:19530", timeout=5)
    try:
        yield client
    finally:
        client.close()


def relevant_hits(
    store,
    query: str,
    vector,
    release: Release,
    recall: int,
    limit: int,
    *,
    clusters=(),
    component: str = "",
    component_version: str = "",
    as_of: date | None = None,
):
    from app.rag.native_milvus import TECHNICAL_TERM

    required = set(TECHNICAL_TERM.findall(query.lower()))
    # 两路检索共用集合、文档范围和快照，再融合保留下来的排名。
    filters = {"scope": release.scope, "snapshot": 1, "limit": recall}
    excluded = excluded_versions(
        release.archives,
        clusters=clusters,
        component=component,
        component_version=component_version,
        as_of=as_of or date.today(),
    )
    if excluded:
        filters["excluded_docs"] = excluded
    sparse = store.sparse(query, **filters)
    dense = store.dense(vector, **filters)
    if required:

        def contains_terms(hit) -> bool:
            # 带点的配置项、告警码等技术词必须在候选里实际出现，语义相近也过不了这一步。
            text = " ".join((hit.heading_path, hit.title, hit.text)).lower()
            return required <= set(TECHNICAL_TERM.findall(text))

        sparse = [hit for hit in sparse if contains_terms(hit)]
        dense = [hit for hit in dense if contains_terms(hit)]
    else:
        # 普通词只用于重排已过语义门槛的候选。避免无关问题被硬塞一条资料。
        dense = [hit for hit in dense if hit.score >= release.dense_min]
        candidates = {hit.chunk_id for hit in dense}
        sparse = [hit for hit in sparse if hit.chunk_id in candidates]
    hits = rrf([sparse, dense], top_k=2 * recall if release.archives else limit)
    return rank_by_recency(hits, release.archives)[:limit] if release.archives else hits


def search_release(
    query: str,
    scope: str,
    limit: int,
    *,
    clusters=(),
    component: str = "",
    component_version: str = "",
    as_of: date | None = None,
):
    from app.rag.native_milvus import NativeMilvus

    settings = get_settings()
    path = Path(settings.rag_release_manifest)
    release = active_release(path, scope)
    if release is None:
        return []
    model_path = Path(settings.rag_embedding_model)
    if not model_path.is_dir() or model_path.name != release.embedding:
        raise ValueError("检索 embedding 与快照不匹配")
    vector = Embedder(str(model_path), settings.rag_embedding_device, local_only=True).encode_one(
        query
    )
    # 向量化以后重读指针，避免慢冷启动持有已退役的集合。
    current = active_release(path, scope)
    if current is None or current.embedding != release.embedding:
        return []
    with milvus_client() as client:
        return relevant_hits(
            NativeMilvus(client, current.collection),
            query,
            vector,
            current,
            settings.rag_recall,
            limit,
            clusters=clusters,
            component=component,
            component_version=component_version,
            as_of=as_of,
        )
