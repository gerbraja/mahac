"""Add async_task_jobs table for durable Cloud Tasks tracking and DLQ

Revision ID: 0012_async_task_jobs
Revises: 0011_auth_sessions_and_token_version
Create Date: 2026-12-12 21:30:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "0012_async_task_jobs"
down_revision = "0011_auth_sessions_and_token_version"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "async_task_jobs" not in tables:
        op.create_table(
            "async_task_jobs",
            sa.Column("id", sa.Integer(), primary_key=True, index=True),
            sa.Column("task_key", sa.String(length=160), nullable=False, unique=True),
            sa.Column("queue_name", sa.String(length=64), nullable=False),
            sa.Column("task_type", sa.String(length=64), nullable=False),
            sa.Column("endpoint_path", sa.String(length=160), nullable=False),
            sa.Column("payload_json", sa.Text(), nullable=False),
            sa.Column(
                "status",
                sa.String(length=32),
                nullable=False,
                server_default="queued",
            ),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("cloud_task_name", sa.String(length=300), nullable=True),
            sa.Column("request_id", sa.String(length=64), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
        )
        op.create_index(
            "ix_async_task_jobs_task_key",
            "async_task_jobs",
            ["task_key"],
            unique=True,
        )
        op.create_index(
            "ix_async_task_jobs_queue_name", "async_task_jobs", ["queue_name"]
        )
        op.create_index(
            "ix_async_task_jobs_task_type", "async_task_jobs", ["task_type"]
        )
        op.create_index("ix_async_task_jobs_status", "async_task_jobs", ["status"])
        op.create_index(
            "ix_async_task_jobs_created_at", "async_task_jobs", ["created_at"]
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "async_task_jobs" in tables:
        op.drop_table("async_task_jobs")
