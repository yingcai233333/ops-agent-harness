"""经 FE MySQL 协议访问 StarRocks。只执行应用构造的 SELECT。"""

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache

from sqlalchemy import Select
from sqlalchemy.dialects.mysql import dialect
from sqlalchemy.engine import IteratorResult, make_url
from sqlalchemy.engine.result import SimpleResultMetaData
from sqlalchemy.pool import QueuePool

from app.core.config import get_settings


@lru_cache(maxsize=1)
def _pool(url_string: str, size: int, timeout: int, ca_file: str, shared: bool) -> QueuePool:
    import pymysql

    url = make_url(url_string)
    if url.drivername != "mysql+pymysql" or not url.host or not url.database or url.query:
        raise ValueError("StarRocks 地址须显式指定 MySQL 驱动、主机和数据库")
    if shared and not ca_file:
        raise ValueError("共享环境需要 StarRocks TLS CA 文件")
    tls = dict(ssl_ca=ca_file, ssl_verify_cert=True, ssl_verify_identity=True) if ca_file else {}

    def connect():
        # 服务端先终止超时查询，客户端多等两秒来接收错误并归还或作废连接。
        return pymysql.connect(
            host=url.host,
            port=url.port or 9030,
            user=url.username,
            password=url.password,
            database=url.database,
            autocommit=True,
            charset="utf8mb4",
            connect_timeout=3,
            read_timeout=timeout + 2,
            write_timeout=3,
            init_command=f"SET query_timeout = {timeout}",
            **tls,
        )

    # StarRocks 走自己的协议连接池，不执行 MySQL 事务库的初始化 SQL。
    return QueuePool(
        connect, pool_size=size, max_overflow=0, timeout=2, recycle=300, reset_on_return=None
    )


class ReadConnection:
    def __init__(self, connection, *, datetime_as_utc: bool):
        self.connection = connection
        self.datetime_as_utc = datetime_as_utc

    def execute(self, statement: Select) -> IteratorResult:
        if not isinstance(statement, Select):
            raise ValueError("StarRocks 适配只执行 SELECT")
        # SQL 结构来自工具代码。时间、角色等值单独交给驱动绑定。
        compiled = statement.compile(
            dialect=dialect(paramstyle="pyformat"), compile_kwargs={"render_postcompile": True}
        )
        with self.connection.cursor() as cursor:
            cursor.execute(str(compiled), compiled.params)
            fields = [field[0] for field in cursor.description]
            rows = cursor.fetchall()
        if self.datetime_as_utc:
            # 契约规定 DATETIME 为 UTC。补时区后，现有工具按本机时区展示仍是同一时刻。
            rows = [
                tuple(
                    value.replace(tzinfo=timezone.utc) if isinstance(value, datetime) else value
                    for value in row
                )
                for row in rows
            ]
        return IteratorResult(SimpleResultMetaData(fields), iter(rows))

    def scalar(self, statement: Select):
        return self.execute(statement).scalar()

    def scalars(self, statement: Select):
        return self.execute(statement).scalars()


@contextmanager
def starrocks_read(*, datetime_as_utc: bool = True):
    import pymysql

    settings = get_settings()
    if not settings.starrocks_url:
        raise RuntimeError("StarRocks 来源未配置")
    pool = _pool(
        settings.starrocks_url,
        settings.starrocks_pool_size,
        settings.starrocks_query_seconds,
        settings.starrocks_ca_file,
        settings.shared_deployment,
    )
    connection = None
    try:
        connection = pool.connect()
        yield ReadConnection(connection, datetime_as_utc=datetime_as_utc)
    except pymysql.Error:
        # 读超时的连接可能还有晚到的数据包，丢弃连接并只报告错误类型。
        if connection is not None:
            connection.invalidate()
        raise RuntimeError("StarRocks 查询失败") from None
    finally:
        if connection is not None:
            connection.close()
