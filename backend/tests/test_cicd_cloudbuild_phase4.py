import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from backend.scripts import setup_cloud_build_trigger

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "frontend"


def test_cloudbuild_yaml_full_pipeline_dag_and_artifact_registry():
    cb_data = yaml.safe_load((REPO_ROOT / "cloudbuild.yaml").read_text(encoding="utf-8"))
    steps = cb_data["steps"]
    step_ids = [s["id"] for s in steps]

    expected_ids = [
        "backend-tests",
        "build-backend",
        "push-backend",
        "deploy-backend",
        "frontend-install",
        "frontend-verify",
        "frontend-build",
        "build-frontend-image",
        "push-frontend-image",
        "deploy-frontend-cloudrun",
        "deploy-frontend-gcs",
        "smoke-check",
    ]
    assert step_ids == expected_ids

    seen = set()
    for step in steps:
        wait_for = step.get("waitFor") or []
        for dep in wait_for:
            if dep == "-":
                continue
            assert dep in seen, f"Step {step['id']} depends on unknown or future step {dep}"
        seen.add(step["id"])

    assert cb_data.get("options", {}).get("logging") == "CLOUD_LOGGING_ONLY"

    images = cb_data.get("images", [])
    assert len(images) == 4
    for img in images:
        assert "docker.pkg.dev" in img
        assert "gcr.io/$PROJECT_ID" not in img

    for step in steps:
        joined_args = " ".join(str(a) for a in step.get("args", []))
        assert "gcr.io/$PROJECT_ID" not in joined_args

    steps_by_id = {s["id"]: s for s in steps}
    backend_test_script = "\n".join(steps_by_id["backend-tests"]["args"])
    for expected_check in (
        "pytest",
        "update_rules.py --dry-run",
        "alembic heads",
        "setup_cloud_tasks.py --dry-run",
        "alembic_prod_sync.py --dry-run",
        "setup_sentry.py --dry-run",
        "setup_cloud_build_trigger.py --dry-run",
        "setup_cloud_monitoring_alerts.py --dry-run",
    ):
        assert expected_check in backend_test_script

    gcs_script = "\n".join(steps_by_id["deploy-frontend-gcs"]["args"])
    assert "gcloud storage rsync" in gcs_script
    assert "no-cache, no-store, must-revalidate" in gcs_script
    assert "public, max-age=31536000, immutable" in gcs_script

    fe_build_script = "\n".join(steps_by_id["frontend-build"]["args"])
    assert "http://localhost*" in fe_build_script
    assert "npm run build" in fe_build_script
    assert "deploy-frontend-gcs" in steps_by_id["smoke-check"]["waitFor"]

    subs = cb_data.get("substitutions", {})
    assert subs.get("_VITE_SENTRY_DSN") == ""
    assert subs.get("_REGION") == "us-central1"
    assert subs.get("_AR_REPO") == "cloud-run-source-deploy"
    assert subs.get("_FRONTEND_BUCKET") == "tuempresainternacional-frontend"

    public_vite_vars = (
        "VITE_GOOGLE_MAPS_API_KEY",
        "VITE_FIREBASE_API_KEY",
        "VITE_FIREBASE_AUTH_DOMAIN",
        "VITE_FIREBASE_DATABASE_URL",
        "VITE_FIREBASE_PROJECT_ID",
        "VITE_FIREBASE_STORAGE_BUCKET",
        "VITE_FIREBASE_MESSAGING_SENDER_ID",
        "VITE_FIREBASE_APP_ID",
    )
    fe_build_env = "\n".join(steps_by_id["frontend-build"].get("env", []))
    fe_img_args = "\n".join(steps_by_id["build-frontend-image"].get("args", []))
    fe_dockerfile = (FRONTEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    for var_name in public_vite_vars:
        assert subs.get(f"_{var_name}") == ""
        assert f"{var_name}=${{_{var_name}}}" in fe_build_env
        assert f"{var_name}=${{_{var_name}}}" in fe_img_args
        assert f"ARG {var_name}=\"\"" in fe_dockerfile
        assert f"ENV {var_name}=${{{var_name}}}" in fe_dockerfile


def test_github_actions_ci_workflow_valid_and_modernized():
    wf_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))

    # PyYAML 1.1 parses bare `on:` key as boolean True
    triggers = wf.get("on") or wf.get(True)
    assert isinstance(triggers, dict)
    assert "main" in triggers["push"]["branches"]
    assert "main" in triggers["pull_request"]["branches"]

    jobs = wf["jobs"]
    assert "backend-ci" in jobs
    assert "frontend-ci" in jobs

    backend_steps = jobs["backend-ci"]["steps"]
    for st in backend_steps:
        assert st.get("working-directory") != "backend"
    backend_cmds = "\n".join(str(st.get("run", "")) for st in backend_steps)
    for expected_cmd in (
        "pytest",
        "update_rules.py --dry-run",
        "alembic heads",
        "setup_cloud_tasks.py --dry-run",
        "alembic_prod_sync.py --dry-run",
        "setup_sentry.py --dry-run",
        "setup_cloud_build_trigger.py --dry-run",
        "setup_cloud_monitoring_alerts.py --dry-run",
    ):
        assert expected_cmd in backend_cmds

    frontend_steps = jobs["frontend-ci"]["steps"]
    run_steps = [st for st in frontend_steps if "run" in st]
    assert run_steps
    for st in run_steps:
        assert st.get("working-directory") == "frontend"
    frontend_cmds = "\n".join(st["run"] for st in run_steps)
    for expected_fe in ("npm ci", "npm test", "npm run build"):
        assert expected_fe in frontend_cmds


def test_frontend_package_test_script_executes_cleanly():
    pkg = json.loads((FRONTEND_DIR / "package.json").read_text(encoding="utf-8"))
    scripts = pkg.get("scripts", {})
    assert scripts.get("test") == "node scripts/test_sentry_scrub.mjs"
    assert scripts.get("test:sentry") == "node scripts/test_sentry_scrub.mjs"
    assert (FRONTEND_DIR / "scripts" / "test_sentry_scrub.mjs").is_file()

    node_bin = shutil.which("node")
    if not node_bin and os.getenv("CI_SKIP_NODE_SUBPROCESS", "").lower() == "true":
        return
    assert node_bin, "Node.js binary is required to run frontend test script"

    proc = subprocess.run(
        [node_bin, "scripts/test_sentry_scrub.mjs"],
        cwd=str(FRONTEND_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Frontend script failed: {proc.stderr}\n{proc.stdout}"
    assert "FRONTEND_SENTRY_SCRUB_OK" in proc.stdout


def test_setup_cloud_build_trigger_script_dry_run_and_commands():
    iam_cmds = setup_cloud_build_trigger.build_iam_commands()
    joined_iam = [" ".join(c) for c in iam_cmds]
    assert any("cloudbuild.googleapis.com" in s and "artifactregistry.googleapis.com" in s for s in joined_iam)
    assert any("roles/logging.logWriter" in s and "--condition=None" in s for s in joined_iam)
    assert any("roles/run.admin" in s and "--condition=None" in s for s in joined_iam)
    assert any("roles/artifactregistry.writer" in s and "--condition=None" in s for s in joined_iam)
    assert any("roles/iam.serviceAccountUser" in s and "--condition=None" in s for s in joined_iam)
    assert any("roles/storage.objectAdmin" in s for s in joined_iam)

    gen1_cmd = " ".join(setup_cloud_build_trigger.build_trigger_command(mode="gen1"))
    assert "builds triggers create github" in gen1_cmd
    assert "--repo-owner=gerbraja" in gen1_cmd
    assert "--repo-name=mahac" in gen1_cmd
    assert "--branch-pattern=^main$" in gen1_cmd
    assert "--build-config=cloudbuild.yaml" in gen1_cmd

    gen2_cmd = " ".join(
        setup_cloud_build_trigger.build_trigger_command(
            mode="gen2",
            connection_name="github-conn",
            frontend_sentry_dsn="https://pubkey@o123.ingest.us.sentry.io/456",
        )
    )
    assert "--region=us-central1" in gen2_cmd
    assert "/connections/github-conn/repositories/gerbraja-mahac" in gen2_cmd
    assert "--service-account=projects/tei-mlm-prod/serviceAccounts/" in gen2_cmd
    assert "--substitutions=_VITE_SENTRY_DSN=https://pubkey@o123.ingest.us.sentry.io/456" in gen2_cmd

    with pytest.raises(ValueError):
        setup_cloud_build_trigger.build_trigger_command(mode="gen2", connection_name="")

    proc = subprocess.run(
        [sys.executable, "backend/scripts/setup_cloud_build_trigger.py", "--dry-run"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "DRY RUN OK" in proc.stdout
    assert "gerbraja/mahac" in proc.stdout
