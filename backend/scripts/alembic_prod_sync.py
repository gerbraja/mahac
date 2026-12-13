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

TARGET_REVISION = "0012_async_task_jobs"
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
import psycopg2

conn = psycopg2.connect(
    host=f"/cloudsql/{os.environ['CLOUD_SQL_CONNECTION_NAME']}",
    dbname=os.environ["DB_NAME"],
    user=os.environ["DB_USER"],
    password=os.environ["DB_PASS"],
)
conn.autocommit = False

TARGET_REV = "__TARGET_REV__"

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
    for tbl in ("users", "refresh_tokens", "wallet_ledger_entries", "async_task_jobs"):
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{tbl}",))
        checks[tbl] = bool(cur.fetchone()[0])

report = {
    "previous_alembic_versions": prev_versions,
    "stamped_alembic_versions": stamped,
    "alembic_version_max_length": int(ver_len_row[0]) if ver_len_row and ver_len_row[0] else None,
    "tables_verified": checks,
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
    b64_payload = base64.b64encode(INNER_SCRIPT.encode("utf-8")).decode("ascii")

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
                f"--args=-c,import base64;exec(base64.b64decode('{b64_payload}'))",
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
