"""显式迁移配置中的数据库。部署时由单个具有 DDL 权限的任务运行。"""

from pathlib import Path

from alembic import command
from alembic.config import Config

from app.core.config import get_settings


def main() -> None:
    if not get_settings().database_url:
        raise SystemExit("请显式配置 OPS_DATABASE_URL 后再迁移")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "head")
    command.current(config)


if __name__ == "__main__":
    main()
