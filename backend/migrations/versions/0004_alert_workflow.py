"""告警诊断、人工处置与知识归档。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0004"
down_revision = "0003"

STAMP = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")


def upgrade():
    schema = sa.inspect(op.get_bind())
    if not schema.has_table("alert_cursor"):
        op.create_table(
            "alert_cursor",
            sa.Column("feed", sa.String(64), primary_key=True),
            sa.Column("seq", sa.BigInteger(), nullable=False),
        )
    if not schema.has_table("alert_job"):
        op.create_table(
            "alert_job",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("source", sa.String(64), nullable=False),
            sa.Column("event_id", sa.String(128), nullable=False),
            sa.Column("cluster", sa.String(64), nullable=False),
            sa.Column("service", sa.String(64), nullable=False),
            sa.Column("role", sa.String(128), nullable=False),
            sa.Column("triggered_at", STAMP, nullable=False),
            sa.Column("monitor_state", sa.String(16), nullable=False),
            sa.Column("evidence_source", sa.String(16), nullable=False),
            sa.Column("created_at", STAMP, nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("lease_token", sa.String(32), nullable=False),
            sa.Column("available_at", STAMP, nullable=False),
            sa.Column(
                "conversation_id", sa.String(36), sa.ForeignKey("conversation.id"), unique=True
            ),
            sa.Column("report", sa.Text(), nullable=False),
            sa.Column("notification", sa.String(16), nullable=False),
            sa.Column("action_id", sa.String(32)),
            sa.Column("recovery_id", sa.String(32)),
            sa.Column("closed_at", STAMP),
            sa.Column("closed_by", sa.String(128), nullable=False),
        )
        op.create_index("ix_alert_claim", "alert_job", ["status", "available_at"])
        op.create_index("ix_alert_cluster_time", "alert_job", ["cluster", "triggered_at", "id"])
    if not schema.has_table("alert_history"):
        op.create_table(
            "alert_history",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("alert_id", sa.String(64), sa.ForeignKey("alert_job.id"), nullable=False),
            sa.Column("kind", sa.String(16), nullable=False),
            sa.Column("actor", sa.String(128), nullable=False),
            sa.Column("created_at", STAMP, nullable=False),
            sa.Column("payload", sa.Text(), nullable=False),
        )
        op.create_index("ix_alert_history_time", "alert_history", ["alert_id", "created_at", "id"])
    if not schema.has_table("archive_version"):
        op.create_table(
            "archive_version",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("doc_key", sa.String(32), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("owner", sa.String(64), nullable=False),
            sa.Column("document_scope", sa.String(64), nullable=False),
            sa.Column("clusters_json", sa.Text(), nullable=False),
            sa.Column("source_type", sa.String(16), nullable=False),
            sa.Column("source_ref", sa.String(160), nullable=False),
            sa.Column("source_snapshot", sa.Text(), nullable=False),
            sa.Column("file_name", sa.String(200), nullable=False),
            sa.Column(
                "original",
                sa.LargeBinary().with_variant(mysql.MEDIUMBLOB(), "mysql"),
                nullable=False,
            ),
            sa.Column("title", sa.String(160), nullable=False),
            sa.Column("category", sa.String(16), nullable=False),
            sa.Column("component", sa.String(16), nullable=False),
            sa.Column("component_version", sa.String(40), nullable=False),
            sa.Column("effective_on", sa.Date(), nullable=False),
            sa.Column("body", sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql"), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("updated_at", STAMP, nullable=False),
            sa.Column("reviewed_at", STAMP),
            sa.Column("reviewed_by", sa.String(128), nullable=False),
            sa.UniqueConstraint("doc_key", "version", name="uq_archive_version"),
        )
        op.create_index(
            "ix_archive_scope_review", "archive_version", ["document_scope", "reviewed_at", "id"]
        )


def downgrade():
    raise RuntimeError("保留告警和知识数据，应用回滚时保留新增表")
