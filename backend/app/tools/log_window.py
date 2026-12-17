"""两个日志工具共用的时间窗、筛选条件和单条日志引用。"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import func

from app.store.models import LogEntry
from app.tools.base import ToolInputError, ToolResult
from app.tools.time_window import storage_time

# 日志工具先控制字段和样本数量。Agent 发给模型前再检查整次请求体。
LOG_PAYLOAD_LIMIT = 5700
ID_PATTERN = re.compile(r"logrow:([1-9]\d{0,18}):[0-9a-f]{16}")


class LogWindowParams(BaseModel):
    cluster: str = Field(min_length=1, max_length=64, description="集群名")
    service: str = Field(default="", max_length=64, description="服务名，留空为全部")
    minutes: int = Field(default=60, ge=5, le=1440, description="未给绝对时间时的回看分钟数")
    role: str = Field(default="", max_length=128, description="角色名，留空为全部")
    level: str = Field(default="", max_length=16, description="日志级别，例如 ERROR，留空为全部")
    start_at: datetime | None = Field(default=None, description="包含的起点，ISO 8601，必须带时区")
    end_at: datetime | None = Field(default=None, description="不包含的终点，ISO 8601，必须带时区")


def log_filters(
    cluster: str,
    service: str,
    role: str,
    level: str,
    window: tuple[datetime, datetime] | None,
    *,
    utc: bool = False,
) -> list:
    filters = [LogEntry.cluster_name == cluster]
    if service:
        filters.append(LogEntry.service_name == service)
    if role:
        filters.append(LogEntry.role_name == role)
    if level:
        filters.append(LogEntry.level == level)
    if window is not None:
        start, end = window
        filters.append(LogEntry.ts >= storage_time(start, utc=utc))
        filters.append(LogEntry.ts < storage_time(end, utc=utc))
    return filters


def log_columns(preview_limit: int) -> tuple:
    return (
        LogEntry.id,
        LogEntry.cluster_name,
        LogEntry.ts,
        LogEntry.service_name,
        LogEntry.role_name,
        LogEntry.level,
        func.substr(LogEntry.message, 1, preview_limit + 1).label("preview"),
    )


def row_evidence_id(row: Any) -> str:
    # 来源、时间和固定长度的正文前缀都参与核对。摘要和详情计算方式一致。
    prefix = (row.preview or "")[:96]
    identity = [
        row.cluster_name,
        row.service_name,
        row.role_name,
        row.level,
        row.ts.isoformat(),
        prefix,
    ]
    original = json.dumps(identity, ensure_ascii=False).encode("utf-8")
    fingerprint = hashlib.sha256(original).hexdigest()[:16]
    return f"logrow:{row.id}:{fingerprint}"


def evidence_row_id(evidence_id: str) -> int:
    match = ID_PATTERN.fullmatch(evidence_id)
    if match is None:
        raise ToolInputError("请传入摘要或日志工具返回的单条日志证据编号")
    row_id = int(match.group(1))
    if row_id > 2**63 - 1:
        raise ToolInputError("日志证据编号超出有效范围")
    return row_id


def log_preview(row: Any, preview_limit: int) -> dict:
    message = row.preview or ""
    return {
        "ts": row.ts.astimezone().isoformat(),
        "service": row.service_name,
        "role": row.role_name,
        "level": row.level,
        "message": message[:preview_limit],
        "message_truncated": len(message) > preview_limit,
        "evidence_id": row_evidence_id(row),
    }


def fits_log_payload(result: ToolResult) -> bool:
    text = json.dumps(result.model_dump(), ensure_ascii=False, default=str)
    return len(text) <= LOG_PAYLOAD_LIMIT
