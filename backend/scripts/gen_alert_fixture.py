"""在新目录生成应用库和独立告警源，不覆盖已有数据。"""

import argparse
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import Column, MetaData, Table, create_engine
from sqlalchemy.engine import URL

from app.alerts.policy import RECOVERY_METRIC, RULE
from app.alerts.source import FEED
from app.core.config import get_settings
from app.store.models import MetricPoint
from app.store.session import reset_engine, session_scope
from scripts.gen_mock_data import generate

CLUSTER = "demo-hot"
SERVICE = "HBASE-1"
ROLE = "hbase-REGIONSERVER-12"


def write_feed(path: Path, anchor: datetime):
    engine = create_engine(URL.create("sqlite", database=str(path)))
    identity = dict(
        source="demo",
        event_id="hbase-write-latency",
        rule=RULE,
        cluster_name=CLUSTER,
        service_name=SERVICE,
        role_name=ROLE,
        triggered_at=anchor.astimezone(timezone.utc).replace(tzinfo=None),
    )
    feed = Table(FEED.name, MetaData(), *[Column(col.name, col.type) for col in FEED.c])
    try:
        feed.create(engine)
        with engine.begin() as db:
            db.execute(
                feed.insert(),
                [
                    dict(identity, seq=1, state="firing", severity="critical"),
                    dict(identity, seq=2, state="firing", severity="critical"),
                    dict(
                        identity, seq=3, state="firing", severity="warning", event_id="low-priority"
                    ),
                    dict(identity, seq=4, state="recovered", severity="critical"),
                ],
            )
    finally:
        engine.dispose()


def seed_recovery(anchor: datetime) -> tuple[datetime, datetime]:
    with session_scope() as db:
        for offset, value in [(1, 3500.0), (2, 2200.0), (5, 200.0), (7, 180.0), (9, 175.0)]:
            db.add(
                MetricPoint(
                    cluster_name=CLUSTER,
                    entity_type="ROLE",
                    entity_name=ROLE,
                    metric=RECOVERY_METRIC,
                    ts=anchor + timedelta(minutes=offset),
                    value=value,
                )
            )
    return anchor + timedelta(minutes=4), anchor + timedelta(minutes=10)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    default = (
        Path(__file__).resolve().parents[2]
        / "data"
        / datetime.now().strftime("alert-demo-%Y%m%d-%H%M%S-%f")
    )
    parser.add_argument("--directory", type=Path, default=default)
    directory = parser.parse_args().directory.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    database = "sqlite:///" + (directory / "app.db").as_posix()
    os.environ["OPS_DATABASE_URL"] = database
    get_settings.cache_clear()
    reset_engine()
    anchor = generate(anchor=datetime.now() - timedelta(minutes=12))["anchor"]
    acted, verified = seed_recovery(anchor)
    feed = directory / "feed.db"
    write_feed(feed, anchor)
    print(f"OPS_DATABASE_URL={database}")
    print(f"OPS_ALERT_FIXTURE_DB={feed}")
    print(f"OPS_ALERT_CLUSTERS={CLUSTER}")
    print(f"告警触发于 {anchor.astimezone().isoformat()}")
    print(f"实际处置模拟时间 {acted.astimezone().isoformat()}")
    print(f"核验窗口 {acted.astimezone().isoformat()} 至 {verified.astimezone().isoformat()}")


if __name__ == "__main__":
    main()
