"""Authenticated Google Cloud Tasks workers and SuperAdmin dead-letter queue (DLQ) controls."""

from datetime import datetime
import hmac
import json
import logging
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.database.connection import get_db
from backend.database.models.async_task_job import AsyncTaskJob
from backend.database.models.compliance_record import ComplianceRecord
from backend.database.models.order import Order
from backend.database.models.user import User
from backend.routers.admin_modules.deps import get_superadmin_user
from backend.routers.kyc import run_kyc_ai_for_record
from backend.services.cloud_tasks_service import (
    QUEUE_BILLING,
    QUEUE_KYC_AI,
    QUEUE_LOGISTICS,
    QUEUE_NOTIFICATIONS,
    enqueue_http_task,
    enqueue_order_notification_task,
    get_tasks_secret,
    is_cloud_tasks_enabled,
)
from backend.services.notification_service import notify_order_event
from backend.services.shipping_service import generar_guia_interrapidisimo
from backend.services.siigo_service import (
    SiigoAPIError,
    SiigoAuthError,
    emit_invoice as emit_siigo_invoice,
)
from backend.utils.auth import get_current_user_optional
from backend.utils.email_service import (
    has_email_transport_configured,
    send_admin_alert_email,
    send_order_invoice_email,
    send_password_reset_email,
    send_physical_sale_confirmation_email,
    send_welcome_email,
)
from backend.utils.logging_config import (
    capture_sentry_exception,
    redact_sensitive_text,
    request_id_ctx,
)
from backend.utils.pagination import (
    apply_pagination_headers,
    build_paginated_payload,
    resolve_pagination,
)
from backend.utils.pydantic_compat import PopulateByNameModel, model_to_dict

import os
from backend.utils.timezone import utc_now

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/tasks", tags=["Async Cloud Tasks"])

FRONTEND_URL = os.getenv("FRONTEND_URL", "https://tuempresainternacional.com").rstrip("/")


class TransientTaskError(RuntimeError):
    """Retryable worker failure that triggers HTTP 503 for Cloud Tasks exponential backoff."""


class PermanentTaskError(RuntimeError):
    """Non-retryable failure that moves the job directly into dead_letter."""


def _verify_task_or_superadmin(
    request: Request,
    current_user: Optional[User] = Depends(get_current_user_optional),
) -> Optional[User]:
    tasks_secret = get_tasks_secret()
    req_secret = request.headers.get("x-tasks-secret", "")
    has_valid_secret = bool(
        tasks_secret and req_secret and hmac.compare_digest(req_secret, tasks_secret)
    )
    is_superadmin = bool(
        current_user
        and getattr(current_user, "is_admin", False)
        and getattr(current_user, "admin_role", "") == "superadmin"
    )
    if has_valid_secret:
        return None
    if is_superadmin:
        return current_user
    raise HTTPException(status_code=403, detail="Not authorized to execute async task worker")


class BaseTaskPayload(PopulateByNameModel):
    job_id: Optional[int] = Field(default=None, alias="_job_id")
    task_key: Optional[str] = Field(default=None, alias="_task_key")


class SiigoInvoiceTaskPayload(BaseTaskPayload):
    order_id: int


class ShippingLabelTaskPayload(BaseTaskPayload):
    order_id: int
    notify_in_transit: bool = True


class OrderNotificationTaskPayload(BaseTaskPayload):
    order_id: int
    event: str
    extra: Optional[Dict[str, Any]] = None


class SendEmailTaskPayload(BaseTaskPayload):
    email_type: str
    to_email: Optional[str] = None
    username: Optional[str] = None
    full_name: Optional[str] = None
    referral_link: Optional[str] = None
    user_id: Optional[int] = None
    order_id: Optional[int] = None
    order_data: Optional[Dict[str, Any]] = None
    merchant_name: Optional[str] = None
    sale_amount: Optional[float] = None
    commission_amount: Optional[float] = None
    transaction_id: Optional[int] = None
    subject: Optional[str] = None
    alert_message: Optional[str] = None


class KycAiTaskPayload(BaseTaskPayload):
    record_id: int


def _parse_retry_count(request: Optional[Request]) -> int:
    if request is None:
        return 0
    raw = request.headers.get("x-cloudtasks-taskretrycount")
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _run_tracked_task(
    db: Session,
    *,
    request: Optional[Request],
    job_id: Optional[int],
    task_key: str,
    queue_name: str,
    task_type: str,
    endpoint_path: str,
    payload: Dict[str, Any],
    default_max_attempts: int,
    handler_fn: Callable[[], Dict[str, Any]],
) -> Dict[str, Any]:
    job: Optional[AsyncTaskJob] = None
    if job_id is not None:
        job = db.query(AsyncTaskJob).filter(AsyncTaskJob.id == job_id).first()
    if job is None and task_key:
        job = db.query(AsyncTaskJob).filter(AsyncTaskJob.task_key == task_key).first()

    if job is None:
        job = AsyncTaskJob(
            task_key=task_key,
            queue_name=queue_name,
            task_type=task_type,
            endpoint_path=endpoint_path,
            payload_json=json.dumps(payload, ensure_ascii=False, default=str),
            status="queued",
            attempts=0,
            max_attempts=default_max_attempts,
            request_id=request_id_ctx.get(),
        )
        db.add(job)
        db.commit()
        db.refresh(job)

    if job.status == "completed":
        return {"status": "already_completed", "job_id": job.id, "task_key": job.task_key}

    job_pk = job.id
    retry_count = _parse_retry_count(request)
    attempt = max(int(job.attempts or 0) + 1, retry_count + 1)
    max_attempts = int(job.max_attempts or default_max_attempts)

    job.status = "processing"
    job.attempts = attempt
    job.updated_at = utc_now()
    db.commit()

    try:
        result = handler_fn()
        refreshed = db.query(AsyncTaskJob).filter(AsyncTaskJob.id == job_pk).first()
        if refreshed is not None:
            refreshed.status = "completed"
            refreshed.completed_at = utc_now()
            refreshed.last_error = None
            refreshed.updated_at = utc_now()
            db.commit()
        logger.info(
            "Cloud Task completed",
            extra={
                "event": "cloud_task_completed",
                "job_id": job_pk,
                "task_key": task_key,
                "task_type": task_type,
                "attempts": attempt,
            },
        )
        return {
            "status": "completed",
            "job_id": job_pk,
            "task_key": task_key,
            "attempts": attempt,
            "result": result,
        }
    except PermanentTaskError as exc:
        db.rollback()
        safe_err = redact_sensitive_text(str(exc))[:1000]
        refreshed = db.query(AsyncTaskJob).filter(AsyncTaskJob.id == job_pk).first()
        if refreshed is not None:
            refreshed.status = "dead_letter"
            refreshed.last_error = safe_err
            refreshed.updated_at = utc_now()
            db.commit()
        logger.warning(
            "Cloud Task moved to dead_letter (permanent error)",
            extra={
                "event": "cloud_task_dead_letter",
                "job_id": job_pk,
                "task_key": task_key,
                "task_type": task_type,
                "attempts": attempt,
                "error": safe_err,
            },
        )
        capture_sentry_exception(
            exc,
            tags={
                "component": "cloud_tasks",
                "queue_name": queue_name,
                "task_type": task_type,
                "dead_letter": "true",
                "error_kind": "permanent",
            },
            extras={
                "job_id": job_pk,
                "task_key": task_key,
                "attempts": attempt,
                "max_attempts": max_attempts,
                "error": safe_err,
            },
        )
        return {
            "status": "dead_letter",
            "job_id": job_pk,
            "task_key": task_key,
            "attempts": attempt,
            "detail": safe_err,
        }
    except Exception as exc:
        db.rollback()
        safe_err = redact_sensitive_text(str(exc))[:1000]
        refreshed = db.query(AsyncTaskJob).filter(AsyncTaskJob.id == job_pk).first()
        if attempt >= max_attempts:
            if refreshed is not None:
                refreshed.status = "dead_letter"
                refreshed.last_error = safe_err
                refreshed.updated_at = utc_now()
                db.commit()
            logger.error(
                "Cloud Task exhausted max_attempts and moved to dead_letter",
                extra={
                    "event": "cloud_task_dead_letter",
                    "job_id": job_pk,
                    "task_key": task_key,
                    "task_type": task_type,
                    "attempts": attempt,
                    "error": safe_err,
                },
            )
            capture_sentry_exception(
                exc,
                tags={
                    "component": "cloud_tasks",
                    "queue_name": queue_name,
                    "task_type": task_type,
                    "dead_letter": "true",
                    "error_kind": "exhausted",
                },
                extras={
                    "job_id": job_pk,
                    "task_key": task_key,
                    "attempts": attempt,
                    "max_attempts": max_attempts,
                    "error": safe_err,
                },
            )
            return {
                "status": "dead_letter",
                "job_id": job_pk,
                "task_key": task_key,
                "attempts": attempt,
                "detail": safe_err,
            }

        if refreshed is not None:
            refreshed.status = "retry_scheduled"
            refreshed.last_error = safe_err
            refreshed.updated_at = utc_now()
            db.commit()
        logger.warning(
            "Cloud Task transient failure; scheduling retry",
            extra={
                "event": "cloud_task_retry_scheduled",
                "job_id": job_pk,
                "task_key": task_key,
                "task_type": task_type,
                "attempts": attempt,
                "error": safe_err,
            },
        )
        raise HTTPException(
            status_code=503,
            detail=f"Transient task error ({task_type}): {safe_err}",
        )


def _execute_siigo_invoice(db: Session, order_id: int) -> Dict[str, Any]:
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise PermanentTaskError(f"Order #{order_id} not found")
    if getattr(order, "siigo_invoice_id", None):
        return {
            "skipped": True,
            "reason": "already_invoiced",
            "siigo_invoice_id": order.siigo_invoice_id,
        }
    if not order.user_id:
        raise PermanentTaskError(f"Order #{order_id} has no user_id for Siigo invoicing")
    user = db.query(User).filter(User.id == order.user_id).first()
    if not user:
        raise PermanentTaskError(f"User #{order.user_id} for Order #{order_id} not found")

    try:
        res = emit_siigo_invoice(order, user, db)
        return {
            "order_id": order.id,
            "siigo_invoice_id": getattr(order, "siigo_invoice_id", None),
            "siigo_status": getattr(order, "siigo_status", None),
            "result": res,
        }
    except (SiigoAuthError, SiigoAPIError) as exc:
        raise TransientTaskError(str(exc)) from exc
    except Exception as exc:
        raise TransientTaskError(f"Siigo execution error: {exc}") from exc


def _execute_shipping_label(
    db: Session, order_id: int, notify_in_transit: bool = True
) -> Dict[str, Any]:
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise PermanentTaskError(f"Order #{order_id} not found")

    already_had_tracking = bool(
        getattr(order, "tracking_number", None)
        and getattr(order, "shipping_label_pdf_url", None)
    )
    tracking = generar_guia_interrapidisimo(order, db)
    if not tracking:
        raise TransientTaskError(f"Failed generating shipping label for Order #{order_id}")

    is_pickup = getattr(order, "shipping_type", "delivery") == "pickup"
    notified = False
    if notify_in_transit and not is_pickup and order.user_id and not already_had_tracking:
        if is_cloud_tasks_enabled():
            enqueue_order_notification_task(db, order.id, "in_transit")
            notified = True
        else:
            user = db.query(User).filter(User.id == order.user_id).first()
            if user:
                notify_order_event("in_transit", order, user, db)
                notified = True

    return {
        "order_id": order.id,
        "tracking_number": tracking,
        "shipping_label_pdf_url": getattr(order, "shipping_label_pdf_url", None),
        "skipped": already_had_tracking,
        "notified_in_transit": notified,
    }


def _execute_order_notification(
    db: Session, order_id: int, event: str, extra: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise PermanentTaskError(f"Order #{order_id} not found")
    if not order.user_id:
        return {"skipped": True, "reason": "no_user_id"}
    user = db.query(User).filter(User.id == order.user_id).first()
    if not user:
        raise PermanentTaskError(f"User #{order.user_id} not found")

    delivered = notify_order_event(event, order, user, db, extra=extra or None)
    if not delivered and has_email_transport_configured():
        raise TransientTaskError(f"Notification delivery failed for Order #{order_id} event={event}")
    return {"order_id": order.id, "event": event, "delivered": bool(delivered)}


def _execute_send_email(db: Session, payload: Dict[str, Any]) -> Dict[str, Any]:
    email_type = (payload.get("email_type") or "").strip().lower()
    transport_configured = has_email_transport_configured()

    if email_type == "welcome":
        to_email = payload.get("to_email")
        if not to_email:
            raise PermanentTaskError("Missing to_email for welcome email")
        ok = send_welcome_email(
            to_email=to_email,
            username=payload.get("username") or "",
            full_name=payload.get("full_name") or "",
            referral_link=payload.get("referral_link") or "",
        )
    elif email_type == "password_reset":
        user_id = payload.get("user_id")
        if not user_id:
            raise PermanentTaskError("Missing user_id for password_reset email")
        user = db.query(User).filter(User.id == int(user_id)).first()
        if not user:
            raise PermanentTaskError(f"User #{user_id} not found")
        if (
            not user.reset_token
            or not user.reset_token_expires
            or user.reset_token_expires < utc_now()
        ):
            return {"skipped": True, "reason": "reset_token_missing_or_expired"}
        reset_link = f"{FRONTEND_URL}/reset-password?token={user.reset_token}"
        ok = send_password_reset_email(to_email=user.email, reset_link=reset_link)
    elif email_type == "order_invoice":
        to_email = payload.get("to_email")
        order_data = payload.get("order_data")
        if order_data is None and payload.get("order_id"):
            order = db.query(Order).filter(Order.id == int(payload["order_id"])).first()
            if not order:
                raise PermanentTaskError(f"Order #{payload.get('order_id')} not found")
            if not to_email and order.user_id:
                u = db.query(User).filter(User.id == order.user_id).first()
                to_email = u.email if u else None
            order_data = {
                "id": order.id,
                "total_usd": float(order.total_usd or 0.0),
                "shipping_address": order.shipping_address,
                "tracking_number": order.tracking_number,
                "items": [
                    {
                        "product_name": it.product_name,
                        "quantity": it.quantity,
                        "subtotal_usd": float(it.subtotal_usd or 0.0),
                    }
                    for it in order.items
                ],
            }
        if not to_email or not order_data:
            raise PermanentTaskError("Missing recipient or order_data for order_invoice email")
        ok = send_order_invoice_email(order_data=order_data, user_email=to_email)
    elif email_type == "physical_sale":
        to_email = payload.get("to_email")
        if not to_email:
            raise PermanentTaskError("Missing to_email for physical_sale email")
        ok = send_physical_sale_confirmation_email(
            to_email=to_email,
            user_name=payload.get("full_name") or "",
            merchant_name=payload.get("merchant_name") or "",
            sale_amount=float(payload.get("sale_amount") or 0.0),
            commission_amount=float(payload.get("commission_amount") or 0.0),
            transaction_id=int(payload.get("transaction_id") or 0),
        )
    elif email_type == "admin_alert":
        ok = send_admin_alert_email(
            subject=payload.get("subject") or "Alerta TEI",
            alert_message=payload.get("alert_message") or "",
        )
    else:
        raise PermanentTaskError(f"Unsupported email_type: {email_type}")

    if not ok and transport_configured:
        raise TransientTaskError(f"Email delivery failed for email_type={email_type}")
    return {"email_type": email_type, "delivered": bool(ok), "transport_configured": transport_configured}


def _execute_kyc_ai(db: Session, record_id: int) -> Dict[str, Any]:
    record = db.query(ComplianceRecord).filter(ComplianceRecord.id == record_id).first()
    if not record:
        raise PermanentTaskError(f"ComplianceRecord #{record_id} not found")
    user = db.query(User).filter(User.id == record.user_id).first()
    if not user:
        raise PermanentTaskError(f"User #{record.user_id} not found")
    try:
        return run_kyc_ai_for_record(db, record, user)
    except ValueError as exc:
        raise PermanentTaskError(str(exc)) from exc
    except Exception as exc:
        raise TransientTaskError(str(exc)) from exc


@router.post("/siigo-invoice")
def worker_siigo_invoice(
    payload: SiigoInvoiceTaskPayload,
    request: Request,
    db: Session = Depends(get_db),
    _actor: Optional[User] = Depends(_verify_task_or_superadmin),
):
    task_key = payload.task_key or f"siigo_invoice:order:{payload.order_id}"
    return _run_tracked_task(
        db,
        request=request,
        job_id=payload.job_id,
        task_key=task_key,
        queue_name=QUEUE_BILLING,
        task_type="siigo_invoice",
        endpoint_path="/api/tasks/siigo-invoice",
        payload={"order_id": payload.order_id},
        default_max_attempts=5,
        handler_fn=lambda: _execute_siigo_invoice(db, payload.order_id),
    )


@router.post("/shipping-label")
def worker_shipping_label(
    payload: ShippingLabelTaskPayload,
    request: Request,
    db: Session = Depends(get_db),
    _actor: Optional[User] = Depends(_verify_task_or_superadmin),
):
    task_key = payload.task_key or f"shipping_label:order:{payload.order_id}"
    return _run_tracked_task(
        db,
        request=request,
        job_id=payload.job_id,
        task_key=task_key,
        queue_name=QUEUE_LOGISTICS,
        task_type="shipping_label",
        endpoint_path="/api/tasks/shipping-label",
        payload={
            "order_id": payload.order_id,
            "notify_in_transit": payload.notify_in_transit,
        },
        default_max_attempts=5,
        handler_fn=lambda: _execute_shipping_label(
            db, payload.order_id, notify_in_transit=payload.notify_in_transit
        ),
    )


@router.post("/order-notification")
def worker_order_notification(
    payload: OrderNotificationTaskPayload,
    request: Request,
    db: Session = Depends(get_db),
    _actor: Optional[User] = Depends(_verify_task_or_superadmin),
):
    task_key = payload.task_key or f"order_notification:order:{payload.order_id}:{payload.event}"
    return _run_tracked_task(
        db,
        request=request,
        job_id=payload.job_id,
        task_key=task_key,
        queue_name=QUEUE_NOTIFICATIONS,
        task_type="order_notification",
        endpoint_path="/api/tasks/order-notification",
        payload={
            "order_id": payload.order_id,
            "event": payload.event,
            "extra": payload.extra or {},
        },
        default_max_attempts=5,
        handler_fn=lambda: _execute_order_notification(
            db, payload.order_id, payload.event, extra=payload.extra
        ),
    )


@router.post("/send-email")
def worker_send_email(
    payload: SendEmailTaskPayload,
    request: Request,
    db: Session = Depends(get_db),
    _actor: Optional[User] = Depends(_verify_task_or_superadmin),
):
    body_dict = model_to_dict(payload, exclude={"job_id", "task_key"}, exclude_none=True)
    task_key = payload.task_key or f"email:{payload.email_type}:{payload.user_id or payload.order_id or payload.to_email or 'adhoc'}"
    return _run_tracked_task(
        db,
        request=request,
        job_id=payload.job_id,
        task_key=task_key,
        queue_name=QUEUE_NOTIFICATIONS,
        task_type=f"email_{payload.email_type}",
        endpoint_path="/api/tasks/send-email",
        payload=body_dict,
        default_max_attempts=5,
        handler_fn=lambda: _execute_send_email(db, body_dict),
    )


@router.post("/kyc-ai-validate")
def worker_kyc_ai_validate(
    payload: KycAiTaskPayload,
    request: Request,
    db: Session = Depends(get_db),
    _actor: Optional[User] = Depends(_verify_task_or_superadmin),
):
    task_key = payload.task_key or f"kyc_ai:record:{payload.record_id}"
    return _run_tracked_task(
        db,
        request=request,
        job_id=payload.job_id,
        task_key=task_key,
        queue_name=QUEUE_KYC_AI,
        task_type="kyc_ai_validate",
        endpoint_path="/api/tasks/kyc-ai-validate",
        payload={"record_id": payload.record_id},
        default_max_attempts=4,
        handler_fn=lambda: _execute_kyc_ai(db, payload.record_id),
    )


@router.get("/admin/jobs")
def list_async_task_jobs(
    response: Response,
    status: Optional[str] = None,
    queue_name: Optional[str] = None,
    limit: Optional[int] = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    paginated: bool = True,
    db: Session = Depends(get_db),
    _superadmin: User = Depends(get_superadmin_user),
):
    """Paginated SuperAdmin view of Cloud Tasks job statuses and dead-letter queue."""
    eff_limit, eff_offset = resolve_pagination(
        limit=limit, offset=offset, paginated=paginated, legacy_default_limit=50
    )

    query = db.query(AsyncTaskJob)
    if status:
        query = query.filter(AsyncTaskJob.status == status.strip())
    if queue_name:
        query = query.filter(AsyncTaskJob.queue_name == queue_name.strip())

    total = query.with_entities(func.count(AsyncTaskJob.id)).scalar() or 0
    rows_query = query.order_by(AsyncTaskJob.created_at.desc(), AsyncTaskJob.id.desc())
    if eff_offset:
        rows_query = rows_query.offset(eff_offset)
    if eff_limit is not None:
        rows_query = rows_query.limit(eff_limit)
    rows = rows_query.all()

    counts_raw = (
        db.query(AsyncTaskJob.status, func.count(AsyncTaskJob.id))
        .group_by(AsyncTaskJob.status)
        .all()
    )
    summary = {str(st): int(cnt) for st, cnt in counts_raw}

    items = [
        {
            "id": r.id,
            "task_key": r.task_key,
            "queue_name": r.queue_name,
            "task_type": r.task_type,
            "endpoint_path": r.endpoint_path,
            "status": r.status,
            "attempts": r.attempts,
            "max_attempts": r.max_attempts,
            "last_error": r.last_error,
            "cloud_task_name": r.cloud_task_name,
            "request_id": r.request_id,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            "completed_at": r.completed_at.isoformat() if r.completed_at else None,
        }
        for r in rows
    ]

    apply_pagination_headers(
        response, total=total, limit=eff_limit, offset=eff_offset, count_returned=len(items)
    )
    return build_paginated_payload(
        items=items,
        total=total,
        limit=eff_limit,
        offset=eff_offset,
        extra={"summary": summary},
    )


@router.post("/admin/jobs/{job_id}/retry")
def retry_async_task_job(
    job_id: int,
    db: Session = Depends(get_db),
    _superadmin: User = Depends(get_superadmin_user),
):
    """SuperAdmin replay for dead_letter or failed async jobs."""
    job = db.query(AsyncTaskJob).filter(AsyncTaskJob.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Async task job not found")
    if job.status == "completed":
        return {"status": "already_completed", "job_id": job.id, "task_key": job.task_key}

    try:
        payload = json.loads(job.payload_json or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"Corrupt job payload JSON: {exc}")

    new_max_attempts = max(int(job.max_attempts or 5), int(job.attempts or 0) + 3)

    if is_cloud_tasks_enabled():
        enqueue_res = enqueue_http_task(
            db,
            queue_name=job.queue_name,
            task_type=job.task_type,
            endpoint_path=job.endpoint_path,
            payload=payload,
            task_key=job.task_key,
            max_attempts=new_max_attempts,
            force_requeue=True,
        )
        return {"status": "requeued", **enqueue_res}

    # Direct in-process replay when Cloud Tasks is disabled (local/dev/tests)
    job.max_attempts = new_max_attempts
    job.last_error = None
    job.completed_at = None
    job.status = "queued"
    job.updated_at = utc_now()
    db.commit()

    handlers: Dict[str, Callable[[], Dict[str, Any]]] = {
        "/api/tasks/siigo-invoice": lambda: _execute_siigo_invoice(db, int(payload["order_id"])),
        "/api/tasks/shipping-label": lambda: _execute_shipping_label(
            db, int(payload["order_id"]), notify_in_transit=bool(payload.get("notify_in_transit", True))
        ),
        "/api/tasks/order-notification": lambda: _execute_order_notification(
            db, int(payload["order_id"]), str(payload["event"]), extra=payload.get("extra")
        ),
        "/api/tasks/send-email": lambda: _execute_send_email(db, payload),
        "/api/tasks/kyc-ai-validate": lambda: _execute_kyc_ai(db, int(payload["record_id"])),
    }
    fn = handlers.get(job.endpoint_path)
    if fn is None:
        raise HTTPException(status_code=400, detail=f"Unsupported job endpoint_path: {job.endpoint_path}")

    return _run_tracked_task(
        db,
        request=None,
        job_id=job.id,
        task_key=job.task_key,
        queue_name=job.queue_name,
        task_type=job.task_type,
        endpoint_path=job.endpoint_path,
        payload=payload,
        default_max_attempts=new_max_attempts,
        handler_fn=fn,
    )
