"""一次只读 CM 采集。采集结果成功时一起提交，失败时保留上次水位。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import isfinite
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.clients.cm import CMClient
from app.store.models import Cluster, CollectionState, MetricPoint, Role, Service
from app.store.session import session_scope
from app.tools.time_window import storage_time


class MetricMapping(BaseModel):
    source: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,127}$")
    target: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    role_type: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")
    scale: float = Field(default=1.0, gt=0, allow_inf_nan=False)


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("采集时间必须带时区")
    return value.astimezone(timezone.utc)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _state(cluster: str) -> CollectionState:
    try:
        with session_scope() as db:
            row = db.get(CollectionState, cluster)
            if row is None:
                row = CollectionState(cluster_name=cluster)
                db.add(row)
                db.flush()
        return row
    except IntegrityError:
        with session_scope() as db:
            row = db.get(CollectionState, cluster)
            if row is None:
                raise
            return row


async def _read(
    cm: CMClient, cluster: str, mappings: list[MetricMapping], start: datetime, end: datetime
):
    clusters = await cm.clusters()
    match = next((row for row in clusters if row["name"] == cluster), None)
    if match is None:
        raise ValueError("CM 没有目标集群")
    version = await cm.version()
    services = await cm.services(cluster)
    if not services:
        raise ValueError("CM 未返回任何服务")
    roles = {}
    for service in services:
        for role in await cm.roles(cluster, service["name"]):
            roles[role["name"]] = (service["name"], role)

    points = {}
    for mapping in mappings:
        query = f'select {mapping.source} where clusterName = "{cluster}" and roleType = "{mapping.role_type}"'
        response = await cm.timeseries(query, start.isoformat(), end.isoformat())
        for item in response:
            if item.get("warnings"):
                raise ValueError("CM 时序查询返回警告，水位未推进")
            for series in item["timeSeries"]:
                metadata = series["metadata"]
                role_name = metadata.get("attributes", {}).get("entityName")
                if metadata.get("metricName") != mapping.source or role_name not in roles:
                    continue
                if roles[role_name][1]["type"] != mapping.role_type or metadata.get(
                    "rollupUsed"
                ) not in (None, "RAW"):
                    continue
                for sample in series["data"]:
                    timestamp = _utc(datetime.fromisoformat(sample["timestamp"]))
                    value = float(sample["value"]) * mapping.scale
                    if start <= timestamp < end and isfinite(value):
                        points[(role_name, mapping.target, storage_time(timestamp))] = value
    return match, version, services, roles, points


def _commit(state: CollectionState, cluster: str, api_version: str, end: datetime, data) -> dict:
    match, version, services, roles, points = data
    batch = uuid4().hex
    watermark = max(end.replace(tzinfo=None), state.window_end or datetime.min)
    with session_scope() as db:
        changed = db.execute(
            update(CollectionState)
            .where(
                CollectionState.cluster_name == cluster,
                CollectionState.revision == state.revision,
            )
            .values(
                revision=state.revision + 1,
                status="ok",
                batch_id=batch,
                last_attempt_at=_now(),
                last_success_at=_now(),
                window_end=watermark,
                points=len(points),
            )
        )
        if changed.rowcount != 1:
            raise RuntimeError("集群刚被另一个采集任务更新")
        row = db.scalar(select(Cluster).where(Cluster.name == cluster))
        if row is None:
            row = Cluster(name=cluster)
            db.add(row)
        row.display_name = match.get("displayName") or cluster
        row.cdp_version = match.get("fullVersion") or ""
        row.cm_version = version
        row.cm_api_version = api_version
        db.execute(delete(Role).where(Role.cluster_name == cluster))
        db.execute(delete(Service).where(Service.cluster_name == cluster))
        for service in services:
            db.add(
                Service(
                    cluster_name=cluster,
                    name=service["name"],
                    type=service["type"],
                    state=service.get("serviceState", ""),
                    health_summary=service.get("healthSummary", ""),
                )
            )
        for name, (service, role) in roles.items():
            db.add(
                Role(
                    cluster_name=cluster,
                    service_name=service,
                    name=name,
                    type=role["type"],
                    host_name=role.get("hostRef", {}).get("hostname", ""),
                    state=role.get("roleState", ""),
                    health_summary=role.get("healthSummary", ""),
                )
            )
        if points:
            keys = {(role, metric) for role, metric, _ in points}
            start_ts = min(ts for _, _, ts in points)
            end_ts = max(ts for _, _, ts in points)
            for role, metric in keys:
                rows = db.scalars(
                    select(MetricPoint).where(
                        MetricPoint.cluster_name == cluster,
                        MetricPoint.entity_type == "ROLE",
                        MetricPoint.entity_name == role,
                        MetricPoint.metric == metric,
                        MetricPoint.ts.between(start_ts, end_ts),
                    )
                )
                for old in rows:
                    key = (role, metric, old.ts)
                    if key in points:
                        old.value = points.pop(key)
            for (role, metric, timestamp), value in points.items():
                db.add(
                    MetricPoint(
                        cluster_name=cluster,
                        entity_type="ROLE",
                        entity_name=role,
                        metric=metric,
                        ts=timestamp,
                        value=value,
                    )
                )
        return {
            "status": "ok",
            "batch_id": batch,
            "window_end": end.isoformat(),
            "services": len(services),
            "roles": len(roles),
            "new_points": len(points),
        }


async def collect(
    cm: CMClient,
    cluster: str,
    mappings: list[MetricMapping],
    *,
    end_at: datetime,
    start_at: datetime | None = None,
) -> dict:
    import re

    if not re.fullmatch(r"[A-Za-z0-9_. -]{1,64}", cluster) or not 1 <= len(mappings) <= 32:
        raise ValueError("集群名或指标清单无效")
    if len({(m.target, m.role_type) for m in mappings}) != len(mappings):
        raise ValueError("同一角色类型的指标不能重复映射")
    state = _state(cluster)
    end = _utc(end_at)
    if start_at is not None:
        start = _utc(start_at)
    elif state.window_end is None:
        start = end - timedelta(minutes=30)
    else:
        start = state.window_end.replace(tzinfo=timezone.utc) - timedelta(minutes=10)
    if not timedelta(0) < end - start <= timedelta(days=1):
        raise ValueError("单批最多采集 24 小时，历史恢复请分段指定窗口")
    try:
        data = await _read(cm, cluster, mappings, start, end)
        return _commit(state, cluster, cm.api_version, end, data)
    except Exception:
        with session_scope() as db:
            db.execute(
                update(CollectionState)
                .where(
                    CollectionState.cluster_name == cluster,
                    CollectionState.revision == state.revision,
                )
                .values(status="failed", last_attempt_at=_now(), revision=state.revision + 1)
            )
        raise
