# -*- coding: utf-8 -*-
"""深入分析工具：日志聚类、查询画像、单查询详情、双实体对比。

这四个是「定位到具体对象之后」才用的——前面几组工具负责缩小范围，
这一组负责把最后一段坐实：
  - 日志里到底在刷什么错（log_summary）
  - 是谁在用集群（impala_pool_stats）
  - 那条慢 SQL 长什么样（impala_query_detail）
  - 异常节点和正常节点差多少（metric_compare）
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field
from sqlalchemy import case, func, select

from app.store.models import ImpalaQuery, LogEntry, MetricPoint
from app.store.monitoring import monitoring_session, uses_starrocks
from app.store.session import run_db, session_scope
from app.tools.base import ToolContext, ToolInputError, ToolNoData, ToolResult, tool
from app.tools.cm_tools import _escape_like, _iso
from app.tools.log_window import (
    LogWindowParams,
    fits_log_payload,
    log_columns,
    log_filters,
    log_preview,
)
from app.tools.time_window import resolve_time_window, storage_time, window_data


class LogSummaryParams(LogWindowParams):
    top_k: int = Field(default=5, ge=1, le=20, description="每组样本条数，以 2 条为上限")


@tool(
    name="log_summary",
    description=(
        "按服务和级别统计指定窗口的日志，返回完整计数和少量样本。"
        "保留窗口内最早的 ERROR/FATAL；可用样本证据编号通过 query_logs 查详情。"
    ),
    params=LogSummaryParams,
)
async def log_summary(
    ctx: ToolContext,
    cluster: str,
    minutes: int,
    service: str,
    level: str,
    top_k: int,
    role: str = "",
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    window = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
    level = level.strip().upper()
    filters = log_filters(cluster, service, role, level, window, utc=uses_starrocks(ctx, "log"))
    data = {"cluster": cluster, "service": service, "role": role, "level": level}
    data.update(window_data(*window))
    group_limit = 5
    preview_limit = 160

    def _query():
        with monitoring_session(ctx, "log") as s:
            count = func.count()
            total = s.scalar(select(count).select_from(LogEntry).where(*filters))
            if not total:
                data.update({"total": 0, "groups": []})
                raise ToolNoData("指定时间和筛选条件下没有日志", data)

            grouped = select(
                LogEntry.service_name,
                LogEntry.level,
                count,
                func.min(LogEntry.ts),
                func.max(LogEntry.ts),
            )
            grouped = grouped.where(*filters).group_by(LogEntry.service_name, LogEntry.level)
            grouped = grouped.order_by(count.desc(), LogEntry.service_name, LogEntry.level)
            group_rows = s.execute(grouped.limit(group_limit + 1)).all()

            sample_query = select(*log_columns(preview_limit)).where(*filters)
            earliest = [LogEntry.ts.asc(), LogEntry.id.asc()]
            latest = [LogEntry.ts.desc(), LogEntry.id.desc()]
            critical_query = sample_query.where(LogEntry.level.in_(("ERROR", "FATAL")))
            critical_row = s.execute(critical_query.order_by(*earliest).limit(1)).first()
            first_critical = log_preview(critical_row, preview_limit) if critical_row else None

            groups = []
            for svc, lvl, matched, first_ts, last_ts in group_rows[:group_limit]:
                scoped = sample_query.where(LogEntry.service_name == svc, LogEntry.level == lvl)
                first = s.execute(scoped.order_by(*earliest).limit(1)).first()
                if first is None:
                    continue
                samples = [log_preview(first, preview_limit)]
                if top_k > 1 and matched > 1:
                    last = s.execute(scoped.order_by(*latest).limit(1)).first()
                    if last is not None and last.id != first.id:
                        samples.append(log_preview(last, preview_limit))
                groups.append(
                    {
                        "service": svc,
                        "level": lvl,
                        "count": matched,
                        "samples": [sample["message"] for sample in samples],
                        "sample_evidence_ids": [sample["evidence_id"] for sample in samples],
                        "first_ts": first_ts.astimezone().isoformat(),
                        "last_ts": last_ts.astimezone().isoformat(),
                    }
                )
            return total, group_rows, first_critical, groups

    total, group_rows, first_critical, groups = await run_db(_query)

    data.update(
        {
            "total": total,
            "count_scope": "all_matches",
            "groups": groups,
            "groups_truncated": len(group_rows) > group_limit,
            "first_critical": first_critical,
        }
    )
    window_start = data["window_start"]
    window_end = data["window_end"]
    result = ToolResult(
        summary="",
        data=data,
        evidence_id=f"logsum:{cluster}:{window_start}:{window_end}",
    )
    groups = result.data["groups"]
    while True:
        evidence = []
        if first_critical:
            evidence.append(first_critical["evidence_id"])
        for group in groups:
            for ref in group["sample_evidence_ids"]:
                if ref not in evidence:
                    evidence.append(ref)
        result.evidence_ids = evidence
        result.summary = f"指定窗口共 {total} 条匹配日志，展示 {len(groups)} 组及少量样本。"
        if first_critical:
            result.summary += f"最早的 ERROR/FATAL 在 {first_critical['ts']}。"
        if fits_log_payload(result):
            return result
        if not groups:
            raise ToolInputError("日志字段太长，请缩小查询范围")
        groups.pop()
        result.data["groups_truncated"] = True


class PoolStatsParams(BaseModel):
    cluster: str = Field(description="集群名")
    minutes: int = Field(default=120, ge=5, le=1440, description="未给绝对时间时的回看分钟数")
    group_by: str = Field(default="pool", description="pool 按资源池，user 按用户")
    top_k: int = Field(default=5, ge=1, le=50, description="返回几组")
    start_at: datetime | None = Field(default=None, description="起点(ISO带时区)")
    end_at: datetime | None = Field(default=None, description="终点(ISO带时区)")


@tool(
    name="impala_pool_stats",
    description=(
        "按资源池或用户聚合 Impala 查询：查询数、平均/最大耗时、失败数。"
        "用来回答「是谁把集群拖慢了」「哪个池的任务最重」。"
        "比起一条条看慢查询，这里能直接看出负载集中在哪。"
    ),
    params=PoolStatsParams,
)
async def impala_pool_stats(
    ctx: ToolContext,
    cluster: str,
    minutes: int,
    group_by: str,
    top_k: int,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
    q_start, q_end = storage_time(start), storage_time(end)
    key = ImpalaQuery.pool if (group_by or "pool").lower() == "pool" else ImpalaQuery.user
    win_payload = {
        "cluster": cluster,
        "group_by": group_by,
        **window_data(start, end),
        "latest_sample_at": None,
        "groups": [],
    }

    def _query():
        with session_scope() as s:
            rows = s.execute(
                select(
                    key,
                    func.count(),
                    func.avg(ImpalaQuery.duration_ms),
                    func.max(ImpalaQuery.duration_ms),
                    func.sum(case((ImpalaQuery.status == "EXCEPTION", 1), else_=0)),
                    func.max(ImpalaQuery.start_ts),
                )
                .where(
                    ImpalaQuery.cluster_name == cluster,
                    ImpalaQuery.start_ts >= q_start,
                    ImpalaQuery.start_ts < q_end,
                )
                .group_by(key)
                .order_by(func.max(ImpalaQuery.duration_ms).desc())
                .limit(top_k)
            ).all()

            if not rows:
                raise ToolNoData(f"集群 {cluster} 在指定窗口内没有 Impala 查询记录", win_payload)
            return rows

    rows = await run_db(_query)
    latest = max(sample_at for *_, sample_at in rows)
    items = [
        {
            "key": str(k or "(空)"),
            "queries": int(cnt),
            "avg_ms": int(avg or 0),
            "max_ms": int(mx or 0),
            "failures": int(fail or 0),
        }
        for k, cnt, avg, mx, fail, _ in rows
    ]
    win_payload["latest_sample_at"] = latest.astimezone().isoformat()
    win_payload["groups"] = items

    top = items[0]
    return ToolResult(
        summary="按"
        + ("资源池" if key is ImpalaQuery.pool else "用户")
        + "聚合："
        + str(len(items))
        + " 组，最重的是 "
        + top["key"]
        + "（"
        + str(top["queries"])
        + " 次查询，最大 "
        + str(top["max_ms"])
        + "ms）",
        data=win_payload,
        evidence_id="impalapool:" + cluster + ":" + _iso(start),
    )


class QueryDetailParams(BaseModel):
    cluster: str = Field(description="集群名")
    query_id: str = Field(default="", description="查询 id；和 keyword 二选一")
    keyword: str = Field(default="", description="SQL 里包含的关键词，用于模糊定位")
    minutes: int = Field(default=360, ge=5, le=1440, description="未给绝对时间时的回看分钟数")
    start_at: datetime | None = Field(default=None, description="起点(ISO带时区)")
    end_at: datetime | None = Field(default=None, description="终点(ISO带时区)")


@tool(
    name="impala_query_detail",
    description=(
        "查单条 Impala 查询的详情：完整 SQL、耗时、扫描行数与字节数、状态、用户与资源池。"
        "从慢查询列表拿到 query_id 之后，用这个看它到底在干什么——"
        "全表扫描、大表 join、还是结果集过大。"
    ),
    params=QueryDetailParams,
)
async def impala_query_detail(
    ctx: ToolContext,
    cluster: str,
    query_id: str,
    keyword: str,
    minutes: int,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    if not query_id and not keyword:
        raise ToolInputError("query_id 和 keyword 至少给一个")

    start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
    q_start, q_end = storage_time(start), storage_time(end)
    win_payload = {"cluster": cluster, **window_data(start, end)}

    def _query():
        with session_scope() as s:
            stmt = select(ImpalaQuery).where(
                ImpalaQuery.cluster_name == cluster,
                ImpalaQuery.start_ts >= q_start,
                ImpalaQuery.start_ts < q_end,
            )
            if query_id:
                stmt = stmt.where(ImpalaQuery.query_id == query_id)
            else:
                stmt = stmt.where(
                    ImpalaQuery.sql_text.like("%" + _escape_like(keyword) + "%", escape="\\")
                )
            row = s.scalars(stmt.order_by(ImpalaQuery.duration_ms.desc()).limit(1)).first()

            if row is None:
                raise ToolNoData(
                    "指定窗口内没找到匹配的查询，可放宽时间范围或换关键词", win_payload
                )

            peers = s.execute(
                select(func.count(), func.avg(ImpalaQuery.duration_ms)).where(
                    ImpalaQuery.cluster_name == cluster,
                    ImpalaQuery.pool == row.pool,
                    ImpalaQuery.start_ts >= q_start,
                    ImpalaQuery.start_ts < q_end,
                )
            ).first()
            return row, peers

    row, peers = await run_db(_query)

    peer_cnt, peer_avg = (int(peers[0] or 0), int(peers[1] or 0)) if peers else (0, 0)
    return ToolResult(
        summary="查询 "
        + row.query_id[:12]
        + "："
        + str(row.duration_ms)
        + "ms，"
        + row.status
        + "，用户 "
        + row.user
        + "，池 "
        + row.pool
        + "（同池平均 "
        + str(peer_avg)
        + "ms）",
        data={
            **win_payload,
            "query_id": row.query_id,
            "start_ts": row.start_ts.astimezone().isoformat(),
            "sql": str(row.sql_text or "")[:1200],
            "duration_ms": row.duration_ms,
            "status": row.status,
            "user": row.user,
            "pool": row.pool,
            "rows_fetched": row.rows_fetched,
            "bytes_read": row.bytes_read,
            "pool_avg_ms": peer_avg,
            "pool_query_count": peer_cnt,
        },
        evidence_id="impalaq:" + cluster + ":" + row.query_id,
    )


class CompareParams(BaseModel):
    cluster: str = Field(description="集群名")
    metric: str = Field(description="指标名，例如 memstore_size_mb")
    entity_a: str = Field(description="第一个实例，通常是异常的那个")
    entity_b: str = Field(description="第二个实例，通常是正常对照")
    entity_type: str = Field(default="ROLE", description="ROLE / SERVICE / HOST")
    minutes: int = Field(default=60, ge=5, le=1440, description="未给绝对时间时的回看分钟数")
    start_at: datetime | None = Field(default=None, description="起点(ISO带时区)")
    end_at: datetime | None = Field(default=None, description="终点(ISO带时区)")


@tool(
    name="metric_compare",
    description=(
        "把同一个指标在两个实例上做对比：起点、峰值、均值、差值。"
        "回答「它俩差多少」比分别查两次再心算更可靠，也更容易写进结论。"
        "排除集群性问题时特别有用——异常节点和正常节点一比，差距一目了然。"
    ),
    params=CompareParams,
)
async def metric_compare(
    ctx: ToolContext,
    cluster: str,
    metric: str,
    entity_a: str,
    entity_b: str,
    entity_type: str,
    minutes: int,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
    q_start, q_end = storage_time(start), storage_time(end)
    et = (entity_type or "ROLE").upper()
    win_payload = {
        "cluster": cluster,
        "metric": metric,
        **window_data(start, end),
        "latest_sample_at": None,
    }

    def _stats(s, entity: str) -> tuple[dict | None, datetime | None]:
        row = s.execute(
            select(
                func.count(),
                func.min(MetricPoint.value),
                func.max(MetricPoint.value),
                func.avg(MetricPoint.value),
                func.max(MetricPoint.ts),
            ).where(
                MetricPoint.cluster_name == cluster,
                MetricPoint.entity_type == et,
                MetricPoint.entity_name == entity,
                MetricPoint.metric == metric,
                MetricPoint.ts >= q_start,
                MetricPoint.ts < q_end,
            )
        ).first()
        if not row or not row[0]:
            return None, None
        first = s.scalars(
            select(MetricPoint)
            .where(
                MetricPoint.cluster_name == cluster,
                MetricPoint.entity_type == et,
                MetricPoint.entity_name == entity,
                MetricPoint.metric == metric,
                MetricPoint.ts >= q_start,
                MetricPoint.ts < q_end,
            )
            .order_by(MetricPoint.ts.asc())
            .limit(1)
        ).first()
        return (
            {
                "points": int(row[0]),
                "min": round(float(row[1]), 2),
                "max": round(float(row[2]), 2),
                "avg": round(float(row[3]), 2),
                "start": round(float(first.value), 2) if first else None,
            },
            row[4],
        )

    def _query():
        with session_scope() as s:
            a, ts_a = _stats(s, entity_a)
            b, ts_b = _stats(s, entity_b)
            if a is None or b is None:
                missing = entity_a if a is None else entity_b
                raise ToolNoData(
                    f"实例 {missing} 在指定窗口内没有指标 {metric}（可先用 cm_service_status 确认实例名）",
                    win_payload,
                )
            return a, b, max(ts_a, ts_b)

    a, b, latest = await run_db(_query)
    win_payload["latest_sample_at"] = latest.astimezone().isoformat()

    delta = round(a["max"] - b["max"], 2)
    times = round(a["max"] / b["max"], 2) if b["max"] else 0.0
    return ToolResult(
        summary=metric
        + " 对比："
        + entity_a
        + " 峰值 "
        + str(a["max"])
        + " vs "
        + entity_b
        + " 峰值 "
        + str(b["max"])
        + "，相差 "
        + str(delta)
        + ("（" + str(times) + " 倍）" if times else ""),
        data={**win_payload, entity_a: a, entity_b: b, "delta_max": delta, "ratio": times},
        evidence_id="cmp:" + cluster + ":" + metric + ":" + _iso(start),
    )
