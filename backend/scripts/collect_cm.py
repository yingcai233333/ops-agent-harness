"""对配置的单个 CM 集群执行一批只读状态与指标采集。"""

import argparse
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import TypeAdapter

from app.clients.cm import CMClient
from app.clients.collector import MetricMapping, collect
from app.core.config import get_settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metrics", type=Path, required=True)
    parser.add_argument("--start-at", type=datetime.fromisoformat)
    parser.add_argument("--end-at", type=datetime.fromisoformat)
    args = parser.parse_args()
    settings = get_settings()
    url = urlsplit(settings.cm_url)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or not settings.cm_user
        or not settings.cm_password
        or not settings.cm_cluster
        or not settings.cm_ca_file
    ):
        parser.error("需要目标 CM HTTPS 地址、只读凭据、集群名、内网 CA")
    mappings = TypeAdapter(list[MetricMapping]).validate_json(
        args.metrics.read_text(encoding="utf-8")
    )
    cm = CMClient(
        settings.cm_url,
        settings.cm_user,
        settings.cm_password,
        settings.cm_api_version,
        settings.cm_timeout,
        ca_file=settings.cm_ca_file,
    )
    output = asyncio.run(
        collect(
            cm,
            settings.cm_cluster,
            mappings,
            start_at=args.start_at,
            end_at=args.end_at or datetime.now(timezone.utc),
        )
    )
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
