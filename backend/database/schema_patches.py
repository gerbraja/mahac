import os
import uuid
from sqlalchemy import text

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
from backend.database.models.exchange_rate import ExchangeRateConfig  # noqa: F401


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
        print("[MAIN] Applied consolidated schema patches successfully", flush=True)
    except Exception as e:
        print(f"[MAIN] Warning applying schema patches: {e}", flush=True)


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
        print(f"[MAIN] Could not batch update magic_tokens: {_m_err}", flush=True)


def run_startup_db_bootstrap(target_engine) -> None:
    """Initialize tables/patches unless disabled for tests or pure Alembic runs."""
    if os.getenv("TESTING") == "true":
        return

    if os.getenv("RUN_STARTUP_DDL", "true").lower() == "true":
        try:
            print("[MAIN] Running Base.metadata.create_all(bind=engine)", flush=True)
            Base.metadata.create_all(bind=target_engine)
        except Exception as _create_err:
            print(f"[MAIN] Warning during Base.metadata.create_all: {_create_err}", flush=True)
        apply_startup_schema_patches(target_engine)

    backfill_merchant_magic_tokens(target_engine)
