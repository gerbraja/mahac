import logging
import os
import uuid
from sqlalchemy import text

logger = logging.getLogger(__name__)

from backend.database.connection import Base
from backend.database.models.product import Product  # noqa: F401
from backend.database.models.pickup_point import PickupPoint  # noqa: F401
from backend.database.models.global_pool import (  # noqa: F401
    GlobalPool,
    GlobalPoolDistribution,
    GlobalPoolPayout,
)
from backend.database.models.media_file import MediaFile  # noqa: F401
from backend.database.models.compliance_record import ComplianceRecord  # noqa: F401
from backend.database.models.monthly_fiscal_closing import MonthlyFiscalClosing  # noqa: F401
from backend.database.models.monthly_closing_run import MonthlyClosingRun  # noqa: F401
from backend.database.models.wallet import WalletHistory  # noqa: F401
from backend.database.models.wallet_ledger import WalletLedgerEntry  # noqa: F401
from backend.database.models.exchange_rate import ExchangeRateConfig  # noqa: F401
from backend.database.models.refresh_token import RefreshToken  # noqa: F401
from backend.database.models.async_task_job import AsyncTaskJob  # noqa: F401


SCHEMA_STATEMENTS = [
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS rating_avg FLOAT DEFAULT 5.0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS rating_count INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS pin_failed_attempts INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS pin_locked_until TIMESTAMP NULL",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS driver_rating INTEGER",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS passenger_rating INTEGER",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS driver_rating_comment VARCHAR(255)",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS passenger_rating_comment VARCHAR(255)",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS payment_method VARCHAR(50) DEFAULT 'cash'",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS driver_earnings FLOAT",
    "ALTER TABLE physical_transactions ALTER COLUMN merchant_id DROP NOT NULL",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS rating_avg FLOAT DEFAULT 0.0",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS rating_count INTEGER DEFAULT 0",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS customer_service_phone VARCHAR(50)",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS payment_mode VARCHAR(50) DEFAULT 'escrow'",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS guarantee_amount_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS pending_cash_amount_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS rating_reason VARCHAR(1000)",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS release_at TIMESTAMP",
    "ALTER TABLE allied_commerces ADD COLUMN IF NOT EXISTS merchant_id INTEGER",
    """CREATE TABLE IF NOT EXISTS driver_credits (
        id SERIAL PRIMARY KEY,
        driver_id INTEGER NOT NULL REFERENCES users(id),
        credit_type VARCHAR(50) DEFAULT 'activation',
        principal_cop FLOAT NOT NULL,
        principal_usd FLOAT NOT NULL,
        interest_rate_daily FLOAT DEFAULT 0.0,
        free_days INTEGER DEFAULT 3,
        admin_fee_cop FLOAT DEFAULT 450.0,
        overdue_fee_cop FLOAT DEFAULT 0.0,
        status VARCHAR(50) DEFAULT 'active',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        paid_at TIMESTAMP,
        days_elapsed INTEGER DEFAULT 0,
        interest_cop FLOAT DEFAULT 0.0,
        total_paid_cop FLOAT DEFAULT 0.0,
        paid_via VARCHAR(50)
    )""",
    "CREATE INDEX IF NOT EXISTS ix_driver_credits_driver_id ON driver_credits(driver_id)",
    "ALTER TABLE driver_credits ADD COLUMN IF NOT EXISTS admin_fee_cop FLOAT DEFAULT 450.0",
    "ALTER TABLE driver_credits ADD COLUMN IF NOT EXISTS overdue_fee_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE driver_credits ADD COLUMN IF NOT EXISTS used_commission_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE driver_credits ADD COLUMN IF NOT EXISTS deadline_started_at TIMESTAMP NULL",
    """CREATE TABLE IF NOT EXISTS merchant_credits (
        id SERIAL PRIMARY KEY,
        merchant_id INTEGER NOT NULL REFERENCES merchants(id),
        user_id INTEGER REFERENCES users(id),
        credit_type VARCHAR(50) DEFAULT 'activation',
        principal_cop FLOAT NOT NULL,
        principal_usd FLOAT NOT NULL,
        admin_fee_cop FLOAT DEFAULT 450.0,
        overdue_fee_cop FLOAT DEFAULT 0.0,
        free_days INTEGER DEFAULT 3,
        status VARCHAR(50) DEFAULT 'active',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        paid_at TIMESTAMP,
        days_elapsed INTEGER DEFAULT 0,
        interest_cop FLOAT DEFAULT 0.0,
        total_paid_cop FLOAT DEFAULT 0.0,
        paid_via VARCHAR(50)
    )""",
    "CREATE INDEX IF NOT EXISTS ix_merchant_credits_merchant_id ON merchant_credits(merchant_id)",
    "CREATE INDEX IF NOT EXISTS ix_merchant_credits_user_id ON merchant_credits(user_id)",
    "ALTER TABLE merchant_credits ADD COLUMN IF NOT EXISTS admin_fee_cop FLOAT DEFAULT 450.0",
    "ALTER TABLE merchant_credits ADD COLUMN IF NOT EXISTS overdue_fee_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE merchant_credits ADD COLUMN IF NOT EXISTS used_commission_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE merchant_credits ADD COLUMN IF NOT EXISTS deadline_started_at TIMESTAMP NULL",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS supplier_has_iva BOOLEAN DEFAULT FALSE",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS supplier_iva_rate FLOAT DEFAULT 0.0",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS supplier_withholding_rate FLOAT DEFAULT 0.0",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS compensation_budget_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS matrix_reserve_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS travel_pool_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS company_profit_cop FLOAT DEFAULT 0.0",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS shipping_cost_cop FLOAT DEFAULT 0.0",
    """CREATE TABLE IF NOT EXISTS monthly_closing_runs (
        id SERIAL PRIMARY KEY,
        closing_type VARCHAR(50) NOT NULL,
        period VARCHAR(7) NOT NULL,
        status VARCHAR(30) NOT NULL DEFAULT 'completed',
        processed_count INTEGER NOT NULL DEFAULT 0,
        total_distributed_usd FLOAT NOT NULL DEFAULT 0.0,
        executed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        CONSTRAINT uq_monthly_closing_type_period UNIQUE (closing_type, period)
    )""",
    """CREATE TABLE IF NOT EXISTS wallet_history (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id),
        amount FLOAT NOT NULL,
        transaction_type VARCHAR(50) NOT NULL,
        description VARCHAR(500),
        reference_id VARCHAR(100),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS ix_wallet_history_user_id ON wallet_history(user_id)",
    """CREATE TABLE IF NOT EXISTS exchange_rate_configs (
        id SERIAL PRIMARY KEY,
        rate_key VARCHAR(50) NOT NULL UNIQUE,
        rate_value FLOAT NOT NULL,
        source VARCHAR(50) NOT NULL DEFAULT 'default',
        updated_by_user_id INTEGER REFERENCES users(id),
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS ix_exchange_rate_configs_rate_key ON exchange_rate_configs(rate_key)",
    "ALTER TABLE media_files ALTER COLUMN file_bytes DROP NOT NULL",
    "ALTER TABLE media_files ADD COLUMN IF NOT EXISTS gcs_bucket VARCHAR(128)",
    "ALTER TABLE media_files ADD COLUMN IF NOT EXISTS gcs_object_name VARCHAR(512)",
    "ALTER TABLE media_files ADD COLUMN IF NOT EXISTS size_bytes INTEGER",
    "ALTER TABLE compliance_records ADD COLUMN IF NOT EXISTS rut_gcs_path VARCHAR(500)",
    "ALTER TABLE compliance_records ADD COLUMN IF NOT EXISTS cedula_gcs_path VARCHAR(500)",
    "ALTER TABLE compliance_records ADD COLUMN IF NOT EXISTS bank_gcs_path VARCHAR(500)",
    "ALTER TABLE compliance_records ADD COLUMN IF NOT EXISTS profile_photo_gcs_path VARCHAR(500)",
    """CREATE TABLE IF NOT EXISTS wallet_ledger_entries (
        id SERIAL PRIMARY KEY,
        journal_id VARCHAR(64) NOT NULL,
        leg_index INTEGER NOT NULL DEFAULT 0,
        idempotency_key VARCHAR(160),
        user_id INTEGER REFERENCES users(id),
        account_code VARCHAR(50) NOT NULL,
        entry_type VARCHAR(10) NOT NULL CHECK (entry_type IN ('debit', 'credit')),
        amount NUMERIC(18, 4) NOT NULL CHECK (amount > 0),
        signed_amount NUMERIC(18, 4) NOT NULL,
        currency VARCHAR(10) NOT NULL DEFAULT 'USD',
        balance_before NUMERIC(18, 4),
        balance_after NUMERIC(18, 4),
        event_type VARCHAR(60) NOT NULL,
        reference_type VARCHAR(50),
        reference_id VARCHAR(100),
        description VARCHAR(500),
        actor_user_id INTEGER REFERENCES users(id),
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CONSTRAINT uq_wallet_ledger_journal_leg UNIQUE (journal_id, leg_index),
        CONSTRAINT uq_wallet_ledger_idempotency_leg UNIQUE (idempotency_key, leg_index)
    )""",
    "CREATE INDEX IF NOT EXISTS ix_wallet_ledger_entries_journal_id ON wallet_ledger_entries(journal_id)",
    "CREATE INDEX IF NOT EXISTS ix_wallet_ledger_entries_idempotency_key ON wallet_ledger_entries(idempotency_key)",
    "CREATE INDEX IF NOT EXISTS ix_wallet_ledger_entries_user_id ON wallet_ledger_entries(user_id)",
    "CREATE INDEX IF NOT EXISTS ix_wallet_ledger_entries_account_code ON wallet_ledger_entries(account_code)",
    "CREATE INDEX IF NOT EXISTS ix_wallet_ledger_entries_event_type ON wallet_ledger_entries(event_type)",
    "CREATE INDEX IF NOT EXISTS ix_wallet_ledger_entries_reference_id ON wallet_ledger_entries(reference_id)",
    "CREATE INDEX IF NOT EXISTS ix_wallet_ledger_entries_created_at ON wallet_ledger_entries(created_at)",
    """CREATE OR REPLACE FUNCTION prevent_wallet_ledger_mutation()
    RETURNS TRIGGER AS $$
    BEGIN
        RAISE EXCEPTION USING MESSAGE = 'wallet_ledger_entries is immutable (' || TG_OP || ' is prohibited)';
    END;
    $$ LANGUAGE plpgsql""",
    """DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_trigger WHERE tgname = 'trg_prevent_wallet_ledger_mutation'
        ) THEN
            CREATE TRIGGER trg_prevent_wallet_ledger_mutation
            BEFORE UPDATE OR DELETE ON wallet_ledger_entries
            FOR EACH ROW EXECUTE FUNCTION prevent_wallet_ledger_mutation();
        END IF;
    END $$""",
    """DO $$
    DECLARE
        pair RECORD;
        curr_type TEXT;
        curr_prec INT;
        curr_scale INT;
    BEGIN
        FOR pair IN SELECT * FROM (VALUES
            ('users', 'monthly_earnings'), ('users', 'total_earnings'),
            ('users', 'available_balance'), ('users', 'bank_balance'),
            ('users', 'released_matrix'), ('users', 'released_millionaire'),
            ('users', 'released_general'), ('users', 'verified_balance'),
            ('users', 'crypto_balance'), ('users', 'purchase_balance'),
            ('wallet_history', 'amount'), ('wallet_transfers', 'amount'),
            ('withdrawal_requests', 'amount'), ('payment_requests', 'amount'),
            ('withholding_records', 'gross_amount'), ('withholding_records', 'retefuente_amount'),
            ('withholding_records', 'reteica_amount'), ('withholding_records', 'total_withheld'),
            ('withholding_records', 'net_amount'),
            ('orders', 'total_usd'), ('orders', 'total_cop'), ('orders', 'total_pv'),
            ('orders', 'shipping_cost_base'), ('orders', 'shipping_tax_amount'),
            ('payment_transactions', 'amount'),
            ('merchant_orders', 'total_amount_cop'), ('merchant_orders', 'shipping_cost_cop'),
            ('merchant_orders', 'commission_amount_cop'), ('merchant_orders', 'guarantee_amount_cop'),
            ('merchant_orders', 'pending_cash_amount_cop'), ('merchant_order_items', 'unit_price_cop'),
            ('global_pools', 'total_accumulated'), ('global_pools', 'current_balance'),
            ('global_pool_distributions', 'total_distributed'), ('global_pool_distributions', 'amount_per_user'),
            ('global_pool_payouts', 'amount'),
            ('unilevel_commissions', 'sale_amount'), ('unilevel_commissions', 'commission_amount'),
            ('binary_commissions', 'sale_amount'), ('binary_commissions', 'commission_amount'),
            ('binary_global_commissions', 'commission_amount'),
            ('matrix_commissions', 'amount'),
            ('sponsorship_commissions', 'package_amount'), ('sponsorship_commissions', 'commission_amount')
        ) AS cols(tname, cname) LOOP
            SELECT data_type, numeric_precision, numeric_scale
            INTO curr_type, curr_prec, curr_scale
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = pair.tname AND column_name = pair.cname;

            IF curr_type IS NOT NULL AND NOT (curr_type = 'numeric' AND curr_prec = 18 AND curr_scale = 4) THEN
                EXECUTE 'ALTER TABLE ' || quote_ident(pair.tname) || ' ALTER COLUMN ' || quote_ident(pair.cname) || ' TYPE NUMERIC(18, 4) USING ROUND(' || quote_ident(pair.cname) || '::numeric, 4)';
            END IF;
        END LOOP;
    END $$""",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 1",
    """CREATE TABLE IF NOT EXISTS refresh_tokens (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        token_hash VARCHAR(64) NOT NULL UNIQUE,
        family_id VARCHAR(64) NOT NULL,
        expires_at TIMESTAMP NOT NULL,
        revoked_at TIMESTAMP NULL,
        replaced_by_hash VARCHAR(64) NULL,
        user_agent VARCHAR(300) NULL,
        ip_address VARCHAR(64) NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_user_id ON refresh_tokens(user_id)",
    "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_token_hash ON refresh_tokens(token_hash)",
    "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_family_id ON refresh_tokens(family_id)",
    "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_expires_at ON refresh_tokens(expires_at)",
    "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_revoked_at ON refresh_tokens(revoked_at)",
    """CREATE TABLE IF NOT EXISTS async_task_jobs (
        id SERIAL PRIMARY KEY,
        task_key VARCHAR(160) NOT NULL UNIQUE,
        queue_name VARCHAR(64) NOT NULL,
        task_type VARCHAR(64) NOT NULL,
        endpoint_path VARCHAR(160) NOT NULL,
        payload_json TEXT NOT NULL,
        status VARCHAR(32) NOT NULL DEFAULT 'queued',
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 5,
        last_error TEXT NULL,
        cloud_task_name VARCHAR(300) NULL,
        request_id VARCHAR(64) NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        completed_at TIMESTAMP NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_async_task_jobs_task_key ON async_task_jobs(task_key)",
    "CREATE INDEX IF NOT EXISTS ix_async_task_jobs_queue_name ON async_task_jobs(queue_name)",
    "CREATE INDEX IF NOT EXISTS ix_async_task_jobs_task_type ON async_task_jobs(task_type)",
    "CREATE INDEX IF NOT EXISTS ix_async_task_jobs_status ON async_task_jobs(status)",
    "CREATE INDEX IF NOT EXISTS ix_async_task_jobs_created_at ON async_task_jobs(created_at)",
]


def apply_schema_statements(conn) -> None:
    """Execute idempotent schema patches safely using savepoints per statement."""
    for stmt in SCHEMA_STATEMENTS:
        try:
            with conn.begin_nested():
                conn.execute(text(stmt))
        except Exception:
            pass


def apply_startup_schema_patches(target_engine) -> None:
    try:
        with target_engine.begin() as conn:
            apply_schema_statements(conn)
        logger.info("Applied consolidated schema patches successfully")
    except Exception as e:
        logger.warning("Warning applying schema patches: %s", e)


def backfill_merchant_magic_tokens(target_engine) -> None:
    """Ensure all merchants have a cryptographically secure magic_token."""
    try:
        with target_engine.begin() as conn:
            rows = conn.execute(
                text(
                    "SELECT id FROM merchants WHERE magic_token IS NULL OR magic_token = '' OR magic_token = 'null'"
                )
            ).fetchall()
            for row in rows:
                conn.execute(
                    text("UPDATE merchants SET magic_token = :tok WHERE id = :mid"),
                    {"tok": str(uuid.uuid4()), "mid": row[0]},
                )
    except Exception as _m_err:
        logger.warning("Could not batch update magic_tokens: %s", _m_err)


def is_startup_ddl_enabled() -> bool:
    """Return True only when RUN_STARTUP_DDL explicitly enables startup DDL."""
    raw = (os.getenv("RUN_STARTUP_DDL") or "false").strip().lower()
    return raw in ("1", "true", "yes", "on")


def run_startup_db_bootstrap(target_engine) -> None:
    """Initialize tables/patches only when explicitly enabled; production uses Alembic."""
    if os.getenv("TESTING") == "true":
        return

    if not is_startup_ddl_enabled():
        logger.info("Startup DDL disabled (RUN_STARTUP_DDL=false); schema managed via Alembic.")
        return

    try:
        logger.info("Running Base.metadata.create_all(bind=engine)")
        Base.metadata.create_all(bind=target_engine)
    except Exception as _create_err:
        logger.warning("Warning during Base.metadata.create_all: %s", _create_err)
    apply_startup_schema_patches(target_engine)
    backfill_merchant_magic_tokens(target_engine)
