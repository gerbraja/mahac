"""Provision or inspect Google Secret Manager and Cloud Run Sentry configuration for TEI."""

import argparse
import os
import shutil
import subprocess
from typing import List, Tuple
from urllib.parse import urlsplit

PROJECT_ID = "tei-mlm-prod"
REGION = "us-central1"
SERVICE_NAME = "mlm-backend"
RUNTIME_SERVICE_ACCOUNT = "679747463414-compute@developer.gserviceaccount.com"
SECRET_NAME = "SENTRY_DSN"

_PLACEHOLDER_MARKERS = (
    "example.ingest",
    "example.com",
    "your-dsn",
    "placeholder",
    "<key>",
    "<project",
)


def _resolve_gcloud() -> str:
    found = shutil.which("gcloud")
    if found:
        return found
    return r"C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"


def validate_sentry_dsn(dsn: str) -> Tuple[bool, str]:
    """Validate that a Sentry DSN is a well-formed HTTPS DSN with numeric project ID."""
    cleaned = (dsn or "").strip()
    if not cleaned:
        return False, "Sentry DSN cannot be empty."
    if any(ch.isspace() for ch in cleaned):
        return False, "Sentry DSN must not contain whitespace."

    lowered = cleaned.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        return False, "Sentry DSN appears to be a placeholder value."

    try:
        parts = urlsplit(cleaned)
    except Exception as exc:
        return False, f"Invalid Sentry DSN URL: {exc}"

    if parts.scheme.lower() != "https":
        return False, "Sentry DSN must use https scheme."
    if not parts.username:
        return False, "Sentry DSN missing public key in URL userinfo."
    if not parts.hostname or "." not in parts.hostname:
        return False, "Sentry DSN missing valid hostname."

    project_segment = parts.path.strip("/")
    if not project_segment or not project_segment.isdigit():
        return False, "Sentry DSN path must end with numeric project ID."

    return True, "OK"


def build_backend_commands(
    project_id: str = PROJECT_ID,
    region: str = REGION,
    service_name: str = SERVICE_NAME,
    service_account: str = RUNTIME_SERVICE_ACCOUNT,
    secret_name: str = SECRET_NAME,
    environment: str = "production",
    traces_sample_rate: str = "0.1",
) -> List[List[str]]:
    """Build idempotent gcloud commands to enable Secret Manager, bind IAM, and wire Cloud Run."""
    gcloud = _resolve_gcloud()
    return [
        [
            gcloud,
            "services",
            "enable",
            "secretmanager.googleapis.com",
            f"--project={project_id}",
        ],
        [
            gcloud,
            "secrets",
            "add-iam-policy-binding",
            secret_name,
            f"--project={project_id}",
            f"--member=serviceAccount:{service_account}",
            "--role=roles/secretmanager.secretAccessor",
        ],
        [
            gcloud,
            "run",
            "services",
            "update",
            service_name,
            f"--project={project_id}",
            f"--region={region}",
            f"--update-secrets={secret_name}={secret_name}:latest",
            (
                "--update-env-vars="
                f"SENTRY_ENVIRONMENT={environment},SENTRY_TRACES_SAMPLE_RATE={traces_sample_rate}"
            ),
        ],
    ]


def build_frontend_hint(
    environment: str = "production",
    traces_sample_rate: str = "0.1",
) -> str:
    """Return non-secret instructions for enabling Vite Sentry at frontend build time."""
    return (
        "Frontend Sentry (Vite):\n"
        "  1) Cloud Build: pass build substitutions without committing DSN:\n"
        f"     --substitutions=_VITE_SENTRY_DSN=<PUBLIC_FRONTEND_DSN>,"
        f"_VITE_SENTRY_ENVIRONMENT={environment},"
        f"_VITE_SENTRY_TRACES_SAMPLE_RATE={traces_sample_rate}\n"
        "  2) Local/GCS build: set VITE_SENTRY_DSN=<PUBLIC_FRONTEND_DSN> before `npm run build`."
    )


def _upsert_secret_from_stdin(
    gcloud: str,
    *,
    project_id: str,
    secret_name: str,
    secret_value: str,
) -> None:
    """Create Secret Manager secret if missing and add a new version via stdin."""
    describe = subprocess.run(
        [
            gcloud,
            "secrets",
            "describe",
            secret_name,
            f"--project={project_id}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if describe.returncode != 0:
        subprocess.run(
            [
                gcloud,
                "secrets",
                "create",
                secret_name,
                "--replication-policy=automatic",
                f"--project={project_id}",
            ],
            check=True,
        )

    subprocess.run(
        [
            gcloud,
            "secrets",
            "versions",
            "add",
            secret_name,
            "--data-file=-",
            f"--project={project_id}",
        ],
        input=secret_value.encode("utf-8"),
        check=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Configure Sentry DSN secret in GCP Secret Manager and bind Cloud Run."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print planned commands without modifying GCP (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Create/update Secret Manager secret and update Cloud Run service.",
    )
    parser.add_argument("--project", default=PROJECT_ID)
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--service", default=SERVICE_NAME)
    parser.add_argument("--service-account", default=RUNTIME_SERVICE_ACCOUNT)
    parser.add_argument("--secret-name", default=SECRET_NAME)
    parser.add_argument("--environment", default="production")
    parser.add_argument("--traces-sample-rate", default="0.1")
    parser.add_argument(
        "--backend-dsn-env",
        default="SENTRY_DSN",
        help="Environment variable holding the backend Sentry DSN during --apply.",
    )
    args = parser.parse_args()

    commands = build_backend_commands(
        project_id=args.project,
        region=args.region,
        service_name=args.service,
        service_account=args.service_account,
        secret_name=args.secret_name,
        environment=args.environment,
        traces_sample_rate=args.traces_sample_rate,
    )

    if not args.apply:
        print(f"DRY RUN OK: {len(commands)} commands planned for Sentry backend wiring:")
        for cmd in commands:
            print("  " + " ".join(cmd))
        print()
        print(
            build_frontend_hint(
                environment=args.environment,
                traces_sample_rate=args.traces_sample_rate,
            )
        )
        return 0

    dsn = (os.getenv(args.backend_dsn_env) or "").strip()
    valid, reason = validate_sentry_dsn(dsn)
    if not valid:
        print(f"ERROR: Invalid {args.backend_dsn_env}: {reason}")
        return 1

    gcloud = commands[0][0]
    subprocess.run(commands[0], check=True)
    _upsert_secret_from_stdin(
        gcloud,
        project_id=args.project,
        secret_name=args.secret_name,
        secret_value=dsn,
    )
    for cmd in commands[1:]:
        subprocess.run(cmd, check=True)

    print(f"Sentry secret '{args.secret_name}' wired to Cloud Run service '{args.service}'.")
    print(
        build_frontend_hint(
            environment=args.environment,
            traces_sample_rate=args.traces_sample_rate,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
