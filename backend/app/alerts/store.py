"""诊断任务、消费游标及人工状态的提交边界。"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.alerts import policy
from app.alerts.source import EventRow
from app.core.config import Settings
from app.store import chat_store
from app.store.models import AlertCursor, AlertHistory, AlertJob
from app.store.session import session_scope


class Conflict(ValueError):
    pass


def cursor_for(settings: Settings) -> int:
    with session_scope() as db:
        position = db.get(AlertCursor, settings.alert_feed_key)
        if position is not None:
            return position.seq
    try:
        with session_scope() as db:
            db.add(AlertCursor(feed=settings.alert_feed_key, seq=settings.alert_start_seq))
        return settings.alert_start_seq
    except IntegrityError:
        with session_scope() as db:
            return db.get(AlertCursor, settings.alert_feed_key).seq


def _upstream_time(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def accept_page(
    rows: list[dict],
    after: int,
    clusters: set[str],
    settings: Settings,
    evidence_source: str,
    *,
    now: datetime | None = None,
) -> dict:
    now = now or policy.utc_now()
    stats = {
        "read": len(rows),
        "queued": 0,
        "duplicates": 0,
        "recovered": 0,
        "ignored": 0,
        "stale_cursor": False,
    }
    if not rows:
        return stats
    last = after
    for raw in rows:
        seq = raw.get("seq")
        if type(seq) is not int or not last < seq < 2**63:
            raise ValueError("告警来源的 seq 必须严格递增")
        last = seq

    with session_scope() as db:
        # 先争夺这段游标。写任务失败时事务一起回滚，下轮重新处理相同页。
        watermark = db.execute(
            update(AlertCursor)
            .where(
                AlertCursor.feed == settings.alert_feed_key,
                AlertCursor.seq == after,
            )
            .values(seq=last)
        )
        if watermark.rowcount != 1:
            stats["stale_cursor"] = True
            return stats
        for raw in rows:
            try:
                event = EventRow.model_validate(raw)
            except ValidationError:
                stats["ignored"] += 1
                continue
            if event.cluster_name not in clusters or event.rule != policy.RULE:
                stats["ignored"] += 1
                continue
            triggered = _upstream_time(event.triggered_at)
            identity = json.dumps(
                [settings.alert_feed_key, event.source, event.event_id], ensure_ascii=False
            )
            key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
            job = db.get(AlertJob, key)
            if job is not None:
                if (job.cluster, job.service, job.role, job.triggered_at) != (
                    event.cluster_name,
                    event.service_name,
                    event.role_name,
                    triggered,
                ):
                    stats["ignored"] += 1
                elif event.state == "recovered" and job.monitor_state != "recovered":
                    job.monitor_state = "recovered"
                    stats["recovered"] += 1
                else:
                    stats["duplicates"] += 1
                continue
            if (
                event.state != "firing"
                or event.severity != "critical"
                or not now - timedelta(minutes=settings.alert_max_age_minutes) <= triggered <= now
            ):
                stats["ignored"] += 1
                continue
            db.add(
                AlertJob(
                    id=key,
                    source=event.source,
                    event_id=event.event_id,
                    cluster=event.cluster_name,
                    service=event.service_name,
                    role=event.role_name,
                    triggered_at=triggered,
                    monitor_state="firing",
                    evidence_source=evidence_source,
                    status="queued",
                    created_at=now,
                    available_at=now,
                )
            )
            stats["queued"] += 1
    return stats


def claim(
    clusters: set[str], settings: Settings, *, now: datetime | None = None
) -> AlertJob | None:
    now = now or policy.utc_now()
    # available_at 在排队时表示可重试时间。领取后它是租约截止时间，超时的任务可被再次领取。
    due = (
        AlertJob.cluster.in_(clusters),
        AlertJob.status.in_(("queued", "running")),
        AlertJob.available_at <= now,
    )
    with session_scope() as db:
        db.execute(
            update(AlertJob)
            .where(*due, AlertJob.attempts >= settings.alert_max_attempts)
            .values(
                status="failed",
                lease_token="",
                report=json.dumps({"reason": "lease_expired"}),
            )
        )
        candidates = list(
            db.scalars(
                select(AlertJob.id)
                .where(
                    *due,
                    AlertJob.attempts < settings.alert_max_attempts,
                )
                .order_by(AlertJob.available_at, AlertJob.id)
                .limit(10)
            )
        )
    for key in candidates:
        with session_scope() as db:
            token = uuid4().hex
            # 列表可能同时被多个 Worker 读到。领取条件放在 UPDATE 里重新判断，只有一方能获得租约。
            changed = db.execute(
                update(AlertJob)
                .where(
                    AlertJob.id == key,
                    *due,
                    AlertJob.attempts < settings.alert_max_attempts,
                )
                .values(
                    status="running",
                    attempts=AlertJob.attempts + 1,
                    lease_token=token,
                    available_at=now + timedelta(seconds=settings.diagnosis_timeout + 30),
                )
            )
            if changed.rowcount == 1:
                return db.get(AlertJob, key)
    return None


def finish(
    job: AlertJob,
    *,
    status: str,
    report: dict,
    question: str = "",
    final: dict | None = None,
    meta: dict | None = None,
    notify: bool = False,
    now: datetime | None = None,
) -> bool:
    now = now or policy.utc_now()
    with session_scope() as db:
        # 锁定这次领取。会话落库失败时，状态也随同回滚，租约到期后可重试。
        changed = db.execute(
            update(AlertJob)
            .where(
                AlertJob.id == job.id,
                AlertJob.status == "running",
                AlertJob.lease_token == job.lease_token,
                AlertJob.available_at > now,
            )
            .values(
                status=status,
                lease_token="",
                report=json.dumps(report, ensure_ascii=False, default=str),
                notification="sending" if notify else "",
                available_at=now + timedelta(seconds=10) if status == "queued" else now,
            )
        )
        if changed.rowcount != 1:
            return False
        if question:
            cid = chat_store.stage_turn(db, "", policy.incident_owner(job), question, final, meta)
            db.get(AlertJob, job.id).conversation_id = cid
    return True


def mark_notified(key: str, status: str) -> None:
    with session_scope() as db:
        db.execute(
            update(AlertJob)
            .where(AlertJob.id == key, AlertJob.notification == "sending")
            .values(notification=status)
        )


def list_jobs(clusters: set[str], limit: int) -> list[AlertJob]:
    with session_scope() as db:
        return list(
            db.scalars(
                select(AlertJob)
                .where(AlertJob.cluster.in_(clusters))
                .order_by(AlertJob.triggered_at.desc(), AlertJob.id.desc())
                .limit(limit)
            )
        )


def get_job(key: str, clusters: set[str]) -> AlertJob | None:
    with session_scope() as db:
        return db.scalar(select(AlertJob).where(AlertJob.id == key, AlertJob.cluster.in_(clusters)))


def job_public(job: AlertJob) -> dict:
    return {
        "id": job.id,
        "cluster": job.cluster,
        "service": job.service,
        "role": job.role,
        "source": job.source,
        "event_id": job.event_id,
        "rule": policy.RULE,
        "severity": "critical",
        "triggered_at": policy.utc_iso(job.triggered_at),
        "received_at": policy.utc_iso(job.created_at),
        "status": job.status,
        "attempts": job.attempts,
        "monitor_state": job.monitor_state,
        "conversation_id": job.conversation_id,
        "closed_at": policy.utc_iso(job.closed_at),
        "closed_by": job.closed_by,
        "notification": job.notification,
    }


def history_public(row: AlertHistory | None) -> dict | None:
    if row is None:
        return None
    return {
        "id": row.id,
        "kind": row.kind,
        "actor": row.actor,
        "created_at": policy.utc_iso(row.created_at),
        **json.loads(row.payload),
    }


def latest_history(job: AlertJob) -> tuple[dict | None, dict | None]:
    with session_scope() as db:
        action = db.get(AlertHistory, job.action_id) if job.action_id else None
        recovery = db.get(AlertHistory, job.recovery_id) if job.recovery_id else None
        return history_public(action), history_public(recovery)


def list_history(job: AlertJob) -> list[dict]:
    with session_scope() as db:
        records = db.scalars(
            select(AlertHistory)
            .where(AlertHistory.alert_id == job.id)
            .order_by(AlertHistory.created_at.desc(), AlertHistory.id.desc())
            .limit(20)
        )
        return [history_public(row) for row in records]


def record_history(job: AlertJob, kind: str, actor: str, payload: dict) -> dict:
    token = uuid4().hex
    # 新处置对应一次新的核验，旧核验保留在历史中。CAS 检查可拦住并行核验提交旧处置的结果。
    values = (
        {"action_id": token, "recovery_id": None} if kind == "action" else {"recovery_id": token}
    )
    with session_scope() as db:
        changed = db.execute(
            update(AlertJob)
            .where(
                AlertJob.id == job.id,
                AlertJob.closed_at.is_(None),
                AlertJob.action_id == job.action_id,
                AlertJob.recovery_id == job.recovery_id,
            )
            .values(**values)
        )
        if changed.rowcount != 1:
            raise Conflict("告警状态已更新，请刷新后重试")
        row = AlertHistory(
            id=token,
            alert_id=job.id,
            kind=kind,
            actor=actor,
            created_at=policy.utc_now(),
            payload=json.dumps(payload, ensure_ascii=False, default=str),
        )
        db.add(row)
        return history_public(row)


def close(job: AlertJob, recovery_id: str, actor: str) -> None:
    with session_scope() as db:
        recovery = db.get(AlertHistory, recovery_id)
        if (
            job.recovery_id != recovery_id
            or recovery is None
            or recovery.alert_id != job.id
            or not json.loads(recovery.payload).get("passed")
        ):
            raise Conflict("请先通过本次处置对应的恢复校验")
        changed = db.execute(
            update(AlertJob)
            .where(
                AlertJob.id == job.id,
                AlertJob.closed_at.is_(None),
                AlertJob.recovery_id == recovery_id,
                AlertJob.status.in_(("reported", "needs_review", "failed")),
            )
            .values(closed_at=policy.utc_now(), closed_by=actor)
        )
        if changed.rowcount != 1:
            raise Conflict("告警状态已更新，请刷新确认")
