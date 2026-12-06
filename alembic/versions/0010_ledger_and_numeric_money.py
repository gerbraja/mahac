"""Add immutable double-entry ledger and migrate monetary columns to NUMERIC(18, 4)

Revision ID: 0010_ledger_and_numeric_money
Revises: 0009_gcs_binary_storage
Create Date: 2026-12-05 22:45:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "0010_ledger_and_numeric_money"
down_revision = "0009_gcs_binary_storage"
branch_labels = None
depends_on = None

MONETARY_COLUMNS = {
    "users": (
        "monthly_earnings",
        "total_earnings",
        "available_balance",
        "bank_balance",
        "released_matrix",
        "released_millionaire",
        "released_general",
        "verified_balance",
        "crypto_balance",
        "purchase_balance",
    ),
    "wallet_history": ("amount",),
    "wallet_transfers": ("amount",),
    "withdrawal_requests": ("amount",),
    "payment_requests": ("amount",),
    "withholding_records": (
        "gross_amount",
        "retefuente_amount",
        "reteica_amount",
        "total_withheld",
        "net_amount",
    ),
    "orders": (
        "total_usd",
        "total_cop",
        "total_pv",
        "shipping_cost_base",
        "shipping_tax_amount",
    ),
    "payment_transactions": ("amount",),
    "merchant_orders": (
        "total_amount_cop",
        "shipping_cost_cop",
        "commission_amount_cop",
        "guarantee_amount_cop",
        "pending_cash_amount_cop",
    ),
    "merchant_order_items": ("unit_price_cop",),
    "global_pools": ("total_accumulated", "current_balance"),
    "global_pool_distributions": ("total_distributed", "amount_per_user"),
    "global_pool_payouts": ("amount",),
    "unilevel_commissions": ("sale_amount", "commission_amount"),
    "binary_commissions": ("sale_amount", "commission_amount"),
    "binary_global_commissions": ("commission_amount",),
    "matrix_commissions": ("amount",),
    "sponsorship_commissions": ("package_amount", "commission_amount"),
}


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "wallet_ledger_entries" not in tables:
        op.create_table(
            "wallet_ledger_entries",
            sa.Column("id", sa.Integer(), primary_key=True, index=True),
            sa.Column("journal_id", sa.String(length=64), nullable=False),
            sa.Column("leg_index", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("idempotency_key", sa.String(length=160), nullable=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("account_code", sa.String(length=50), nullable=False),
            sa.Column("entry_type", sa.String(length=10), nullable=False),
            sa.Column("amount", sa.Numeric(18, 4), nullable=False),
            sa.Column("signed_amount", sa.Numeric(18, 4), nullable=False),
            sa.Column("currency", sa.String(length=10), nullable=False, server_default="USD"),
            sa.Column("balance_before", sa.Numeric(18, 4), nullable=True),
            sa.Column("balance_after", sa.Numeric(18, 4), nullable=True),
            sa.Column("event_type", sa.String(length=60), nullable=False),
            sa.Column("reference_type", sa.String(length=50), nullable=True),
            sa.Column("reference_id", sa.String(length=100), nullable=True),
            sa.Column("description", sa.String(length=500), nullable=True),
            sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("journal_id", "leg_index", name="uq_wallet_ledger_journal_leg"),
            sa.UniqueConstraint("idempotency_key", "leg_index", name="uq_wallet_ledger_idempotency_leg"),
            sa.CheckConstraint("amount > 0", name="ck_wallet_ledger_amount_positive"),
            sa.CheckConstraint("entry_type IN ('debit', 'credit')", name="ck_wallet_ledger_entry_type"),
        )
        op.create_index("ix_wallet_ledger_entries_journal_id", "wallet_ledger_entries", ["journal_id"])
        op.create_index("ix_wallet_ledger_entries_idempotency_key", "wallet_ledger_entries", ["idempotency_key"])
        op.create_index("ix_wallet_ledger_entries_user_id", "wallet_ledger_entries", ["user_id"])
        op.create_index("ix_wallet_ledger_entries_account_code", "wallet_ledger_entries", ["account_code"])
        op.create_index("ix_wallet_ledger_entries_event_type", "wallet_ledger_entries", ["event_type"])
        op.create_index("ix_wallet_ledger_entries_reference_type", "wallet_ledger_entries", ["reference_type"])
        op.create_index("ix_wallet_ledger_entries_reference_id", "wallet_ledger_entries", ["reference_id"])
        op.create_index("ix_wallet_ledger_entries_created_at", "wallet_ledger_entries", ["created_at"])

    if bind.dialect.name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION prevent_wallet_ledger_mutation()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION USING MESSAGE = 'wallet_ledger_entries is immutable (' || TG_OP || ' is prohibited)';
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        op.execute(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_trigger WHERE tgname = 'trg_prevent_wallet_ledger_mutation'
                ) THEN
                    CREATE TRIGGER trg_prevent_wallet_ledger_mutation
                    BEFORE UPDATE OR DELETE ON wallet_ledger_entries
                    FOR EACH ROW EXECUTE FUNCTION prevent_wallet_ledger_mutation();
                END IF;
            END $$;
            """
        )

        for table_name, cols in MONETARY_COLUMNS.items():
            if table_name not in tables:
                continue
            for col_name in cols:
                row = bind.execute(
                    sa.text(
                        """
                        SELECT data_type, numeric_precision, numeric_scale
                        FROM information_schema.columns
                        WHERE table_schema = 'public'
                          AND table_name = :tname
                          AND column_name = :cname
                        """
                    ),
                    {"tname": table_name, "cname": col_name},
                ).fetchone()
                if not row:
                    continue
                if row[0] == "numeric" and row[1] == 18 and row[2] == 4:
                    continue
                op.execute(
                    sa.text(
                        f'ALTER TABLE "{table_name}" ALTER COLUMN "{col_name}" '
                        f'TYPE NUMERIC(18, 4) USING ROUND("{col_name}"::numeric, 4)'
                    )
                )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if bind.dialect.name == "postgresql":
        op.execute(
            "DROP TRIGGER IF EXISTS trg_prevent_wallet_ledger_mutation ON wallet_ledger_entries"
        )
        op.execute("DROP FUNCTION IF EXISTS prevent_wallet_ledger_mutation()")

    if "wallet_ledger_entries" in tables:
        op.drop_table("wallet_ledger_entries")
