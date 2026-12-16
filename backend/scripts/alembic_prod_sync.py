"""Idempotent production Cloud SQL Alembic baseline & schema sync helper.

Creates missing tables (such as async_task_jobs), widens alembic_version.version_num
to VARCHAR(64), and stamps TARGET_REVISION in Cloud SQL via an ephemeral Cloud Run Job.
Defaults to --dry-run unless --apply is passed explicitly.
"""

import argparse
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import zlib

TARGET_REVISION = "0013_schema_alignment_merchant_orders"
PROJECT_ID = "tei-mlm-prod"
REGION = "us-central1"
JOB_NAME = "tei-alembic-sync"
DEFAULT_IMAGE = (
    "us-central1-docker.pkg.dev/tei-mlm-prod/cloud-run-source-deploy/mlm-backend:latest"
)
INSTANCE_CONN = "tei-mlm-prod:us-central1:mlm-db-us"
SERVICE_ACCOUNT = "679747463414-compute@developer.gserviceaccount.com"

INNER_SCRIPT = r'''
import json
import os
import sys
import psycopg2

conn = psycopg2.connect(
    host=f"/cloudsql/{os.environ['CLOUD_SQL_CONNECTION_NAME']}",
    dbname=os.environ["DB_NAME"],
    user=os.environ["DB_USER"],
    password=os.environ["DB_PASS"],
)
conn.autocommit = False

TARGET_REV = "__TARGET_REV__"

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

# ALTER TYPE ... ADD VALUE cannot run cleanly inside a non-autocommit block across PG workflows
conn.autocommit = True
with conn.cursor() as cur:
    cur.execute("SELECT typname FROM pg_type WHERE typtype = 'e'")
    existing_pg_enums = {str(r[0]) for r in cur.fetchall()}
    for enum_name, values in PG_ENUM_VALUES.items():
        if enum_name in existing_pg_enums:
            for val in values:
                cur.execute(f"ALTER TYPE {enum_name} ADD VALUE IF NOT EXISTS '{val}'")
conn.autocommit = False

SCHEMA_ALIGNMENT_STATEMENTS = [
    # merchant_orders (0013)
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS tracking_number VARCHAR(255)",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS payment_mode VARCHAR(50) DEFAULT 'escrow'",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS guarantee_amount_cop NUMERIC(18, 4) DEFAULT 0",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS pending_cash_amount_cop NUMERIC(18, 4) DEFAULT 0",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS rating_reason VARCHAR(1000)",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS release_at TIMESTAMP",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS shipping_cost_cop NUMERIC(18, 4) DEFAULT 0",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS commission_amount_cop NUMERIC(18, 4) DEFAULT 0",
    "ALTER TABLE merchant_orders ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP",
    # merchants (0013)
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS is_virtual_store BOOLEAN DEFAULT FALSE",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS is_approved_virtual_store BOOLEAN DEFAULT FALSE",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS store_slug VARCHAR(255)",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS logo_url VARCHAR(255)",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS banner_url VARCHAR(255)",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS store_description VARCHAR(1000)",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS payment_instructions VARCHAR(2000)",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS rating_avg DOUBLE PRECISION DEFAULT 0",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS rating_count INTEGER DEFAULT 0",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS customer_service_phone VARCHAR(50)",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS terms_accepted BOOLEAN DEFAULT FALSE",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMP",
    "ALTER TABLE merchants ADD COLUMN IF NOT EXISTS terms_accepted_ip VARCHAR(50)",
    # pickup_points (0013)
    "ALTER TABLE pickup_points ADD COLUMN IF NOT EXISTS country VARCHAR(100) DEFAULT 'Colombia'",
    "ALTER TABLE pickup_points ADD COLUMN IF NOT EXISTS active BOOLEAN DEFAULT TRUE",
    # products (0013)
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS direct_bonus_pv DOUBLE PRECISION DEFAULT 0",
]

with conn.cursor() as cur:
    # Ensure async_task_jobs + indexes exist (0012)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS async_task_jobs (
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
        )
        """
    )
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_async_task_jobs_task_key ON async_task_jobs(task_key)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_async_task_jobs_queue_name ON async_task_jobs(queue_name)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_async_task_jobs_task_type ON async_task_jobs(task_type)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_async_task_jobs_status ON async_task_jobs(status)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_async_task_jobs_created_at ON async_task_jobs(created_at)"
    )

    # Apply schema alignment statements only when target table already exists
    cur.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    )
    existing_tables = {str(r[0]) for r in cur.fetchall()}
    for stmt in SCHEMA_ALIGNMENT_STATEMENTS:
        target_tbl = stmt.split()[2]
        if target_tbl in existing_tables:
            cur.execute(stmt)

    # Create or widen alembic_version to VARCHAR(64) and stamp head
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS alembic_version (
            version_num VARCHAR(64) NOT NULL,
            CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
        )
        """
    )
    cur.execute("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(64)")
    cur.execute("SELECT version_num FROM alembic_version")
    prev_versions = [str(r[0]) for r in cur.fetchall()]
    cur.execute("DELETE FROM alembic_version")
    cur.execute("INSERT INTO alembic_version (version_num) VALUES (%s)", (TARGET_REV,))

conn.commit()

with conn.cursor() as cur:
    cur.execute("SELECT version_num FROM alembic_version")
    stamped = [str(r[0]) for r in cur.fetchall()]
    cur.execute(
        """
        SELECT character_maximum_length
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'alembic_version' AND column_name = 'version_num'
        """
    )
    ver_len_row = cur.fetchone()
    checks = {}
    for tbl in ("users", "refresh_tokens", "wallet_ledger_entries", "async_task_jobs", "merchant_orders"):
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{tbl}",))
        checks[tbl] = bool(cur.fetchone()[0])

    cur.execute(
        """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
        """
    )
    db_cols_by_table = {}
    for tbl_name, col_name in cur.fetchall():
        db_cols_by_table.setdefault(str(tbl_name), set()).add(str(col_name))

    cur.execute(
        """
        SELECT t.typname, e.enumlabel
        FROM pg_type t
        JOIN pg_enum e ON t.oid = e.enumtypid
        ORDER BY t.typname, e.enumsortorder
        """
    )
    pg_enum_labels = {}
    for typname, enumlabel in cur.fetchall():
        pg_enum_labels.setdefault(str(typname), []).append(str(enumlabel))

missing_pg_enum_values = {}
for enum_name, expected_vals in PG_ENUM_VALUES.items():
    if enum_name in pg_enum_labels:
        present = set(pg_enum_labels[enum_name])
        missing_vals = [v for v in expected_vals if v not in present]
        if missing_vals:
            missing_pg_enum_values[enum_name] = missing_vals

if "/app" not in sys.path:
    sys.path.insert(0, "/app")
os.environ.setdefault("TESTING", "true")
os.environ.setdefault("RUN_STARTUP_DDL", "false")
os.environ.setdefault("SECRET_KEY", "alembic_sync_schema_audit_secret_key_12345")

import backend.main  # noqa: F401, E402
from backend.database.connection import Base  # noqa: E402

missing_orm_columns = {}
for tbl_name, table_obj in sorted(Base.metadata.tables.items()):
    if tbl_name not in db_cols_by_table:
        missing_orm_columns[tbl_name] = ["__MISSING_TABLE__"]
        continue
    existing_cols = db_cols_by_table[tbl_name]
    missing = sorted(col.name for col in table_obj.columns if col.name not in existing_cols)
    if missing:
        missing_orm_columns[tbl_name] = missing

report = {
    "previous_alembic_versions": prev_versions,
    "stamped_alembic_versions": stamped,
    "alembic_version_max_length": int(ver_len_row[0]) if ver_len_row and ver_len_row[0] else None,
    "tables_verified": checks,
    "merchant_orders_has_tracking_number": "tracking_number" in db_cols_by_table.get("merchant_orders", set()),
    "missing_orm_columns": missing_orm_columns,
    "pg_enum_labels": pg_enum_labels,
    "missing_pg_enum_values": missing_pg_enum_values,
}
print("ALEMBIC_SYNC_REPORT_JSON:" + json.dumps(report, ensure_ascii=False))
conn.close()
'''.replace("__TARGET_REV__", TARGET_REVISION)


def _resolve_gcloud() -> str:
    found = shutil.which("gcloud")
    if found:
        return found
    return r"C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"


def _validate_target_migration_file() -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    mig_path = repo_root / "alembic" / "versions" / f"{TARGET_REVISION}.py"
    if not mig_path.exists():
        raise FileNotFoundError(f"Expected Alembic revision file missing: {mig_path}")
    return mig_path


def _resolve_backend_image(gcloud: str, project_id: str, region: str) -> str:
    try:
        out = subprocess.check_output(
            [
                gcloud,
                "run",
                "services",
                "describe",
                "mlm-backend",
                f"--project={project_id}",
                f"--region={region}",
                "--format=value(spec.template.spec.containers[0].image)",
            ],
            text=True,
        ).strip()
        if out:
            return out
    except Exception:
        pass
    return DEFAULT_IMAGE


def _fetch_db_env(gcloud: str, project_id: str, region: str) -> dict[str, str]:
    raw = subprocess.check_output(
        [
            gcloud,
            "run",
            "services",
            "describe",
            "mlm-backend",
            f"--project={project_id}",
            f"--region={region}",
            "--format=json(spec.template.spec.containers[0].env)",
        ],
        text=True,
    )
    envs = json.loads(raw)["spec"]["template"]["spec"]["containers"][0]["env"]
    needed = {"CLOUD_SQL_CONNECTION_NAME", "DB_USER", "DB_PASS", "DB_NAME"}
    result = {}
    for item in envs:
        name = item.get("name")
        if name in needed and "value" in item:
            result[name] = item["value"]
    missing = needed - set(result.keys())
    if missing:
        raise RuntimeError(f"Missing DB env vars on mlm-backend: {sorted(missing)}")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sync schema and stamp Alembic revision in production Cloud SQL."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Validate target revision and print planned Cloud Run Job steps (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Execute ephemeral Cloud Run Job against Cloud SQL and stamp Alembic version.",
    )
    parser.add_argument("--project", default=PROJECT_ID)
    parser.add_argument("--region", default=REGION)
    args = parser.parse_args()

    mig_path = _validate_target_migration_file()
    gcloud = _resolve_gcloud()

    if not args.apply:
        print(f"DRY RUN OK: validated revision {TARGET_REVISION} at {mig_path}")
        print(f"  Planned Cloud Run Job: {JOB_NAME} (project={args.project}, region={args.region})")
        print(f"  Planned Cloud SQL instance: {INSTANCE_CONN}")
        print(f"  Planned actions: ensure async_task_jobs + widen alembic_version VARCHAR(64) + stamp {TARGET_REVISION}")
        return 0

    image = _resolve_backend_image(gcloud, args.project, args.region)
    db_env = _fetch_db_env(gcloud, args.project, args.region)
    b64_payload = base64.b64encode(zlib.compress(INNER_SCRIPT.encode("utf-8"), 9)).decode("ascii")

    subprocess.run(
        [
            gcloud,
            "run",
            "jobs",
            "delete",
            JOB_NAME,
            f"--project={args.project}",
            f"--region={args.region}",
            "--quiet",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    tmp_yaml_path = None
    job_created = False
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".yaml",
            delete=False,
        ) as tf:
            tmp_yaml_path = tf.name
            for k, v in db_env.items():
                tf.write(f"{k}: {json.dumps(v)}\n")

        subprocess.run(
            [
                gcloud,
                "run",
                "jobs",
                "create",
                JOB_NAME,
                f"--project={args.project}",
                f"--region={args.region}",
                f"--image={image}",
                f"--set-cloudsql-instances={INSTANCE_CONN}",
                f"--service-account={SERVICE_ACCOUNT}",
                f"--env-vars-file={tmp_yaml_path}",
                "--task-timeout=180s",
                "--max-retries=0",
                "--command=python",
                f"--args=-c,import base64;import zlib;exec(zlib.decompress(base64.b64decode('{b64_payload}')))",
            ],
            check=True,
        )
        job_created = True
    finally:
        if tmp_yaml_path and os.path.exists(tmp_yaml_path):
            os.remove(tmp_yaml_path)

    try:
        subprocess.run(
            [
                gcloud,
                "run",
                "jobs",
                "execute",
                JOB_NAME,
                f"--project={args.project}",
                f"--region={args.region}",
                "--wait",
            ],
            check=True,
        )

        report_json = None
        for _ in range(8):
            log_out = subprocess.check_output(
                [
                    gcloud,
                    "logging",
                    "read",
                    f"resource.type=cloud_run_job AND resource.labels.job_name={JOB_NAME}",
                    f"--project={args.project}",
                    "--limit=40",
                    "--format=value(textPayload)",
                ],
                text=True,
            )
            for line in log_out.splitlines():
                if "ALEMBIC_SYNC_REPORT_JSON:" in line:
                    raw_json = line.split("ALEMBIC_SYNC_REPORT_JSON:", 1)[1].strip()
                    report_json = json.loads(raw_json)
                    break
            if report_json is not None:
                break
            time.sleep(3)

        if report_json is None:
            raise RuntimeError("ALEMBIC_SYNC_REPORT_JSON not found in job logs")

        print(json.dumps(report_json, indent=2, ensure_ascii=False))
    finally:
        if job_created:
            subprocess.run(
                [
                    gcloud,
                    "run",
                    "jobs",
                    "delete",
                    JOB_NAME,
                    f"--project={args.project}",
                    f"--region={args.region}",
                    "--quiet",
                ],
                check=True,
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
