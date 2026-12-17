"""时序、日志与基础设施诊断工具按执行上下文选择证据库。"""

from app.core.config import get_settings
from app.store.session import session_scope
from app.store.starrocks import starrocks_read


def uses_starrocks(ctx, dataset: str) -> bool:
    return ctx.evidence_source == "starrocks_all" or (
        ctx.evidence_source == "starrocks" and dataset == "log"
    )


def monitoring_session(ctx, dataset: str):
    if uses_starrocks(ctx, dataset):
        return starrocks_read()
    return session_scope()


def max_sample_gap() -> int:
    """监控数据源允许的最大采样间隔，单位为秒。"""
    return get_settings().metric_max_gap_seconds
