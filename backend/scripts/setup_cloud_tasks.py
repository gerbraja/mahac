"""Provision or inspect Google Cloud Tasks queues and IAM permissions for TEI."""

import argparse
import shutil
import subprocess
from typing import List, Tuple

PROJECT_ID = "tei-mlm-prod"
LOCATION = "us-central1"
RUNTIME_SERVICE_ACCOUNT = "679747463414-compute@developer.gserviceaccount.com"

QUEUE_DEFINITIONS: List[Tuple[str, dict]] = [
    (
        "tei-billing",
        {
            "max_attempts": 5,
            "min_backoff": "10s",
            "max_backoff": "300s",
            "max_doublings": 5,
            "max_dispatches_per_second": 5,
            "max_concurrent_dispatches": 10,
        },
    ),
    (
        "tei-logistics",
        {
            "max_attempts": 5,
            "min_backoff": "10s",
            "max_backoff": "300s",
            "max_doublings": 5,
            "max_dispatches_per_second": 10,
            "max_concurrent_dispatches": 15,
        },
    ),
    (
        "tei-notifications",
        {
            "max_attempts": 5,
            "min_backoff": "5s",
            "max_backoff": "180s",
            "max_doublings": 5,
            "max_dispatches_per_second": 20,
            "max_concurrent_dispatches": 25,
        },
    ),
    (
        "tei-kyc-ai",
        {
            "max_attempts": 4,
            "min_backoff": "15s",
            "max_backoff": "300s",
            "max_doublings": 4,
            "max_dispatches_per_second": 3,
            "max_concurrent_dispatches": 5,
        },
    ),
]


def _resolve_gcloud() -> str:
    found = shutil.which("gcloud")
    if found:
        return found
    return r"C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"


def build_commands(
    project_id: str = PROJECT_ID,
    location: str = LOCATION,
    service_account: str = RUNTIME_SERVICE_ACCOUNT,
) -> List[List[str]]:
    gcloud = _resolve_gcloud()
    commands: List[List[str]] = [
        [
            gcloud,
            "services",
            "enable",
            "cloudtasks.googleapis.com",
            f"--project={project_id}",
        ],
        [
            gcloud,
            "projects",
            "add-iam-policy-binding",
            project_id,
            f"--member=serviceAccount:{service_account}",
            "--role=roles/cloudtasks.enqueuer",
        ],
    ]

    for queue_name, cfg in QUEUE_DEFINITIONS:
        commands.append(
            [
                gcloud,
                "tasks",
                "queues",
                "create",
                queue_name,
                f"--location={location}",
                f"--project={project_id}",
                f"--max-attempts={cfg['max_attempts']}",
                f"--min-backoff={cfg['min_backoff']}",
                f"--max-backoff={cfg['max_backoff']}",
                f"--max-doublings={cfg['max_doublings']}",
                f"--max-dispatches-per-second={cfg['max_dispatches_per_second']}",
                f"--max-concurrent-dispatches={cfg['max_concurrent_dispatches']}",
            ]
        )
    return commands


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Provision Cloud Tasks queues and IAM permissions for TEI."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print planned gcloud commands without executing (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Execute provisioning commands against GCP.",
    )
    parser.add_argument("--project", default=PROJECT_ID)
    parser.add_argument("--location", default=LOCATION)
    parser.add_argument("--service-account", default=RUNTIME_SERVICE_ACCOUNT)
    args = parser.parse_args()

    commands = build_commands(
        project_id=args.project,
        location=args.location,
        service_account=args.service_account,
    )

    if not args.apply:
        print(f"DRY RUN OK: {len(commands)} commands planned for Cloud Tasks queues:")
        for cmd in commands:
            print("  " + " ".join(cmd))
        return 0

    for cmd in commands:
        # Handle queue create vs update idempotently when queue already exists
        if len(cmd) > 4 and cmd[1:4] == ["tasks", "queues", "create"]:
            queue_name = cmd[4]
            describe = subprocess.run(
                [
                    cmd[0],
                    "tasks",
                    "queues",
                    "describe",
                    queue_name,
                    f"--location={args.location}",
                    f"--project={args.project}",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if describe.returncode == 0:
                cmd = [cmd[0], "tasks", "queues", "update", queue_name, *cmd[5:]]
        subprocess.run(cmd, check=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
