"""Add monthly_closing_runs and wallet_history tables

Revision ID: 0007_monthly_closing_runs
Revises: 0006_phase2_schema_consolidation
Create Date: 2026-12-05 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "0007_monthly_closing_runs"
down_revision = "0006_phase2_schema_consolidation"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "monthly_closing_runs" not in tables:
        op.create_table(
            "monthly_closing_runs",
            sa.Column("id", sa.Integer(), primary_key=True, index=True),
            sa.Column("closing_type", sa.String(length=50), nullable=False),
            sa.Column("period", sa.String(length=7), nullable=False),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="completed"),
            sa.Column("processed_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_distributed_usd", sa.Float(), nullable=False, server_default="0.0"),
            sa.Column("executed_at", sa.DateTime(), server_default=sa.func.now()),
            sa.UniqueConstraint("closing_type", "period", name="uq_monthly_closing_type_period"),
        )

    if "wallet_history" not in tables:
        op.create_table(
            "wallet_history",
            sa.Column("id", sa.Integer(), primary_key=True, index=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("amount", sa.Float(), nullable=False),
            sa.Column("transaction_type", sa.String(length=50), nullable=False),
            sa.Column("description", sa.String(length=500), nullable=True),
            sa.Column("reference_id", sa.String(length=100), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        )
        op.create_index("ix_wallet_history_user_id", "wallet_history", ["user_id"])


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "wallet_history" in tables:
        op.drop_table("wallet_history")
    if "monthly_closing_runs" in tables:
        op.drop_table("monthly_closing_runs")
