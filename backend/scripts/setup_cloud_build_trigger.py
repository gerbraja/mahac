"""Provision or inspect Cloud Build IAM permissions and GitHub CI/CD triggers for TEI."""

import argparse
import os
import shutil
import subprocess
from typing import List

PROJECT_ID = "tei-mlm-prod"
PROJECT_NUMBER = "679747463414"
REGION = "us-central1"
CLOUDBUILD_SA = f"{PROJECT_NUMBER}@cloudbuild.gserviceaccount.com"
RUNTIME_SA = f"{PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
GITHUB_OWNER = "gerbraja"
GITHUB_REPO = "mahac"
BRANCH_PATTERN = "^main$"
TRIGGER_NAME = "tei-main-cicd"
BUILD_CONFIG = "cloudbuild.yaml"
FRONTEND_BUCKET = "tuempresainternacional-frontend"


def _resolve_gcloud() -> str:
    found = shutil.which("gcloud")
    if found:
        return found
    return r"C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"


def build_iam_commands(
    project_id: str = PROJECT_ID,
    cloudbuild_sa: str = CLOUDBUILD_SA,
    runtime_sa: str = RUNTIME_SA,
    frontend_bucket: str = FRONTEND_BUCKET,
) -> List[List[str]]:
    """Build idempotent gcloud commands to enable APIs and grant deploy roles."""
    gcloud = _resolve_gcloud()
    commands: List[List[str]] = [
        [
            gcloud,
            "services",
            "enable",
            "cloudbuild.googleapis.com",
            "run.googleapis.com",
            "artifactregistry.googleapis.com",
            f"--project={project_id}",
        ]
    ]

    service_accounts = list(dict.fromkeys([cloudbuild_sa, runtime_sa]))
    for sa in service_accounts:
        project_roles = ["roles/run.admin", "roles/artifactregistry.writer"]
        if sa == runtime_sa:
            project_roles.insert(0, "roles/logging.logWriter")
        for role in project_roles:
            commands.append(
                [
                    gcloud,
                    "projects",
                    "add-iam-policy-binding",
                    project_id,
                    f"--member=serviceAccount:{sa}",
                    f"--role={role}",
                    "--condition=None",
                ]
            )
        commands.append(
            [
                gcloud,
                "iam",
                "service-accounts",
                "add-iam-policy-binding",
                runtime_sa,
                f"--project={project_id}",
                f"--member=serviceAccount:{sa}",
                "--role=roles/iam.serviceAccountUser",
                "--condition=None",
            ]
        )
        commands.append(
            [
                gcloud,
                "storage",
                "buckets",
                "add-iam-policy-binding",
                f"gs://{frontend_bucket}",
                f"--project={project_id}",
                f"--member=serviceAccount:{sa}",
                "--role=roles/storage.objectAdmin",
            ]
        )
    return commands


def build_trigger_command(
    project_id: str = PROJECT_ID,
    region: str = REGION,
    trigger_name: str = TRIGGER_NAME,
    repo_owner: str = GITHUB_OWNER,
    repo_name: str = GITHUB_REPO,
    branch_pattern: str = BRANCH_PATTERN,
    build_config: str = BUILD_CONFIG,
    mode: str = "gen1",
    connection_name: str = "",
    frontend_sentry_dsn: str = "",
    runtime_sa: str = RUNTIME_SA,
) -> List[str]:
    """Build a Cloud Build GitHub trigger creation command (Gen1 or Gen2)."""
    gcloud = _resolve_gcloud()
    normalized_mode = (mode or "gen1").strip().lower()
    if normalized_mode not in ("gen1", "gen2"):
        raise ValueError(f"Unsupported Cloud Build trigger mode: {mode}")

    cmd: List[str] = [
        gcloud,
        "builds",
        "triggers",
        "create",
        "github",
        f"--project={project_id}",
    ]

    if normalized_mode == "gen2":
        conn = (connection_name or "").strip()
        if not conn:
            raise ValueError("connection_name is required when mode='gen2'")
        repository_resource = (
            f"projects/{project_id}/locations/{region}/connections/{conn}"
            f"/repositories/{repo_owner}-{repo_name}"
        )
        cmd.extend(
            [
                f"--region={region}",
                f"--name={trigger_name}",
                f"--repository={repository_resource}",
                f"--service-account=projects/{project_id}/serviceAccounts/{runtime_sa}",
            ]
        )
    else:
        cmd.extend(
            [
                f"--name={trigger_name}",
                f"--repo-owner={repo_owner}",
                f"--repo-name={repo_name}",
            ]
        )

    cmd.extend(
        [
            f"--branch-pattern={branch_pattern}",
            f"--build-config={build_config}",
            "--ignored-files=**/*.md,docs/**",
        ]
    )

    dsn_clean = (frontend_sentry_dsn or "").strip()
    if dsn_clean:
        cmd.append(f"--substitutions=_VITE_SENTRY_DSN={dsn_clean}")

    return cmd


def build_prerequisites_note(
    project_id: str = PROJECT_ID,
    repo_owner: str = GITHUB_OWNER,
    repo_name: str = GITHUB_REPO,
) -> str:
    """Return one-time Cloud Console GitHub App connection instructions."""
    return (
        "Prerequisite before --apply:\n"
        f"  Authorize the Google Cloud Build GitHub App for repository {repo_owner}/{repo_name}\n"
        f"  in Google Cloud Console -> Cloud Build -> Triggers / Repositories (project={project_id}).\n"
        "  (OAuth consent cannot be automated from CLI.)"
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Configure Cloud Build IAM roles and GitHub trigger for TEI."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Print planned IAM and trigger commands without executing (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Apply IAM bindings and create the Cloud Build trigger in GCP.",
    )
    parser.add_argument("--project", default=PROJECT_ID)
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--cloudbuild-sa", default=CLOUDBUILD_SA)
    parser.add_argument("--runtime-sa", default=RUNTIME_SA)
    parser.add_argument("--frontend-bucket", default=FRONTEND_BUCKET)
    parser.add_argument("--trigger-name", default=TRIGGER_NAME)
    parser.add_argument("--repo-owner", default=GITHUB_OWNER)
    parser.add_argument("--repo-name", default=GITHUB_REPO)
    parser.add_argument("--branch-pattern", default=BRANCH_PATTERN)
    parser.add_argument("--build-config", default=BUILD_CONFIG)
    parser.add_argument("--mode", choices=["gen1", "gen2"], default="gen1")
    parser.add_argument("--connection-name", default="")
    parser.add_argument(
        "--frontend-sentry-dsn-env",
        default="VITE_SENTRY_DSN",
        help="Optional env var holding public frontend Sentry DSN during --apply.",
    )
    args = parser.parse_args()

    iam_commands = build_iam_commands(
        project_id=args.project,
        cloudbuild_sa=args.cloudbuild_sa,
        runtime_sa=args.runtime_sa,
        frontend_bucket=args.frontend_bucket,
    )
    trigger_cmd = build_trigger_command(
        project_id=args.project,
        region=args.region,
        trigger_name=args.trigger_name,
        repo_owner=args.repo_owner,
        repo_name=args.repo_name,
        branch_pattern=args.branch_pattern,
        build_config=args.build_config,
        mode=args.mode,
        connection_name=args.connection_name,
        frontend_sentry_dsn=(os.getenv(args.frontend_sentry_dsn_env) or "").strip()
        if args.apply
        else "",
        runtime_sa=args.runtime_sa,
    )

    if not args.apply:
        print(
            f"DRY RUN OK: {len(iam_commands)} IAM/API commands + 1 trigger command planned:"
        )
        for cmd in iam_commands:
            print("  " + " ".join(cmd))
        print("  " + " ".join(trigger_cmd))
        print()
        print(
            build_prerequisites_note(
                project_id=args.project,
                repo_owner=args.repo_owner,
                repo_name=args.repo_name,
            )
        )
        return 0

    for cmd in iam_commands:
        subprocess.run(cmd, check=True)

    gcloud = trigger_cmd[0]
    describe_cmd = [
        gcloud,
        "builds",
        "triggers",
        "describe",
        args.trigger_name,
        f"--project={args.project}",
    ]
    if args.mode == "gen2":
        describe_cmd.append(f"--region={args.region}")

    existing = subprocess.run(
        describe_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if existing.returncode == 0:
        print(f"Cloud Build trigger '{args.trigger_name}' already exists; skipping create.")
        return 0

    subprocess.run(trigger_cmd, check=True)
    print(f"Cloud Build trigger '{args.trigger_name}' created successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
