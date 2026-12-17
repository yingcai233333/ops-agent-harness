import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    schema = sa.inspect(op.get_bind())
    if not schema.has_table("cm_collection_state"):
        op.create_table(
            "cm_collection_state",
            sa.Column("cluster_name", sa.String(length=64), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("batch_id", sa.String(length=32), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False),
            sa.Column("last_attempt_at", sa.DateTime(), nullable=True),
            sa.Column("last_success_at", sa.DateTime(), nullable=True),
            sa.Column("window_end", sa.DateTime(), nullable=True),
            sa.Column("points", sa.Integer(), nullable=False),
            sa.PrimaryKeyConstraint("cluster_name"),
        )
    if not schema.has_table("turn_request"):
        op.create_table(
            "turn_request",
            sa.Column("key", sa.String(length=64), nullable=False),
            sa.Column("fingerprint", sa.String(length=64), nullable=False),
            sa.Column("attempt", sa.String(length=32), nullable=False),
            sa.Column("lease_until", sa.DateTime(), nullable=False),
            sa.Column("response", sa.Text(), nullable=True),
            sa.PrimaryKeyConstraint("key"),
        )
    if "ix_conversation_owner_page" not in {
        item["name"] for item in schema.get_indexes("conversation")
    }:
        op.create_index(
            "ix_conversation_owner_page",
            "conversation",
            ["user_id", "updated_at", "id"],
            unique=False,
        )
    if "ix_message_conversation_page" not in {
        item["name"] for item in schema.get_indexes("message")
    }:
        op.create_index(
            "ix_message_conversation_page", "message", ["conversation_id", "id"], unique=False
        )


def downgrade():
    raise RuntimeError("保留数据。回滚应用时继续保留兼容的增量结构")
