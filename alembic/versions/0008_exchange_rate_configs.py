"""Add exchange_rate_configs table

Revision ID: 0008_exchange_rate_configs
Revises: 0007_monthly_closing_runs
Create Date: 2026-12-05 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "0008_exchange_rate_configs"
down_revision = "0007_monthly_closing_runs"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "exchange_rate_configs" not in tables:
        op.create_table(
            "exchange_rate_configs",
            sa.Column("id", sa.Integer(), primary_key=True, index=True),
            sa.Column("rate_key", sa.String(length=50), nullable=False, unique=True),
            sa.Column("rate_value", sa.Float(), nullable=False),
            sa.Column("source", sa.String(length=50), nullable=False, server_default="default"),
            sa.Column("updated_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
        )
        op.create_index(
            "ix_exchange_rate_configs_rate_key",
            "exchange_rate_configs",
            ["rate_key"],
            unique=True,
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "exchange_rate_configs" in tables:
        op.drop_table("exchange_rate_configs")
