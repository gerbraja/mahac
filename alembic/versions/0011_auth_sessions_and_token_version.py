"""Add refresh_tokens table and users.token_version for revocable sessions

Revision ID: 0011_auth_sessions_and_token_version
Revises: 0010_ledger_and_numeric_money
Create Date: 2026-12-06 21:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "0011_auth_sessions_and_token_version"
down_revision = "0010_ledger_and_numeric_money"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" in tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "token_version" not in user_cols:
            op.add_column(
                "users",
                sa.Column(
                    "token_version",
                    sa.Integer(),
                    nullable=False,
                    server_default="1",
                ),
            )

    if "refresh_tokens" not in tables:
        op.create_table(
            "refresh_tokens",
            sa.Column("id", sa.Integer(), primary_key=True, index=True),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
            sa.Column("family_id", sa.String(length=64), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("replaced_by_hash", sa.String(length=64), nullable=True),
            sa.Column("user_agent", sa.String(length=300), nullable=True),
            sa.Column("ip_address", sa.String(length=64), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )
        op.create_index("ix_refresh_tokens_user_id", "refresh_tokens", ["user_id"])
        op.create_index(
            "ix_refresh_tokens_token_hash",
            "refresh_tokens",
            ["token_hash"],
            unique=True,
        )
        op.create_index(
            "ix_refresh_tokens_family_id", "refresh_tokens", ["family_id"]
        )
        op.create_index(
            "ix_refresh_tokens_expires_at", "refresh_tokens", ["expires_at"]
        )
        op.create_index(
            "ix_refresh_tokens_revoked_at", "refresh_tokens", ["revoked_at"]
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "refresh_tokens" in tables:
        op.drop_table("refresh_tokens")

    if "users" in tables:
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "token_version" in user_cols:
            op.drop_column("users", "token_version")
