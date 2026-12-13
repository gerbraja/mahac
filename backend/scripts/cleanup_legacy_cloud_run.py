"""Safely inspect or delete deprecated Cloud Run services while protecting active production."""

import argparse
import shutil
import subprocess
from typing import Iterable, List, Optional, Tuple

PROJECT_ID = "tei-mlm-prod"

PROTECTED_ACTIVE_SERVICES = frozenset(
    {
        ("mlm-backend", "us-central1"),
        ("tei-frontend-us", "us-central1"),
    }
)

LEGACY_FRONTEND_SERVICES: List[Tuple[str, str]] = [
    ("mlm-frontend", "us-central1"),
    ("mlm-frontend", "southamerica-east1"),
    ("tei-frontend", "southamerica-east1"),
]

LEGACY_BACKEND_SERVICES: List[Tuple[str, str]] = [
    ("mlm-backend", "southamerica-east1"),
]


def _resolve_gcloud() -> str:
    found = shutil.which("gcloud")
    if found:
        return found
    return r"C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"


def build_delete_commands(
    project_id: str = PROJECT_ID,
    include_legacy_backend: bool = True,
    services: Optional[Iterable[Tuple[str, str]]] = None,
) -> List[List[str]]:
    """Build gcloud run delete commands after verifying no protected service is targeted."""
    gcloud = _resolve_gcloud()
    if services is not None:
        targets = list(services)
    else:
        targets = list(LEGACY_FRONTEND_SERVICES)
        if include_legacy_backend:
            targets.extend(LEGACY_BACKEND_SERVICES)

    commands: List[List[str]] = []
    for name, region in targets:
        if (name, region) in PROTECTED_ACTIVE_SERVICES:
            raise ValueError(
                f"Refusing to delete protected active Cloud Run service: {name} ({region})"
            )
        commands.append(
            [
                gcloud,
                "run",
                "services",
                "delete",
                name,
                f"--region={region}",
                f"--project={project_id}",
                "--quiet",
            ]
        )
    return commands


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Retire obsolete Cloud Run services safely without touching active production."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print protected services and planned deletions without modifying GCP (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Delete obsolete Cloud Run services in GCP.",
    )
    parser.add_argument("--project", default=PROJECT_ID)
    parser.add_argument(
        "--only-frontend",
        action="store_true",
        help="Delete only deprecated frontend services (keep legacy southamerica-east1 backend).",
    )
    args = parser.parse_args()

    commands = build_delete_commands(
        project_id=args.project,
        include_legacy_backend=not args.only_frontend,
    )

    protected_list = ", ".join(f"{n} ({r})" for n, r in sorted(PROTECTED_ACTIVE_SERVICES))
    if not args.apply:
        print(f"Protected active services (untouched): {protected_list}")
        print(f"DRY RUN OK: {len(commands)} legacy Cloud Run delete commands planned:")
        for cmd in commands:
            print("  " + " ".join(cmd))
        return 0

    gcloud = commands[0][0] if commands else _resolve_gcloud()
    for cmd in commands:
        service_name = cmd[4]
        region_flag = cmd[5]
        describe = subprocess.run(
            [
                gcloud,
                "run",
                "services",
                "describe",
                service_name,
                region_flag,
                f"--project={args.project}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if describe.returncode != 0:
            print(f"Service {service_name} ({region_flag}) already absent; skipping.")
            continue
        subprocess.run(cmd, check=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
