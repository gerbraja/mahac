from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from jose import jwt, JWTError
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime, timedelta
from pydantic import BaseModel
from backend.database.connection import get_db
from backend.utils.auth import get_current_user
from backend.database.models.user import User
from backend.routers.wallet_modules.common import (
    COP_EXCHANGE_RATE,
    P2P_DAILY_MAX_USD,
    P2P_TRANSFER_MINIMUM_USD,
    _calculate_system_usage_fee_usd,
    _find_target_user_by_identifier,
)

router = APIRouter()


class TransferCreate(BaseModel):
    recipient_identifier: str
    amount: float
    pin: str


@router.get("/lookup_user")
def lookup_user_for_transfer(query: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from fastapi import HTTPException
    target_user = _find_target_user_by_identifier(db, query)
    
    if not target_user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado. Verifica el Usuario (username), Cédula, Correo o ID.")
    
    if target_user.id == current_user.id:
        raise HTTPException(status_code=400, detail="No puedes transferir saldo a tu propia cuenta.")
        
    return {
        "id": target_user.id,
        "username": target_user.username,
        "name": target_user.name or "Usuario TEI"
    }


@router.post("/transfer")
def process_wallet_transfer(
    data: TransferCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from fastapi import HTTPException
    from backend.routers.auth import pwd_context
    from backend.database.models.wallet_transfer import WalletTransfer
    import math
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    
    # 0. Validación de Bloqueo por Intentos Fallidos de Segunda Clave (Máximo 3 intentos / 24 Horas)
    now_utc = datetime.utcnow()
    pin_locked_until = getattr(current_user, "pin_locked_until", None)
    if pin_locked_until and pin_locked_until > now_utc:
        remaining_seconds = (pin_locked_until - now_utc).total_seconds()
        remaining_hours = max(1, math.ceil(remaining_seconds / 3600))
        remaining_mins = max(1, math.ceil(remaining_seconds / 60))
        time_msg = f"{remaining_hours} hora(s)" if remaining_hours > 1 else f"{remaining_mins} minuto(s)"
        raise HTTPException(
            status_code=403,
            detail=f"Seguridad Activada: Las transacciones y retiros están bloqueados temporalmente por registrar 3 intentos fallidos con tu Segunda Clave. Podrás intentar nuevamente en {time_msg}."
        )

    if pin_locked_until and pin_locked_until <= now_utc:
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()

    if not current_user.transaction_pin:
        raise HTTPException(status_code=400, detail="Debes configurar tu Segunda Clave (Clave de Transacciones / PIN) en la sección de Seguridad primero.")
        
    if not data.pin or not data.pin.strip():
        raise HTTPException(status_code=400, detail="Debes ingresar tu Segunda Clave (Clave de Transacciones) para autorizar la transferencia.")

    if not pwd_context.verify(data.pin.strip(), current_user.transaction_pin):
        failed_count = (getattr(current_user, "pin_failed_attempts", 0) or 0) + 1
        current_user.pin_failed_attempts = failed_count
        if failed_count >= 3:
            current_user.pin_locked_until = now_utc + timedelta(hours=24)
            db.commit()
            raise HTTPException(
                status_code=403,
                detail="Has superado el límite de 3 intentos fallidos con tu Segunda Clave. Por seguridad, los retiros y transferencias han sido bloqueados por 24 horas."
            )
        else:
            attempts_left = 3 - failed_count
            db.commit()
            raise HTTPException(
                status_code=401,
                detail=f"Segunda Clave incorrecta. Te queda(n) {attempts_left} intento(s) antes del bloqueo de seguridad por 24 horas."
            )

    if getattr(current_user, "pin_failed_attempts", 0):
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()

    if data.amount <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a cero.")

    req_amount = round(data.amount, 2)

    if req_amount < P2P_TRANSFER_MINIMUM_USD:
        raise HTTPException(
            status_code=400,
            detail=f"El monto mínimo para transferir entre usuarios de la plataforma es de ${P2P_TRANSFER_MINIMUM_USD:.2f} USD ($13.500 COP)."
        )

    if req_amount > P2P_DAILY_MAX_USD:
        raise HTTPException(
            status_code=400,
            detail=f"El límite máximo por transacción y diario entre usuarios es de ${P2P_DAILY_MAX_USD:.2f} USD ($2.700.000 COP)."
        )

    # Validar tope acumulado diario (últimas 24 horas)
    since_24h = now_utc - timedelta(hours=24)
    transferred_last_24h = float(
        db.query(func.sum(WalletTransfer.amount)).filter(
            WalletTransfer.sender_id == current_user.id,
            WalletTransfer.transfer_type == "p2p",
            WalletTransfer.status == "completed",
            WalletTransfer.created_at >= since_24h
        ).scalar() or 0.0
    )
    remaining_daily_usd = round(max(0.0, P2P_DAILY_MAX_USD - transferred_last_24h), 2)
    if round(transferred_last_24h + req_amount, 2) > P2P_DAILY_MAX_USD:
        remaining_cop = int(round(remaining_daily_usd * COP_EXCHANGE_RATE))
        raise HTTPException(
            status_code=400,
            detail=(
                f"Superas el límite máximo diario de transferencias entre usuarios ($600.00 USD / $2.700.000 COP). "
                f"Hoy ya has transferido ${transferred_last_24h:.2f} USD. "
                f"Tu cupo disponible por hoy es de ${remaining_daily_usd:.2f} USD (${remaining_cop:,} COP)."
            )
        )
        
    target_user = _find_target_user_by_identifier(db, data.recipient_identifier)
        
    if not target_user:
        raise HTTPException(status_code=404, detail="Usuario destinatario no encontrado.")
        
    if target_user.id == current_user.id:
        raise HTTPException(status_code=400, detail="No puedes transferir saldo a ti mismo.")
        
    sender_verified = round(current_user.verified_balance or 0.0, 4)
    sender_available = round(current_user.available_balance or 0.0, 4)
    total_transferable = round(sender_verified + sender_available, 2)

    system_fee_usd = _calculate_system_usage_fee_usd(req_amount)
    total_to_deduct = round(data.amount + system_fee_usd, 4)
    total_required_rounded = round(req_amount + system_fee_usd, 2)

    if total_transferable < total_required_rounded:
        if system_fee_usd > 0:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Saldo insuficiente para cubrir el monto a transferir (${req_amount:.2f} USD) "
                    f"más la tarifa de uso del sistema (+${system_fee_usd:.2f} USD). "
                    f"Total requerido: ${total_required_rounded:.2f} USD | Disponible: ${total_transferable:.2f} USD."
                )
            )
        raise HTTPException(
            status_code=400,
            detail=f"Saldo insuficiente para transferir. Tienes ${total_transferable:.2f} USD disponible."
        )
        
    # Deduct total_to_deduct (monto + tarifa de uso del sistema) from Banco (verified_balance) first, then available_balance if needed
    if round(sender_verified, 2) >= total_required_rounded:
        actual_deduct = min(total_to_deduct, sender_verified)
        current_user.verified_balance = max(0.0, round(sender_verified - actual_deduct, 4))
    else:
        remainder = round(total_to_deduct - sender_verified, 4)
        current_user.verified_balance = 0.0
        current_user.available_balance = max(0.0, round(sender_available - remainder, 4))

    # Credit recipient's Banco (verified_balance) with the exact amount sent (recipient receives 100%)
    target_user.verified_balance = round((target_user.verified_balance or 0.0) + data.amount, 4)
    
    # Record transfer
    transfer_record = WalletTransfer(
        sender_id=current_user.id,
        recipient_id=target_user.id,
        amount=round(data.amount, 2),
        status="completed",
        transfer_type="p2p"
    )
    db.add(transfer_record)
    db.commit()
    db.refresh(transfer_record)
    
    fee_text = f" (Tarifa de uso del sistema: +${system_fee_usd:.2f} USD)" if system_fee_usd > 0 else ""
    return {
        "success": True, 
        "message": f"Transferencia de ${data.amount:.2f} USD a @{target_user.username} completada con éxito{fee_text}.",
        "new_balance": current_user.verified_balance,
        "system_fee_usd": system_fee_usd,
        "total_deducted_usd": total_required_rounded
    }


@router.get("/transfers/history")
def get_transfer_history(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from backend.database.models.wallet_transfer import WalletTransfer
    
    transfers = db.query(WalletTransfer, User.username).outerjoin(
        User, (User.id == WalletTransfer.recipient_id) | (User.id == WalletTransfer.sender_id)
    ).filter(
        (WalletTransfer.sender_id == current_user.id) | (WalletTransfer.recipient_id == current_user.id)
    ).order_by(WalletTransfer.created_at.desc()).limit(100).all()
    
    # We need to properly map the username of the counterparty
    results = []
    for tx, counterparty_username in transfers: # This query might not map perfectly, doing it safely:
        pass
        
    # Safe query:
    all_txs = db.query(WalletTransfer).filter(
        (WalletTransfer.sender_id == current_user.id) | (WalletTransfer.recipient_id == current_user.id)
    ).order_by(WalletTransfer.created_at.desc()).limit(100).all()
    
    for tx in all_txs:
        is_sender = tx.sender_id == current_user.id
        counterparty_id = tx.recipient_id if is_sender else tx.sender_id
        counterparty = db.query(User).filter(User.id == counterparty_id).first()
        
        results.append({
            "id": tx.id,
            "type": "transfer_sent" if is_sender else "transfer_received",
            "amount": tx.amount,
            "date": tx.created_at.isoformat(),
            "counterparty": counterparty.username if counterparty else "Unknown",
            "status": tx.status
        })
        
    return results


class POSRequestCreate(BaseModel):
    customer_identifier: str
    amount: float


class POSApproveRequest(BaseModel):
    pin: str


pos_oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


def get_pos_merchant_user_id(token: str = Depends(pos_oauth2_scheme), db: Session = Depends(get_db)) -> int:
    from backend.utils.auth import SECRET_KEY, ALGORITHM
    from backend.database.models.merchant import Merchant
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        from fastapi import HTTPException
        raise HTTPException(status_code=401, detail="Invalid token")
        
    role = payload.get("role")
    if role == "merchant":
        merchant_id = payload.get("merchant_id")
        merchant = db.query(Merchant).filter(Merchant.id == merchant_id).first()
        from fastapi import HTTPException
        if not merchant or not merchant.user_id:
            raise HTTPException(status_code=401, detail="Merchant not found or not linked to user")
        return merchant.user_id
        
    user_id = payload.get("user_id")
    if user_id:
        return user_id
        
    from fastapi import HTTPException
    raise HTTPException(status_code=401, detail="Invalid token payload")


@router.post("/pos/request")
def create_pos_request(
    data: POSRequestCreate,
    db: Session = Depends(get_db),
    merchant_user_id: int = Depends(get_pos_merchant_user_id)
):
    from fastapi import HTTPException
    from backend.database.models.payment_request import PaymentRequest
    
    # Must be a merchant/driver (Implicitly verified by auth dependency or by the fact they have access)
        
    if data.amount <= 0:
        raise HTTPException(status_code=400, detail="Monto inválido.")
        
    target_user = None
    if data.customer_identifier.isdigit():
        target_user = db.query(User).filter(User.id == int(data.customer_identifier)).first()
    if not target_user:
        target_user = db.query(User).filter(User.username == data.customer_identifier).first()
        
    if not target_user:
        raise HTTPException(status_code=404, detail="Cliente no encontrado.")
        
    req = PaymentRequest(
        merchant_id=merchant_user_id,
        customer_id=target_user.id,
        amount=data.amount,
        status="pending"
    )
    db.add(req)
    db.commit()
    db.refresh(req)
    
    return {"success": True, "request_id": req.id}


@router.get("/pos/status/{req_id}")
def check_pos_status(req_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from fastapi import HTTPException
    from backend.database.models.payment_request import PaymentRequest
    
    req = db.query(PaymentRequest).filter(PaymentRequest.id == req_id, PaymentRequest.merchant_id == current_user.id).first()
    if not req:
        raise HTTPException(status_code=404, detail="Solicitud no encontrada.")
        
    return {"status": req.status}


@router.get("/pos/pending")
def get_pending_pos_requests(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    from backend.database.models.payment_request import PaymentRequest
    reqs = db.query(PaymentRequest).filter(PaymentRequest.customer_id == current_user.id, PaymentRequest.status == "pending").all()
    
    results = []
    for r in reqs:
        merchant = db.query(User).filter(User.id == r.merchant_id).first()
        results.append({
            "id": r.id,
            "merchant_name": merchant.name or merchant.username,
            "amount": r.amount,
            "date": r.created_at.isoformat()
        })
    return results


@router.post("/pos/approve/{req_id}")
def approve_pos_request(
    req_id: int,
    data: POSApproveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from fastapi import HTTPException
    from backend.routers.auth import pwd_context
    from backend.database.models.payment_request import PaymentRequest
    from backend.database.models.wallet_transfer import WalletTransfer
    from backend.database.models.merchant import Merchant
    
    req = db.query(PaymentRequest).filter(PaymentRequest.id == req_id, PaymentRequest.customer_id == current_user.id).first()
    if not req or req.status != "pending":
        raise HTTPException(status_code=404, detail="Solicitud no válida o ya procesada.")
        
    import math
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    now_utc = datetime.utcnow()
    pin_locked_until = getattr(current_user, "pin_locked_until", None)
    if pin_locked_until and pin_locked_until > now_utc:
        remaining_hours = max(1, math.ceil((pin_locked_until - now_utc).total_seconds() / 3600))
        raise HTTPException(status_code=403, detail=f"Seguridad Activada: Transacciones bloqueadas por 3 intentos fallidos. Intenta en {remaining_hours} hora(s).")
    if pin_locked_until and pin_locked_until <= now_utc:
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()

    if not current_user.transaction_pin:
        raise HTTPException(status_code=400, detail="Debes configurar tu Clave de Transacciones (PIN) en Seguridad primero.")
        
    if not data.pin or not pwd_context.verify(data.pin.strip(), current_user.transaction_pin):
        failed_count = (getattr(current_user, "pin_failed_attempts", 0) or 0) + 1
        current_user.pin_failed_attempts = failed_count
        if failed_count >= 3:
            current_user.pin_locked_until = now_utc + timedelta(hours=24)
            db.commit()
            raise HTTPException(status_code=403, detail="Has superado el límite de 3 intentos fallidos con tu Segunda Clave. Bloqueo por 24 horas activado.")
        db.commit()
        raise HTTPException(status_code=401, detail=f"Clave de transacciones incorrecta. Te queda(n) {3 - failed_count} intento(s).")

    if getattr(current_user, "pin_failed_attempts", 0):
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()
        
    if (current_user.available_balance or 0.0) < req.amount:
        raise HTTPException(status_code=400, detail="Saldo insuficiente.")
        
    merchant_user = db.query(User).filter(User.id == req.merchant_id).first()
    merchant_profile = db.query(Merchant).filter(Merchant.user_id == req.merchant_id).first()
    
    commission_margin = getattr(merchant_profile, 'commission_margin', 20.0) if merchant_profile else 20.0
    tei_commission = req.amount * (commission_margin / 100.0)
    net_amount = req.amount - tei_commission
    
    # Update balances
    current_user.available_balance -= req.amount
    if not merchant_user.available_balance: merchant_user.available_balance = 0.0
    merchant_user.available_balance += net_amount
    
    req.status = "approved"
    
    # Record transfer in history
    transfer_record = WalletTransfer(
        sender_id=current_user.id,
        recipient_id=merchant_user.id,
        amount=req.amount,
        status="completed",
        transfer_type="pos_payment"
    )
    db.add(transfer_record)
    db.commit()
    
    return {"success": True, "message": "Pago exitoso"}


@router.post("/pos/reject/{req_id}")
def reject_pos_request(
    req_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from fastapi import HTTPException
    from backend.database.models.payment_request import PaymentRequest
    
    req = db.query(PaymentRequest).filter(PaymentRequest.id == req_id, PaymentRequest.customer_id == current_user.id).first()
    if not req or req.status != "pending":
        raise HTTPException(status_code=404, detail="Solicitud no válida o ya procesada.")
        
    req.status = "rejected"
    db.commit()
    return {"success": True, "message": "Solicitud rechazada"}
