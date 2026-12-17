"""日志和指标共用的时间范围。"""

from datetime import datetime, timedelta, timezone

from app.tools.base import ToolInputError

TS_QUERY_MAX_MINUTES = 120


def sample_coverage(end: datetime, latest: datetime, max_gap: int) -> dict:
    """相对于用户查询的窗口终点判断滞后，不能用峰值时刻或服务器当前时间代替。"""
    gap = (end.astimezone(timezone.utc) - latest.astimezone(timezone.utc)).total_seconds()
    return {
        "status": "lagging" if gap > max_gap else "within_gap",
        "gap_seconds": gap,
        "max_gap_seconds": max_gap,
        "latest_sample_at": latest.isoformat(),
    }


def resolve_time_window(
    minutes: int,
    start_at: datetime | None,
    end_at: datetime | None,
    *,
    max_minutes: int,
) -> tuple[datetime, datetime]:
    if start_at is None and end_at is None:
        end = datetime.now(timezone.utc)
        return end - timedelta(minutes=minutes), end
    if start_at is None or end_at is None:
        raise ToolInputError("start_at 和 end_at 必须一起填写")
    if start_at.utcoffset() is None or end_at.utcoffset() is None:
        raise ToolInputError("start_at 和 end_at 必须带时区，例如 +08:00")
    start = start_at.astimezone(timezone.utc)
    end = end_at.astimezone(timezone.utc)
    if not timedelta(0) < end - start <= timedelta(minutes=max_minutes):
        raise ToolInputError(f"时间窗必须大于 0 且不超过 {max_minutes} 分钟")
    return start, end


def storage_time(timestamp: datetime, *, utc: bool = False) -> datetime:
    """StarRocks 视图约定保存 UTC，旧模拟库保存无时区本地时间。"""
    zone = timezone.utc if utc else None
    return timestamp.astimezone(zone).replace(tzinfo=None)


def window_data(start: datetime, end: datetime) -> dict:
    return {
        "window_start": start.astimezone().isoformat(),
        "window_end": end.astimezone().isoformat(),
        "minutes": (end - start).total_seconds() / 60,
    }
