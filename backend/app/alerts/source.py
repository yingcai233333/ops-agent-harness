"""上游监控系统提供平铺视图，Agent 只消费已入库事件。"""

from datetime import datetime

from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, DateTime, String, column, select, table
from sqlalchemy.engine import Engine

from app.store.starrocks import starrocks_read

FEED = table(
    "ops_alert_feed",
    column("seq", BigInteger),
    column("source", String),
    column("event_id", String),
    column("rule", String),
    column("severity", String),
    column("cluster_name", String),
    column("service_name", String),
    column("role_name", String),
    column("triggered_at", DateTime),
    column("state", String),
)
NAME = r"^[A-Za-z0-9_.-]+$"


class EventRow(BaseModel):
    seq: int = Field(gt=0, lt=2**63, strict=True)
    source: str = Field(min_length=1, max_length=64, pattern=NAME)
    event_id: str = Field(min_length=1, max_length=128)
    rule: str = Field(min_length=1, max_length=64)
    severity: str = Field(min_length=1, max_length=16)
    cluster_name: str = Field(min_length=1, max_length=64, pattern=NAME)
    service_name: str = Field(min_length=1, max_length=64, pattern=NAME)
    role_name: str = Field(min_length=1, max_length=128, pattern=NAME)
    triggered_at: datetime
    state: str = Field(min_length=1, max_length=16)


def read_page(after: int, limit: int, fixture: Engine | None = None) -> list[dict]:
    query = select(FEED).where(FEED.c.seq > after).order_by(FEED.c.seq).limit(limit)
    if fixture is not None:
        with fixture.connect() as db:
            db.exec_driver_sql("PRAGMA query_only = ON")
            return [dict(row) for row in db.execute(query).mappings()]
    with starrocks_read(datetime_as_utc=False) as db:
        return [dict(row) for row in db.execute(query).mappings()]
