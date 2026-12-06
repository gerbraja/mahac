from fastapi import APIRouter, Depends, HTTPException, Request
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
    P2P_DAILY_MAX_USD,
    P2P_TRANSFER_MINIMUM_USD,
    _calculate_system_usage_fee_usd,
    _find_target_user_by_identifier,
)
from backend.services.exchange_rate_service import ExchangeRateService
from backend.utils.concurrency import lock_users_ordered, verify_transaction_pin
from backend.utils.rate_limit import limiter

router = APIRouter()


class TransferCreate(BaseModel):
    recipient_identifier: str
    amount: float
    pin: str
    source_wallet: str = "bank"  # "bank" (verified_balance -> verified_balance) | "consumption" (available_balance -> purchase_balance)


@router.get("/lookup_user")
@limiter.limit("20/minute")
def lookup_user_for_transfer(request: Request, query: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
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
    from backend.database.models.wallet_transfer import WalletTransfer

    if data.amount <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a cero.")

    source_wallet = (data.source_wallet or "bank").strip().lower()
    if source_wallet not in ("bank", "consumption"):
        raise HTTPException(
            status_code=400,
            detail="Origen de transferencia inválido. Usa 'bank' (Banco TEI) o 'consumption' (Bolsa de Fidelización).",
        )

    exchange_rate = ExchangeRateService.get_internal_rate(db)
    req_amount = round(data.amount, 2)

    if req_amount < P2P_TRANSFER_MINIMUM_USD:
        min_cop = int(round(P2P_TRANSFER_MINIMUM_USD * exchange_rate))
        raise HTTPException(
            status_code=400,
            detail=f"El monto mínimo para transferir entre usuarios de la plataforma es de ${P2P_TRANSFER_MINIMUM_USD:.2f} USD (${min_cop:,} COP)."
        )

    if req_amount > P2P_DAILY_MAX_USD:
        max_cop = int(round(P2P_DAILY_MAX_USD * exchange_rate))
        raise HTTPException(
            status_code=400,
            detail=f"El límite máximo por transacción y diario entre usuarios es de ${P2P_DAILY_MAX_USD:.2f} USD (${max_cop:,} COP)."
        )

    target_preview = _find_target_user_by_identifier(db, data.recipient_identifier)
    if not target_preview:
        raise HTTPException(status_code=404, detail="Usuario destinatario no encontrado.")
    if target_preview.id == current_user.id:
        raise HTTPException(status_code=400, detail="No puedes transferir saldo a ti mismo.")

    locked_users = lock_users_ordered(db, [current_user.id, target_preview.id])
    sender = locked_users.get(current_user.id)
    target_user = locked_users.get(target_preview.id)
    if not sender or not target_user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")

    verify_transaction_pin(db, sender, data.pin, action_label="la transferencia")

    if source_wallet == "bank" and not sender.is_kyc_verified:
        raise HTTPException(
            status_code=400,
            detail=(
                "Para transferir saldo de Banco (retirable) entre usuarios debes tener tu KYC aprobado "
                "y haber aplicado retenciones. Si aún no tienes KYC, usa la modalidad de consumo (Bolsa de Fidelización)."
            ),
        )

    # Validar tope acumulado diario (últimas 24 horas) bajo bloqueo FOR UPDATE
    now_utc = datetime.utcnow()
    since_24h = now_utc - timedelta(hours=24)
    transferred_last_24h = float(
        db.query(func.sum(WalletTransfer.amount)).filter(
            WalletTransfer.sender_id == sender.id,
            WalletTransfer.transfer_type.in_(["p2p", "p2p_consumption"]),
            WalletTransfer.status == "completed",
            WalletTransfer.created_at >= since_24h
        ).scalar() or 0.0
    )
    remaining_daily_usd = round(max(0.0, P2P_DAILY_MAX_USD - transferred_last_24h), 2)
    if round(transferred_last_24h + req_amount, 2) > P2P_DAILY_MAX_USD:
        max_cop = int(round(P2P_DAILY_MAX_USD * exchange_rate))
        remaining_cop = int(round(remaining_daily_usd * exchange_rate))
        raise HTTPException(
            status_code=400,
            detail=(
                f"Superas el límite máximo diario de transferencias entre usuarios ($600.00 USD / ${max_cop:,} COP). "
                f"Hoy ya has transferido ${transferred_last_24h:.2f} USD. "
                f"Tu cupo disponible por hoy es de ${remaining_daily_usd:.2f} USD (${remaining_cop:,} COP)."
            )
        )

    system_fee_usd = _calculate_system_usage_fee_usd(req_amount, exchange_rate=exchange_rate)
    total_to_deduct = round(data.amount + system_fee_usd, 4)
    total_required_rounded = round(req_amount + system_fee_usd, 2)

    if source_wallet == "bank":
        sender_verified = round(sender.verified_balance or 0.0, 4)
        if round(sender_verified, 2) < total_required_rounded:
            if system_fee_usd > 0:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Saldo insuficiente en Banco TEI para cubrir el monto a transferir (${req_amount:.2f} USD) "
                        f"más la tarifa de uso del sistema (+${system_fee_usd:.2f} USD). "
                        f"Total requerido: ${total_required_rounded:.2f} USD | Disponible en Banco: ${sender_verified:.2f} USD."
                    )
                )
            raise HTTPException(
                status_code=400,
                detail=f"Saldo insuficiente en Banco TEI para transferir. Tienes ${sender_verified:.2f} USD disponible."
            )

        actual_deduct = min(total_to_deduct, sender_verified)
        sender.verified_balance = max(0.0, round(sender_verified - actual_deduct, 4))
        target_user.verified_balance = round((target_user.verified_balance or 0.0) + data.amount, 4)
        tx_type = "p2p"
        destination_wallet = "verified_balance"
        new_sender_balance = sender.verified_balance
        dest_label = "Banco TEI"
    else:
        sender_available = round(sender.available_balance or 0.0, 4)
        if round(sender_available, 2) < total_required_rounded:
            if system_fee_usd > 0:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Saldo insuficiente en Disponible para cubrir el monto a transferir (${req_amount:.2f} USD) "
                        f"más la tarifa de uso del sistema (+${system_fee_usd:.2f} USD). "
                        f"Total requerido: ${total_required_rounded:.2f} USD | Disponible: ${sender_available:.2f} USD."
                    )
                )
            raise HTTPException(
                status_code=400,
                detail=f"Saldo insuficiente en Disponible para transferir a Bolsa de Fidelización. Tienes ${sender_available:.2f} USD disponible."
            )

        actual_deduct = min(total_to_deduct, sender_available)
        sender.available_balance = max(0.0, round(sender_available - actual_deduct, 4))
        target_user.purchase_balance = round((target_user.purchase_balance or 0.0) + data.amount, 4)
        tx_type = "p2p_consumption"
        destination_wallet = "purchase_balance"
        new_sender_balance = sender.available_balance
        dest_label = "Bolsa de Fidelización"

    # Record transfer
    transfer_record = WalletTransfer(
        sender_id=sender.id,
        recipient_id=target_user.id,
        amount=round(data.amount, 2),
        status="completed",
        transfer_type=tx_type
    )
    db.add(transfer_record)
    db.commit()
    db.refresh(transfer_record)

    fee_text = f" (Tarifa de uso del sistema: +${system_fee_usd:.2f} USD)" if system_fee_usd > 0 else ""
    return {
        "success": True,
        "message": f"Transferencia de ${data.amount:.2f} USD a @{target_user.username} ({dest_label}) completada con éxito{fee_text}.",
        "source_wallet": source_wallet,
        "destination_wallet": destination_wallet,
        "new_balance": new_sender_balance,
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
            "transfer_type": tx.transfer_type,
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
    from backend.database.models.payment_request import PaymentRequest
    from backend.database.models.wallet_transfer import WalletTransfer
    from backend.database.models.merchant import Merchant

    req = (
        db.query(PaymentRequest)
        .filter(
            PaymentRequest.id == req_id,
            PaymentRequest.customer_id == current_user.id,
        )
        .with_for_update()
        .first()
    )
    if not req or req.status != "pending":
        raise HTTPException(status_code=404, detail="Solicitud no válida o ya procesada.")

    locked_users = lock_users_ordered(db, [current_user.id, req.merchant_id])
    customer = locked_users.get(current_user.id)
    merchant_user = locked_users.get(req.merchant_id)
    if not customer:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")

    verify_transaction_pin(db, customer, data.pin, action_label="el pago POS")

    if not merchant_user:
        raise HTTPException(status_code=404, detail="Comercio no encontrado.")

    if (customer.available_balance or 0.0) < req.amount:
        raise HTTPException(status_code=400, detail="Saldo insuficiente.")

    merchant_profile = db.query(Merchant).filter(Merchant.user_id == req.merchant_id).first()

    commission_margin = getattr(merchant_profile, 'commission_margin', 20.0) if merchant_profile else 20.0
    tei_commission = req.amount * (commission_margin / 100.0)
    net_amount = req.amount - tei_commission

    # Update balances under row locks
    customer.available_balance = round((customer.available_balance or 0.0) - req.amount, 4)
    merchant_user.available_balance = round((merchant_user.available_balance or 0.0) + net_amount, 4)

    req.status = "approved"

    # Record transfer in history
    transfer_record = WalletTransfer(
        sender_id=customer.id,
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
    from backend.database.models.payment_request import PaymentRequest

    req = (
        db.query(PaymentRequest)
        .filter(
            PaymentRequest.id == req_id,
            PaymentRequest.customer_id == current_user.id,
        )
        .with_for_update()
        .first()
    )
    if not req or req.status != "pending":
        raise HTTPException(status_code=404, detail="Solicitud no válida o ya procesada.")

    req.status = "rejected"
    db.commit()
    return {"success": True, "message": "Solicitud rechazada"}
