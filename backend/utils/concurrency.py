from datetime import datetime, timedelta
import math
from typing import Iterable, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session

from backend.database.models.user import User
from backend.utils.timezone import utc_now


def lock_users_ordered(db: Session, user_ids: Iterable[Optional[int]]) -> dict[int, User]:
    """
    Acquire row-level FOR UPDATE locks on User rows in ascending primary-key order
    so concurrent multi-user transactions never deadlock on opposing lock orders.
    """
    unique_ids = sorted({int(uid) for uid in user_ids if uid is not None})
    if not unique_ids:
        return {}
    rows = (
        db.query(User)
        .filter(User.id.in_(unique_ids))
        .order_by(User.id.asc())
        .with_for_update()
        .all()
    )
    return {u.id: u for u in rows}


def verify_transaction_pin(
    db: Session,
    user: User,
    pin: Optional[str],
    action_label: str = "la transacción",
) -> None:
    """
    Validate the caller's transactional PIN under a held FOR UPDATE lock.
    Failed attempts are persisted via db.commit(); expiry cleanup and success resets
    stay uncommitted in-memory so the caller's row locks remain held until commit.
    """
    from backend.routers.auth import pwd_context

    now_utc = utc_now()
    pin_locked_until = getattr(user, "pin_locked_until", None)
    if pin_locked_until and pin_locked_until > now_utc:
        remaining_seconds = (pin_locked_until - now_utc).total_seconds()
        remaining_hours = max(1, math.ceil(remaining_seconds / 3600))
        remaining_mins = max(1, math.ceil(remaining_seconds / 60))
        time_msg = (
            f"{remaining_hours} hora(s)"
            if remaining_hours > 1
            else f"{remaining_mins} minuto(s)"
        )
        raise HTTPException(
            status_code=403,
            detail=(
                "Seguridad Activada: Las transacciones están bloqueadas temporalmente "
                f"por registrar 3 intentos fallidos con tu Segunda Clave. Podrás intentar nuevamente en {time_msg}."
            ),
        )

    if pin_locked_until and pin_locked_until <= now_utc:
        user.pin_failed_attempts = 0
        user.pin_locked_until = None

    if not getattr(user, "transaction_pin", None):
        raise HTTPException(
            status_code=400,
            detail="Debes configurar tu Segunda Clave (Clave de Transacciones / PIN) en la sección de Seguridad primero.",
        )

    if not pin or not pin.strip():
        raise HTTPException(
            status_code=400,
            detail=f"Debes ingresar tu Segunda Clave (PIN de Transacciones) para autorizar {action_label}.",
        )

    if not pwd_context.verify(pin.strip(), user.transaction_pin):
        failed_count = (getattr(user, "pin_failed_attempts", 0) or 0) + 1
        user.pin_failed_attempts = failed_count
        if failed_count >= 3:
            user.pin_locked_until = now_utc + timedelta(hours=24)
            db.commit()
            raise HTTPException(
                status_code=403,
                detail=(
                    "Has superado el límite de 3 intentos fallidos con tu Segunda Clave. "
                    "Por seguridad de tu cuenta, las transacciones han sido bloqueadas por 24 horas."
                ),
            )
        attempts_left = 3 - failed_count
        db.commit()
        raise HTTPException(
            status_code=401,
            detail=(
                f"Segunda Clave incorrecta. Te queda(n) {attempts_left} intento(s) "
                "antes del bloqueo de seguridad por 24 horas."
            ),
        )

    if getattr(user, "pin_failed_attempts", 0) or getattr(user, "pin_locked_until", None):
        user.pin_failed_attempts = 0
        user.pin_locked_until = None
