# -*- coding: utf-8 -*-
"""补充工具：慢查询与事件流。

为什么单独一个文件：cm_tools.py 已经装的是「看状态」的基础四件套，
这两个是「追时间线」用的——诊断后期才需要，职责不同，放一起会变长。

它们回答的是 CM 页面里最难查的两个问题：
  1. **到底哪条 SQL 慢？** → impala_slow_queries
  2. **什么时候开始变的？** → cm_events
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field
from sqlalchemy import select

from app.store.models import Event, ImpalaQuery
from app.store.session import run_db, session_scope
from app.tools.base import ToolContext, ToolNoData, ToolResult, tool
from app.tools.time_window import resolve_time_window, storage_time, window_data


class SlowQueryParams(BaseModel):
    cluster: str = Field(description="集群名，例如 cdp-cold")
    minutes: int = Field(default=60, ge=5, le=1440, description="未给绝对时间时的回看分钟数")
    min_duration_ms: int = Field(default=0, ge=0, description="只看超过这个耗时的查询")
    top_k: int = Field(default=5, ge=1, le=20, description="返回最慢的几条")
    start_at: datetime | None = Field(default=None, description="起点(ISO带时区)")
    end_at: datetime | None = Field(default=None, description="终点(ISO带时区)")


@tool(
    name="impala_slow_queries",
    description=(
        "查 Impala 的慢查询：耗时、用户、资源池、状态、SQL 原文。"
        "用户问「有没有慢查询」「哪条 SQL 慢」时用。"
        "从慢查询的 SQL 能看出是全表扫描、大表 join 还是缺统计信息。"
    ),
    params=SlowQueryParams,
)
async def impala_slow_queries(
    ctx: ToolContext,
    cluster: str,
    minutes: int,
    min_duration_ms: int,
    top_k: int,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
    q_start, q_end = storage_time(start), storage_time(end)
    win_payload = {
        "cluster": cluster,
        **window_data(start, end),
        "latest_sample_at": None,
        "queries": [],
    }

    def _query():
        with session_scope() as s:
            rows = s.scalars(
                select(ImpalaQuery)
                .where(
                    ImpalaQuery.cluster_name == cluster,
                    ImpalaQuery.start_ts >= q_start,
                    ImpalaQuery.start_ts < q_end,
                    ImpalaQuery.duration_ms >= min_duration_ms,
                )
                .order_by(ImpalaQuery.duration_ms.desc())
                .limit(top_k)
            ).all()

            if not rows:
                raise ToolNoData(
                    f"指定窗口内没有超过 {min_duration_ms}ms 的 Impala 查询",
                    win_payload,
                )

            items = [
                {
                    "query_id": q.query_id,
                    "start_ts": q.start_ts.astimezone().isoformat(),
                    "duration_ms": q.duration_ms,
                    "status": q.status,
                    "user": q.user,
                    "pool": q.pool,
                    "rows_fetched": q.rows_fetched,
                    "bytes_read": q.bytes_read,
                    "sql": (q.sql_text or "")[:400],
                }
                for q in rows
            ]
            latest = max(q.start_ts for q in rows)
            slowest = rows[0]
            return (
                items,
                latest,
                slowest.duration_ms,
                slowest.status,
                slowest.user,
                slowest.query_id,
            )

    items, latest, dur_ms, status, user, qid = await run_db(_query)
    win_payload["latest_sample_at"] = latest.astimezone().isoformat()
    win_payload["queries"] = items

    return ToolResult(
        summary="指定窗口最慢的查询 "
        + str(len(items))
        + " 条，最慢 "
        + str(dur_ms)
        + "ms（"
        + status
        + "，"
        + user
        + "）",
        data=win_payload,
        # 证据精确到具体那条查询，结论里说「118秒那条」能对得上
        evidence_id="impala:" + cluster + ":" + qid,
    )


class EventsParams(BaseModel):
    cluster: str = Field(description="集群名，例如 cdp-demo")
    minutes: int = Field(default=120, ge=5, le=1440, description="未给绝对时间时的回看分钟数")
    severity: str = Field(default="", description="只看某个级别：INFO / WARN / ERROR，留空为全部")
    top_k: int = Field(default=20, ge=1, le=100, description="返回几条")
    start_at: datetime | None = Field(default=None, description="起点(ISO带时区)")
    end_at: datetime | None = Field(default=None, description="终点(ISO带时区)")


@tool(
    name="cm_events",
    description=(
        "查集群事件流：健康恶化、配置变更、角色重启。"
        "用来回答「什么时候开始变的」「最近有没有人改过配置」。"
        "指标异常但找不到原因时，先看这里有没有同时刻的变更。"
    ),
    params=EventsParams,
)
async def cm_events(
    ctx: ToolContext,
    cluster: str,
    minutes: int,
    severity: str,
    top_k: int,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
    q_start, q_end = storage_time(start), storage_time(end)
    sev = (severity or "").strip().upper()
    win_payload = {
        "cluster": cluster,
        **window_data(start, end),
        "latest_sample_at": None,
        "events": [],
    }

    def _query():
        with session_scope() as s:
            stmt = select(Event).where(
                Event.cluster_name == cluster,
                Event.ts >= q_start,
                Event.ts < q_end,
            )
            if sev:
                stmt = stmt.where(Event.severity == sev)
            rows = s.scalars(stmt.order_by(Event.ts.desc()).limit(top_k)).all()

            if not rows:
                raise ToolNoData(
                    "指定窗口内没有事件" + ("（级别 " + sev + "）" if sev else ""),
                    win_payload,
                )

            items = [
                {
                    "ts": e.ts.astimezone().isoformat(),
                    "category": e.category,
                    "severity": e.severity,
                    "entity": e.entity,
                    "content": (e.content or "")[:200],
                }
                for e in rows
            ]
            warn_count = sum(1 for e in rows if e.severity in ("WARN", "ERROR"))
            latest = rows[0]
            return items, warn_count, latest.ts, latest.content[:60], latest.id

    items, warn_count, latest_ts, latest_head, latest_id = await run_db(_query)
    win_payload["latest_sample_at"] = latest_ts.astimezone().isoformat()
    win_payload["events"] = items

    return ToolResult(
        summary="指定窗口共 "
        + str(len(items))
        + " 条事件，其中 "
        + str(warn_count)
        + " 条告警/错误。最新："
        + latest_head,
        data=win_payload,
        evidence_id="event:" + cluster + ":" + str(latest_id),
    )
