# -*- coding: utf-8 -*-
"""CM 相关工具：全部查数据库，不直连 Cloudera Manager。

为什么查库而不是直连 CM：
  1. 生产里 CM 是同步接口，一次诊断要查十几个指标，直连会把响应时间拖到几十秒
  2. 本地没有生产环境，但可以造同样形状的库 —— 本地验证过的逻辑，生产不用重写
  3. 采集器可以慢慢拉、失败重试；Agent 只负责读，读不到就是「没数据」而不是「超时」

每个工具都必须产出 evidence_id，结论要能追溯回具体的那几行数据。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.core.config import get_settings
from app.store.models import Cluster, CollectionState, Event, LogEntry, MetricPoint, Role, Service
from app.store.monitoring import max_sample_gap, monitoring_session, uses_starrocks
from app.store.session import run_db, session_scope
from app.tools.base import ToolContext, ToolInputError, ToolNoData, ToolResult, tool
from app.tools.execution import observation_id
from app.tools.log_window import (
    LogWindowParams,
    evidence_row_id,
    fits_log_payload,
    log_columns,
    log_filters,
    log_preview,
    row_evidence_id,
)
from app.tools.time_window import (
    TS_QUERY_MAX_MINUTES,
    resolve_time_window,
    sample_coverage,
    storage_time,
    window_data,
)


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符。

    不做这一步的话，用户传一个 % 就等于匹配全表 —— 不是注入（参数是绑定的），
    但会把一次「查某个关键词」变成全表扫描。配合 escape 参数使用。
    """
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M")


# ============================================================================
# 1. 集群健康总览
# ============================================================================
class ClusterHealthParams(BaseModel):
    cluster: str = Field(description="集群名，例如 cdp-demo")


@tool(
    name="cm_cluster_health",
    description=(
        "查询一个 CDP 集群的整体健康：各服务的健康状态、不健康的角色实例、最近的事件。"
        "排查任何问题都应该先看一眼这里，确认「坏了什么、什么时候开始坏的」。"
    ),
    params=ClusterHealthParams,
)
async def cm_cluster_health(ctx: ToolContext, cluster: str) -> ToolResult:
    ctx.ensure_cluster(cluster)
    since = datetime.now() - timedelta(hours=2)

    def _query() -> tuple[dict, list[dict], list[dict], list[dict]]:
        with session_scope() as s:
            info = s.scalar(select(Cluster).where(Cluster.name == cluster))
            if info is None:
                raise ToolInputError("库里没有集群 " + cluster)

            services = s.scalars(
                select(Service).where(Service.cluster_name == cluster).order_by(Service.name)
            ).all()
            bad_roles = s.scalars(
                select(Role).where(
                    Role.cluster_name == cluster,
                    Role.health_summary.in_(["BAD", "CONCERNING"]),
                )
            ).all()
            events = s.scalars(
                select(Event)
                .where(Event.cluster_name == cluster, Event.ts >= since)
                .order_by(Event.ts.desc())
                .limit(20)
            ).all()

            cluster_info = {
                "cdp_version": info.cdp_version or "?",
                "cm_version": info.cm_version or "?",
            }
            collection = s.get(CollectionState, cluster)
            if collection is not None:
                sampled = collection.last_success_at
                freshness = "missing"
                if sampled is not None:
                    age = datetime.now(timezone.utc).replace(tzinfo=None) - sampled
                    freshness = (
                        "lagging"
                        if age.total_seconds() > get_settings().metric_max_gap_seconds
                        else "fresh"
                    )
                cluster_info["collection"] = {
                    "status": collection.status,
                    "batch_id": collection.batch_id,
                    "observed_at": sampled.replace(tzinfo=timezone.utc).isoformat()
                    if sampled
                    else None,
                    "freshness": freshness,
                }
            svc_rows = [
                {
                    "service": x.name,
                    "type": x.type,
                    "version": x.version,
                    "state": x.state,
                    "health": x.health_summary,
                }
                for x in services
            ]
            role_rows = [
                {"role": x.name, "type": x.type, "host": x.host_name, "health": x.health_summary}
                for x in bad_roles
            ]
            evt_rows = [
                {"ts": _iso(e.ts), "severity": e.severity, "entity": e.entity, "content": e.content}
                for e in events
            ]
            latest_event_at = events[0].ts.astimezone().isoformat() if events else None
            cluster_info["latest_event_at"] = latest_event_at
            return cluster_info, svc_rows, role_rows, evt_rows

    cluster_info, svc_rows, role_rows, evt_rows = await run_db(_query)

    bad_services = [r for r in svc_rows if r["health"] != "GOOD"]
    summary = (
        "集群 "
        + cluster
        + "（CDP "
        + cluster_info["cdp_version"]
        + " / CM "
        + cluster_info["cm_version"]
        + "）："
        + str(len(svc_rows))
        + " 个服务，其中 "
        + str(len(bad_services))
        + " 个不健康；"
        + str(len(role_rows))
        + " 个角色异常。"
    )
    if bad_services:
        summary += " 异常服务：" + "、".join(r["service"] for r in bad_services) + "。"
    if role_rows:
        summary += " 异常角色：" + "、".join(r["role"] for r in role_rows) + "。"

    collection = cluster_info.get("collection")
    if collection is not None and collection["freshness"] != "fresh":
        summary += " 当前缺少新鲜的采集快照，请核对观测时间。"
    snapshot_info = {"collection": collection} if collection is not None else {}
    return ToolResult(
        summary=summary,
        data={
            "cluster": cluster,
            "services": svc_rows,
            "unhealthy_roles": role_rows,
            "recent_events": evt_rows,
            "events_window_hours": 2,
            "latest_event_at": cluster_info["latest_event_at"],
            "snapshot_note": "服务与角色健康度来自数据库最近一次采集快照，事件仅回看最近 2 小时。",
            **snapshot_info,
        },
        evidence_id="health:" + cluster + ":" + _iso(datetime.now()),
    )


# ============================================================================
# 2. 服务与角色状态
# ============================================================================
class ServiceStatusParams(BaseModel):
    cluster: str = Field(description="集群名")
    service: str = Field(description="服务名，例如 HBASE-1 / IMPALA-1 / HDFS-1 / YARN-1")


@tool(
    name="cm_service_status",
    description=(
        "查询某个服务下所有角色实例的状态和健康度，以及该服务最近的告警事件。"
        "用于把「服务整体不健康」缩小到「具体哪个实例出问题」。"
    ),
    params=ServiceStatusParams,
)
async def cm_service_status(ctx: ToolContext, cluster: str, service: str) -> ToolResult:
    ctx.ensure_cluster(cluster)
    since = datetime.now() - timedelta(hours=2)

    def _query() -> tuple[dict, list[dict], list[dict], str | None]:
        with session_scope() as s:
            svc = s.scalar(
                select(Service).where(Service.cluster_name == cluster, Service.name == service)
            )
            if svc is None:
                names = s.scalars(select(Service.name).where(Service.cluster_name == cluster)).all()
                raise ToolInputError(
                    "集群 " + cluster + " 下没有服务 " + service + "，可用：" + "、".join(names)
                )

            roles = s.scalars(
                select(Role)
                .where(Role.cluster_name == cluster, Role.service_name == service)
                .order_by(Role.name)
            ).all()
            events = s.scalars(
                select(Event)
                .where(
                    Event.cluster_name == cluster,
                    Event.ts >= since,
                    Event.entity.in_([service] + [r.name for r in roles]),
                )
                .order_by(Event.ts.desc())
                .limit(20)
            ).all()

            role_rows = [
                {
                    "role": r.name,
                    "type": r.type,
                    "host": r.host_name,
                    "state": r.state,
                    "health": r.health_summary,
                }
                for r in roles
            ]
            evt_rows = [
                {"ts": _iso(e.ts), "severity": e.severity, "entity": e.entity, "content": e.content}
                for e in events
            ]
            svc_info = {
                "service": svc.name,
                "type": svc.type,
                "version": svc.version,
                "state": svc.state,
                "health": svc.health_summary,
            }
            latest_event_at = events[0].ts.astimezone().isoformat() if events else None
            return svc_info, role_rows, evt_rows, latest_event_at

    svc_info, role_rows, evt_rows, latest_event_at = await run_db(_query)

    bad = [r for r in role_rows if r["health"] != "GOOD"]
    summary = (
        service
        + "（"
        + svc_info["type"]
        + " "
        + svc_info["version"]
        + "）状态 "
        + svc_info["state"]
        + "，健康 "
        + svc_info["health"]
        + "；"
        + str(len(role_rows))
        + " 个角色，异常 "
        + str(len(bad))
        + " 个"
    )
    if bad:
        summary += "：" + "、".join(r["role"] + "(" + r["health"] + ")" for r in bad)
    summary += "。"

    return ToolResult(
        summary=summary,
        data={
            "service": svc_info,
            "roles": role_rows,
            "events": evt_rows,
            "events_window_hours": 2,
            "latest_event_at": latest_event_at,
            "snapshot_note": "服务与角色状态来自数据库最近一次采集快照，事件仅回看最近 2 小时。",
        },
        evidence_id="svc:" + cluster + ":" + service + ":" + _iso(datetime.now()),
    )


# ============================================================================
# 3. 时序指标
# ============================================================================


class TsQueryParams(BaseModel):
    cluster: str = Field(min_length=1, max_length=64, description="集群名")
    entity_type: str = Field(
        default="ROLE", max_length=16, description="CLUSTER / SERVICE / ROLE / HOST / QUEUE"
    )
    entity_name: str = Field(
        min_length=1, max_length=128, description="对象名，例如 hbase-REGIONSERVER-12"
    )
    metric: str = Field(
        min_length=1, max_length=64, description="指标名，例如 rpc_queue_len / memstore_size_mb"
    )
    minutes: int = Field(
        default=30, ge=5, le=TS_QUERY_MAX_MINUTES, description="未给绝对时间时的回看分钟数"
    )
    start_at: datetime | None = Field(default=None, description="包含的起点，ISO 8601，必须带时区")
    end_at: datetime | None = Field(default=None, description="不包含的终点，ISO 8601，必须带时区")


METRIC_PREVIEW_LIMIT = 25


@tool(
    name="cm_tsquery",
    description=(
        "查一个对象在指定窗口内的时序指标，返回最后样本、峰值及发生时间、变化趋势。"
        "传入与日志相同的 start_at 和 end_at 可以对照时间线；窗口最长 120 分钟。"
    ),
    params=TsQueryParams,
    fixed_window_read=True,
)
async def cm_tsquery(
    ctx: ToolContext,
    cluster: str,
    entity_type: str,
    entity_name: str,
    metric: str,
    minutes: int,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=TS_QUERY_MAX_MINUTES)
    data = window_data(start, end)
    data.update(
        {"cluster": cluster, "entity_type": entity_type, "entity": entity_name, "metric": metric}
    )
    max_gap = max_sample_gap()
    use_utc = uses_starrocks(ctx, "metric")
    entity_filters = (
        MetricPoint.cluster_name == cluster,
        MetricPoint.entity_type == entity_type,
        MetricPoint.entity_name == entity_name,
    )
    # 对象条件也用于空窗提示。真正取样时再附加指标名与包含起点、排除终点的范围。
    filters = (
        *entity_filters,
        MetricPoint.metric == metric,
        MetricPoint.ts >= storage_time(start, utc=use_utc),
        MetricPoint.ts < storage_time(end, utc=use_utc),
    )
    statement = select(MetricPoint.id, MetricPoint.ts, MetricPoint.value).where(*filters)

    def _query():
        with monitoring_session(ctx, "metric") as s:
            order = (MetricPoint.ts.asc(), MetricPoint.id.asc())
            # 展示上限是 25。多取一个点即可区分已取齐和需要抽样的窗口。
            head = statement.order_by(*order).limit(METRIC_PREVIEW_LIMIT + 1)
            rows = s.execute(head).all()
            if not rows:
                available = []
                if ctx.scope is None or not ctx.scope.target:
                    available = s.scalars(
                        select(MetricPoint.metric)
                        .where(*entity_filters)
                        .distinct()
                        .order_by(MetricPoint.metric)
                        .limit(16)
                    ).all()
                data.update(
                    {
                        "sample_count": 0,
                        "points": [],
                        "available_metrics": list(available),
                        "sampling": {"status": "missing", "max_gap_seconds": max_gap},
                    }
                )
                names = "、".join(available) or "（无数据）"
                raise ToolNoData(
                    f"{entity_name} 在指定窗口内没有 {metric}。该对象可用的指标：{names}", data
                )

            first_row = rows[0]
            count = len(rows)
            if count <= METRIC_PREVIEW_LIMIT:
                last_row = rows[-1]
                peak_row = first_row
                for row in rows:
                    if row.value > peak_row.value:
                        peak_row = row
            else:
                edge_count = METRIC_PREVIEW_LIMIT // 2
                tail = statement.order_by(MetricPoint.ts.desc(), MetricPoint.id.desc()).limit(
                    edge_count
                )
                tail_rows = s.execute(tail).all()
                last_row = tail_rows[0]
                # 峰值和总数沿用全窗的筛选条件，不能只在网页展示的首尾样本里找。
                peak_statement = statement.order_by(MetricPoint.value.desc(), *order).limit(1)
                peak_row = s.execute(peak_statement).one()
                count = s.scalar(select(func.count()).select_from(MetricPoint).where(*filters))
                # 先选前 12 点和末 12 点，再补上中间可能被省掉的真实峰值。
                selected = {}
                for row in rows[:edge_count]:
                    selected[row.id] = row
                for row in tail_rows:
                    selected[row.id] = row
                selected[peak_row.id] = peak_row
                rows = sorted(selected.values(), key=lambda row: (row.ts, row.id))
            return rows, first_row, last_row, peak_row, count

    rows, first_row, last_row, peak_row, count = await run_db(_query)

    points = []
    for row in rows:
        points.append({"ts": row.ts.astimezone().isoformat(), "value": row.value})
    first = first_row.value
    last = last_row.value
    peak = peak_row.value
    first_at = first_row.ts.astimezone().isoformat()
    last_sample = last_row.ts.astimezone()
    last_at = last_sample.isoformat()
    peak_at = peak_row.ts.astimezone().isoformat()
    if first == 0:
        trend = "从 0 变化到 " + str(last)
    else:
        change = (last - first) / abs(first) * 100
        # 首尾变化超过正负 5% 才归为上升或下降，其余归为基本持平。
        trend = (
            ("上升 " if change > 5 else "下降 " if change < -5 else "基本持平 ")
            + str(round(change, 1))
            + "%"
        )

    summary = (
        f"{entity_name} 的 {metric} 在指定窗口内有 {count} 个采样点。"
        f"窗口内最后样本 {last}（{last_at}），峰值 {peak}（{peak_at}）。"
        f"首个样本 {first}，{trend}。"
    )
    # 结束时间取本次查询窗口的 end，查询历史故障时也按当时的窗口衡量覆盖。
    sampling = sample_coverage(end, last_sample, max_gap)
    if sampling["status"] == "lagging":
        summary += "最后采样离窗口结束较远，窗口后段情况待核实。"
    data.update(
        {
            "points": points,
            "first": first,
            "last": last,
            "peak": peak,
            "first_sample_at": first_at,
            "latest_sample_at": last_at,
            "peak_at": peak_at,
            "sample_count": count,
            "points_truncated": count > len(points),
            "sampling": sampling,
        }
    )

    # 固定窗口里也会有补采样。将生效条件和观测内容分别编码，模型仍只复制一个 evidence_id。
    filters_for_id = {
        "cluster": cluster,
        "entity_type": entity_type,
        "entity": entity_name,
        "metric": metric,
        "starrocks": use_utc,
    }
    return ToolResult(
        summary=summary,
        data=data,
        evidence_id=observation_id(
            f"metric:{cluster}:{entity_type}:{entity_name}:{metric}",
            start=start,
            end=end,
            filters=filters_for_id,
            data=data,
        ),
    )


# ============================================================================
# 4. 日志检索
# ============================================================================
class QueryLogsParams(LogWindowParams):
    keyword: str = Field(
        default="", max_length=128, description="关键词，例如 RegionTooBusy / spill"
    )
    limit: int = Field(default=10, ge=1, le=50, description="最多返回几条")
    evidence_id: str = Field(default="", max_length=64, description="用 logrow: 证据编号精确查一条")


@tool(
    name="query_logs",
    description=(
        "按角色、时间窗、级别或关键词检索日志。"
        "也可用 log_summary 返回的 logrow: 证据编号精确查询一条。"
    ),
    params=QueryLogsParams,
)
async def query_logs(
    ctx: ToolContext,
    cluster: str,
    service: str,
    keyword: str,
    minutes: int,
    limit: int,
    role: str = "",
    level: str = "",
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    evidence_id: str = "",
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    window = None
    if not evidence_id or start_at is not None or end_at is not None:
        window = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
    filters = log_filters(
        cluster, service, role, level.strip().upper(), window, utc=uses_starrocks(ctx, "log")
    )
    if keyword:
        filters.append(LogEntry.message.like("%" + _escape_like(keyword) + "%", escape="\\"))
    if evidence_id:
        filters.append(LogEntry.id == evidence_row_id(evidence_id))

    preview_limit = 1200 if evidence_id else 320
    page_size = 1 if evidence_id else limit

    def _query():
        with monitoring_session(ctx, "log") as s:
            stmt = select(*log_columns(preview_limit)).where(*filters)
            stmt = stmt.order_by(LogEntry.ts.desc(), LogEntry.id.desc())
            return s.execute(stmt.limit(page_size + 1)).all()

    rows = await run_db(_query)

    data = {"cluster": cluster, "service": service, "role": role, "keyword": keyword}
    if window is not None:
        data.update(window_data(*window))
    if evidence_id and (not rows or row_evidence_id(rows[0]) != evidence_id):
        raise ToolNoData("该集群没有可用的对应日志证据，请确认本轮数据批次", data)
    if not rows:
        data["returned_count"] = 0
        raise ToolNoData("指定时间和筛选条件下没有日志", data)

    logs = []
    for row in rows[:page_size]:
        logs.append(log_preview(row, preview_limit))
    data.update({"logs": logs, "has_more": len(rows) > page_size})
    primary_id = evidence_id
    if not primary_id:
        primary_id = f"log:{cluster}:{service or 'ALL'}:{keyword or '*'}:{_iso(rows[0].ts)}"
    result = ToolResult(data=data, summary="", evidence_id=primary_id)
    logs = result.data["logs"]
    while True:
        result.data["returned_count"] = len(logs)
        result.summary = f"返回 {len(logs)} 条日志：" + logs[0]["message"][:80]
        result.evidence_ids = [log["evidence_id"] for log in logs]
        if fits_log_payload(result):
            return result
        if len(logs) > 1:
            logs.pop()
            result.data["has_more"] = True
        else:
            message = logs[0]["message"]
            if not message:
                raise ToolInputError("日志字段太长，请缩小查询范围")
            logs[0]["message"] = message[: len(message) // 2]
            logs[0]["message_truncated"] = True
