import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import DATETIME

revision = "0003"
down_revision = "0002"


def upgrade():
    # SQLite INTEGER 已支持 64 位，现有本地文件无需重建。
    if op.get_bind().dialect.name != "mysql":
        return
    for name in ("rows_fetched", "bytes_read"):
        op.alter_column(
            "impala_query",
            name,
            existing_type=sa.Integer(),
            type_=sa.BigInteger(),
            existing_nullable=False,
        )
    for table, name in (
        ("metric_point", "ts"),
        ("conversation", "updated_at"),
        ("turn_request", "lease_until"),
    ):
        op.alter_column(
            table, name, existing_type=sa.DateTime(), type_=DATETIME(fsp=6), existing_nullable=False
        )


def downgrade():
    raise RuntimeError("回滚应用时继续使用兼容的宽列，避免损失计数和时间精度")
