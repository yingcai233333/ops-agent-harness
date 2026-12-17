# -*- coding: utf-8 -*-
"""数据库连接与会话。

本地用 SQLite。MySQL 和文件 SQLite 都有每进程的连接池上限。
注意：SQLite 和 MySQL 在 SQL 方言上有差异（比如日期函数、大小写、并发写），
所以生产前必须用 MySQL 再跑一遍测试，不能只看本地绿了就算数。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import TypeVar

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings

T = TypeVar("T")

_engine = None
_engine_lock = Lock()
_SessionLocal: sessionmaker[Session] | None = None


def _default_sqlite_url() -> str:
    """没配数据库时落一个本地文件，保证「clone 下来就能跑」。"""
    root = Path(__file__).resolve().parents[3]
    return "sqlite:///" + str(root / "data" / "ops_agent.db").replace("\\", "/")


def get_engine():
    global _engine
    with _engine_lock:
        if _engine is not None:
            return _engine
        settings = get_settings()
        url = make_url(settings.database_url or _default_sqlite_url())
        backend = url.get_backend_name()
        file_sqlite = (
            backend == "sqlite"
            and url.database not in (None, "", ":memory:")
            and url.query.get("mode") != "memory"
        )
        if file_sqlite and url.query.get("uri") not in ("true", "1"):
            Path(url.database).parent.mkdir(parents=True, exist_ok=True)
        options: dict = {}
        if file_sqlite or backend in ("mysql", "mariadb"):
            options = {
                "pool_size": settings.db_pool_size,
                "max_overflow": 0,
                "pool_timeout": settings.db_pool_timeout,
            }
        if file_sqlite:
            # 池化连接可能在不同工作线程间复用，放开 SQLite 线程检查
            options["connect_args"] = {"check_same_thread": False}
        if backend == "mysql" and url.get_driver_name() == "pymysql":
            zone = settings.db_mysql_time_zone
            if not re.fullmatch(r"[+-](?:0[0-9]|1[0-4]):[0-5][0-9]", zone):
                raise ValueError("MySQL 时区请使用数值偏移，如 +00:00")
            options.update(pool_pre_ping=True, pool_recycle=600)
            args = {
                "connect_timeout": settings.db_mysql_connect_timeout,
                "read_timeout": settings.db_mysql_read_timeout,
                "write_timeout": settings.db_mysql_read_timeout,
                "init_command": (
                    f"SET SESSION time_zone = '{zone}', "
                    f"max_execution_time = {settings.db_mysql_select_ms}, "
                    f"innodb_lock_wait_timeout = {settings.db_mysql_read_timeout}"
                ),
            }
            if settings.db_mysql_ca_file:
                args.update(
                    ssl_ca=settings.db_mysql_ca_file, ssl_verify_cert=True, ssl_verify_identity=True
                )
            options["connect_args"] = args
        if settings.shared_deployment or backend == "mysql":
            options["hide_parameters"] = True
        _engine = create_engine(url, future=True, **options)
        return _engine


def get_sessionmaker() -> sessionmaker[Session]:
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine(), expire_on_commit=False, future=True)
    return _SessionLocal


@contextmanager
def session_scope() -> Iterator[Session]:
    """上下文管理器：正常提交、异常回滚、无论如何关闭。"""
    s = get_sessionmaker()()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def init_db() -> None:
    from app.store.models import Base

    Base.metadata.create_all(get_engine())


def reset_engine() -> None:
    """在没有活动请求的测试或演示中切库，先释放文件连接。"""
    global _engine, _SessionLocal
    with _engine_lock:
        if _engine is not None:
            _engine.dispose()
        _engine = None
        _SessionLocal = None


def _can_offload_db() -> bool:
    """文件 SQLite（已设 check_same_thread=False）和网络数据库可安全切到工作线程。
    测试注入的内存 sqlite:// 默认绑定创建线程，留在当前线程执行。
    """
    engine = get_engine()
    url = engine.url
    backend = url.get_backend_name()
    if backend != "sqlite":
        return True
    in_memory = url.database in (None, "", ":memory:") or url.query.get("mode") == "memory"
    return not in_memory


async def run_db(fn: Callable[[], T]) -> T:
    """把同步数据库查询放到工作线程，避免阻塞 FastAPI 异步事件循环。"""
    if _can_offload_db():
        return await asyncio.to_thread(fn)
    return fn()
