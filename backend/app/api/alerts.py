"""告警详情、处置记录和基于采样的恢复核验。"""

import json
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.alerts import policy, store
from app.core.auth import AuthContext, AuthError, resolve
from app.core.config import get_settings
from app.store.session import run_db
from app.tools import registry

router = APIRouter(tags=["alerts"])
AlertId = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]


async def auth_for(request: Request) -> AuthContext:
    try:
        return await run_db(lambda: resolve(request.headers.get("X-API-Key", "")))
    except AuthError as exc:
        raise HTTPException(401, str(exc)) from None


async def load_alert(alert_id: str, auth: AuthContext):
    clusters = policy.permitted_clusters(auth, get_settings())
    job = await run_db(lambda: store.get_job(alert_id, clusters)) if clusters else None
    if job is None:
        raise HTTPException(404, "告警不存在")
    return job


def require_operator(auth: AuthContext) -> None:
    if auth.shared and "alert_operate" not in auth.permissions:
        raise HTTPException(403, "当前身份没有告警处置权限")


@router.get("/alerts")
async def alerts(request: Request, limit: int = Query(30, ge=1, le=100)):
    auth = await auth_for(request)
    settings = get_settings()
    clusters = policy.permitted_clusters(auth, settings)
    rows = await run_db(lambda: store.list_jobs(clusters, limit)) if clusters else []
    return {"enabled": settings.alert_enabled, "items": [store.job_public(job) for job in rows]}


@router.get("/alerts/{alert_id}")
async def detail(alert_id: AlertId, request: Request):
    auth = await auth_for(request)
    job = await load_alert(alert_id, auth)
    action, recovery = await run_db(lambda: store.latest_history(job))
    history = await run_db(lambda: store.list_history(job))
    return {
        **store.job_public(job),
        "question": policy.question_for(job),
        "report": json.loads(job.report or "{}"),
        "action": action,
        "recovery": recovery,
        "history": history,
        "can_operate": not auth.shared or "alert_operate" in auth.permissions,
    }


class ActionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    decision: str = Field(min_length=1, max_length=500)
    action: str = Field(min_length=1, max_length=2000)
    acted_at: AwareDatetime


@router.post("/alerts/{alert_id}/actions", status_code=201)
async def record_action(alert_id: AlertId, data: ActionInput, request: Request):
    auth = await auth_for(request)
    job = await load_alert(alert_id, auth)
    require_operator(auth)
    if (
        not job.triggered_at.replace(tzinfo=timezone.utc)
        <= data.acted_at
        <= datetime.now(timezone.utc)
    ):
        raise HTTPException(422, "处置时间须在告警触发与当前时间之间")
    try:
        return await run_db(
            lambda: store.record_history(job, "action", auth.actor, data.model_dump(mode="json"))
        )
    except store.Conflict as exc:
        raise HTTPException(409, str(exc)) from None


class RecoveryWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_at: AwareDatetime
    end_at: AwareDatetime


@router.post("/alerts/{alert_id}/recovery", status_code=201)
async def verify_recovery(alert_id: AlertId, window: RecoveryWindow, request: Request):
    auth = await auth_for(request)
    job = await load_alert(alert_id, auth)
    require_operator(auth)
    action, _ = await run_db(lambda: store.latest_history(job))
    if job.closed_at or not action:
        raise HTTPException(409, "请先记录本次实际处置")
    acted_at = datetime.fromisoformat(action["acted_at"])
    # 只验证处置后的一段采样，避免把处置前已经正常的曲线当成恢复证据。
    if (
        window.start_at < acted_at
        or window.end_at > datetime.now(timezone.utc)
        or not timedelta(0) < window.end_at - window.start_at <= timedelta(hours=1)
    ):
        raise HTTPException(422, "复查须在实际处置后且截至当前，窗口最长一小时")

    scope = policy.scope_for(job, (window.start_at, window.end_at))
    ctx = auth.tool_context(scope=scope)
    ctx.evidence_source = job.evidence_source
    result = await registry.dispatch(
        "cm_tsquery",
        {
            "cluster": job.cluster,
            "entity_type": "ROLE",
            "entity_name": job.role,
            "metric": policy.RECOVERY_METRIC,
            "start_at": scope.start_at,
            "end_at": scope.end_at,
        },
        ctx,
    )
    data = result.get("data") or {}
    # 恢复由有界 SQL 和阈值计算，模型生成的诊断结论不参与判定。
    threshold = get_settings().alert_recovery_max_ms
    count = data.get("sample_count", 0)
    sampling = (data.get("sampling") or {}).get("status")
    if "code" in result:
        state = "missing" if result.get("reason") == "no_data" else "error"
    elif count < 3 or sampling != "within_gap":
        state = "insufficient_samples"
    else:
        state = "passed" if data["peak"] <= threshold else "above_threshold"
    payload = {
        **window.model_dump(mode="json"),
        "action_id": job.action_id,
        "metric": policy.RECOVERY_METRIC,
        "passed": state == "passed",
        "state": state,
        "samples": count,
        "peak": data.get("peak"),
        "threshold": threshold,
        "latest_sample_at": data.get("latest_sample_at"),
        "evidence_id": result.get("evidence_id"),
        "error_code": result.get("code"),
    }
    try:
        return await run_db(lambda: store.record_history(job, "recovery", auth.actor, payload))
    except store.Conflict as exc:
        raise HTTPException(409, str(exc)) from None


class CloseInput(BaseModel):
    recovery_id: str = Field(pattern=r"^[0-9a-f]{32}$")


@router.post("/alerts/{alert_id}/close")
async def close_alert(alert_id: AlertId, data: CloseInput, request: Request):
    auth = await auth_for(request)
    job = await load_alert(alert_id, auth)
    require_operator(auth)
    try:
        await run_db(lambda: store.close(job, data.recovery_id, auth.actor))
    except store.Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    return {"id": job.id, "closed": True}
