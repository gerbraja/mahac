"""Align production Cloud SQL tables (merchant_orders, merchants, pickup_points, products) with ORM models.

Revision ID: 0013_schema_alignment_merchant_orders
Revises: 0012_async_task_jobs
Create Date: 2026-12-15 13:45:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "0013_schema_alignment_merchant_orders"
down_revision = "0012_async_task_jobs"
branch_labels = None
depends_on = None

PG_ENUM_VALUES = {
    "merchantorderstatus": [
        "escrow_funded",
        "direct_cod_created",
        "shipped",
        "delivered_pending_rating",
        "delivered_pending_release",
        "delivered",
        "disputed_bad_rating",
        "disputed",
        "cancelled_refunded",
        "failed_delivery",
    ],
    "merchantstatus": [
        "active",
        "inactive",
        "pending",
        "suspended",
    ],
    "bonustype": [
        "PRODUCT_PURCHASE",
        "CAR_PURCHASE",
        "APARTMENT_PURCHASE",
        "TRAVEL",
    ],
    "bonusstatus": [
        "PENDING",
        "ACTIVE",
        "USED",
        "EXPIRED",
    ],
}


def _ensure_pg_enum_values() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    rows = bind.execute(sa.text("SELECT typname FROM pg_type WHERE typtype = 'e'")).fetchall()
    existing_enums = {str(r[0]) for r in rows}
    with op.get_context().autocommit_block():
        for enum_name, values in PG_ENUM_VALUES.items():
            if enum_name in existing_enums:
                for val in values:
                    op.execute(sa.text(f"ALTER TYPE {enum_name} ADD VALUE IF NOT EXISTS '{val}'"))


def _ensure_columns(table_name: str, columns: list[sa.Column]) -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if table_name not in set(inspector.get_table_names()):
        return
    existing = {col["name"] for col in inspector.get_columns(table_name)}
    for col in columns:
        if col.name not in existing:
            op.add_column(table_name, col)


def upgrade():
    _ensure_pg_enum_values()
    _ensure_columns(
        "merchant_orders",
        [
            sa.Column("tracking_number", sa.String(length=255), nullable=True),
            sa.Column("payment_mode", sa.String(length=50), nullable=True, server_default="escrow"),
            sa.Column("guarantee_amount_cop", sa.Numeric(18, 4), nullable=True, server_default="0"),
            sa.Column("pending_cash_amount_cop", sa.Numeric(18, 4), nullable=True, server_default="0"),
            sa.Column("rating_reason", sa.String(length=1000), nullable=True),
            sa.Column("release_at", sa.DateTime(), nullable=True),
            sa.Column("shipping_cost_cop", sa.Numeric(18, 4), nullable=True, server_default="0"),
            sa.Column("commission_amount_cop", sa.Numeric(18, 4), nullable=True, server_default="0"),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        ],
    )
    _ensure_columns(
        "merchants",
        [
            sa.Column("is_virtual_store", sa.Boolean(), nullable=True, server_default=sa.text("false")),
            sa.Column("is_approved_virtual_store", sa.Boolean(), nullable=True, server_default=sa.text("false")),
            sa.Column("store_slug", sa.String(length=255), nullable=True),
            sa.Column("logo_url", sa.String(length=255), nullable=True),
            sa.Column("banner_url", sa.String(length=255), nullable=True),
            sa.Column("store_description", sa.String(length=1000), nullable=True),
            sa.Column("payment_instructions", sa.String(length=2000), nullable=True),
            sa.Column("rating_avg", sa.Float(), nullable=True, server_default="0"),
            sa.Column("rating_count", sa.Integer(), nullable=True, server_default="0"),
            sa.Column("customer_service_phone", sa.String(length=50), nullable=True),
            sa.Column("terms_accepted", sa.Boolean(), nullable=True, server_default=sa.text("false")),
            sa.Column("terms_accepted_at", sa.DateTime(), nullable=True),
            sa.Column("terms_accepted_ip", sa.String(length=50), nullable=True),
        ],
    )
    _ensure_columns(
        "pickup_points",
        [
            sa.Column("country", sa.String(length=100), nullable=True, server_default="Colombia"),
            sa.Column("active", sa.Boolean(), nullable=True, server_default=sa.text("true")),
        ],
    )
    _ensure_columns(
        "products",
        [
            sa.Column("direct_bonus_pv", sa.Float(), nullable=True, server_default="0"),
        ],
    )


def downgrade():
    pass
