import hmac
import os
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.database.connection import get_db
from backend.database.models.user import User
from backend.mlm.services.closing_service import ClosingAlreadyExecutedError
from backend.services.background_tasks import (
    run_monthly_fiscal_closing_job,
    run_sync_allied_commerces_job,
    run_sync_trm_job,
)
from backend.services.blob_migration_service import migrate_blobs_to_gcs
from backend.utils.auth import get_current_user_optional
from backend.utils.logging_config import capture_sentry_exception

router = APIRouter(prefix="/api/cron", tags=["Cloud Scheduler Crons"])


def _verify_cron_or_superadmin(
    request: Request,
    current_user: Optional[User] = Depends(get_current_user_optional),
) -> Optional[User]:
    cron_secret = os.getenv("CRON_SECRET", "")
    req_secret = request.headers.get("x-cron-secret", "")
    has_valid_secret = bool(
        cron_secret and req_secret and hmac.compare_digest(req_secret, cron_secret)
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
    raise HTTPException(status_code=403, detail="Not authorized to run scheduled cron job")


class SyncTrmCronPayload(BaseModel):
    force: bool = False
    custom_trm: Optional[float] = Field(default=None, gt=0)


class FiscalClosingCronPayload(BaseModel):
    year: Optional[int] = Field(default=None, ge=2024, le=2100)
    month: Optional[int] = Field(default=None, ge=1, le=12)
    emit_siigo: bool = True
    force: bool = False


class MigrateBlobsCronPayload(BaseModel):
    migrate_media: bool = True
    migrate_kyc: bool = True
    batch_size: int = Field(default=25, ge=1, le=200)
    dry_run: bool = True


@router.post("/sync-trm")
async def cron_sync_trm(
    payload: Optional[SyncTrmCronPayload] = None,
    force: bool = False,
    custom_trm: Optional[float] = None,
    db: Session = Depends(get_db),
    actor: Optional[User] = Depends(_verify_cron_or_superadmin),
):
    effective_force = payload.force if payload is not None else force
    effective_custom_trm = (
        payload.custom_trm if (payload is not None and payload.custom_trm is not None) else custom_trm
    )
    try:
        return await run_sync_trm_job(
            db,
            force=effective_force,
            custom_trm=effective_custom_trm,
            updated_by_user_id=actor.id if actor else None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        capture_sentry_exception(e, tags={"component": "cloud_scheduler", "cron_job": "sync-trm"})
        raise HTTPException(status_code=500, detail=f"Error ejecutando cron sync-trm: {e}")


@router.post("/sync-allied-commerces")
def cron_sync_allied_commerces(
    db: Session = Depends(get_db),
    _actor: Optional[User] = Depends(_verify_cron_or_superadmin),
):
    try:
        return run_sync_allied_commerces_job(db)
    except Exception as e:
        db.rollback()
        capture_sentry_exception(
            e, tags={"component": "cloud_scheduler", "cron_job": "sync-allied-commerces"}
        )
        raise HTTPException(status_code=500, detail=f"Error sincronizando comercios aliados: {e}")


@router.post("/monthly-fiscal-closing")
def cron_monthly_fiscal_closing(
    payload: Optional[FiscalClosingCronPayload] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    emit_siigo: bool = True,
    force: bool = False,
    db: Session = Depends(get_db),
    _actor: Optional[User] = Depends(_verify_cron_or_superadmin),
):
    effective_year = payload.year if (payload is not None and payload.year is not None) else year
    effective_month = payload.month if (payload is not None and payload.month is not None) else month
    effective_emit_siigo = payload.emit_siigo if payload is not None else emit_siigo
    effective_force = payload.force if payload is not None else force

    try:
        return run_monthly_fiscal_closing_job(
            db,
            year=effective_year,
            month=effective_month,
            emit_siigo=effective_emit_siigo,
            force=effective_force,
        )
    except ClosingAlreadyExecutedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        capture_sentry_exception(
            e, tags={"component": "cloud_scheduler", "cron_job": "monthly-fiscal-closing"}
        )
        raise HTTPException(status_code=500, detail=f"Error en cierre fiscal mensual: {e}")


@router.post("/migrate-blobs-to-gcs")
def cron_migrate_blobs_to_gcs(
    payload: Optional[MigrateBlobsCronPayload] = None,
    migrate_media: bool = True,
    migrate_kyc: bool = True,
    batch_size: int = 25,
    dry_run: bool = True,
    db: Session = Depends(get_db),
    _actor: Optional[User] = Depends(_verify_cron_or_superadmin),
):
    effective_media = payload.migrate_media if payload is not None else migrate_media
    effective_kyc = payload.migrate_kyc if payload is not None else migrate_kyc
    effective_batch = payload.batch_size if payload is not None else batch_size
    effective_dry_run = payload.dry_run if payload is not None else dry_run

    try:
        return migrate_blobs_to_gcs(
            db,
            migrate_media=effective_media,
            migrate_kyc=effective_kyc,
            batch_size=effective_batch,
            dry_run=effective_dry_run,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        capture_sentry_exception(
            e, tags={"component": "cloud_scheduler", "cron_job": "migrate-blobs-to-gcs"}
        )
        raise HTTPException(status_code=500, detail=f"Error migrando blobs a GCS: {e}")
