import datetime

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from backend.database.connection import get_db
from backend.database.models.user import User
from backend.database.models.wallet_transfer import WalletTransfer
from backend.routers.wallet_modules.common import (
    _verify_cron_or_admin,
    execute_user_release_to_vault,
)
from backend.utils.timezone import now_bogota
from backend.utils.timezone import utc_now

router = APIRouter()


@router.post("/cron/process-releases")
def cron_process_releases(db: Session = Depends(get_db), _auth: bool = Depends(_verify_cron_or_admin)):
    """
    Cron job periódico e idempotente para liberar comisiones pendientes a Caja Fuerte (cortes 01, 11 y 21)
    y transferir automáticamente a Banco cuando el usuario tiene KYC y supera el mínimo ($11 USD).
    Bloquea cada usuario en orden ascendente de ID y confirma transacciones atómicas por usuario.
    """
    today = now_bogota()
    user_ids = [r[0] for r in db.query(User.id).order_by(User.id.asc()).all()]

    processed_count = 0
    auto_transferred = 0
    errors = []

    for uid in user_ids:
        try:
            locked_user = db.query(User).filter(User.id == uid).with_for_update().first()
            if not locked_user:
                continue
            res = execute_user_release_to_vault(
                db,
                locked_user,
                now=today,
                auto_transfer_to_bank=True,
            )
            if res["released_total"] > 0 or res["auto_transferred"]:
                db.commit()
                if res["released_total"] > 0:
                    processed_count += 1
                if res["auto_transferred"]:
                    auto_transferred += 1
            else:
                db.rollback()
        except Exception as e:
            db.rollback()
            errors.append(f"user_{uid}: {e}")

    response = {
        "message": f"Cron ejecutado exitosamente para el día {today.day}.",
        "users_released_to_vault": processed_count,
        "users_auto_transferred_to_bank": auto_transferred,
    }
    if errors:
        response["errors"] = errors
    return response


@router.post("/cron/cleanup-history")
def cleanup_transaction_history(db: Session = Depends(get_db), _auth: bool = Depends(_verify_cron_or_admin)):
    cutoff_date = utc_now() - datetime.timedelta(days=365)

    deleted_count = db.query(WalletTransfer).filter(WalletTransfer.created_at < cutoff_date).delete()
    db.commit()

    return {"success": True, "deleted_transfers": deleted_count}
