# -*- coding: utf-8 -*-
"""数据模型：CM 数据的本地快照。

为什么长这样：**采集和消费分离**。

生产环境由一个采集器定期把 Cloudera Manager 的数据拉下来写进这些表；
本地没有生产环境，就由 scripts/gen_mock_data.py 生成同样形状的数据。

对工具层来说两者没有区别 —— 它只查库。这样本地验证过的逻辑，
换到生产只需要把「谁往表里写」从模拟器换成采集器，代码一行不改。

表结构刻意贴近 CM 的概念（cluster / service / role / host / metric / event / log），
不另造一套抽象。理由：诊断知识全是围绕这些概念建立的，
换成「实体-属性-值」那套通用模型，反而对不上专家的思路。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
from sqlalchemy.dialects.mysql import MEDIUMBLOB, MEDIUMTEXT
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


TIMESTAMP = DateTime().with_variant(MySQLDateTime(fsp=6), "mysql")
LARGE_COUNT = BigInteger().with_variant(Integer(), "sqlite")


class Cluster(Base):
    """一个 CDP 集群。"""

    __tablename__ = "cluster"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)  # demo-hot
    display_name: Mapped[str] = mapped_column(String(128), default="")
    env: Mapped[str] = mapped_column(String(16), default="prod")  # 环境标签
    cm_version: Mapped[str] = mapped_column(String(32), default="")  # 7.6.1
    cm_api_version: Mapped[str] = mapped_column(String(16), default="")  # v40 / v41
    cdp_version: Mapped[str] = mapped_column(String(32), default="")  # 7.1.9
    note: Mapped[str] = mapped_column(String(255), default="")


class Host(Base):
    """集群里的机器。"""

    __tablename__ = "host"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cluster_name: Mapped[str] = mapped_column(String(64), index=True)
    hostname: Mapped[str] = mapped_column(String(128))  # dn-08.db.example
    ip: Mapped[str] = mapped_column(String(64), default="")
    rack: Mapped[str] = mapped_column(String(64), default="")

    __table_args__ = (UniqueConstraint("cluster_name", "hostname", name="uq_host"),)


class Service(Base):
    """CM 里的服务，例如 HBASE、IMPALA、HDFS、YARN。"""

    __tablename__ = "service"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cluster_name: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(64))  # HBASE-1
    type: Mapped[str] = mapped_column(String(32))  # HBASE
    version: Mapped[str] = mapped_column(String(32), default="")
    state: Mapped[str] = mapped_column(String(32), default="")  # STARTED
    health_summary: Mapped[str] = mapped_column(String(32), default="")  # GOOD / CONCERNING / BAD

    __table_args__ = (UniqueConstraint("cluster_name", "name", name="uq_service"),)


class Role(Base):
    """服务下的角色实例，例如 RegionServer、Impala Daemon。"""

    __tablename__ = "role"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cluster_name: Mapped[str] = mapped_column(String(64), index=True)
    service_name: Mapped[str] = mapped_column(String(64), index=True)
    name: Mapped[str] = mapped_column(String(128))  # hbase-REGIONSERVER-12
    type: Mapped[str] = mapped_column(String(32))  # REGIONSERVER
    host_name: Mapped[str] = mapped_column(String(128), default="")
    state: Mapped[str] = mapped_column(String(32), default="")
    health_summary: Mapped[str] = mapped_column(String(32), default="")

    __table_args__ = (UniqueConstraint("cluster_name", "name", name="uq_role"),)


class MetricPoint(Base):
    """时序指标的一个采样点。

    窄表（一行一个点）而不是宽表：CM 的指标集合因版本和服务而异，
    宽表每加一个指标就要改 schema，窄表不用。
    代价是查询要多一次 metric 过滤 —— 下面这个复合索引就是为它准备的。
    """

    __tablename__ = "metric_point"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cluster_name: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(16))  # CLUSTER / SERVICE / ROLE / HOST / QUEUE
    entity_name: Mapped[str] = mapped_column(String(128))
    metric: Mapped[str] = mapped_column(String(64))
    ts: Mapped[datetime] = mapped_column(TIMESTAMP, index=False)
    value: Mapped[float] = mapped_column(Float)

    __table_args__ = (
        Index("ix_metric_lookup", "cluster_name", "entity_type", "entity_name", "metric", "ts"),
    )


class Event(Base):
    """CM 事件：健康恶化、配置变更、角色重启。诊断时用来看「什么时候开始变的」。"""

    __tablename__ = "event"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cluster_name: Mapped[str] = mapped_column(String(64), index=True)
    ts: Mapped[datetime] = mapped_column()
    category: Mapped[str] = mapped_column(String(64), default="")  # HEALTH / LOG / CONFIG
    severity: Mapped[str] = mapped_column(String(16), default="")  # INFO / WARN / ERROR
    entity: Mapped[str] = mapped_column(String(128), default="")  # 出事的对象
    content: Mapped[str] = mapped_column(Text, default="")


class LogEntry(Base):
    """日志摘要。

    只存「诊断有用的那几行」，不是全量日志 —— 全量在 ES 里，
    这里存的是采集器按关键词挑出来的样本，够 Agent 判断就够了。
    """

    __tablename__ = "log_entry"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cluster_name: Mapped[str] = mapped_column(String(64), index=True)
    service_name: Mapped[str] = mapped_column(String(64), index=True)
    role_name: Mapped[str] = mapped_column(String(128), default="")
    ts: Mapped[datetime] = mapped_column()
    level: Mapped[str] = mapped_column(String(16), default="")  # WARN / ERROR
    message: Mapped[str] = mapped_column(Text)

    __table_args__ = (Index("ix_log_lookup", "cluster_name", "service_name", "ts"),)


class ImpalaQuery(Base):
    """Impala 查询历史（慢查询诊断用）。"""

    __tablename__ = "impala_query"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    cluster_name: Mapped[str] = mapped_column(String(64), index=True)
    query_id: Mapped[str] = mapped_column(String(64), index=True)
    user: Mapped[str] = mapped_column(String(64), default="")
    start_ts: Mapped[datetime] = mapped_column()
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="")  # FINISHED / EXCEPTION
    pool: Mapped[str] = mapped_column(String(64), default="")
    rows_fetched: Mapped[int] = mapped_column(LARGE_COUNT, default=0)
    bytes_read: Mapped[int] = mapped_column(LARGE_COUNT, default=0)
    sql_text: Mapped[str] = mapped_column(Text, default="")


class Conversation(Base):
    """一次会话。

    为什么要落库：之前 conversation_id 只在单次请求里传递，
    刷新页面历史就没了，出了问题也追溯不到「当时问的是什么」。
    """

    __tablename__ = "conversation"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), default="local", index=True)
    # 标题取第一句话的前 60 字，够列表页辨认
    title: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP, default=datetime.now, index=True)
    __table_args__ = (Index("ix_conversation_owner_page", "user_id", "updated_at", "id"),)


class Message(Base):
    """会话里的一条消息。

    meta 存 JSON：步数、耗时、token、工具调用序列、证据 id。
    单独存成文本而不是拆表，是因为这些东西只增不改、只在回放时整体读，
    拆表反而增加 join 成本。
    """

    __tablename__ = "message"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("conversation.id"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # user / assistant
    content: Mapped[str] = mapped_column(Text, default="")
    meta: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    __table_args__ = (Index("ix_message_conversation_page", "conversation_id", "id"),)


class TurnRequest(Base):
    """幂等请求的执行租约和完成后可回放的 SSE 结果。"""

    __tablename__ = "turn_request"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    attempt: Mapped[str] = mapped_column(String(32))
    lease_until: Mapped[datetime] = mapped_column(TIMESTAMP)
    response: Mapped[str | None] = mapped_column(Text)


class CollectionState(Base):
    """每个集群最后一次采集尝试和最近一次成功的水位。时间统一存 UTC。"""

    __tablename__ = "cm_collection_state"
    cluster_name: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    batch_id: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(32), default="pending")
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime)
    window_end: Mapped[datetime | None] = mapped_column(DateTime)
    points: Mapped[int] = mapped_column(Integer, default=0)


class AlertCursor(Base):
    __tablename__ = "alert_cursor"
    feed: Mapped[str] = mapped_column(String(64), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger)


class AlertJob(Base):
    __tablename__ = "alert_job"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(64))
    event_id: Mapped[str] = mapped_column(String(128))
    cluster: Mapped[str] = mapped_column(String(64))
    service: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(128))
    triggered_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    monitor_state: Mapped[str] = mapped_column(String(16))
    evidence_source: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    status: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease_token: Mapped[str] = mapped_column(String(32), default="")
    available_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    conversation_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("conversation.id"), unique=True
    )
    report: Mapped[str] = mapped_column(Text, default="")
    notification: Mapped[str] = mapped_column(String(16), default="")
    action_id: Mapped[str | None] = mapped_column(String(32))
    recovery_id: Mapped[str | None] = mapped_column(String(32))
    closed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    closed_by: Mapped[str] = mapped_column(String(128), default="")
    __table_args__ = (
        Index("ix_alert_claim", "status", "available_at"),
        Index("ix_alert_cluster_time", "cluster", "triggered_at", "id"),
    )


class AlertHistory(Base):
    """由操作员提交的处置与程序复查的恢复证据分开记录。"""

    __tablename__ = "alert_history"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    alert_id: Mapped[str] = mapped_column(String(64), ForeignKey("alert_job.id"))
    kind: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    payload: Mapped[str] = mapped_column(Text)
    __table_args__ = (Index("ix_alert_history_time", "alert_id", "created_at", "id"),)


class ArchiveVersion(Base):
    __tablename__ = "archive_version"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    doc_key: Mapped[str] = mapped_column(String(32))
    version: Mapped[int] = mapped_column(Integer)
    owner: Mapped[str] = mapped_column(String(64))
    document_scope: Mapped[str] = mapped_column(String(64))
    clusters_json: Mapped[str] = mapped_column(Text)
    source_type: Mapped[str] = mapped_column(String(16))
    source_ref: Mapped[str] = mapped_column(String(160))
    source_snapshot: Mapped[str] = mapped_column(Text, default="")
    file_name: Mapped[str] = mapped_column(String(200), default="")
    original: Mapped[bytes] = mapped_column(
        LargeBinary().with_variant(MEDIUMBLOB(), "mysql"), deferred=True
    )
    title: Mapped[str] = mapped_column(String(160))
    category: Mapped[str] = mapped_column(String(16))
    component: Mapped[str] = mapped_column(String(16))
    component_version: Mapped[str] = mapped_column(String(40))
    effective_on: Mapped[date] = mapped_column(Date)
    body: Mapped[str] = mapped_column(Text().with_variant(MEDIUMTEXT(), "mysql"))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP)
    reviewed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP)
    reviewed_by: Mapped[str] = mapped_column(String(128), default="")
    __table_args__ = (
        UniqueConstraint("doc_key", "version", name="uq_archive_version"),
        Index("ix_archive_scope_review", "document_scope", "reviewed_at", "id"),
    )
