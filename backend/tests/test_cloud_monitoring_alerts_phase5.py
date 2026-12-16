import subprocess
import sys
from pathlib import Path

import pytest

from backend.scripts import setup_cloud_monitoring_alerts

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_validate_alert_email_and_channel_payload():
    assert (
        setup_cloud_monitoring_alerts.validate_alert_email("  soporte@tuempresainternacional.com ")
        == "soporte@tuempresainternacional.com"
    )
    for bad in ("", "not-an-email", "foo@bar", "a b@tuempresainternacional.com"):
        with pytest.raises(ValueError):
            setup_cloud_monitoring_alerts.validate_alert_email(bad)

    payload = setup_cloud_monitoring_alerts.build_notification_channel_payload(
        "soporte@tuempresainternacional.com"
    )
    assert payload["type"] == "email"
    assert payload["enabled"] is True
    assert payload["labels"]["email_address"] == "soporte@tuempresainternacional.com"


def test_build_all_7_alert_policies_and_correct_aggregations():
    channel = "projects/tei-mlm-prod/notificationChannels/123456"
    policies = setup_cloud_monitoring_alerts.build_alert_policies("tei-mlm-prod", channel)
    assert len(policies) == 7

    by_name = {p["displayName"]: p for p in policies}
    assert set(by_name.keys()) == {
        "TEI - Backend Exceptions & Error Reporting (mlm-backend)",
        "TEI - Backend HTTP 5xx Responses (mlm-backend)",
        "TEI - Cloud Scheduler Cron Job Failures (us-central1)",
        "TEI - Cloud Tasks Dead-Letter Queue (DLQ)",
        "TEI - Cloud SQL Disk Utilization > 80% (mlm-db-us)",
        "TEI - Cloud SQL Memory Utilization > 85% (mlm-db-us)",
        "TEI - Cloud SQL Active Connections > 20 (mlm-db-us)",
    }

    for policy in policies:
        assert policy["enabled"] is True
        assert policy["notificationChannels"] == [channel]
        cond = policy["conditions"][0]
        if "conditionMatchedLog" in cond:
            rate_limit = policy.get("alertStrategy", {}).get("notificationRateLimit", {})
            assert rate_limit.get("period", "").endswith("s")

    # 5xx policy must align DELTA metric run.googleapis.com/request_count with ALIGN_DELTA
    p5xx = by_name["TEI - Backend HTTP 5xx Responses (mlm-backend)"]
    th5xx = p5xx["conditions"][0]["conditionThreshold"]
    assert th5xx["aggregations"][0]["perSeriesAligner"] == "ALIGN_DELTA"
    assert 'response_code_class = "5xx"' in th5xx["filter"]

    # DLQ policy must match exact structured log event emitted by tasks router
    p_dlq = by_name["TEI - Cloud Tasks Dead-Letter Queue (DLQ)"]
    assert 'jsonPayload.event="cloud_task_dead_letter"' in p_dlq["conditions"][0]["conditionMatchedLog"]["filter"]

    # Cloud SQL policies must target tei-mlm-prod:mlm-db-us
    for sql_name in (
        "TEI - Cloud SQL Disk Utilization > 80% (mlm-db-us)",
        "TEI - Cloud SQL Memory Utilization > 85% (mlm-db-us)",
        "TEI - Cloud SQL Active Connections > 20 (mlm-db-us)",
    ):
        sql_filter = by_name[sql_name]["conditions"][0]["conditionThreshold"]["filter"]
        assert "tei-mlm-prod:mlm-db-us" in sql_filter


def test_setup_cloud_monitoring_alerts_dry_run_subprocess():
    proc = subprocess.run(
        [sys.executable, "backend/scripts/setup_cloud_monitoring_alerts.py", "--dry-run"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "DRY RUN OK" in proc.stdout
    assert "soporte@tuempresainternacional.com" in proc.stdout
    assert "TEI - Cloud Tasks Dead-Letter Queue (DLQ)" in proc.stdout
