# -*- coding: utf-8 -*-
"""分析类工具：横向对比与分布判断。

和 cm_tools 的区别：
  cm_tools 看「一个对象怎么样」，这里看「一群对象之间谁不对劲」。
  诊断后期最常问的就是后者——「哪个节点最不正常」「Region 分布均不均」。

三个工具都基于 metric_point 窄表，按实体聚合窗口内的极值，
所以不依赖采集器的采样频率，多少点都能算。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.store.models import MetricPoint
from app.store.session import run_db, session_scope
from app.tools.base import ToolContext, ToolInputError, ToolNoData, ToolResult, tool
from app.tools.cm_tools import _iso
from app.tools.execution import observation_id
from app.tools.time_window import resolve_time_window, storage_time, window_data


class MetricRankParams(BaseModel):
    cluster: str = Field(description="集群名")
    metric: str = Field(description="指标名，例如 memstore_size_mb、rpc_queue_len、gc_time_ms")
    entity_type: str = Field(default="ROLE", description="ROLE 或 SERVICE")
    minutes: int = Field(default=60, ge=5, le=1440, description="未给绝对时间时的回看分钟数")
    top_k: int = Field(default=5, ge=1, le=50, description="返回前几条")
    order: str = Field(default="desc", description="desc=最大的在前，asc=最小的在前")
    start_at: datetime | None = Field(default=None, description="起点(ISO带时区)")
    end_at: datetime | None = Field(default=None, description="终点(ISO带时区)")


@tool(
    name="cm_metric_rank",
    description=(
        "把同一指标在多个实例间横向排名，找「谁最不对劲」。"
        "例如哪个 RegionServer 的 memstore 最高、哪个节点 RPC 队列最长、"
        "哪个 Impala Daemon 的 GC 时间最久。"
        "诊断时用它快速锁定异常实例，比逐个查快得多。"
    ),
    params=MetricRankParams,
    fixed_window_read=True,
)
async def cm_metric_rank(
    ctx: ToolContext,
    cluster: str,
    metric: str,
    entity_type: str,
    minutes: int,
    top_k: int,
    order: str,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    et = (entity_type or "ROLE").upper()
    if et not in ("ROLE", "SERVICE", "HOST"):
        raise ToolInputError("entity_type 只能是 ROLE / SERVICE / HOST，收到：" + entity_type)
    # 仅传 minutes（如指标排名 Skill）时保留本机无时区时间口径，确保与既有契约一致；
    # 传入 start_at/end_at 时切到统一的带时区绝对时间窗（左闭右开 [start, end)），便于与日志对齐。
    use_abs = start_at is not None or end_at is not None
    if use_abs:
        start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
        q_start, q_end = storage_time(start), storage_time(end)
        win_meta = window_data(start, end)
    else:
        now = datetime.now()
        since = now - timedelta(minutes=minutes)
        q_start, q_end = since, now
        win_meta = {
            "minutes": minutes,
            "window_start": since.isoformat(),
            "window_end": now.isoformat(),
        }
        start, end = since, now

    win_payload = {
        "cluster": cluster,
        "metric": metric,
        "entity_type": et,
        **win_meta,
        "latest_sample_at": None,
    }

    def _query():
        with session_scope() as s:
            end_cond = MetricPoint.ts < q_end if use_abs else MetricPoint.ts <= q_end
            rows = s.execute(
                select(
                    MetricPoint.entity_name,
                    func.max(MetricPoint.value),
                    func.min(MetricPoint.value),
                    func.max(MetricPoint.ts),
                )
                .where(
                    MetricPoint.cluster_name == cluster,
                    MetricPoint.entity_type == et,
                    MetricPoint.metric == metric,
                    MetricPoint.ts >= q_start,
                    end_cond,
                )
                .group_by(MetricPoint.entity_name)
            ).all()

            if not rows:
                avail = [
                    m
                    for (m,) in s.execute(
                        select(MetricPoint.metric)
                        .where(MetricPoint.cluster_name == cluster, MetricPoint.entity_type == et)
                        .distinct()
                    ).all()
                ]
                known_metrics = "、".join(sorted(set(avail))[:12]) or "无"
                message = f"集群 {cluster} 在指定窗口内没有指标 {metric} 的样本。可用指标：{known_metrics}"
                raise ToolNoData(message, win_payload)
            return rows

    rows = await run_db(_query)

    latest = rows[0][3]
    items = []
    for name, mx, mn, sample_at in rows:
        if sample_at > latest:
            latest = sample_at
        items.append({"entity": name, "max": round(float(mx), 2), "min": round(float(mn), 2)})
    win_payload["latest_sample_at"] = (
        latest.astimezone().isoformat() if use_abs else latest.isoformat()
    )
    # desc 看谁最高（找异常），asc 看谁最低（找掉队的）
    ascending = (order or "desc").lower() == "asc"
    # 并列时固定按名称排序，避免数据库返回顺序变化导致 top_k 边缘的结果漂移。
    items.sort(key=lambda x: x["entity"])
    items.sort(key=lambda x: x["max"], reverse=not ascending)
    items = items[:top_k]

    top = items[0]
    data = {**win_payload, "ranking": items}
    filters = {
        "cluster": cluster,
        "metric": metric,
        "entity_type": et,
        "top_k": top_k,
        "ascending": ascending,
        "end_inclusive": not use_abs,
    }
    return ToolResult(
        summary=metric
        + " 排名前 "
        + str(len(items))
        + "："
        + top["entity"]
        + " 最高 "
        + str(top["max"])
        + "（"
        + ", ".join(x["entity"].split("-")[-1] + "=" + str(x["max"]) for x in items[:3])
        + "）",
        data=data,
        evidence_id=observation_id(
            f"rank:{cluster}:{metric}", start=start, end=end, filters=filters, data=data
        ),
    )


class ServiceMetricsParams(BaseModel):
    cluster: str = Field(description="集群名")
    minutes: int = Field(default=30, ge=5, le=1440, description="未给绝对时间时的回看分钟数")
    start_at: datetime | None = Field(default=None, description="起点(ISO带时区)")
    end_at: datetime | None = Field(default=None, description="终点(ISO带时区)")


@tool(
    name="cm_service_metrics",
    description=(
        "查看服务级指标的窗口极值：HDFS 容量使用率与缺块数、"
        "Impala 活跃会话/排队数/平均查询耗时等。"
        "想知道「集群整体健康度」「有没有排队」「磁盘够不够」时用它。"
    ),
    params=ServiceMetricsParams,
)
async def cm_service_metrics(
    ctx: ToolContext,
    cluster: str,
    minutes: int,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
    win_payload = {
        "cluster": cluster,
        **window_data(start, end),
        "latest_sample_at": None,
        "services": {},
    }

    def _query():
        with session_scope() as s:
            rows = s.execute(
                select(
                    MetricPoint.entity_name,
                    MetricPoint.metric,
                    func.max(MetricPoint.value),
                    func.max(MetricPoint.ts),
                )
                .where(
                    MetricPoint.cluster_name == cluster,
                    MetricPoint.entity_type == "SERVICE",
                    MetricPoint.ts >= storage_time(start),
                    MetricPoint.ts < storage_time(end),
                )
                .group_by(MetricPoint.entity_name, MetricPoint.metric)
            ).all()
            if not rows:
                raise ToolNoData(f"集群 {cluster} 在指定窗口内没有服务级指标样本", win_payload)
            return rows

    rows = await run_db(_query)

    grouped: dict[str, dict[str, float]] = {}
    latest = rows[0][3]
    for svc, metric, val, sample_at in rows:
        if sample_at > latest:
            latest = sample_at
        grouped.setdefault(svc, {})[metric] = round(float(val), 2)
    win_payload["latest_sample_at"] = latest.astimezone().isoformat()
    win_payload["services"] = grouped

    flat = "；".join(
        svc + "：" + ", ".join(k + "=" + str(v) for k, v in m.items())
        for svc, m in list(grouped.items())[:3]
    )
    return ToolResult(
        summary="服务级指标（" + str(len(grouped)) + " 个服务）。" + flat[:180],
        data=win_payload,
        evidence_id="svcmetric:" + cluster + ":" + _iso(start),
    )


class RegionBalanceParams(BaseModel):
    cluster: str = Field(description="HBase 集群名")
    minutes: int = Field(default=30, ge=5, le=1440, description="未给绝对时间时的回看分钟数")
    top_k: int = Field(default=10, ge=1, le=50, description="列出几个 RegionServer")
    start_at: datetime | None = Field(default=None, description="起点(ISO带时区)")
    end_at: datetime | None = Field(default=None, description="终点(ISO带时区)")


@tool(
    name="hbase_region_balance",
    description=(
        "检查 HBase 的 Region 分布是否均衡：每个 RegionServer 承载的 Region 数、"
        "写入请求量，以及最大/最小比值。"
        "分布严重不均通常意味着热点——某个 Region 的数据量和请求量远超其他。"
    ),
    params=RegionBalanceParams,
)
async def hbase_region_balance(
    ctx: ToolContext,
    cluster: str,
    minutes: int,
    top_k: int,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ToolResult:
    ctx.ensure_cluster(cluster)
    start, end = resolve_time_window(minutes, start_at, end_at, max_minutes=1440)
    win_payload = {"cluster": cluster, **window_data(start, end), "latest_sample_at": None}
    q_start, q_end = storage_time(start), storage_time(end)

    def _by_metric(s, metric: str) -> tuple[dict[str, float], datetime | None]:
        rows = s.execute(
            select(MetricPoint.entity_name, func.max(MetricPoint.value), func.max(MetricPoint.ts))
            .where(
                MetricPoint.cluster_name == cluster,
                MetricPoint.entity_type == "ROLE",
                MetricPoint.metric == metric,
                MetricPoint.ts >= q_start,
                MetricPoint.ts < q_end,
            )
            .group_by(MetricPoint.entity_name)
        ).all()
        latest = max((ts for _, _, ts in rows), default=None)
        return {name: round(float(v), 2) for name, v, _ in rows}, latest

    def _query():
        with session_scope() as s:
            regions, latest_reg = _by_metric(s, "region_count")
            writes, latest_w = _by_metric(s, "write_requests_rate")
            if not regions:
                raise ToolNoData(
                    f"集群 {cluster} 在指定窗口内没有 region_count 指标（可能窗口无样本或非 HBase 集群）",
                    win_payload,
                )
            return regions, writes, latest_reg, latest_w

    regions, writes, latest_reg, latest_w = await run_db(_query)
    latest = max(t for t in (latest_reg, latest_w) if t is not None)
    win_payload["latest_sample_at"] = latest.astimezone().isoformat()

    values = sorted(regions.values())
    avg = sum(values) / len(values)
    ratio = round(values[-1] / avg, 2) if avg else 0.0
    spread = round(values[-1] / values[0], 2) if values[0] else 0.0

    items = [
        {
            "regionserver": name,
            "region_count": regions[name],
            "write_requests_rate": writes.get(name, 0.0),
        }
        for name in sorted(regions, key=lambda k: -regions[k])
    ][:top_k]

    # 判据写死在文字里，模型不用自己猜阈值
    verdict = (
        "明显不均，最大节点是均值的 " + str(ratio) + " 倍，存在热点风险"
        if ratio >= 1.5
        else "相对均衡，最大节点是均值的 " + str(ratio) + " 倍"
    )
    # 这句提示很关键：Region 数均衡**不等于**没有热点。
    # 单个 Region 数据倾斜（比如 rowkey 单调递增）照样会把那台的 memstore 打爆，
    # 而每台机器的 region 数看起来还是一样多。不写明的话模型容易下错结论。
    caveat = (
        "注意：region 数均衡不代表没有热点 —— 单个 Region 数据倾斜"
        "同样会打爆 memstore，请配合 cm_metric_rank 看 memstore_size_mb 与 write_requests_rate"
    )
    return ToolResult(
        summary="Regionserver "
        + str(len(regions))
        + " 个，region 数 "
        + str(values[0])
        + "~"
        + str(values[-1])
        + "，"
        + verdict
        + "。",
        data={
            **win_payload,
            "spread_ratio": spread,
            "max_over_avg": ratio,
            "balanced": ratio < 1.5,
            "note": caveat,
            "regionservers": items,
        },
        evidence_id="regions:" + cluster + ":" + _iso(start),
    )
