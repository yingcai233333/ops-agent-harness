"""消费告警，顺序执行待诊断任务。生产和本地运行同一套任务状态机。"""

import argparse
import asyncio
import json
import logging
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import URL

from app.agent import loop
from app.alerts import notify, policy, worker
from app.core.auth import resolve
from app.core.config import get_settings
from app.store.session import run_db


async def work(once: bool) -> None:
    settings = get_settings()
    if not settings.alert_enabled or not settings.database_url:
        raise SystemExit("需要启用告警功能并显式配置应用数据库")
    fixture = None
    if settings.alert_fixture_db:
        path = Path(settings.alert_fixture_db).resolve()
        if settings.shared_deployment or settings.starrocks_url or not path.is_file():
            raise SystemExit("本地模拟源需为已有的 SQLite 文件，且只能在本地模式启用")
        fixture = create_engine(URL.create("sqlite", database=str(path)), hide_parameters=True)
    elif not settings.starrocks_url:
        raise SystemExit("需要配置 StarRocks 告警源")

    gateway = loop.ModelGateway()
    try:
        webhooks = notify.destinations(settings)
        while True:
            # 每轮检查权限。来源暂时不可读时仍可处理此前已入库的任务。
            auth = await run_db(lambda: resolve(settings.alert_worker_api_key))
            try:
                policy.worker_clusters(auth, settings)
            except ValueError as exc:
                raise SystemExit(str(exc)) from None
            try:
                stats = await worker.poll(auth, settings, fixture)
            except Exception as exc:
                if once:
                    raise SystemExit(f"告警读取失败 ({type(exc).__name__})") from None
                logging.warning("告警读取失败 (%s)", type(exc).__name__)
                stats = {}
            try:
                outcome = await worker.process_next(auth, settings, gateway, webhooks)
            except Exception as exc:
                if once:
                    raise SystemExit(f"告警任务提交失败 ({type(exc).__name__})") from None
                logging.warning("告警任务提交失败 (%s)", type(exc).__name__)
                outcome = None
            if stats.get("read") or outcome or once:
                print(
                    json.dumps({"ingest": stats, "outcome": outcome}, ensure_ascii=False),
                    flush=True,
                )
            if once:
                return
            # 历史积压也按轮询间隔读取，避免批次刚好读满时连续压 StarRocks。
            await asyncio.sleep(settings.alert_poll_seconds)
    finally:
        await gateway.close()
        await asyncio.to_thread(loop.close_tracing)
        if fixture is not None:
            fixture.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="读取一页并处理至多一个待办任务")
    asyncio.run(work(parser.parse_args().once))
