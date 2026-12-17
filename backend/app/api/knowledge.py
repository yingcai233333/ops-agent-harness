"""会话、Office 文件和文字共用的草稿与审核入口。"""

import json
from datetime import date
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.alerts import policy, store
from app.api.alerts import auth_for, load_alert
from app.core.config import get_settings
from app.knowledge import draft, service
from app.store import chat_store
from app.store.session import run_db

router = APIRouter(tags=["knowledge"])
VersionId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]


def scope_for(auth) -> str:
    if auth.shared and not auth.document_scope:
        raise HTTPException(403, "当前身份没有知识库范围")
    return auth.document_scope or "default"


async def load_version(version_id, auth, *, original=False):
    saved = await run_db(lambda: service.get(version_id, auth, scope_for(auth), original=original))
    if saved is None:
        raise HTTPException(404, "归档版本不存在")
    return saved


@router.get("/knowledge/versions")
async def versions(request: Request, limit: int = Query(30, ge=1, le=100)):
    auth = await auth_for(request)
    scope = scope_for(auth)
    items = await run_db(lambda: service.list_versions(auth, scope, limit))
    return {"items": items, "can_review": service.can_review(auth)}


@router.get("/knowledge/versions/{version_id}")
async def read_version(version_id: VersionId, request: Request):
    auth = await auth_for(request)
    doc = await load_version(version_id, auth)
    value = service.public(doc)
    value["can_edit"] = doc.owner == auth.user_id or service.can_review(auth)
    value["can_review"] = service.can_review(auth)
    value["in_active_release"] = False
    manifest = get_settings().rag_release_manifest
    if manifest and doc.reviewed_at is not None:
        from pathlib import Path as FilePath

        from app.rag.release import active_release

        release = await run_db(lambda: active_release(FilePath(manifest), scope_for(auth)))
        value["in_active_release"] = release is not None and value["doc_id"] in release.archives
    return value


@router.get("/knowledge/versions/{version_id}/original")
async def original_file(version_id: VersionId, request: Request):
    auth = await auth_for(request)
    name, content = await load_version(version_id, auth, original=True)
    if not name:
        raise HTTPException(404, "此版本没有上传附件")
    return Response(
        content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(default="", max_length=draft.MAX_BODY)
    conversation_id: str = Field(default="", max_length=36, pattern=r"^[A-Za-z0-9_.:-]*$")
    alert_id: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    assist: bool = True


def conversation_excerpt(messages: list[dict]) -> tuple[str, str]:
    paragraphs = []
    references = {}
    for row in messages:
        speaker = "提问" if row["role"] == "user" else "Agent 当时的回答"
        if row["content"]:
            paragraphs.append(f"### {speaker}\n{row['content'][:1600]}")
        meta = row.get("meta") or {}
        used = set(meta.get("evidence") or [])
        for step in meta.get("step_records") or []:
            ref = step.get("evidenceId")
            if ref and ref in used and step.get("ok"):
                references[ref] = step["summary"][:200]
    lines = [f"- {ref} · {summary}" for ref, summary in list(references.items())[:10]]
    return "\n\n".join(paragraphs), "\n".join(lines)


async def new_draft(content, auth, source_type, request, *, assist, scope, clusters, **origin):
    generated = False
    if assist:
        content, generated = await draft.organize(
            content,
            source_type=source_type,
            gateway=getattr(request.app.state, "model_gateway", None),
        )
    saved = await run_db(
        lambda: service.add(content, auth, scope, clusters, source_type=source_type, **origin)
    )
    return {**saved, "ai_generated": generated}


@router.post("/knowledge/drafts", status_code=201)
async def create_draft(data: DraftInput, request: Request):
    auth = await auth_for(request)
    scope = scope_for(auth)
    if sum(bool(value) for value in (data.text, data.conversation_id, data.alert_id)) != 1:
        raise HTTPException(422, "请选择一种草稿来源")
    clusters = auth.clusters if auth.shared else []
    effective_on = date.today()
    category = "runbook"
    component = "GENERAL"
    snapshot = ""
    source_ref = ""
    if data.alert_id:
        job = await load_alert(data.alert_id, auth)
        if not job.closed_at:
            raise HTTPException(409, "确认恢复并关闭告警后可以归档")
        action, recovery = await run_db(lambda: store.latest_history(job))
        # 来自数据库的复查结果和人工记录单独附在草稿末尾。整理模型无法覆盖这部分。
        report = json.loads(job.report or "{}").get("checks", {})
        snapshot = (
            f"- 告警对象：{job.cluster} / {job.service} / {job.role}\n"
            f"- 触发时间：{policy.utc_iso(job.triggered_at)}\n"
            f"- 确认关闭：{policy.utc_iso(job.closed_at)}（{job.closed_by}）\n"
            f"- 人工决定：{action['decision']}\n"
            f"- 实际处置：{action['action']}（{action['acted_at']}，{action['actor']}）\n"
            f"- 恢复窗口：{recovery['start_at']} 至 {recovery['end_at']}，"
            f"峰值 {recovery['peak']} ms，{recovery['samples']} 个采样点\n"
            f"- 恢复证据：{recovery['evidence_id']}\n"
        )
        for name in ("metric", "logs"):
            check = report.get(name, {})
            if check.get("evidence_id"):
                snapshot += f"- 诊断证据：{check['evidence_id']} · {check['summary']}\n"
        critical = report.get("log_detail", {}).get("sample") or report.get("logs", {}).get(
            "first_critical"
        )
        if critical:
            snapshot += f"- 关键日志摘录：{critical['evidence_id']} · {critical['message']}\n"
        messages = (
            await run_db(
                lambda: chat_store.load_messages(
                    job.conversation_id,
                    limit=8,
                    user_id=policy.incident_owner(job),
                    recent=True,
                )
            )
            if job.conversation_id
            else []
        )
        narrative, _ = conversation_excerpt(messages)
        body = snapshot + "\n\n" + narrative
        title = "HBase 写入延迟处置记录"
        source_type, source_ref = "alert", "alert:" + job.id
        category, component, clusters = "incident", "HBASE", [job.cluster]
        effective_on = job.closed_at.date()
    elif data.conversation_id:
        messages = await run_db(
            lambda: chat_store.load_messages(
                data.conversation_id,
                limit=8,
                user_id=auth.user_id,
                recent=True,
            )
        )
        if not messages:
            raise HTTPException(404, "会话不存在或无可归档内容")
        body, snapshot = conversation_excerpt(messages)
        title = "会话排查笔记"
        source_type, source_ref, category = (
            "conversation",
            "conversation:" + data.conversation_id,
            "incident",
        )
    else:
        title, body, source_type = "未命名运维文档", data.text, "text"

    content = draft.Editable(
        title=title, body=body, category=category, component=component, effective_on=effective_on
    )
    original = data.text.encode("utf-8") if data.text else body.encode("utf-8")
    return await new_draft(
        content,
        auth,
        source_type,
        request,
        assist=data.assist,
        scope=scope,
        clusters=clusters,
        source_ref=source_ref,
        source_snapshot=snapshot,
        original=original,
        file_name="粘贴原文.txt" if data.text else "",
    )


@router.post("/knowledge/uploads", status_code=201)
async def upload(
    request: Request, filename: str = Query(min_length=1, max_length=200), assist: bool = True
):
    auth = await auth_for(request)
    scope = scope_for(auth)
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or any(ord(char) < 32 for char in name):
        raise HTTPException(422, "文件名无效")
    raw = bytearray()
    async for block in request.stream():
        if len(raw) + len(block) > draft.MAX_UPLOAD:
            raise HTTPException(413, "单份文件最多 2 MiB")
        raw.extend(block)
    original = bytes(raw)
    try:
        text = await run_db(lambda: draft.decode_file(name, original))
        content = draft.Editable(
            title=name[:160],
            body=text[: draft.MAX_BODY],
            category="runbook",
            component="GENERAL",
            effective_on=date.today(),
        )
    except UnicodeDecodeError:
        raise HTTPException(422, "Markdown 和文本请使用 UTF-8") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    value = await new_draft(
        content,
        auth,
        "file",
        request,
        assist=assist,
        scope=scope,
        clusters=auth.clusters if auth.shared else [],
        file_name=name,
        original=original,
    )
    return {**value, "source_truncated": len(text) > draft.MAX_BODY}


class EditInput(draft.Editable):
    revision: int = Field(ge=1)


@router.put("/knowledge/versions/{version_id}")
async def edit_version(version_id: VersionId, data: EditInput, request: Request):
    auth = await auth_for(request)
    doc = await load_version(version_id, auth)
    if doc.owner != auth.user_id and not service.can_review(auth):
        raise HTTPException(403, "没有编辑此草稿的权限")
    if doc.source_type == "alert" and (data.category != "incident" or data.component != "HBASE"):
        raise HTTPException(422, "此告警归档为 HBase 故障案例")
    content = draft.Editable.model_validate(data.model_dump(exclude={"revision"}))
    try:
        await run_db(lambda: service.edit(doc, data.revision, content))
    except service.Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    return {"revision": data.revision + 1}


class ReviewInput(BaseModel):
    revision: int = Field(ge=1)


@router.post("/knowledge/versions/{version_id}/approve")
async def approve(version_id: VersionId, data: ReviewInput, request: Request):
    auth = await auth_for(request)
    doc = await load_version(version_id, auth)
    if not service.can_review(auth):
        raise HTTPException(403, "当前身份没有审核权限")
    try:
        await run_db(lambda: service.edit(doc, data.revision, None, reviewer=auth.actor))
    except service.Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    return {"approved": True}


@router.post("/knowledge/versions/{version_id}/revise", status_code=201)
async def revise(version_id: VersionId, request: Request):
    auth = await auth_for(request)
    doc = await load_version(version_id, auth)
    if doc.owner != auth.user_id and not service.can_review(auth):
        raise HTTPException(403, "没有修订此文档的权限")
    try:
        return await run_db(lambda: service.revise(doc, auth))
    except service.Conflict as exc:
        raise HTTPException(409, str(exc)) from None
