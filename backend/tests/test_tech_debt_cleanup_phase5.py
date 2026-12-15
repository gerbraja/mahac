from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace
import warnings

import pytest
from pydantic import ValidationError

from backend.scripts import cleanup_legacy_cloud_run
from backend.utils.pydantic_compat import (
    IS_PYDANTIC_V2,
    OrmBaseModel,
    PopulateByNameModel,
    compat_validator,
    list_field,
    model_to_dict,
)
from backend.utils.timezone import utc_now

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"
FRONTEND_SRC = REPO_ROOT / "frontend" / "src"

_LEGACY_UTCNOW_REGEX = re.compile(r"\bdatetime\.(?:datetime\.)?" + "utcnow" + r"\b")


def test_utc_now_is_naive_utc_and_no_utcnow_in_active_backend():
    before = datetime.now(timezone.utc).replace(tzinfo=None)
    now_val = utc_now()
    after = datetime.now(timezone.utc).replace(tzinfo=None)

    assert isinstance(now_val, datetime)
    assert now_val.tzinfo is None
    assert before <= now_val <= after

    target_dirs = [
        BACKEND_DIR / "database" / "models",
        BACKEND_DIR / "mlm",
        BACKEND_DIR / "routers",
        BACKEND_DIR / "services",
        BACKEND_DIR / "utils",
        BACKEND_DIR / "tests",
    ]
    offenders = []
    for base in target_dirs:
        for path in sorted(base.rglob("*.py")):
            txt = path.read_text(encoding="utf-8", errors="replace")
            if _LEGACY_UTCNOW_REGEX.search(txt):
                offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == [], f"Legacy utcnow() calls remain in: {offenders}"


def test_pydantic_compat_helpers_work_without_deprecation_warnings():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")

        class SampleOrm(OrmBaseModel):
            id: int
            label: str

        class SamplePayload(PopulateByNameModel):
            job_id: int | None = None
            items: list[str] = list_field(..., min_items=1, max_items=3)
            code: str

            @compat_validator("code", pre=True)
            def normalize_code(cls, v):
                return str(v or "").strip().upper()

            @compat_validator("code", pre=False)
            def check_code(cls, v):
                if len(v) < 2:
                    raise ValueError("code too short")
                return v

        orm_obj = SimpleNamespace(id=10, label="ok")
        parsed_orm = (
            SampleOrm.model_validate(orm_obj)
            if IS_PYDANTIC_V2
            else SampleOrm.from_orm(orm_obj)
        )
        assert parsed_orm.id == 10
        assert parsed_orm.label == "ok"

        valid = SamplePayload(job_id=5, items=["a", "b"], code=" tei ")
        assert valid.code == "TEI"
        assert model_to_dict(valid, exclude_none=True) == {
            "job_id": 5,
            "items": ["a", "b"],
            "code": "TEI",
        }

        with pytest.raises(ValidationError):
            SamplePayload(items=[], code="OK")

        with pytest.raises(ValidationError):
            SamplePayload(items=["a"], code="x")

    pydantic_warnings = [
        w
        for w in caught
        if "pydantic" in str(w.filename).lower()
        or "pydantic" in str(w.message).lower()
        or issubclass(w.category, UserWarning)
    ]
    assert pydantic_warnings == [], f"Unexpected Pydantic warnings: {[str(w.message) for w in pydantic_warnings]}"


def test_activation_service_broadcast_guard_no_runtime_warning():
    src = (BACKEND_DIR / "mlm" / "services" / "activation_service.py").read_text(encoding="utf-8")
    assert "asyncio.get_running_loop()" in src
    assert "asyncio.create_task(manager.broadcast" not in src

    import asyncio

    async def _dummy_broadcast():
        return None

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            loop.create_task(_dummy_broadcast())

    runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert runtime_warnings == []


def test_frontend_no_stale_southamerica_backend_fallback():
    stale_host = "mlm-backend-s52yictoyq-rj.a.run.app"
    hits = []
    for path in sorted(FRONTEND_SRC.rglob("*")):
        if path.suffix in (".js", ".jsx"):
            content = path.read_text(encoding="utf-8", errors="replace")
            if stale_host in content:
                hits.append(str(path.relative_to(REPO_ROOT)))
    assert hits == [], f"Stale southamerica-east1 backend URL still in frontend: {hits}"

    for rel in (
        "api/orders.js",
        "services/cartService.js",
        "components/MarketingBubbles.jsx",
        "components/RegistroNotifications.jsx",
    ):
        txt = (FRONTEND_SRC / rel).read_text(encoding="utf-8")
        assert "https://api.tuempresainternacional.com" in txt


def test_cleanup_legacy_cloud_run_script_dry_run_and_active_protection():
    with pytest.raises(ValueError):
        cleanup_legacy_cloud_run.build_delete_commands(services=[("mlm-backend", "us-central1")])
    with pytest.raises(ValueError):
        cleanup_legacy_cloud_run.build_delete_commands(services=[("tei-frontend-us", "us-central1")])

    fe_only_cmds = cleanup_legacy_cloud_run.build_delete_commands(include_legacy_backend=False)
    assert len(fe_only_cmds) == 3
    joined_fe = [" ".join(c) for c in fe_only_cmds]
    assert all("tei-frontend-us" not in line for line in joined_fe)
    assert any("mlm-frontend --region=us-central1" in line for line in joined_fe)

    proc = subprocess.run(
        [sys.executable, "backend/scripts/cleanup_legacy_cloud_run.py", "--dry-run"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "DRY RUN OK" in proc.stdout
    assert "Protected active services" in proc.stdout


def test_frontend_geo_city_chunk_split_and_no_monolithic_city_import():
    offenders = []
    for path in sorted(FRONTEND_SRC.rglob("*")):
        if path.suffix in (".js", ".jsx", ".mjs"):
            txt = path.read_text(encoding="utf-8", errors="replace")
            if "country-state-city" in txt:
                offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == [], f"Legacy monolithic country-state-city imports found: {offenders}"

    frontend_dir = REPO_ROOT / "frontend"
    nginx_conf = (frontend_dir / "nginx.conf").read_text(encoding="utf-8")
    assert "location /geo/" in nginx_conf
    assert "gzip on;" in nginx_conf

    cb_text = (REPO_ROOT / "cloudbuild.yaml").read_text(encoding="utf-8")
    assert "/geo/**" in cb_text

    node_bin = shutil.which("node")
    if not node_bin and os.getenv("CI_SKIP_NODE_SUBPROCESS", "").lower() == "true":
        return
    assert node_bin, "Node.js binary is required to verify frontend geo split"

    build_proc = subprocess.run(
        [node_bin, "scripts/build_geo_assets.mjs"],
        cwd=str(frontend_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_proc.returncode == 0, f"build_geo_assets failed: {build_proc.stderr}\n{build_proc.stdout}"
    assert "GEO_ASSETS_OK" in build_proc.stdout

    test_proc = subprocess.run(
        [node_bin, "scripts/test_geo_data.mjs"],
        cwd=str(frontend_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert test_proc.returncode == 0, f"test_geo_data failed: {test_proc.stderr}\n{test_proc.stdout}"
    assert "FRONTEND_GEO_SPLIT_OK" in test_proc.stdout
