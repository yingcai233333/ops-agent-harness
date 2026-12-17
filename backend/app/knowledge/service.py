"""审核与版本管理。可编辑正文和从事件复制的事实分别保存。"""

import json
from uuid import uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from app.alerts.policy import utc_iso, utc_now
from app.core.auth import AuthContext
from app.knowledge.draft import Editable
from app.store.models import ArchiveVersion
from app.store.session import session_scope


class Conflict(ValueError):
    pass


def can_review(auth: AuthContext) -> bool:
    return not auth.shared or "knowledge_review" in auth.permissions


def doc_id(doc: ArchiveVersion) -> str:
    return f"archive-{doc.doc_key}-v{doc.version}"


def visible(doc: ArchiveVersion, auth: AuthContext, scope: str) -> bool:
    return (
        doc.document_scope == scope
        and set(json.loads(doc.clusters_json)) <= set(auth.clusters)
        and (doc.reviewed_at is not None or doc.owner == auth.user_id or can_review(auth))
    )


def public(doc: ArchiveVersion, *, detail: bool = True) -> dict:
    values = {
        "id": doc.id,
        "doc_key": doc.doc_key,
        "doc_id": doc_id(doc),
        "version": doc.version,
        "source_type": doc.source_type,
        "source_ref": doc.source_ref,
        "file_name": doc.file_name,
        "revision": doc.revision,
        "title": doc.title,
        "category": doc.category,
        "component": doc.component,
        "component_version": doc.component_version,
        "effective_on": doc.effective_on.isoformat(),
        "reviewed_at": utc_iso(doc.reviewed_at),
        "reviewed_by": doc.reviewed_by,
    }
    if detail:
        values["body"] = doc.body
        values["confirmed_source"] = doc.source_snapshot
    return values


def add(
    content: Editable,
    auth: AuthContext,
    scope: str,
    clusters: list[str],
    *,
    source_type: str,
    source_ref: str = "",
    source_snapshot: str = "",
    file_name: str = "",
    original: bytes = b"",
) -> dict:
    ident = uuid4().hex
    doc = ArchiveVersion(
        id=ident,
        doc_key=ident,
        version=1,
        owner=auth.user_id,
        document_scope=scope,
        clusters_json=json.dumps(sorted(set(clusters))),
        source_type=source_type,
        source_ref=source_ref,
        source_snapshot=source_snapshot,
        file_name=file_name,
        original=original,
        revision=1,
        updated_at=utc_now(),
        **content.model_dump(),
    )
    with session_scope() as db:
        db.add(doc)
    return public(doc)


def get(key: str, auth: AuthContext, scope: str, *, original: bool = False):
    with session_scope() as db:
        doc = db.get(ArchiveVersion, key)
        if doc is None or not visible(doc, auth, scope):
            return None
        if original:
            # 修订共用最初的原件。读取前已检查当前版本的并行权限。
            first = doc if doc.version == 1 else db.get(ArchiveVersion, doc.doc_key)
            return doc.file_name, first.original
        return doc


def list_versions(auth: AuthContext, scope: str, limit: int) -> list[dict]:
    with session_scope() as db:
        query = select(ArchiveVersion).where(ArchiveVersion.document_scope == scope)
        if not can_review(auth):
            query = query.where(
                or_(ArchiveVersion.reviewed_at.is_not(None), ArchiveVersion.owner == auth.user_id)
            )
        # 先按范围过滤，再截页，避免最近的跨集群记录挡住调用者能看的文档。
        docs = db.scalars(
            query.order_by(
                ArchiveVersion.updated_at.desc(), ArchiveVersion.id.desc()
            ).execution_options(yield_per=40)
        )
        output = []
        try:
            for doc in docs:
                if visible(doc, auth, scope):
                    output.append(public(doc, detail=False))
                    if len(output) == limit:
                        break
        finally:
            docs.close()
        return output


def edit(
    doc: ArchiveVersion, revision: int, content: Editable | None, *, reviewer: str = ""
) -> None:
    # 审核与编辑都使用页面读取时的修订号。审核者打开草稿之后有人修改时，需要重新核对。
    values = (
        content.model_dump()
        if content is not None
        else {"reviewed_by": reviewer, "reviewed_at": utc_now()}
    )
    with session_scope() as db:
        changed = db.execute(
            update(ArchiveVersion)
            .where(
                ArchiveVersion.id == doc.id,
                ArchiveVersion.revision == revision,
                ArchiveVersion.reviewed_at.is_(None),
            )
            .values(**values, updated_at=utc_now(), revision=revision + 1)
        )
        if changed.rowcount != 1:
            raise Conflict("草稿已经审核或被修改，请刷新后重试")


def revise(doc: ArchiveVersion, auth: AuthContext) -> dict:
    if doc.reviewed_at is None:
        raise Conflict("先审核当前草稿，再创建新版本")
    try:
        with session_scope() as db:
            latest = db.scalar(
                select(func.max(ArchiveVersion.version)).where(
                    ArchiveVersion.doc_key == doc.doc_key
                )
            )
            if doc.version != latest:
                raise Conflict("已有更新的版本，请继续编辑最新版本")
            new = ArchiveVersion(
                id=uuid4().hex,
                doc_key=doc.doc_key,
                version=doc.version + 1,
                owner=auth.user_id,
                document_scope=doc.document_scope,
                clusters_json=doc.clusters_json,
                source_type=doc.source_type,
                source_ref=doc.source_ref,
                source_snapshot=doc.source_snapshot,
                file_name=doc.file_name,
                original=b"",
                title=doc.title,
                category=doc.category,
                component=doc.component,
                component_version=doc.component_version,
                effective_on=doc.effective_on,
                body=doc.body,
                revision=1,
                updated_at=utc_now(),
            )
            db.add(new)
        return public(new)
    except IntegrityError:
        raise Conflict("已有更新的版本，请继续编辑最新版本") from None


def approved(scope: str) -> dict:
    """候选发布内容，按稳定文档编号保留多版供历史检索。"""
    from app.rag.archive_metadata import ArchiveMetadata

    with session_scope() as db:
        records = list(
            db.scalars(
                select(ArchiveVersion)
                .where(
                    ArchiveVersion.document_scope == scope,
                    ArchiveVersion.reviewed_at.is_not(None),
                )
                .order_by(ArchiveVersion.doc_key, ArchiveVersion.version)
                .limit(501)
            )
        )
        if len(records) > 500:
            raise ValueError("单次归档发布最多 500 个版本，请按文档范围分批维护")
        publication = {}
        for doc in records:
            meta = ArchiveMetadata(
                doc_key=doc.doc_key,
                version=doc.version,
                category=doc.category,
                component=doc.component,
                component_version=doc.component_version,
                effective_on=doc.effective_on,
                clusters=json.loads(doc.clusters_json),
            )
            header = f'---\ntitle: "{doc.title}"\nsource: "{doc.source_ref or doc_id(doc)}"\n---\n'
            body = doc.body
            if doc.source_snapshot:
                body += "\n\n## 归档来源与确认记录\n" + doc.source_snapshot
            publication[doc_id(doc)] = (header + body, meta)
        return publication
