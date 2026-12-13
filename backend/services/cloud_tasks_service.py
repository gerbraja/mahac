"""Google Cloud Tasks REST v2 dispatcher and durable job tracking."""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import re
from typing import Any, Dict, Optional

import google.auth
from google.auth.transport.requests import Request as GoogleAuthRequest
import httpx
from sqlalchemy.orm import Session

from backend.database.models.async_task_job import AsyncTaskJob
from backend.utils.logging_config import redact_sensitive_text, request_id_ctx
from backend.utils.timezone import utc_now

logger = logging.getLogger(__name__)

QUEUE_BILLING = "tei-billing"
QUEUE_LOGISTICS = "tei-logistics"
QUEUE_NOTIFICATIONS = "tei-notifications"
QUEUE_KYC_AI = "tei-kyc-ai"

_QUEUE_ENV_OVERRIDES = {
    QUEUE_BILLING: "CLOUD_TASKS_QUEUE_BILLING",
    QUEUE_LOGISTICS: "CLOUD_TASKS_QUEUE_LOGISTICS",
    QUEUE_NOTIFICATIONS: "CLOUD_TASKS_QUEUE_NOTIFICATIONS",
    QUEUE_KYC_AI: "CLOUD_TASKS_QUEUE_KYC_AI",
}

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


def is_cloud_tasks_enabled() -> bool:
    """Return True only when CLOUD_TASKS_ENABLED explicitly enables Cloud Tasks dispatch."""
    raw = (os.getenv("CLOUD_TASKS_ENABLED") or "false").strip().lower()
    return raw in ("1", "true", "yes", "on")


def is_kyc_async_ai_enabled() -> bool:
    """Return True when both Cloud Tasks and async KYC AI processing are enabled."""
    if not is_cloud_tasks_enabled():
        return False
    raw = (os.getenv("KYC_ASYNC_AI_ENABLED") or "false").strip().lower()
    return raw in ("1", "true", "yes", "on")


def get_tasks_secret() -> str:
    """Return shared HMAC secret used to authenticate Cloud Tasks worker HTTP calls."""
    return (os.getenv("TASKS_SECRET") or os.getenv("CRON_SECRET") or "").strip()


def _resolve_queue_name(queue_name: str) -> str:
    env_var = _QUEUE_ENV_OVERRIDES.get(queue_name)
    if env_var:
        override = (os.getenv(env_var) or "").strip()
        if override:
            return override
    return queue_name


def _get_gcp_project() -> str:
    return (
        os.getenv("GOOGLE_CLOUD_PROJECT")
        or os.getenv("GCP_PROJECT_ID")
        or "tei-mlm-prod"
    ).strip()


def _get_tasks_location() -> str:
    return (os.getenv("CLOUD_TASKS_LOCATION") or "us-central1").strip()


def _get_target_base_url() -> str:
    return (
        os.getenv("TASKS_TARGET_BASE_URL")
        or os.getenv("API_PUBLIC_URL")
        or "https://api.tuempresainternacional.com"
    ).strip().rstrip("/")


def _build_task_id(task_key: str, suffix: str = "") -> str:
    """Convert an arbitrary task_key into a valid deterministic Cloud Tasks task ID."""
    digest = hashlib.sha256(task_key.encode("utf-8")).hexdigest()[:12]
    clean = _SAFE_ID_RE.sub("-", task_key).strip("-_")
    clean_suffix = _SAFE_ID_RE.sub("-", suffix).strip("-_") if suffix else ""
    reserve = len(digest) + 1 + (len(clean_suffix) + 1 if clean_suffix else 0)
    prefix = clean[: max(8, 110 - reserve)].strip("-_") or "task"
    parts = [prefix, digest]
    if clean_suffix:
        parts.append(clean_suffix)
    return "-".join(parts)


def _dispatch_cloud_task(
    *,
    queue_name: str,
    endpoint_path: str,
    task_id: str,
    body_payload: Dict[str, Any],
    schedule_delay_seconds: int = 0,
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Dispatch a single HTTP task to Google Cloud Tasks REST v2 API."""
    project_id = _get_gcp_project()
    location = _get_tasks_location()
    resolved_queue = _resolve_queue_name(queue_name)
    base_url = _get_target_base_url()
    normalized_path = endpoint_path if endpoint_path.startswith("/") else f"/{endpoint_path}"
    target_url = f"{base_url}{normalized_path}"

    task_parent = f"projects/{project_id}/locations/{location}/queues/{resolved_queue}"
    task_name = f"{task_parent}/tasks/{task_id}"
    api_url = f"https://cloudtasks.googleapis.com/v2/{task_parent}/tasks"

    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/cloud-platform"]
    )
    if not credentials.valid:
        credentials.refresh(GoogleAuthRequest())

    headers: Dict[str, str] = {"Content-Type": "application/json"}
    tasks_secret = get_tasks_secret()
    if tasks_secret:
        headers["X-Tasks-Secret"] = tasks_secret
    if request_id:
        headers["X-Request-ID"] = request_id

    body_bytes = json.dumps(body_payload, ensure_ascii=False, default=str).encode("utf-8")
    http_request: Dict[str, Any] = {
        "httpMethod": "POST",
        "url": target_url,
        "headers": headers,
        "body": base64.b64encode(body_bytes).decode("ascii"),
    }

    oidc_sa = (os.getenv("CLOUD_TASKS_OIDC_SERVICE_ACCOUNT") or "").strip()
    if oidc_sa:
        http_request["oidcToken"] = {
            "serviceAccountEmail": oidc_sa,
            "audience": base_url,
        }

    task_spec: Dict[str, Any] = {
        "name": task_name,
        "httpRequest": http_request,
    }
    if schedule_delay_seconds > 0:
        schedule_at = datetime.now(timezone.utc) + timedelta(seconds=schedule_delay_seconds)
        task_spec["scheduleTime"] = schedule_at.isoformat().replace("+00:00", "Z")

    response = httpx.post(
        api_url,
        json={"task": task_spec},
        headers={
            "Authorization": f"Bearer {credentials.token}",
            "Content-Type": "application/json",
        },
        timeout=10.0,
    )

    if response.status_code in (200, 201):
        data = response.json() if response.content else {}
        return {"name": data.get("name", task_name), "deduplicated": False}

    if response.status_code == 409:
        logger.info(
            "Cloud Task already exists (deduplicated)",
            extra={"queue": resolved_queue, "task_id": task_id},
        )
        return {"name": task_name, "deduplicated": True}

    safe_err = redact_sensitive_text(response.text[:300])
    raise RuntimeError(f"Cloud Tasks API returned HTTP {response.status_code}: {safe_err}")


def enqueue_http_task(
    db: Session,
    *,
    queue_name: str,
    task_type: str,
    endpoint_path: str,
    payload: Dict[str, Any],
    task_key: str,
    max_attempts: int = 5,
    schedule_delay_seconds: int = 0,
    force_requeue: bool = False,
) -> Dict[str, Any]:
    """Persist an AsyncTaskJob row idempotently and dispatch an HTTP task to Cloud Tasks."""
    resolved_queue = _resolve_queue_name(queue_name)
    req_id = request_id_ctx.get()
    payload_str = json.dumps(payload, ensure_ascii=False, default=str)

    existing = db.query(AsyncTaskJob).filter(AsyncTaskJob.task_key == task_key).first()
    suffix = ""
    if existing:
        if existing.status == "completed" and not force_requeue:
            return {"enqueued": False, "reason": "already_completed", "job_id": existing.id}
        if (
            existing.status in ("queued", "processing", "retry_scheduled")
            and not force_requeue
        ):
            return {"enqueued": False, "reason": "already_in_flight", "job_id": existing.id}

        existing.queue_name = resolved_queue
        existing.task_type = task_type
        existing.endpoint_path = endpoint_path
        existing.payload_json = payload_str
        existing.status = "queued"
        existing.max_attempts = max_attempts
        existing.last_error = None
        existing.completed_at = None
        existing.request_id = req_id
        existing.updated_at = utc_now()
        job = existing
        suffix = f"r{existing.attempts + 1}"
    else:
        job = AsyncTaskJob(
            task_key=task_key,
            queue_name=resolved_queue,
            task_type=task_type,
            endpoint_path=endpoint_path,
            payload_json=payload_str,
            status="queued",
            attempts=0,
            max_attempts=max_attempts,
            request_id=req_id,
        )
        db.add(job)

    db.commit()
    db.refresh(job)

    task_id = _build_task_id(task_key, suffix=suffix)
    dispatch_body = {
        **payload,
        "_job_id": job.id,
        "_task_key": job.task_key,
    }

    try:
        dispatch_res = _dispatch_cloud_task(
            queue_name=resolved_queue,
            endpoint_path=endpoint_path,
            task_id=task_id,
            body_payload=dispatch_body,
            schedule_delay_seconds=schedule_delay_seconds,
            request_id=req_id,
        )
        job.cloud_task_name = dispatch_res.get("name")
        job.updated_at = utc_now()
        db.commit()
        logger.info(
            "Cloud Task enqueued",
            extra={
                "event": "cloud_task_enqueued",
                "job_id": job.id,
                "task_key": job.task_key,
                "queue": resolved_queue,
                "task_type": task_type,
                "deduplicated": bool(dispatch_res.get("deduplicated", False)),
            },
        )
        return {
            "enqueued": True,
            "job_id": job.id,
            "task_key": job.task_key,
            "cloud_task_name": job.cloud_task_name,
            "deduplicated": bool(dispatch_res.get("deduplicated", False)),
        }
    except Exception as exc:
        safe_err = redact_sensitive_text(str(exc))[:1000]
        job.status = "failed"
        job.last_error = safe_err
        job.updated_at = utc_now()
        db.commit()
        logger.error(
            "Failed dispatching Cloud Task",
            extra={
                "event": "cloud_task_enqueue_failed",
                "job_id": job.id,
                "task_key": job.task_key,
                "queue": resolved_queue,
                "error": safe_err,
            },
        )
        return {
            "enqueued": False,
            "fallback_required": True,
            "job_id": job.id,
            "task_key": job.task_key,
            "error": safe_err,
        }


def enqueue_siigo_invoice_task(db: Session, order_id: int) -> Dict[str, Any]:
    return enqueue_http_task(
        db,
        queue_name=QUEUE_BILLING,
        task_type="siigo_invoice",
        endpoint_path="/api/tasks/siigo-invoice",
        payload={"order_id": int(order_id)},
        task_key=f"siigo_invoice:order:{int(order_id)}",
        max_attempts=5,
    )


def enqueue_shipping_label_task(
    db: Session, order_id: int, notify_in_transit: bool = True
) -> Dict[str, Any]:
    return enqueue_http_task(
        db,
        queue_name=QUEUE_LOGISTICS,
        task_type="shipping_label",
        endpoint_path="/api/tasks/shipping-label",
        payload={
            "order_id": int(order_id),
            "notify_in_transit": bool(notify_in_transit),
        },
        task_key=f"shipping_label:order:{int(order_id)}",
        max_attempts=5,
    )


def enqueue_order_notification_task(
    db: Session, order_id: int, event: str, extra: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    return enqueue_http_task(
        db,
        queue_name=QUEUE_NOTIFICATIONS,
        task_type="order_notification",
        endpoint_path="/api/tasks/order-notification",
        payload={
            "order_id": int(order_id),
            "event": event,
            "extra": extra or {},
        },
        task_key=f"order_notification:order:{int(order_id)}:{event}",
        max_attempts=5,
    )


def enqueue_email_task(
    db: Session, *, email_type: str, payload: Dict[str, Any], task_key: str
) -> Dict[str, Any]:
    return enqueue_http_task(
        db,
        queue_name=QUEUE_NOTIFICATIONS,
        task_type=f"email_{email_type}",
        endpoint_path="/api/tasks/send-email",
        payload={"email_type": email_type, **payload},
        task_key=task_key,
        max_attempts=5,
    )


def enqueue_kyc_ai_task(
    db: Session, record_id: int, *, force_requeue: bool = False
) -> Dict[str, Any]:
    return enqueue_http_task(
        db,
        queue_name=QUEUE_KYC_AI,
        task_type="kyc_ai_validate",
        endpoint_path="/api/tasks/kyc-ai-validate",
        payload={"record_id": int(record_id)},
        task_key=f"kyc_ai:record:{int(record_id)}",
        max_attempts=4,
        force_requeue=force_requeue,
    )
