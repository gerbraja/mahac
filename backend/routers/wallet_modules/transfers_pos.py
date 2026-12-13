from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.security import OAuth2PasswordBearer
from jose import jwt, JWTError
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional
from pydantic import BaseModel
from backend.database.connection import get_db
from backend.utils.auth import get_current_user
from backend.utils.pagination import (
    apply_pagination_headers,
    build_paginated_payload,
    resolve_pagination,
)
from backend.database.models.user import User
from backend.routers.wallet_modules.common import (
    P2P_DAILY_MAX_USD,
    P2P_TRANSFER_MINIMUM_USD,
    _calculate_system_usage_fee_usd,
    _find_target_user_by_identifier,
)
from backend.services.exchange_rate_service import ExchangeRateService
from backend.services.wallet_ledger_service import LedgerLeg, WalletLedgerService
from backend.utils.concurrency import lock_users_ordered, verify_transaction_pin
from backend.utils.money import ZERO, to_cents, to_decimal
from backend.utils.rate_limit import limiter
from backend.utils.timezone import utc_now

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
    now_utc = utc_now()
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

    system_fee_dec = to_decimal(_calculate_system_usage_fee_usd(req_amount, exchange_rate=exchange_rate))
    system_fee_usd = float(system_fee_dec)
    credit_dec = to_decimal(data.amount)
    total_to_deduct_dec = to_decimal(credit_dec + system_fee_dec)
    total_required_rounded = float(to_cents(to_cents(req_amount) + system_fee_dec))

    if source_wallet == "bank":
        sender_bal_dec = to_decimal(sender.verified_balance or 0)
        sender_verified = float(sender_bal_dec)
        if to_cents(sender_bal_dec) < to_cents(total_required_rounded):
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
        sender_acct = "user_verified"
        target_acct = "user_verified"
        tx_type = "p2p"
        event_type = "p2p_transfer"
        destination_wallet = "verified_balance"
        dest_label = "Banco TEI"
    else:
        sender_bal_dec = to_decimal(sender.available_balance or 0)
        sender_available = float(sender_bal_dec)
        if to_cents(sender_bal_dec) < to_cents(total_required_rounded):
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
        sender_acct = "user_available"
        target_acct = "user_purchase"
        tx_type = "p2p_consumption"
        event_type = "p2p_consumption"
        destination_wallet = "purchase_balance"
        dest_label = "Bolsa de Fidelización"

    actual_deduct_dec = min(total_to_deduct_dec, sender_bal_dec)
    if actual_deduct_dec >= credit_dec:
        effective_credit_dec = credit_dec
        effective_fee_dec = to_decimal(actual_deduct_dec - credit_dec)
    else:
        effective_credit_dec = actual_deduct_dec
        effective_fee_dec = ZERO

    # Record transfer first to get its ID for ledger traceability
    transfer_record = WalletTransfer(
        sender_id=sender.id,
        recipient_id=target_user.id,
        amount=float(to_cents(data.amount)),
        status="completed",
        transfer_type=tx_type
    )
    db.add(transfer_record)
    db.flush()

    legs = [
        LedgerLeg(
            account_code=sender_acct,
            signed_amount=-actual_deduct_dec,
            user=sender,
            description=f"Transferencia P2P #{transfer_record.id} a @{target_user.username}",
        ),
        LedgerLeg(
            account_code=target_acct,
            signed_amount=effective_credit_dec,
            user=target_user,
            description=f"Recepción P2P #{transfer_record.id} desde @{sender.username}",
        ),
    ]
    if effective_fee_dec > ZERO:
        legs.append(
            LedgerLeg(
                account_code="system_fees",
                signed_amount=effective_fee_dec,
                description=f"Tarifa uso sistema transferencia #{transfer_record.id}",
            )
        )

    WalletLedgerService.post_journal(
        db,
        event_type=event_type,
        legs=legs,
        reference_type="wallet_transfer",
        reference_id=str(transfer_record.id),
        idempotency_key=f"wallet_transfer:{transfer_record.id}",
        description=f"Transferencia {tx_type} @{sender.username} -> @{target_user.username}",
        actor_user_id=sender.id,
    )

    new_sender_balance = sender.verified_balance if source_wallet == "bank" else sender.available_balance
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
def get_transfer_history(
    response: Response,
    limit: Optional[int] = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    paginated: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from backend.database.models.wallet_transfer import WalletTransfer

    eff_limit, eff_offset = resolve_pagination(
        limit, offset, paginated, legacy_default_limit=100
    )

    base_query = db.query(WalletTransfer).filter(
        (WalletTransfer.sender_id == current_user.id)
        | (WalletTransfer.recipient_id == current_user.id)
    )
    total = base_query.with_entities(func.count(WalletTransfer.id)).scalar() or 0

    data_query = base_query.order_by(
        WalletTransfer.created_at.desc(), WalletTransfer.id.desc()
    )
    if eff_offset > 0:
        data_query = data_query.offset(eff_offset)
    if eff_limit is not None:
        data_query = data_query.limit(eff_limit)

    all_txs = data_query.all()

    counterparty_ids = {
        tx.recipient_id if tx.sender_id == current_user.id else tx.sender_id
        for tx in all_txs
    }
    counterparty_ids.discard(None)
    username_map = {}
    if counterparty_ids:
        rows = (
            db.query(User.id, User.username)
            .filter(User.id.in_(counterparty_ids))
            .all()
        )
        username_map = {uid: uname for uid, uname in rows}

    results = []
    for tx in all_txs:
        is_sender = tx.sender_id == current_user.id
        counterparty_id = tx.recipient_id if is_sender else tx.sender_id
        results.append({
            "id": tx.id,
            "type": "transfer_sent" if is_sender else "transfer_received",
            "transfer_type": tx.transfer_type,
            "amount": float(tx.amount or 0),
            "date": tx.created_at.isoformat() if tx.created_at else None,
            "counterparty": username_map.get(counterparty_id) or "Unknown",
            "status": tx.status,
        })

    apply_pagination_headers(
        response,
        total=total,
        limit=eff_limit,
        offset=eff_offset,
        count_returned=len(results),
    )
    if paginated:
        return build_paginated_payload(
            results,
            total=total,
            limit=eff_limit,
            offset=eff_offset,
        )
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

    gross_dec = to_decimal(req.amount)
    if to_decimal(customer.available_balance or 0) < gross_dec:
        raise HTTPException(status_code=400, detail="Saldo insuficiente.")

    merchant_profile = db.query(Merchant).filter(Merchant.user_id == req.merchant_id).first()

    commission_margin = getattr(merchant_profile, 'commission_margin', 20.0) if merchant_profile else 20.0
    tei_commission_dec = to_decimal(gross_dec * to_decimal(commission_margin) / Decimal("100"))
    net_amount_dec = to_decimal(gross_dec - tei_commission_dec)

    legs = [
        LedgerLeg(
            account_code="user_available",
            signed_amount=-gross_dec,
            user=customer,
            description=f"Pago POS #{req.id} a comercio",
        )
    ]
    if net_amount_dec > ZERO:
        legs.append(
            LedgerLeg(
                account_code="user_available",
                signed_amount=net_amount_dec,
                user=merchant_user,
                description=f"Ingreso neto POS #{req.id}",
            )
        )
    if tei_commission_dec > ZERO:
        legs.append(
            LedgerLeg(
                account_code="system_fees",
                signed_amount=tei_commission_dec,
                description=f"Comisión TEI por pago POS #{req.id}",
            )
        )

    WalletLedgerService.post_journal(
        db,
        event_type="pos_payment",
        legs=legs,
        reference_type="payment_request",
        reference_id=str(req.id),
        idempotency_key=f"pos_approve:{req.id}",
        description=f"Aprobación pago POS #{req.id}",
        actor_user_id=customer.id,
    )

    req.status = "approved"

    # Record transfer in history
    transfer_record = WalletTransfer(
        sender_id=customer.id,
        recipient_id=merchant_user.id,
        amount=float(gross_dec),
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
