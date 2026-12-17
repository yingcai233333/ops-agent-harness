"""告警规则、与原始告警绑定的查询范围。"""

from datetime import datetime, timedelta, timezone

from app.agent.scope import DiagnosisScope
from app.core.auth import AuthContext
from app.core.config import Settings
from app.store.models import AlertJob

RULE = "hbase_write_latency"
METRIC = "memstore_size_mb"
RECOVERY_METRIC = "write_latency_ms"
TOOLS = ("cm_tsquery", "log_summary", "query_logs")


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def configured_clusters(settings: Settings) -> set[str]:
    return {name.strip() for name in settings.alert_clusters.split(",") if name.strip()}


def permitted_clusters(auth: AuthContext, settings: Settings) -> set[str]:
    """页面按当前用户可见的集群取交集。"""
    if not settings.alert_enabled or (
        auth.shared and not set(TOOLS) <= (auth.allowed_tools or set())
    ):
        return set()
    return configured_clusters(settings).intersection(auth.clusters)


def worker_clusters(auth: AuthContext, settings: Settings) -> set[str]:
    """一个来源只有一个消费水位，后台必须能处理配置里的所有集群。"""
    clusters = permitted_clusters(auth, settings)
    if not clusters or clusters != configured_clusters(settings):
        raise ValueError("告警后台身份必须拥有全部配置集群及诊断工具权限")
    return clusters


def incident_owner(job: AlertJob) -> str:
    # 隔离于普通私有会话，告警接口会先检查本次身份的集群和工具授权。
    return job.id


def scope_for(job: AlertJob, recovery: tuple[datetime, datetime] | None = None) -> DiagnosisScope:
    fired = job.triggered_at.replace(tzinfo=timezone.utc)
    # 首报按触发时间冻结窗口。恢复核验沿用角色，但使用值班员选的处置后窗口。
    start, end = recovery or (fired - timedelta(minutes=20), fired + timedelta(seconds=1))
    return DiagnosisScope(
        cluster=job.cluster,
        service=job.service,
        role=job.role,
        start_at=start,
        end_at=end,
        metrics=[RECOVERY_METRIC if recovery else METRIC],
        tools=["cm_tsquery"] if recovery else list(TOOLS),
    )


def question_for(job: AlertJob) -> str:
    scope = scope_for(job)
    return (
        f"监控告警：{job.cluster} 集群 {job.service} 的 {job.role} 写入延迟异常。"
        f"诊断窗口为 {scope.start_at.isoformat()} 至 {scope.end_at.isoformat()}。"
        f"先用 cm_tsquery 查询 ROLE 的 {METRIC}，再用 log_summary 统计所有级别（level 留空）。"
        "若有最早 ERROR/FATAL，使用 query_logs 按编号核对原文。三个工具共用同一绝对窗口。"
        "请列出观测、证据、可能原因和缺少什么。把处置作为人工建议。"
    )
