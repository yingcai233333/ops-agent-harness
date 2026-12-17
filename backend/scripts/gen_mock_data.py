# -*- coding: utf-8 -*-
"""生成模拟数据。

命令行仅允许新建 SQLite 样例库。指标与日志由确定性规则生成，
集群、主机、用户和业务对象均为虚构。四类现象同时出现不代表互为因果。

  demo-hot（HBase 集群）
    demo_events 表 rowkey 单调递增 + Region 未预分区
      -> 写入全打到一个 Region -> memstore 撑爆 -> RegionTooBusy
      -> 客户端重试放大 -> RegionServer-12 RPC 队列 120 → 1832

  demo-archive（Impala 集群）
    ods 大表缺统计信息 -> 优化器选了 broadcast join
      -> 内存撑爆 -> spill 到磁盘 -> 单查询 118 秒

版本字段用于模拟不同组件的查询接口，不作为兼容性认证。
"""

from __future__ import annotations

import argparse
import os
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402
from app.store.models import (  # noqa: E402
    Base,
    Cluster,
    Event,
    Host,
    ImpalaQuery,
    LogEntry,
    MetricPoint,
    Role,
    Service,
)
from app.store.session import get_engine, reset_engine, session_scope  # noqa: E402

# ---- 公共常量 ----------------------------------------------------------
CM_VERSION = "7.6.1"
CM_API_VERSION = "v40"
CDP_VERSION = "7.1.9"
STEP_MIN = 5  # 采样粒度
# 生成 90 分钟：一次演示要跑 3~5 分钟，「现在」是往前走的。
# 只按 60 分钟生成的话，跑到后面再查 60 分钟窗口就会少一个点，
# 表现为「同样的查询每次结果不一样」——这类不确定性必须从数据侧消掉。
WINDOW_MIN = 90
VERSIONS = {
    "HDFS": "3.1.1",
    "YARN": "3.1.1",
    "HBASE": "2.4.0",
    "IMPALA": "4.4.0",
    "HIVE": "3.1.3",
    "ZOOKEEPER": "3.5.5",
}

rng = random.Random(42)  # 固定种子：每次生成的数据一致，测试才能断言

# 序号同时用于主机名和 DataNode / NodeManager 角色名。12 号机还承担 RegionServer。
WORKERS = {"demo-hot": (1, 2, 3, 4, 5, 6, 12), "demo-archive": (1, 2, 3, 4)}


def _times(anchor: datetime, minutes: int = WINDOW_MIN, step: int = STEP_MIN) -> list[datetime]:
    """从 anchor 往前推，每 step 分钟一个点，时间递增返回。"""
    n = minutes // step + 1
    start = anchor - timedelta(minutes=minutes)
    return [start + timedelta(minutes=step * i) for i in range(n)]


# ---- 集群与拓扑 --------------------------------------------------------
def seed_topology() -> None:
    with session_scope() as s:
        s.add_all(
            [
                Cluster(
                    name="demo-hot",
                    display_name="CDP 主集群（HBase 在线）",
                    env="demo",
                    cm_version=CM_VERSION,
                    cm_api_version=CM_API_VERSION,
                    cdp_version=CDP_VERSION,
                    note="HBase 在线业务集群",
                ),
                Cluster(
                    name="demo-archive",
                    display_name="CDP 冷数据集群（Impala 分析）",
                    env="demo",
                    cm_version=CM_VERSION,
                    cm_api_version=CM_API_VERSION,
                    cdp_version=CDP_VERSION,
                    note="冷数据与即席查询",
                ),
            ]
        )
        s.flush()

        # 机器
        hosts_a = [("hbase-master-01", "192.0.2.11"), ("hbase-master-02", "192.0.2.12")]
        hosts_a += [("dn-%02d" % i, "192.0.2.%d" % (20 + i)) for i in WORKERS["demo-hot"]]
        hosts_b = [("impala-master-01", "198.51.100.11")]
        hosts_b += [
            ("dn-cold-%02d" % i, "198.51.100.%d" % (20 + i)) for i in WORKERS["demo-archive"]
        ]

        for name, ip in hosts_a:
            s.add(
                Host(cluster_name="demo-hot", hostname=name + ".db.example", ip=ip, rack="/default")
            )
        for name, ip in hosts_b:
            s.add(
                Host(
                    cluster_name="demo-archive",
                    hostname=name + ".db.example",
                    ip=ip,
                    rack="/default",
                )
            )

        for cluster, workers in WORKERS.items():
            cold = cluster == "demo-archive"
            master = "impala-master-01" if cold else "hbase-master-01"
            roles = [("HDFS", "NAMENODE", 1, master), ("YARN", "RESOURCEMANAGER", 1, master)]
            for i in workers:
                host = ("dn-cold-" if cold else "dn-") + f"{i:02d}"
                roles.extend([("HDFS", "DATANODE", i, host), ("YARN", "NODEMANAGER", i, host)])
            for service, kind, i, host in roles:
                s.add(
                    Role(
                        cluster_name=cluster,
                        service_name=service + "-1",
                        name=f"{service.lower()}-{kind}-{i:02d}",
                        type=kind,
                        host_name=host + ".db.example",
                        state="STARTED",
                        health_summary="GOOD",
                    )
                )

        # demo-hot 的服务与角色
        a_services = [
            ("HDFS-1", "HDFS", "GOOD"),
            ("YARN-1", "YARN", "GOOD"),
            ("ZOOKEEPER-1", "ZOOKEEPER", "GOOD"),
            ("HBASE-1", "HBASE", "CONCERNING"),  # ← 已经恶化的服务
            ("IMPALA-1", "IMPALA", "GOOD"),
            ("HIVE-1", "HIVE", "GOOD"),
        ]
        for svc_name, svc_type, health in a_services:
            s.add(
                Service(
                    cluster_name="demo-hot",
                    name=svc_name,
                    type=svc_type,
                    version=VERSIONS.get(svc_type, ""),
                    state="STARTED",
                    health_summary=health,
                )
            )

        # HBase: 1 master + 5 regionserver；第 5 个是出问题的那个
        s.add(
            Role(
                cluster_name="demo-hot",
                service_name="HBASE-1",
                name="hbase-MASTER-01",
                type="MASTER",
                host_name="hbase-master-01.db.example",
                state="STARTED",
                health_summary="GOOD",
            )
        )
        rs_hosts = ["dn-01", "dn-02", "dn-03", "dn-04", "dn-12"]
        for i, h in enumerate(rs_hosts, start=1):
            bad = i == 5
            s.add(
                Role(
                    cluster_name="demo-hot",
                    service_name="HBASE-1",
                    name="hbase-REGIONSERVER-%d" % (7 + i),
                    type="REGIONSERVER",
                    host_name=h + ".db.example",
                    state="STARTED",
                    health_summary="BAD" if bad else "GOOD",
                )
            )

        # demo-archive 的服务
        b_services = [
            ("HDFS-1", "HDFS", "GOOD"),
            ("YARN-1", "YARN", "GOOD"),
            ("IMPALA-1", "IMPALA", "CONCERNING"),
            ("HIVE-1", "HIVE", "GOOD"),
        ]
        for svc_name, svc_type, health in b_services:
            s.add(
                Service(
                    cluster_name="demo-archive",
                    name=svc_name,
                    type=svc_type,
                    version=VERSIONS.get(svc_type, ""),
                    state="STARTED",
                    health_summary=health,
                )
            )

        s.add(
            Role(
                cluster_name="demo-archive",
                service_name="IMPALA-1",
                name="impala-STATESTORE",
                type="STATESTORE",
                host_name="impala-master-01.db.example",
                state="STARTED",
                health_summary="GOOD",
            )
        )
        for i, h in enumerate(["dn-cold-01", "dn-cold-02", "dn-cold-03"], start=1):
            s.add(
                Role(
                    cluster_name="demo-archive",
                    service_name="IMPALA-1",
                    name="impala-IMPALAD-%d" % i,
                    type="IMPALAD",
                    host_name=h + ".db.example",
                    state="STARTED",
                    health_summary="CONCERNING" if i == 2 else "GOOD",
                )
            )


# ---- 指标 --------------------------------------------------------------
def _ramp(i: int, n: int, lo: float, hi: float, power: float = 2.0) -> float:
    """从 lo 涨到 hi 的曲线。power>1 表示后段涨得更快，像真实的热点恶化。"""
    if n <= 1:
        return hi
    x = i / (n - 1)
    return lo + (hi - lo) * (x**power)


def seed_hbase_metrics(anchor: datetime) -> None:
    """HBase 故障故事：RegionServer-12 的 RPC 队列一路涨。"""
    times = _times(anchor)
    n = len(times)
    bad_role = "hbase-REGIONSERVER-12"
    normal_roles = [
        "hbase-REGIONSERVER-8",
        "hbase-REGIONSERVER-9",
        "hbase-REGIONSERVER-10",
        "hbase-REGIONSERVER-11",
    ]

    rows: list[MetricPoint] = []

    # 出问题的 RegionServer：队列、memstore、GC 一起恶化
    for i, t in enumerate(times):
        rows.append(
            MetricPoint(
                cluster_name="demo-hot",
                entity_type="ROLE",
                entity_name=bad_role,
                metric="rpc_queue_len",
                ts=t,
                value=round(_ramp(i, n, 120, 1832), 1),
            )
        )
        rows.append(
            MetricPoint(
                cluster_name="demo-hot",
                entity_type="ROLE",
                entity_name=bad_role,
                metric="memstore_size_mb",
                ts=t,
                value=round(_ramp(i, n, 380, 1980), 1),
            )
        )
        rows.append(
            MetricPoint(
                cluster_name="demo-hot",
                entity_type="ROLE",
                entity_name=bad_role,
                metric="gc_time_ms",
                ts=t,
                value=round(_ramp(i, n, 210, 780), 1),
            )
        )
        rows.append(
            MetricPoint(
                cluster_name="demo-hot",
                entity_type="ROLE",
                entity_name=bad_role,
                metric="write_requests_rate",
                ts=t,
                value=round(_ramp(i, n, 6100, 7400, power=1.3), 1),
            )
        )
        rows.append(
            MetricPoint(
                cluster_name="demo-hot",
                entity_type="ROLE",
                entity_name=bad_role,
                metric="heap_used_mb",
                ts=t,
                value=round(_ramp(i, n, 5200, 7600), 1),
            )
        )
        # region 数：热点不会让 region 变多（这条用来排除「region 分裂风暴」）
        rows.append(
            MetricPoint(
                cluster_name="demo-hot",
                entity_type="ROLE",
                entity_name=bad_role,
                metric="region_count",
                ts=t,
                value=float(rng.randint(148, 152)),
            )
        )

    # 其他 RegionServer 保持平稳（有噪声，但不涨）
    for role in normal_roles:
        for t in times:
            rows.append(
                MetricPoint(
                    cluster_name="demo-hot",
                    entity_type="ROLE",
                    entity_name=role,
                    metric="rpc_queue_len",
                    ts=t,
                    value=round(rng.uniform(20, 90), 1),
                )
            )
            rows.append(
                MetricPoint(
                    cluster_name="demo-hot",
                    entity_type="ROLE",
                    entity_name=role,
                    metric="memstore_size_mb",
                    ts=t,
                    value=round(rng.uniform(300, 520), 1),
                )
            )
            # 正常节点也要有写入量，否则「对比正常节点」这条推理走不通
            rows.append(
                MetricPoint(
                    cluster_name="demo-hot",
                    entity_type="ROLE",
                    entity_name=role,
                    metric="write_requests_rate",
                    ts=t,
                    value=round(rng.uniform(5600, 6300), 1),
                )
            )
            rows.append(
                MetricPoint(
                    cluster_name="demo-hot",
                    entity_type="ROLE",
                    entity_name=role,
                    metric="region_count",
                    ts=t,
                    value=float(rng.randint(145, 155)),
                )
            )

    # HDFS 磁盘使用率（次要线索，没到危险线）
    for t in times:
        rows.append(
            MetricPoint(
                cluster_name="demo-hot",
                entity_type="SERVICE",
                entity_name="HDFS-1",
                metric="dfs_capacity_used_pct",
                ts=t,
                value=round(rng.uniform(71.5, 73.2), 2),
            )
        )
        rows.append(
            MetricPoint(
                cluster_name="demo-hot",
                entity_type="SERVICE",
                entity_name="HDFS-1",
                metric="missing_blocks",
                ts=t,
                value=0.0,
            )
        )
    s_rows = rows
    with session_scope() as s:
        s.add_all(s_rows)


def seed_impala_metrics(anchor: datetime) -> None:
    """Impala 故事：查询变慢，但集群整体没坏 —— 这是最容易误判的一类。"""
    times = _times(anchor)
    n = len(times)
    rows: list[MetricPoint] = []
    for i, t in enumerate(times):
        rows.append(
            MetricPoint(
                cluster_name="demo-archive",
                entity_type="ROLE",
                entity_name="impala-IMPALAD-2",
                metric="impala_daemon_mem_used_mb",
                ts=t,
                value=round(_ramp(i, n, 9800, 24500), 1),
            )
        )
        rows.append(
            MetricPoint(
                cluster_name="demo-archive",
                entity_type="SERVICE",
                entity_name="IMPALA-1",
                metric="impala_admission_queue_size",
                ts=t,
                value=round(_ramp(i, n, 1, 17, power=1.5), 1),
            )
        )
        rows.append(
            MetricPoint(
                cluster_name="demo-archive",
                entity_type="SERVICE",
                entity_name="IMPALA-1",
                metric="impala_query_duration_avg_ms",
                ts=t,
                value=round(_ramp(i, n, 4200, 68000, power=1.6), 1),
            )
        )
        rows.append(
            MetricPoint(
                cluster_name="demo-archive",
                entity_type="SERVICE",
                entity_name="IMPALA-1",
                metric="impala_active_sessions",
                ts=t,
                value=float(rng.randint(6, 14)),
            )
        )
        rows.append(
            MetricPoint(
                cluster_name="demo-archive",
                entity_type="SERVICE",
                entity_name="HDFS-1",
                metric="dfs_capacity_used_pct",
                ts=t,
                value=round(rng.uniform(84.0, 86.4), 2),
            )
        )
    with session_scope() as s:
        s.add_all(rows)


def seed_infrastructure(anchor: datetime) -> None:
    """正常对照和异常使用相同采样频率。伴随指标峰值刻意错开，检验是否错误拼接。"""
    rows = []
    for cluster, workers in WORKERS.items():
        cold = cluster == "demo-archive"
        for ts in _times(anchor):
            age = int((anchor - ts).total_seconds() // 60)
            if cold:
                rows.append(
                    MetricPoint(
                        cluster_name=cluster,
                        entity_type="SERVICE",
                        entity_name="HDFS-1",
                        metric="missing_blocks",
                        ts=ts,
                        value=0,
                    )
                )
            for i in workers:
                write, ack = 12 + i, 2
                if not cold and i == 12:
                    write = {20: 85, 15: 420, 10: 170, 5: 68}.get(age, write)
                    ack = {20: 42, 15: 95, 10: 130, 5: 18}.get(age, ack)
                values = {
                    "hdfs_write_block_avg_ms": write,
                    "hdfs_read_block_avg_ms": 5 + i,
                    "hdfs_ack_rtt_ms": ack,
                }
                for metric, value in values.items():
                    rows.append(
                        MetricPoint(
                            cluster_name=cluster,
                            entity_type="ROLE",
                            entity_name=f"hdfs-DATANODE-{i:02d}",
                            ts=ts,
                            metric=metric,
                            value=value,
                        )
                    )
            for queue in ("root.etl", "root.interactive"):
                waiting = 0
                available = 16384
                if cold and queue == "root.etl":
                    waiting = {25: 2, 20: 6, 15: 12, 10: 5, 5: 1}.get(age, 0)
                    if waiting:
                        available = 1024
                # 模拟每个待分配容器请求 4096 MB。应用数和容器数属于不同口径。
                values = {
                    "yarn_pending_mb": waiting * 4096,
                    "yarn_available_mb": available,
                    "yarn_allocated_mb": 65536 - available,
                    "yarn_pending_containers": waiting,
                    "yarn_apps_pending": min(3, waiting),
                }
                for metric, value in values.items():
                    rows.append(
                        MetricPoint(
                            cluster_name=cluster,
                            entity_type="QUEUE",
                            entity_name=queue,
                            ts=ts,
                            metric=metric,
                            value=value,
                        )
                    )

    with session_scope() as s:
        s.add_all(rows)
        for cluster, service, role, warning, recovery in (
            (
                "demo-hot",
                "HDFS-1",
                "hdfs-DATANODE-12",
                "Slow BlockReceiver write, writeBlock average=420ms, check pipeline acknowledgements",
                "DataNode write latency returned to baseline",
            ),
            (
                "demo-archive",
                "YARN-1",
                "yarn-RESOURCEMANAGER-01",
                "queue=root.etl request=4096MB, available=1024MB, pendingContainers=12",
                "queue=root.etl pendingContainers=0",
            ),
        ):
            # 最新健康快照为 GOOD，历史窗口里仍有短时资源压力。
            for age, level, message in ((15, "WARN", warning), (0, "INFO", recovery)):
                ts = anchor - timedelta(minutes=age)
                s.add(
                    LogEntry(
                        cluster_name=cluster,
                        service_name=service,
                        role_name=role,
                        ts=ts,
                        level=level,
                        message=message,
                    )
                )
                s.add(
                    Event(
                        cluster_name=cluster,
                        entity=role,
                        category="HEALTH",
                        severity=level,
                        ts=ts,
                        content=message,
                    )
                )


# ---- 事件与日志 --------------------------------------------------------
def seed_events_and_logs(anchor: datetime) -> None:
    t0 = anchor - timedelta(minutes=60)
    with session_scope() as s:
        s.add_all(
            [
                Event(
                    cluster_name="demo-hot",
                    ts=t0 + timedelta(minutes=45),
                    category="HEALTH",
                    severity="WARN",
                    entity="hbase-REGIONSERVER-12",
                    content="RegionServer-12 健康状态由 GOOD 变为 CONCERNING",
                ),
                Event(
                    cluster_name="demo-hot",
                    ts=t0 + timedelta(minutes=52),
                    category="HEALTH",
                    severity="ERROR",
                    entity="HBASE-1",
                    content="HBase 服务健康状态由 GOOD 变为 CONCERNING：1 个 RegionServer 不健康",
                ),
                Event(
                    cluster_name="demo-hot",
                    ts=t0 + timedelta(minutes=55),
                    category="HEALTH",
                    severity="ERROR",
                    entity="hbase-REGIONSERVER-12",
                    content="RegionServer-12 健康状态由 CONCERNING 变为 BAD",
                ),
                Event(
                    cluster_name="demo-hot",
                    ts=t0 + timedelta(minutes=12),
                    category="CONFIG",
                    severity="INFO",
                    entity="demo_events",
                    content="表 demo_events 新建，未配置预分区",
                ),
                Event(
                    cluster_name="demo-archive",
                    ts=t0 + timedelta(minutes=40),
                    category="HEALTH",
                    severity="WARN",
                    entity="impala-IMPALAD-2",
                    content="Impala Daemon 内存使用率达到 82%，触发内存限制告警",
                ),
            ]
        )

        logs = [
            (
                46,
                "WARN",
                "RegionTooBusyException: Over memstore limit, region=demo_events,,1234567890.abc, memstore=1873MB",
            ),
            (
                48,
                "WARN",
                "RegionTooBusyException: Over memstore limit, region=demo_events,,1234567890.abc, memstore=1912MB",
            ),
            (50, "WARN", "Client retry: retries=3, operation=Put, table=demo_events"),
            (52, "ERROR", "RegionServer-12 rpc queue length exceeded 1500, dropping requests"),
            (
                54,
                "WARN",
                "RegionTooBusyException: Over memstore limit, region=demo_events,,1234567890.abc, memstore=1980MB",
            ),
            (
                56,
                "ERROR",
                "RegionTooBusyException: Over memstore limit, retries=12, table=demo_events",
            ),
            (58, "WARN", "Slow put: table=demo_events, latency=2400ms"),
        ]
        for minutes, level, msg in logs:
            s.add(
                LogEntry(
                    cluster_name="demo-hot",
                    service_name="HBASE-1",
                    role_name="hbase-REGIONSERVER-12",
                    ts=t0 + timedelta(minutes=minutes),
                    level=level,
                    message=msg,
                )
            )

        impala_logs = [
            (
                41,
                "WARN",
                "Query exceeded memory limit, spilling to disk: query=8f3a..., spilled=12.4GB",
            ),
            (43, "ERROR", "Backend 2 cancelled query: memory limit exceeded, node=dn-cold-02"),
            (45, "WARN", "Broadcast join exceeded broadcast_bytes_limit, falling back"),
            (49, "WARN", "Missing table stats for db=sample table=orders_daily"),
        ]
        for minutes, level, msg in impala_logs:
            s.add(
                LogEntry(
                    cluster_name="demo-archive",
                    service_name="IMPALA-1",
                    role_name="impala-IMPALAD-2",
                    ts=t0 + timedelta(minutes=minutes),
                    level=level,
                    message=msg,
                )
            )


def seed_impala_queries(anchor: datetime) -> None:
    t0 = anchor - timedelta(minutes=60)
    rows = [
        (
            "8f3a2c1d9e7b4a10:1a2b3c4d",
            "app_etl",
            43,
            118400,
            "FINISHED",
            "etl",
            182_000_000,
            96_500_000_000,
            "select o.user_id, sum(o.amount) from sample.orders_daily o "
            "join sample.users u on o.user_id = u.user_id group by o.user_id",
        ),
        (
            "a71b5e2f0c8d4931:5f6a7b8c",
            "bi_report",
            47,
            46200,
            "FINISHED",
            "default",
            2_100_000,
            8_900_000_000,
            "select count(*) from sample.order_snapshot where dt = '2026-11-13'",
        ),
        (
            "c93e1a7b2d5f4062:9c0d1e2f",
            "app_etl",
            50,
            9800,
            "FINISHED",
            "etl",
            840_000,
            1_200_000_000,
            "select * from sample.orders_daily limit 100",
        ),
        (
            "d15f2b8c3e6a4173:2e3f4a5b",
            "bi_report",
            52,
            152000,
            "EXCEPTION",
            "default",
            0,
            0,
            "select a.*, b.* from sample.trade_detail a join sample.trade_ext b "
            "on a.trade_id = b.trade_id where a.dt = '2026-11-13'",
        ),
    ]
    with session_scope() as s:
        for qid, user, minutes, dur, status, pool, rows_f, bytes_r, sql in rows:
            s.add(
                ImpalaQuery(
                    cluster_name="demo-archive",
                    query_id=qid,
                    user=user,
                    start_ts=t0 + timedelta(minutes=minutes),
                    duration_ms=dur,
                    status=status,
                    pool=pool,
                    rows_fetched=rows_f,
                    bytes_read=bytes_r,
                    sql_text=sql,
                )
            )


# ---- 入口 --------------------------------------------------------------
def generate(anchor: datetime | None = None) -> dict:
    """在隔离测试库中写入一次合成观测，拒绝覆盖已有记录。"""
    anchor = anchor or datetime.now()
    anchor = anchor.replace(second=0, microsecond=0)
    anchor = anchor - timedelta(minutes=anchor.minute % STEP_MIN)

    engine = get_engine()
    if engine.dialect.name != "sqlite":
        raise ValueError("演示造数仅允许 SQLite")
    Base.metadata.create_all(engine)
    with session_scope() as session:
        from sqlalchemy import select

        for model in (MetricPoint, LogEntry, Event, ImpalaQuery, Role, Service, Host, Cluster):
            if session.scalar(select(model).limit(1)) is not None:
                raise ValueError("已有监控数据，请为本轮演示使用新库")

    rng.seed(42)  # 同进程再次造数时也从相同的随机序列开始。
    seed_topology()
    seed_hbase_metrics(anchor)
    seed_impala_metrics(anchor)
    seed_events_and_logs(anchor)
    seed_impala_queries(anchor)
    seed_infrastructure(anchor)

    from sqlalchemy import func, select

    with session_scope() as s:
        counts = {
            "cluster": s.scalar(select(func.count()).select_from(Cluster)),
            "host": s.scalar(select(func.count()).select_from(Host)),
            "service": s.scalar(select(func.count()).select_from(Service)),
            "role": s.scalar(select(func.count()).select_from(Role)),
            "metric_point": s.scalar(select(func.count()).select_from(MetricPoint)),
            "event": s.scalar(select(func.count()).select_from(Event)),
            "log_entry": s.scalar(select(func.count()).select_from(LogEntry)),
            "impala_query": s.scalar(select(func.count()).select_from(ImpalaQuery)),
        }
    counts["anchor"] = anchor
    return counts


def memory_fixture() -> dict:
    """单进程演示使用独立内存库，不继承应用配置里的数据库。"""
    os.environ["OPS_DATABASE_URL"] = "sqlite://"
    get_settings.cache_clear()
    reset_engine()
    return generate()


def create_fixture(path: Path, anchor: datetime | None = None) -> dict:
    """先独占创建空文件，再连接指定路径。禁止复用或覆盖文件。"""
    path = path.absolute()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=False)
    os.environ["OPS_DATABASE_URL"] = "sqlite:///" + path.as_posix()
    get_settings.cache_clear()
    reset_engine()
    if get_engine().url.database != path.as_posix():
        raise RuntimeError("连接未指向新建文件")
    return generate(anchor=anchor)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--database",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "data" / "ops_agent.db",
        help="本轮新建的 SQLite 文件路径，不读取 OPS_DATABASE_URL",
    )
    ap.add_argument("--anchor", default="", help="时间基准（ISO），不填用当前时间")
    args = ap.parse_args()

    anchor = datetime.fromisoformat(args.anchor) if args.anchor else datetime.now()
    try:
        counts = create_fixture(args.database, anchor)
    except FileExistsError:
        ap.error("文件已存在，请用 --database 指定新路径")
    print("OPS_DATABASE_URL=sqlite:///" + args.database.absolute().as_posix())

    print()
    print("时间基准 " + str(counts.pop("anchor")))
    for k, v in counts.items():
        print("  " + k.ljust(14) + " " + str(v))
    print()
    print("故事线：")
    print("  demo-hot      HBase RegionServer-12 RPC 队列 120 -> 1832，memstore 380 -> 1980MB")
    print("  demo-archive  Impala 单查询 118 秒，发生 spill 和 broadcast join")
    print("  demo-hot      HDFS DataNode-12 写块均值峰值 420ms，YARN 队列无等待")
    print("  demo-archive  YARN root.etl 待分配内存峰值 49152MB，HDFS 写块耗时平稳")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
