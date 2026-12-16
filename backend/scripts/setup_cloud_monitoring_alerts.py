"""Provision or inspect Google Cloud Monitoring email notification channels and alert policies."""

import argparse
import json
import os
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

PROJECT_ID = "tei-mlm-prod"
REGION = "us-central1"
BACKEND_SERVICE = "mlm-backend"
SQL_INSTANCE = "mlm-db-us"
DEFAULT_ALERT_EMAIL = "soporte@tuempresainternacional.com"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _resolve_gcloud() -> str:
    found = shutil.which("gcloud")
    if found:
        return found
    return r"C:\Users\mahac\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"


def validate_alert_email(email: str) -> str:
    cleaned = (email or "").strip()
    if not cleaned or not _EMAIL_RE.match(cleaned):
        raise ValueError(f"Invalid alert notification email: {email!r}")
    return cleaned


def build_notification_channel_payload(email: str) -> Dict[str, Any]:
    clean_email = validate_alert_email(email)
    return {
        "type": "email",
        "displayName": f"TEI Alertas Operaciones ({clean_email})",
        "labels": {"email_address": clean_email},
        "enabled": True,
    }


def build_alert_policies(
    project_id: str,
    channel_name: str,
    region: str = REGION,
    backend_service: str = BACKEND_SERVICE,
    sql_instance: str = SQL_INSTANCE,
) -> List[Dict[str, Any]]:
    """Build all 7 production Cloud Monitoring alert policies for TEI."""
    channels = [channel_name] if channel_name else []
    db_id = f"{project_id}:{sql_instance}"

    return [
        {
            "displayName": "TEI - Backend Exceptions & Error Reporting (mlm-backend)",
            "combiner": "OR",
            "enabled": True,
            "notificationChannels": channels,
            "documentation": {
                "content": (
                    "Se detectó un log ERROR/CRITICAL en Cloud Run `mlm-backend` (`us-central1`). "
                    "Revisa Google Cloud Error Reporting y Cloud Logging filtrando por `request_id`."
                ),
                "mimeType": "text/markdown",
            },
            "conditions": [
                {
                    "displayName": "Application log severity >= ERROR on mlm-backend",
                    "conditionMatchedLog": {
                        "filter": (
                            f'resource.type="cloud_run_revision" '
                            f'AND resource.labels.location="{region}" '
                            f'AND resource.labels.service_name="{backend_service}" '
                            f'AND severity>=ERROR '
                            f'AND NOT logName:"run.googleapis.com%2Frequests"'
                        )
                    },
                }
            ],
            "alertStrategy": {
                "notificationRateLimit": {"period": "900s"},
                "autoClose": "86400s",
            },
        },
        {
            "displayName": "TEI - Backend HTTP 5xx Responses (mlm-backend)",
            "combiner": "OR",
            "enabled": True,
            "notificationChannels": channels,
            "documentation": {
                "content": (
                    "Cloud Run `mlm-backend` devolvió respuestas HTTP 5xx en la ventana de 5 minutos. "
                    "Revisa trazas de error en Error Reporting y estado de PostgreSQL (`mlm-db-us`)."
                ),
                "mimeType": "text/markdown",
            },
            "conditions": [
                {
                    "displayName": "Cloud Run 5xx request count > 0",
                    "conditionThreshold": {
                        "filter": (
                            f'resource.type = "cloud_run_revision" '
                            f'AND resource.labels.location = "{region}" '
                            f'AND resource.labels.service_name = "{backend_service}" '
                            f'AND metric.type = "run.googleapis.com/request_count" '
                            f'AND metric.labels.response_code_class = "5xx"'
                        ),
                        "aggregations": [
                            {
                                "alignmentPeriod": "300s",
                                "perSeriesAligner": "ALIGN_DELTA",
                                "crossSeriesReducer": "REDUCE_SUM",
                            }
                        ],
                        "comparison": "COMPARISON_GT",
                        "thresholdValue": 0,
                        "duration": "0s",
                        "trigger": {"count": 1},
                    },
                }
            ],
            "alertStrategy": {"autoClose": "86400s"},
        },
        {
            "displayName": "TEI - Cloud Scheduler Cron Job Failures (us-central1)",
            "combiner": "OR",
            "enabled": True,
            "notificationChannels": channels,
            "documentation": {
                "content": (
                    "Falló uno de los crons programados de TEI en Cloud Scheduler (`us-central1`: "
                    "`tei-store-release-escrow`, `tei-monthly-fiscal-closing`, `tei-sync-allied-commerces`, "
                    "`tei-wallet-process-releases` o `tei-sync-trm`)."
                ),
                "mimeType": "text/markdown",
            },
            "conditions": [
                {
                    "displayName": "Cloud Scheduler job log severity >= ERROR",
                    "conditionMatchedLog": {
                        "filter": (
                            f'resource.type="cloud_scheduler_job" '
                            f'AND resource.labels.location="{region}" '
                            f'AND severity>=ERROR'
                        )
                    },
                }
            ],
            "alertStrategy": {
                "notificationRateLimit": {"period": "900s"},
                "autoClose": "86400s",
            },
        },
        {
            "displayName": "TEI - Cloud Tasks Dead-Letter Queue (DLQ)",
            "combiner": "OR",
            "enabled": True,
            "notificationChannels": channels,
            "documentation": {
                "content": (
                    "Una tarea asíncrona de Cloud Tasks (`tei-billing`, `tei-logistics`, "
                    "`tei-notifications` o `tei-kyc-ai`) pasó a estado `dead_letter`. "
                    "Inspecciona y reintenta desde `/api/tasks/admin/jobs`."
                ),
                "mimeType": "text/markdown",
            },
            "conditions": [
                {
                    "displayName": "Structured log event cloud_task_dead_letter",
                    "conditionMatchedLog": {
                        "filter": (
                            f'resource.type="cloud_run_revision" '
                            f'AND resource.labels.location="{region}" '
                            f'AND resource.labels.service_name="{backend_service}" '
                            f'AND jsonPayload.event="cloud_task_dead_letter"'
                        )
                    },
                }
            ],
            "alertStrategy": {
                "notificationRateLimit": {"period": "300s"},
                "autoClose": "86400s",
            },
        },
        {
            "displayName": "TEI - Cloud SQL Disk Utilization > 80% (mlm-db-us)",
            "combiner": "OR",
            "enabled": True,
            "notificationChannels": channels,
            "documentation": {
                "content": (
                    "El disco de `mlm-db-us` (`db-f1-micro`) superó el 80% durante 5 minutos. "
                    "Evalúa tablas temporales o `VACUUM` / tamaño de disco."
                ),
                "mimeType": "text/markdown",
            },
            "conditions": [
                {
                    "displayName": "Cloud SQL disk utilization > 0.80",
                    "conditionThreshold": {
                        "filter": (
                            f'resource.type = "cloudsql_database" '
                            f'AND resource.labels.database_id = "{db_id}" '
                            f'AND metric.type = "cloudsql.googleapis.com/database/disk/utilization"'
                        ),
                        "aggregations": [
                            {
                                "alignmentPeriod": "300s",
                                "perSeriesAligner": "ALIGN_MEAN",
                            }
                        ],
                        "comparison": "COMPARISON_GT",
                        "thresholdValue": 0.8,
                        "duration": "300s",
                        "trigger": {"count": 1},
                    },
                }
            ],
            "alertStrategy": {"autoClose": "86400s"},
        },
        {
            "displayName": "TEI - Cloud SQL Memory Utilization > 85% (mlm-db-us)",
            "combiner": "OR",
            "enabled": True,
            "notificationChannels": channels,
            "documentation": {
                "content": (
                    "La memoria RAM de `mlm-db-us` (`db-f1-micro`) superó el 85% durante 5 minutos. "
                    "Revisa consultas pesadas o conexiones abiertas."
                ),
                "mimeType": "text/markdown",
            },
            "conditions": [
                {
                    "displayName": "Cloud SQL memory utilization > 0.85",
                    "conditionThreshold": {
                        "filter": (
                            f'resource.type = "cloudsql_database" '
                            f'AND resource.labels.database_id = "{db_id}" '
                            f'AND metric.type = "cloudsql.googleapis.com/database/memory/utilization"'
                        ),
                        "aggregations": [
                            {
                                "alignmentPeriod": "300s",
                                "perSeriesAligner": "ALIGN_MEAN",
                            }
                        ],
                        "comparison": "COMPARISON_GT",
                        "thresholdValue": 0.85,
                        "duration": "300s",
                        "trigger": {"count": 1},
                    },
                }
            ],
            "alertStrategy": {"autoClose": "86400s"},
        },
        {
            "displayName": "TEI - Cloud SQL Active Connections > 20 (mlm-db-us)",
            "combiner": "OR",
            "enabled": True,
            "notificationChannels": channels,
            "documentation": {
                "content": (
                    "Las conexiones activas a PostgreSQL en `mlm-db-us` superaron 20 backends "
                    "simultáneos durante 5 minutos. Revisa escalado de `mlm-backend` o sesiones colgadas."
                ),
                "mimeType": "text/markdown",
            },
            "conditions": [
                {
                    "displayName": "Cloud SQL PostgreSQL num_backends > 20",
                    "conditionThreshold": {
                        "filter": (
                            f'resource.type = "cloudsql_database" '
                            f'AND resource.labels.database_id = "{db_id}" '
                            f'AND metric.type = "cloudsql.googleapis.com/database/postgresql/num_backends"'
                        ),
                        "aggregations": [
                            {
                                "alignmentPeriod": "300s",
                                "perSeriesAligner": "ALIGN_MAX",
                                "crossSeriesReducer": "REDUCE_SUM",
                            }
                        ],
                        "comparison": "COMPARISON_GT",
                        "thresholdValue": 20,
                        "duration": "300s",
                        "trigger": {"count": 1},
                    },
                }
            ],
            "alertStrategy": {"autoClose": "86400s"},
        },
    ]


def _api_request(
    url: str,
    token: str,
    project_id: str,
    *,
    method: str = "GET",
    body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Goog-User-Project": project_id,
    }
    data_bytes = None
    if body is not None:
        data_bytes = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib_request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urllib_request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", "replace").strip()
            return json.loads(raw) if raw else {}
    except urllib_error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        raise RuntimeError(f"Monitoring API {method} {url} failed ({exc.code}): {err_body}") from exc


def _list_paginated(
    base_url: str,
    list_key: str,
    token: str,
    project_id: str,
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    page_token = ""
    while True:
        url = base_url
        if page_token:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}pageToken={urllib_parse.quote(page_token)}"
        data = _api_request(url, token, project_id, method="GET")
        items.extend(data.get(list_key) or [])
        page_token = data.get("nextPageToken") or ""
        if not page_token:
            break
    return items


def _ensure_email_channel(project_id: str, email: str, token: str) -> Tuple[str, str]:
    base_url = f"https://monitoring.googleapis.com/v3/projects/{project_id}/notificationChannels"
    existing = _list_paginated(base_url, "notificationChannels", token, project_id)
    for ch in existing:
        if ch.get("type") == "email" and (ch.get("labels") or {}).get("email_address") == email:
            return ch["name"], ch.get("verificationStatus") or "UNKNOWN"

    created = _api_request(
        base_url,
        token,
        project_id,
        method="POST",
        body=build_notification_channel_payload(email),
    )
    return created["name"], created.get("verificationStatus") or "UNVERIFIED"


def _upsert_alert_policies(
    project_id: str,
    policies: List[Dict[str, Any]],
    token: str,
) -> List[str]:
    base_url = f"https://monitoring.googleapis.com/v3/projects/{project_id}/alertPolicies"
    existing = _list_paginated(base_url, "alertPolicies", token, project_id)
    existing_by_name = {
        p.get("displayName"): p["name"] for p in existing if p.get("displayName") and p.get("name")
    }

    configured: List[str] = []
    for policy in policies:
        display_name = policy["displayName"]
        if display_name in existing_by_name:
            old_name = existing_by_name[display_name]
            _api_request(f"https://monitoring.googleapis.com/v3/{old_name}", token, project_id, method="DELETE")

        created = _api_request(base_url, token, project_id, method="POST", body=policy)
        configured.append(created.get("displayName") or display_name)
    return configured


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Configure proactive Google Cloud Monitoring email alert policies for TEI."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Validate configuration and print planned notification channel and policies (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Enable APIs and create/update notification channel and alert policies in GCP.",
    )
    parser.add_argument("--project", default=PROJECT_ID)
    parser.add_argument("--region", default=REGION)
    parser.add_argument(
        "--email",
        default=os.getenv("ALERT_EMAIL", DEFAULT_ALERT_EMAIL),
        help="Target email address for Cloud Monitoring notifications.",
    )
    args = parser.parse_args()

    email = validate_alert_email(args.email)
    channel_payload = build_notification_channel_payload(email)
    sample_channel_name = f"projects/{args.project}/notificationChannels/DRY_RUN_CHANNEL"
    policies = build_alert_policies(
        args.project,
        sample_channel_name,
        region=args.region,
    )

    if not args.apply:
        print(f"DRY RUN OK: email={email} channel={channel_payload['displayName']}")
        print(f"Planned Cloud Monitoring policies ({len(policies)}):")
        for idx, pol in enumerate(policies, start=1):
            print(f"  {idx}. {pol['displayName']}")
        return 0

    gcloud = _resolve_gcloud()
    subprocess.run(
        [
            gcloud,
            "services",
            "enable",
            "monitoring.googleapis.com",
            "logging.googleapis.com",
            "clouderrorreporting.googleapis.com",
            f"--project={args.project}",
        ],
        check=True,
    )
    token = subprocess.check_output([gcloud, "auth", "print-access-token"], text=True).strip()
    channel_name, verification_status = _ensure_email_channel(args.project, email, token)
    real_policies = build_alert_policies(args.project, channel_name, region=args.region)
    configured = _upsert_alert_policies(args.project, real_policies, token)

    summary = {
        "project_id": args.project,
        "region": args.region,
        "email": email,
        "channel_name": channel_name,
        "verification_status": verification_status,
        "policies_configured": len(configured),
        "policy_names": configured,
    }
    print("MONITORING_ALERTS_SUMMARY:" + json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
