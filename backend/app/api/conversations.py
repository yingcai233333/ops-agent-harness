# -*- coding: utf-8 -*-
"""会话查询接口。

为什么需要：会话落库之后，前端刷新能回放历史，出问题能追溯
「当时问的是什么、模型调了哪些工具、引用了哪些证据」。
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Query, Request
from starlette.responses import JSONResponse

from app.alerts.policy import incident_owner
from app.api.alerts import load_alert
from app.core.auth import AuthError, resolve
from app.store import chat_store
from app.store.session import run_db

router = APIRouter(tags=["conversations"])


def _auth_or_none(request: Request):
    try:
        return resolve(request.headers.get("X-API-Key", "")), None
    except AuthError as exc:
        return None, JSONResponse(
            status_code=401, content={"code": "UNAUTHORIZED", "message": str(exc)}
        )


@router.get("/conversations")
async def list_conversations(
    request: Request,
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=90),
):
    """当前用户最近的会话。apikey 模式下只返回自己的。"""
    auth, err = await run_db(lambda: _auth_or_none(request))
    if err:
        return err
    before = None
    if cursor is not None:
        try:
            stamp, cid = cursor.split("|", maxsplit=1)
            updated_at = datetime.fromisoformat(stamp)
            if updated_at.tzinfo is not None or not 1 <= len(cid) <= 36:
                raise ValueError("cursor")
            before = updated_at, cid
        except ValueError:
            return JSONResponse(
                status_code=422, content={"code": "INVALID_CURSOR", "message": "会话游标无效"}
            )
    return await run_db(lambda: chat_store.conversation_page(auth.user_id, limit, before))


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: str,
    request: Request,
    limit: int = Query(100, ge=1, le=100),
    before: int | None = Query(default=None, gt=0),
    alert_id: str = Query(default="", pattern=r"^(?:[0-9a-f]{64})?$"),
):
    """回放一个会话：按时间顺序的消息 + 每轮的元信息。"""
    auth, err = await run_db(lambda: _auth_or_none(request))
    if err:
        return err
    owner = auth.user_id
    if alert_id:
        job = await load_alert(alert_id, auth)
        if job.conversation_id == conversation_id:
            owner = incident_owner(job)
    # 带上 user_id：不属于当前用户的会话一律当作不存在（404），
    # 不要区分「存在但无权」和「不存在」，那会把 id 是否有效泄露出去。
    messages = await run_db(
        lambda: chat_store.load_messages(
            conversation_id,
            limit + 1,
            user_id=owner,
            recent=True,
            before=before,
        )
    )
    if not messages:
        if before is not None and await run_db(
            lambda: chat_store.load_messages(
                conversation_id,
                1,
                user_id=owner,
            )
        ):
            return {"id": conversation_id, "messages": [], "next_before": None}
        return JSONResponse(
            status_code=404, content={"code": "NOT_FOUND", "message": "会话不存在或没有消息"}
        )
    next_before = None
    if len(messages) > limit:
        # 读库多取的一条已经排在最前面。去掉它，再用本页最早 ID 作为排他的下一页边界。
        messages = messages[1:]
        next_before = messages[0]["id"]
    return {"id": conversation_id, "messages": messages, "next_before": next_before}
