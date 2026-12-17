"""按对象找出写块或等待内存的峰值，再读同一采样点的其他指标。"""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, func, select

from app.infra import HDFS, YARN, Profile
from app.store.models import MetricPoint
from app.store.monitoring import max_sample_gap, monitoring_session, uses_starrocks
from app.store.session import run_db
from app.tools.base import ToolContext, ToolInputError, ToolNoData, ToolResult, tool
from app.tools.execution import observation_id
from app.tools.time_window import (
    TS_QUERY_MAX_MINUTES,
    resolve_time_window,
    sample_coverage,
    storage_time,
    window_data,
)


class Window(BaseModel):
    # 拼错队列/角色参数时不能悄悄退化成全局查询。
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    cluster: str = Field(min_length=1, max_length=64)
    minutes: int = Field(default=60, ge=1, le=TS_QUERY_MAX_MINUTES)
    start_at: datetime | None = Field(default=None, description="含起点，ISO带时区")
    end_at: datetime | None = Field(default=None, description="不含终点，ISO带时区")
    top_k: int = Field(default=5, ge=1, le=10)


class DataNodeParams(Window):
    datanode: str | None = Field(
        default=None, min_length=1, max_length=128, description="精确角色名"
    )


class QueueParams(Window):
    queue: str | None = Field(
        default=None, min_length=1, max_length=128, description="完整队列名，例如 root.etl"
    )


def _statement(
    profile: Profile, cluster: str, entity: str | None, start: datetime, end: datetime, top_k: int
):
    point = MetricPoint
    names = profile.metrics
    filters = [
        point.cluster_name == cluster,
        point.entity_type == profile.entity_type,
        point.metric.in_(names),
        point.ts >= start,
        point.ts < end,
    ]
    if entity is not None:
        filters.append(point.entity_name == entity)

    # 先按对象与采样时刻转成一行。不能分别取每列的全窗最大值，
    # 例如 9:00 的待分配内存和 9:30 的可用内存可能从未同时出现。
    columns = []
    for name in names:
        value = case((point.metric == name, point.value))
        columns.append(func.max(value).label(name))
        # 采集重试可能重复写同一个值。仅在同一时刻出现不同值时标为冲突。
        differs = func.min(value) != func.max(value)
        columns.append(case((differs, 1), else_=0).label("bad_" + name))
    samples = (
        select(
            point.entity_name.label("entity"),
            point.ts,
            *columns,
        )
        .where(*filters)
        .group_by(point.entity_name, point.ts)
        .subquery()
    )

    # 同一峰值以首次出现为准，与 cm_tsquery 的 peak_at 一致。
    primary = samples.c[profile.primary]
    by_entity = samples.c.entity
    ordered = (
        select(
            samples,
            func.row_number()
            .over(partition_by=by_entity, order_by=[primary.desc(), samples.c.ts])
            .label("rn"),
            func.max(samples.c.ts).over(partition_by=by_entity).label("latest"),
            # 任意时刻的主指标冲突都可能改写排名，不能偷偷换用该对象的第二高读数。
            func.max(samples.c["bad_" + profile.primary])
            .over(partition_by=by_entity)
            .label("invalid"),
        )
        .where(primary.is_not(None))
        .subquery()
    )
    # 一个对象只留一行后再计数。有效对象排在前面，冲突项不能占用 top_k 名额。
    excluded = func.sum(ordered.c.invalid).over().label("excluded")
    return (
        select(ordered, excluded)
        .where(ordered.c.rn == 1)
        .order_by(ordered.c.invalid, ordered.c[profile.primary].desc(), ordered.c.entity)
        .limit(top_k + 1)
    )


async def _read(
    ctx: ToolContext,
    profile: Profile,
    entity: str | None,
    *,
    cluster: str,
    minutes: int,
    top_k: int,
    start_at: datetime | None,
    end_at: datetime | None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=TS_QUERY_MAX_MINUTES)
    utc = uses_starrocks(ctx, "metric")
    stmt = _statement(
        profile, cluster, entity, storage_time(start, utc=utc), storage_time(end, utc=utc), top_k
    )

    def query():
        with monitoring_session(ctx, "metric") as session:
            return session.execute(stmt).mappings().all()

    def local_time(ts: datetime) -> datetime:
        if utc:
            ts = ts.replace(tzinfo=timezone.utc)
        return ts.astimezone()

    rows = await run_db(query)
    data = dict(
        cluster=cluster,
        service=profile.service,
        entity_type=profile.entity_type,
        metric=profile.primary,
        requested_entity=entity,
        **window_data(start, end),
        latest_sample_at=None,
        items=[],
        has_more=False,
        note=profile.note,
    )
    if not rows:
        # requested_entity 保留原始筛选条件，空值表示查询了整个集群。
        if entity is not None:
            data["entity"] = entity
        raise ToolNoData(f"{profile.service} 在指定范围没有 {profile.primary} 样本", data)
    valid = [row for row in rows if not row["invalid"]]
    if not valid:
        raise ToolInputError("所有对象都存在同刻不同值的主指标，无法给出可靠排名")
    data["has_more"] = len(valid) > top_k
    excluded = int(rows[0]["excluded"])
    shown = valid[:top_k]
    data["latest_sample_at"] = local_time(max(row["latest"] for row in shown)).isoformat()
    max_gap = max_sample_gap()
    excluded_note = (
        f"主指标冲突，已排除 {excluded} 个对象，仅在有效对象中排名。" if excluded else ""
    )
    lagging = 0
    partial = 0
    for row in shown:
        latest = local_time(row["latest"])
        sampling = sample_coverage(end, latest, max_gap)
        if sampling["status"] == "lagging":
            lagging += 1
        # 峰值时刻缺少伴随指标保留为 None。异值冲突也不选边，另外给出原因。
        related = {}
        conflicts = []
        for name in profile.related:
            if row["bad_" + name]:
                conflicts.append(name)
                related[name] = None
            else:
                related[name] = row[name]
        item = dict(
            entity=row["entity"],
            peak=row[profile.primary],
            peak_at=local_time(row["ts"]).isoformat(),
            latest_sample_at=latest.isoformat(),
            sampling=sampling,
            at_peak=related,
        )
        warning = excluded_note
        if conflicts:
            partial += 1
            warning += f"同刻读数冲突，已隐藏 {', '.join(conflicts)}。"
        if warning:
            item["quality_warning"] = warning
        data["items"].append(item)
    first = data["items"][0]
    summary = (
        f"{excluded_note}{profile.service} 的 {profile.primary} 最高为 {first['peak']}，"
        f"对象 {first['entity']}，首次出现在 {first['peak_at']}。{profile.note}"
    )
    if partial:
        summary += f"有 {partial} 个对象存在伴随读数冲突。"
    if lagging:
        summary += f"有 {lagging} 个对象采样滞后，窗口后段状态待核实。"
    filters = {"cluster": cluster, "entity": entity, "top_k": top_k, "starrocks": utc}
    ref = observation_id(
        f"infra:{cluster}:{profile.primary}", start=start, end=end, filters=filters, data=data
    )
    return ToolResult(summary=summary, data=data, evidence_id=ref)


@tool(
    name="hdfs_datanode_io",
    params=DataNodeParams,
    fixed_window_read=True,
    description="HDFS DataNode 写块平均耗时峰值排名及同时刻读块、ACK耗时(ms)。最长120分钟。",
)
async def hdfs_datanode_io(ctx: ToolContext, datanode: str | None, **window) -> ToolResult:
    return await _read(ctx, HDFS, datanode, **window)


@tool(
    name="yarn_queue_pressure",
    params=QueueParams,
    fixed_window_read=True,
    description="YARN 队列待分配内存峰值排名及同时刻可用/已分配内存、待分配容器、等待应用。最长120分钟。",
)
async def yarn_queue_pressure(ctx: ToolContext, queue: str | None, **window) -> ToolResult:
    return await _read(ctx, YARN, queue, **window)
