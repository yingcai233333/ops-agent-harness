from alembic import context

from app.store.models import Base
from app.store.session import get_engine

if context.is_offline_mode():
    raise RuntimeError("迁移需连接数据库，核对已有结构后再执行")

with get_engine().connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
