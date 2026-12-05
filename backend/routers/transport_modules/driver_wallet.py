from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session
from typing import Optional
from datetime import datetime, timedelta
from pydantic import BaseModel
import math
import os
import hashlib
from urllib.parse import urlencode
from backend.database.connection import get_db
from backend.database.models.user import User
from backend.database.models.transport import Vehicle, Trip, TripStatus, VehicleStatus, DriverCredit
from backend.database.models.payment_transaction import PaymentTransaction
from backend.utils.auth import get_current_user_object as get_current_user
from backend.routers.transport_modules.common import logger
from backend.services.exchange_rate_service import ExchangeRateService

router = APIRouter()


@router.get("/driver-wallet")
def get_driver_wallet_info(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Returns current driver wallet balance (in USD and COP), active credit line, and recent movements """
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    
    # 1. Escala de Confianza (+ $4.500 COP por ciclo pagado a tiempo, tope $77.000 COP)
    paid_credits_count = db.query(DriverCredit).filter(
        DriverCredit.driver_id == current_user.id,
        DriverCredit.status == "paid"
    ).count()
    bonus_cupo_cop = paid_credits_count * 4500.0
    cupo_confianza_cop = min(77000.0, 38000.0 + bonus_cupo_cop)

    # Línea de Crédito Respaldada por Caja Fuerte (70%) o Escala de Confianza
    caja_balance_usd = current_user.bank_balance or 0.0
    caja_balance_cop = round(caja_balance_usd * EXCHANGE_RATE)
    caja_70_cop = round(caja_balance_cop * 0.70)
    
    banco_balance_usd = current_user.verified_balance or 0.0
    banco_balance_cop = round(banco_balance_usd * EXCHANGE_RATE)

    available_usd = current_user.available_balance or 0.0
    available_cop = round(available_usd * EXCHANGE_RATE)
    total_earnings_usd = current_user.total_earnings or 0.0
    total_earnings_cop = round(total_earnings_usd * EXCHANGE_RATE)
    dias_antiguedad = (datetime.utcnow() - current_user.created_at).days
    
    # Límite máximo de cupo operativo = mayor entre confianza y 70% Caja Fuerte (Tope seguro: $77.000 COP)
    limite_credito_cop = min(77000.0, max(cupo_confianza_cop, caja_70_cop))
    limite_credito_usd = round(limite_credito_cop / EXCHANGE_RATE, 2)

    # 2. Verificar Cupo Operativo Activo del Conductor
    active_credit = db.query(DriverCredit).filter(
        DriverCredit.driver_id == current_user.id,
        DriverCredit.status == "active"
    ).order_by(DriverCredit.created_at.desc()).first()

    active_credit_info = None
    credito_usado_cop = 0
    total_due_cop = 0.0
    admin_fee_cop = 450.0
    overdue_fee_cop = 0.0
    days_elapsed = 0
    if active_credit:
        now = datetime.utcnow()
        used_commission_cop = active_credit.used_commission_cop or 0.0
        remaining_balance_cop = max(0.0, active_credit.principal_cop - used_commission_cop)
        
        is_clock_running = active_credit.deadline_started_at is not None
        days_remaining = 3
        is_overdue = False
        period_status = "Cupo Disponible y Protegido (Sin plazo activo)"

        if is_clock_running:
            diff_sec = (now - active_credit.deadline_started_at).total_seconds()
            days_elapsed = max(1, math.ceil(diff_sec / 86400)) # Mínimo 1 día
            
            if days_elapsed <= 3:
                overdue_fee_cop = 0.0
                is_overdue = False
                period_status = "Plazo Oportuno Activo (Días 1-3)"
                days_remaining = 3 - days_elapsed
            else:
                overdue_fee_cop = 2000.0
                is_overdue = True
                period_status = "Normalización Operativa (Día 4+)"
                days_remaining = 0
        elif remaining_balance_cop <= 5000.0:
            active_credit.deadline_started_at = now
            db.commit()
            is_clock_running = True
            days_elapsed = 1
            days_remaining = 2
            period_status = "Plazo Oportuno Activo (Días 1-3)"
            
        total_due_cop = max(0.0, used_commission_cop + overdue_fee_cop)
        credito_usado_cop = used_commission_cop
        
        active_credit_info = {
            "id": active_credit.id,
            "credit_type": active_credit.credit_type,
            "principal_cop": active_credit.principal_cop,
            "used_commission_cop": used_commission_cop,
            "remaining_balance_cop": remaining_balance_cop,
            "is_clock_running": is_clock_running,
            "deadline_started_at": active_credit.deadline_started_at.strftime("%Y-%m-%d %H:%M") if active_credit.deadline_started_at else None,
            "days_elapsed": days_elapsed,
            "admin_fee_cop": admin_fee_cop,
            "overdue_fee_cop": overdue_fee_cop,
            "is_overdue": is_overdue,
            "period_status": period_status,
            "days_remaining": days_remaining,
            "total_due_cop": total_due_cop,
            "is_low_balance": remaining_balance_cop <= 5000.0,
            "created_at": active_credit.created_at.strftime("%Y-%m-%d %H:%M")
        }

    # Cupo disponible
    credito_disponible_cop = (active_credit.principal_cop - active_credit.used_commission_cop) if active_credit else limite_credito_cop

    # 3. Préstamo de Activación de Bienvenida ($38.000 COP)
    vehicle = db.query(Vehicle).filter(Vehicle.user_id == current_user.id).first()
    vehicle_approved = bool(vehicle and vehicle.status == VehicleStatus.APPROVED)
    activation_loan_used = bool(db.query(DriverCredit).filter(
        DriverCredit.driver_id == current_user.id,
        DriverCredit.credit_type == "activation"
    ).first())
    can_take_activation_loan = (not activation_loan_used) and vehicle_approved and (not bool(active_credit))

    # 4. Historial de movimientos recientes del conductor (últimos viajes finalizados o cancelados)
    recent_trips = db.query(Trip).filter(
        Trip.driver_id == current_user.id
    ).order_by(Trip.created_at.desc()).limit(20).all()
    
    movements = []
    for t in recent_trips:
        if t.status == TripStatus.COMPLETED:
            if t.payment_method == "tei_bank":
                net_earn = t.driver_earnings or ((t.final_price or 0.0) - (t.platform_fee or 0.0))
                movements.append({
                    "id": f"dig_{t.id}",
                    "type": "digital_fare",
                    "title": f"Pago Digital TEI - Ganancia Viaje #{t.id}",
                    "date": t.completed_at.strftime("%Y-%m-%d %H:%M") if t.completed_at else t.created_at.strftime("%Y-%m-%d %H:%M"),
                    "amount_cop": +net_earn,
                    "earnings_cop": net_earn,
                    "is_credit": True
                })
            else:
                movements.append({
                    "id": f"com_{t.id}",
                    "type": "commission",
                    "title": f"Comisión TEI (Efectivo) - Viaje #{t.id}",
                    "date": t.completed_at.strftime("%Y-%m-%d %H:%M") if t.completed_at else t.created_at.strftime("%Y-%m-%d %H:%M"),
                    "amount_cop": -(t.platform_fee or 0.0),
                    "earnings_cop": (t.final_price or 0.0) - (t.platform_fee or 0.0),
                    "is_credit": False
                })
        elif t.status == TripStatus.CANCELLED and t.payment_method != "tei_bank":
            movements.append({
                "id": f"ref_{t.id}",
                "type": "refund",
                "title": f"Devolución Comisión - Viaje Cancelado #{t.id}",
                "date": t.updated_at.strftime("%Y-%m-%d %H:%M") if t.updated_at else t.created_at.strftime("%Y-%m-%d %H:%M"),
                "amount_cop": +(t.platform_fee or 0.0),
                "is_credit": True
            })
            
    # Movimientos de recarga Wompi e Internas
    user_id = current_user.id
    all_recharges_tx = db.query(PaymentTransaction).filter(
        PaymentTransaction.provider.in_(["wompi", "internal_banco", "internal_credit"])
    ).order_by(PaymentTransaction.created_at.desc()).all()

    user_recharges = []
    for tx_item in all_recharges_tx:
        meta = tx_item.metadata_json or {}
        if isinstance(meta, dict) and meta.get("user_id") == user_id:
            user_recharges.append(tx_item)

    approved_recharges = [r for r in user_recharges if str(r.status).lower() == "approved"]
    has_activation_or_approved = (len(approved_recharges) > 0 or activation_loan_used)
    is_first_recharge = not has_activation_or_approved

    # Regla: Si tiene crédito activo, la recarga mínima debe cubrir la deuda total + 1 Dólar TEI ($4.500 COP)
    if active_credit:
        min_recharge_cop = total_due_cop + 4500.0
    else:
        min_recharge_cop = 38000.0 if is_first_recharge else 10000.0

    for r in user_recharges[:10]:
        if str(r.status).lower() == "approved":
            prov_label = "Banco TEI" if r.provider == "internal_banco" else ("Crédito/Adelanto" if r.provider == "internal_credit" else "Wompi")
            movements.append({
                "id": f"rec_{r.id}",
                "type": "recharge",
                "title": f"Recarga {prov_label} Aprobada",
                "date": r.created_at.strftime("%Y-%m-%d %H:%M") if r.created_at else "",
                "amount_cop": r.amount,
                "is_credit": True
            })

    # Movimientos de transferencia hacia Saldo Banco TEI
    to_bank_tx = db.query(PaymentTransaction).filter(
        PaymentTransaction.provider == "driver_to_banco"
    ).order_by(PaymentTransaction.created_at.desc()).all()
    user_to_bank = [
        tx_b for tx_b in to_bank_tx
        if tx_b.metadata_json and isinstance(tx_b.metadata_json, dict) and tx_b.metadata_json.get("user_id") == user_id
    ]
    for tb in user_to_bank[:10]:
        movements.append({
            "id": f"tbank_{tb.id}",
            "type": "transfer_to_bank",
            "title": "Transferencia a Saldo Banco TEI",
            "date": tb.created_at.strftime("%Y-%m-%d %H:%M") if tb.created_at else "",
            "amount_cop": -tb.amount,
            "is_credit": False
        })

    # Movimientos de créditos del conductor
    user_credits = db.query(DriverCredit).filter(DriverCredit.driver_id == current_user.id).order_by(DriverCredit.created_at.desc()).limit(10).all()
    for c in user_credits:
        c_title = "Préstamo de Activación ($38.000 COP)" if c.credit_type == "activation" else "Línea de Crédito Caja Fuerte"
        movements.append({
            "id": f"crd_{c.id}",
            "type": "credit_disbursement",
            "title": f"Desembolso: {c_title}",
            "date": c.created_at.strftime("%Y-%m-%d %H:%M") if c.created_at else "",
            "amount_cop": c.principal_cop,
            "is_credit": True
        })
        if c.status == "paid" and c.paid_at:
            movements.append({
                "id": f"crd_pay_{c.id}",
                "type": "credit_payment",
                "title": f"Pago Crédito ({c.paid_via or 'billetera'})",
                "date": c.paid_at.strftime("%Y-%m-%d %H:%M") if c.paid_at else "",
                "amount_cop": -(c.total_paid_cop or c.principal_cop),
                "is_credit": False
            })

    # Movimientos de retiros bancarios del conductor
    pending_withdrawals_count = 0
    try:
        from ..database.models.withdrawal import WithdrawalRequest
        user_withdrawals = db.query(WithdrawalRequest).filter(
            WithdrawalRequest.user_id == current_user.id,
            WithdrawalRequest.source_type == "driver_wallet"
        ).order_by(WithdrawalRequest.created_at.desc()).limit(10).all()
        
        for w in user_withdrawals:
            status_txt = "Pendiente" if w.status == "pending" else ("Pagado" if w.status in ["approved", "paid"] else "Rechazado")
            if w.status == "pending":
                pending_withdrawals_count += 1
            movements.append({
                "id": f"wd_{w.id}",
                "withdrawal_id": w.id,
                "type": "withdrawal",
                "title": f"Retiro a Banco ({status_txt})",
                "date": w.created_at.strftime("%Y-%m-%d %H:%M") if w.created_at else "",
                "amount_cop": -(round(w.amount * EXCHANGE_RATE)),
                "is_credit": False,
                "status": w.status,
                "can_cancel": (w.status == "pending")
            })
    except Exception as w_err:
        logger.warning(f"Error querying driver withdrawals: {w_err}")

    # Información de Seguridad y Cuenta Bancaria Verificada (KYC)
    from ..database.models.compliance_record import ComplianceRecord
    comp_record = db.query(ComplianceRecord).filter(ComplianceRecord.user_id == current_user.id).first()

    is_kyc_verified = bool(current_user.is_kyc_verified or (comp_record and comp_record.status == "approved"))
    has_transaction_pin = bool(current_user.transaction_pin)

    verified_bank_name = ""
    verified_account_type = "Ahorros"
    verified_account_number = ""
    verified_account_holder = current_user.name or ""
    verified_document_id = current_user.document_id or ""

    if comp_record:
        verified_bank_name = comp_record.bank_name or comp_record.input_bank_name or ""
        verified_account_type = comp_record.bank_account_type or comp_record.input_bank_account_type or "Ahorros"
        verified_account_number = comp_record.bank_account_number or comp_record.input_bank_account_number or ""
        if comp_record.input_full_name_cedula:
            verified_account_holder = comp_record.input_full_name_cedula
        if comp_record.input_document_id_rut:
            verified_document_id = comp_record.input_document_id_rut

    # Ordenar movimientos recientes
    return {
        "user_id": current_user.id,
        "available_balance_usd": available_usd,
        "available_balance_cop": available_cop,
        "banco_balance_usd": banco_balance_usd,
        "banco_balance_cop": banco_balance_cop,
        "caja_balance_usd": caja_balance_usd,
        "caja_balance_cop": caja_balance_cop,
        "cupo_base_cop": 38000.0,
        "cupo_max_cop": 77000.0,
        "paid_credits_count": paid_credits_count,
        "bonus_cupo_cop": bonus_cupo_cop,
        "credit_limit_usd": limite_credito_usd,
        "credit_limit_cop": limite_credito_cop,
        "credit_used_cop": credito_usado_cop,
        "credit_available_cop": credito_disponible_cop,
        "admin_fee_cop": 450.0,
        "overdue_fee_cop": 2000.0,
        "fee_structure_label": "Tarifa de Gestión: $450 COP fijos · Días 1 a 3 Plazo Oportuno · Día 4+ Cargo Normalización $2.000 COP",
        "radar_restricted": bool(active_credit and days_elapsed >= 4),
        "can_take_activation_loan": can_take_activation_loan,
        "activation_loan_used": activation_loan_used,
        "vehicle_approved": vehicle_approved,
        "active_credit": active_credit_info,
        "total_earnings_usd": total_earnings_usd,
        "total_earnings_cop": total_earnings_cop,
        "dias_antiguedad": dias_antiguedad,
        "is_first_recharge": is_first_recharge,
        "min_recharge_cop": min_recharge_cop,
        "is_kyc_verified": is_kyc_verified,
        "has_transaction_pin": has_transaction_pin,
        "is_pin_locked": bool(current_user.pin_locked_until and current_user.pin_locked_until > datetime.utcnow()),
        "pin_locked_hours": max(1, math.ceil((current_user.pin_locked_until - datetime.utcnow()).total_seconds() / 3600)) if (current_user.pin_locked_until and current_user.pin_locked_until > datetime.utcnow()) else 0,
        "pin_failed_attempts": current_user.pin_failed_attempts or 0,
        "verified_bank_name": verified_bank_name,
        "verified_account_type": verified_account_type,
        "verified_account_number": verified_account_number,
        "verified_account_holder": verified_account_holder,
        "verified_document_id": verified_document_id,
        "pending_withdrawals_count": pending_withdrawals_count,
        "movements": movements[:15]
    }


class RechargeRequest(BaseModel):
    amount_cop: float


class InternalRechargeRequest(BaseModel):
    amount_cop: float
    source: str  # Solo "banco"


class CreditRequest(BaseModel):
    credit_type: str  # "activation" o "vault_backed"
    amount_cop: float = 38000.0


class PayCreditRequest(BaseModel):
    payment_method: str = "wallet_balance"  # "wallet_balance" o "tei_bank"


@router.post("/driver-credit/request")
def request_driver_credit(
    payload: CreditRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Desembolsa un microcrédito al conductor:
    1. 'activation': Préstamo de Bienvenida ($38.000 COP) para conductores nuevos con vehículo aprobado.
    2. 'vault_backed': Adelanto respaldado por hasta el 70% de Caja Fuerte.
    
    Tasa: 0.09% diario (mínimo 1 día). ¡Los primeros 3 días Gratis!
    """
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()

    # Verificar si ya tiene crédito activo pendiente
    existing_active = db.query(DriverCredit).filter(
        DriverCredit.driver_id == current_user.id,
        DriverCredit.status == "active"
    ).with_for_update().first()
    if existing_active:
        raise HTTPException(
            status_code=400,
            detail=f"Ya tienes un crédito activo por ${existing_active.principal_cop:,.0f} COP pendiente de pago."
        )

    if payload.credit_type == "activation":
        vehicle = db.query(Vehicle).filter(Vehicle.user_id == current_user.id).first()
        if not vehicle or vehicle.status != VehicleStatus.APPROVED:
            raise HTTPException(
                status_code=400,
                detail="Tu vehículo y documentos deben estar APROBADOS por auditoría para recibir el Préstamo de Bienvenida."
            )
        already_used = db.query(DriverCredit).filter(
            DriverCredit.driver_id == current_user.id,
            DriverCredit.credit_type == "activation"
        ).first()
        if already_used:
            raise HTTPException(
                status_code=400,
                detail="Ya utilizaste el beneficio de Préstamo de Activación de Bienvenida."
            )
        amount_cop = 38000.0
        amount_usd = round(amount_cop / EXCHANGE_RATE, 4)

    elif payload.credit_type == "vault_backed":
        caja_cop = round((current_user.bank_balance or 0.0) * EXCHANGE_RATE)
        paid_credits_count = db.query(DriverCredit).filter(
            DriverCredit.driver_id == current_user.id,
            DriverCredit.status == "paid"
        ).count()
        bonus_cupo_cop = paid_credits_count * 4500.0
        cupo_confianza_cop = min(77000.0, 38000.0 + bonus_cupo_cop)
        caja_70_cop = round(caja_cop * 0.70)
        max_credit_cop = min(77000.0, max(cupo_confianza_cop, caja_70_cop))

        if max_credit_cop < 10000:
            raise HTTPException(
                status_code=400,
                detail=f"Tu cupo disponible es de ${max_credit_cop:,.0f} COP. El monto mínimo es $10.000 COP."
            )
        if payload.amount_cop > max_credit_cop or payload.amount_cop < 10000:
            raise HTTPException(
                status_code=400,
                detail=f"El monto debe estar entre $10.000 COP y tu cupo máximo disponible de ${max_credit_cop:,.0f} COP (Tope máximo de seguridad: $77.000 COP)."
            )
        amount_cop = float(payload.amount_cop)
        amount_usd = round(amount_cop / EXCHANGE_RATE, 4)

    else:
        raise HTTPException(status_code=400, detail="Tipo de crédito inválido. Usa 'activation' o 'vault_backed'.")

    ADMIN_FEE_COP = 450.0
    ADMIN_FEE_USD = round(ADMIN_FEE_COP / EXCHANGE_RATE, 4)

    # Cobro de la Tarifa Fija de Gestión ($450 COP) inmediatamente al activar:
    user_wallet_cop = round((current_user.available_balance or 0.0) * EXCHANGE_RATE)
    user_bank_cop = round((current_user.verified_balance or 0.0) * EXCHANGE_RATE)

    fee_debited_source = "cupo"
    if user_wallet_cop >= ADMIN_FEE_COP:
        current_user.available_balance = max(0.0, round((current_user.available_balance or 0.0) - ADMIN_FEE_USD, 4))
        fee_debited_source = "billetera"
    elif user_bank_cop >= ADMIN_FEE_COP:
        current_user.verified_balance = max(0.0, round((current_user.verified_balance or 0.0) - ADMIN_FEE_USD, 4))
        fee_debited_source = "banco"
    else:
        fee_debited_source = "cupo_directo"

    init_used_cop = ADMIN_FEE_COP if fee_debited_source == "cupo_directo" else 0.0

    credit = DriverCredit(
        driver_id=current_user.id,
        credit_type=payload.credit_type,
        principal_cop=amount_cop,
        principal_usd=amount_usd,
        admin_fee_cop=ADMIN_FEE_COP,
        overdue_fee_cop=0.0,
        interest_rate_daily=0.0,
        free_days=3,
        status="active",
        used_commission_cop=init_used_cop,
        deadline_started_at=None  # Inicia solo cuando el saldo de cupo queda en <= $5.000 COP
    )
    db.add(credit)

    # Registrar transacción interna para que el radar lo tome como cuenta activada
    tx = PaymentTransaction(
        amount=amount_cop,
        currency="COP",
        status="approved",
        provider="internal_credit",
        metadata_json={
            "user_id": current_user.id,
            "credit_type": payload.credit_type,
            "amount_usd": amount_usd,
            "admin_fee_cop": ADMIN_FEE_COP,
            "admin_fee_debited_from": fee_debited_source
        },
        order_id=None
    )
    db.add(tx)
    db.commit()
    db.refresh(credit)
    db.refresh(current_user)

    available_initial_cop = amount_cop - init_used_cop

    return {
        "message": f"¡Cupo de Respaldo de ${amount_cop:,.0f} COP activado exitosamente!",
        "credit_id": credit.id,
        "amount_cop": amount_cop,
        "amount_usd": amount_usd,
        "admin_fee_cop": ADMIN_FEE_COP,
        "admin_fee_deducted_from": fee_debited_source,
        "available_credit_cop": available_initial_cop,
        "fee_info": f"Tarifa de Gestión de $450 COP descontada ({fee_debited_source}). El plazo de 3 días se activará cuando tu saldo de cupo llegue a $5.000 COP o menos."
    }


@router.post("/driver-credit/pay")
def pay_driver_credit(
    payload: PayCreditRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Permite liquidar el cupo activo restaurándolo al 100%:
    1. 'wallet_balance': Saldo disponible en Billetera de viajes.
    2. 'tei_bank': Saldo disponible en Banco TEI.
    """
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    active_credit = db.query(DriverCredit).filter(
        DriverCredit.driver_id == current_user.id,
        DriverCredit.status == "active"
    ).with_for_update().first()
    if not active_credit:
        raise HTTPException(status_code=400, detail="No tienes ningún cupo activo pendiente de pago.")

    now = datetime.utcnow()
    used_commission_cop = active_credit.used_commission_cop or 0.0
    days_elapsed = 0
    overdue_fee_cop = 0.0

    if active_credit.deadline_started_at:
        diff_sec = (now - active_credit.deadline_started_at).total_seconds()
        days_elapsed = max(1, math.ceil(diff_sec / 86400))
        if days_elapsed >= 4:
            overdue_fee_cop = 2000.0

    # Total a pagar para reponer y restaurar el cupo
    total_due_cop = max(0.0, used_commission_cop + overdue_fee_cop)
    total_due_usd = round(total_due_cop / EXCHANGE_RATE, 4)

    if total_due_cop > 0:
        if payload.payment_method == "wallet_balance":
            current_bal_cop = round((current_user.available_balance or 0.0) * EXCHANGE_RATE)
            if current_bal_cop < total_due_cop:
                raise HTTPException(
                    status_code=400,
                    detail=f"Saldo insuficiente en Billetera (${current_bal_cop:,.0f} COP). Se requieren ${total_due_cop:,.0f} COP para restaurar tu cupo."
                )
            current_user.available_balance = round(current_user.available_balance - total_due_usd, 4)

        elif payload.payment_method == "tei_bank":
            banco_bal_cop = round((current_user.verified_balance or 0.0) * EXCHANGE_RATE)
            if banco_bal_cop < total_due_cop:
                raise HTTPException(
                    status_code=400,
                    detail=f"Saldo insuficiente en Banco TEI (${banco_bal_cop:,.0f} COP). Se requieren ${total_due_cop:,.0f} COP."
                )
            current_user.verified_balance = round(current_user.verified_balance - total_due_usd, 4)

        else:
            raise HTTPException(status_code=400, detail="Método de pago no soportado. Usa 'wallet_balance' o 'tei_bank'.")

    active_credit.status = "paid"
    active_credit.paid_at = now
    active_credit.days_elapsed = days_elapsed
    active_credit.overdue_fee_cop = overdue_fee_cop
    active_credit.interest_cop = overdue_fee_cop
    active_credit.total_paid_cop = total_due_cop
    active_credit.paid_via = payload.payment_method

    db.commit()
    db.refresh(current_user)

    paid_count = db.query(DriverCredit).filter(
        DriverCredit.driver_id == current_user.id,
        DriverCredit.status == "paid"
    ).count()
    new_limit_cop = min(77000.0, 38000.0 + (paid_count * 4500.0))

    return {
        "message": f"¡Cupo liquidado y restaurado exitosamente! Total cubierto: ${total_due_cop:,.0f} COP{', Normalización: $2.000 COP' if overdue_fee_cop > 0 else ''}. Tu nuevo cupo de confianza es de ${new_limit_cop:,.0f} COP.",
        "total_paid_cop": total_due_cop,
        "overdue_fee_cop": overdue_fee_cop,
        "days_elapsed": days_elapsed,
        "new_trust_limit_cop": new_limit_cop,
        "paid_credits_count": paid_count
    }


@router.post("/driver-wallet/recharge-internal")
def recharge_wallet_internal(
    payload: InternalRechargeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Permite al conductor recargar su Billetera de Conductor usando su saldo en:
    1. Saldo Banco TEI (verified_balance)
    (Caja Fuerte solo opera como Línea de Crédito / Respaldo para preservar la retención tributaria).
    """
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    user_id = current_user.id

    if payload.source == "caja_fuerte":
        raise HTTPException(
            status_code=400,
            detail="El saldo de Caja Fuerte no permite recargas directas por retención de impuestos. Utiliza la opción de 'Línea de Crédito' (hasta el 70%) respaldada por tu Caja Fuerte."
        )

    # 1. Determinar si hay crédito activo pendiente
    active_credit = db.query(DriverCredit).filter(
        DriverCredit.driver_id == user_id,
        DriverCredit.status == "active"
    ).with_for_update().first()

    now = datetime.utcnow()
    total_due_cop = 0.0
    interest_cop = 0.0
    days_elapsed = 0

    now = datetime.utcnow()
    total_due_cop = 0.0
    days_elapsed = 0
    admin_fee_cop = 450.0
    overdue_fee_cop = 0.0

    if active_credit:
        diff_sec = (now - active_credit.created_at).total_seconds()
        days_elapsed = max(1, math.ceil(diff_sec / 86400))
        overdue_fee_cop = 2000.0 if days_elapsed >= 4 else 0.0
        total_due_cop = active_credit.principal_cop + admin_fee_cop + overdue_fee_cop
        min_required = total_due_cop + 4500.0  # Deuda total + 1 Dólar TEI ($4.500 COP)
    else:
        all_recharges_tx = db.query(PaymentTransaction).filter(
            PaymentTransaction.provider.in_(["wompi", "internal_banco", "internal_credit"])
        ).all()
        user_approved = [
            r for r in all_recharges_tx 
            if r.metadata_json and isinstance(r.metadata_json, dict) and r.metadata_json.get("user_id") == user_id and str(r.status).lower() == "approved"
        ]
        has_activation_loan = bool(db.query(DriverCredit).filter(
            DriverCredit.driver_id == user_id,
            DriverCredit.credit_type == "activation"
        ).first())
        is_first_recharge = (len(user_approved) == 0 and not has_activation_loan)
        min_required = 38000.0 if is_first_recharge else 10000.0

    if payload.amount_cop < min_required:
        if active_credit:
            raise HTTPException(
                status_code=400,
                detail=f"Tienes un saldo pendiente por ${total_due_cop:,.0f} COP (incluye tarifa de gestión{' y normalización' if overdue_fee_cop > 0 else ''}). Para recargar debes cubrir la deuda más 1 Dólar TEI ($4.500 COP) para saldo activo. Recarga mínima requerida: ${min_required:,.0f} COP."
            )
        elif is_first_recharge:
            raise HTTPException(
                status_code=400, 
                detail="La primera recarga obligatoria para operar como conductor en TEI RIDE debe ser de mínimo $38.000 COP."
            )
        else:
            raise HTTPException(
                status_code=400, 
                detail=f"El monto mínimo de recarga es de ${min_required:,.0f} COP."
            )

    amount_usd = round(payload.amount_cop / EXCHANGE_RATE, 4)

    # 2. Validar fondos en Banco TEI
    if payload.source == "banco":
        banco_usd = current_user.verified_balance or 0.0
        if banco_usd < amount_usd:
            banco_cop = round(banco_usd * EXCHANGE_RATE)
            raise HTTPException(
                status_code=400,
                detail=f"Saldo insuficiente en Banco TEI. Tienes ${banco_cop:,.0f} COP (${banco_usd:.2f} USD) disponibles."
            )
        current_user.verified_balance = round(banco_usd - amount_usd, 4)
        
        # Liquidar deuda activa primero si existe; el excedente queda como saldo activo
        if active_credit:
            active_credit.status = "paid"
            active_credit.paid_at = now
            active_credit.days_elapsed = days_elapsed
            active_credit.admin_fee_cop = admin_fee_cop
            active_credit.overdue_fee_cop = overdue_fee_cop
            active_credit.interest_cop = admin_fee_cop + overdue_fee_cop
            active_credit.total_paid_cop = total_due_cop
            active_credit.paid_via = "recharge_banco"
            
            excedente_cop = payload.amount_cop - total_due_cop
            excedente_usd = round(excedente_cop / EXCHANGE_RATE, 4)
            current_user.available_balance = round((current_user.available_balance or 0.0) + excedente_usd, 4)
            success_msg = f"¡Recarga exitosa! Se liquidó tu saldo pendiente de ${total_due_cop:,.0f} COP y te quedó un excedente activo de ${excedente_cop:,.0f} COP (${excedente_usd:.2f} USD)."
        else:
            current_user.available_balance = round((current_user.available_balance or 0.0) + amount_usd, 4)
            success_msg = f"¡Recarga exitosa! Se transfirieron ${payload.amount_cop:,.0f} COP desde tu Banco TEI a tu Billetera de Conductor."
            
        provider_name = "internal_banco"
        source_label = "Banco TEI"
    else:
        raise HTTPException(
            status_code=400,
            detail="Origen de fondos inválido. Selecciona 'banco'."
        )

    # 3. Registrar transacción contable de recarga aprobada
    tx = PaymentTransaction(
        amount=payload.amount_cop,
        currency="COP",
        status="approved",
        provider=provider_name,
        metadata_json={
            "user_id": current_user.id,
            "source": payload.source,
            "amount_usd": amount_usd,
            "type": "internal_recharge",
            "paid_credit": bool(active_credit)
        },
        order_id=None
    )
    db.add(tx)
    db.commit()
    db.refresh(current_user)

    return {
        "message": success_msg,
        "amount_cop": payload.amount_cop,
        "amount_usd": amount_usd,
        "source": payload.source,
        "paid_credit": bool(active_credit),
        "new_available_balance_cop": round((current_user.available_balance or 0.0) * EXCHANGE_RATE),
        "new_available_balance_usd": current_user.available_balance,
        "new_banco_balance_cop": round((current_user.verified_balance or 0.0) * EXCHANGE_RATE),
        "new_caja_balance_cop": round((current_user.bank_balance or 0.0) * EXCHANGE_RATE),
        "is_first_recharge": False
    }


class DriverTransferToBankRequest(BaseModel):
    amount_cop: float


@router.post("/driver-wallet/transfer-to-bank")
def transfer_driver_wallet_to_bank(
    payload: DriverTransferToBankRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Permite al conductor transferir fondos desde su Saldo Disponible para Viajes (available_balance)
    hacia su Saldo Banco TEI (verified_balance) de forma inmediata y sin costo.
    """
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    if not payload.amount_cop or payload.amount_cop < 1000:
        raise HTTPException(
            status_code=400,
            detail="El monto mínimo para transferir a Banco TEI es de $1.000 COP."
        )

    locked_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    if not locked_user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")

    available_usd = locked_user.available_balance or 0.0
    available_cop = round(available_usd * EXCHANGE_RATE)

    if payload.amount_cop > available_cop:
        raise HTTPException(
            status_code=400,
            detail=f"Saldo insuficiente en Saldo Disponible para Viajes. Tienes ${available_cop:,.0f} COP (${available_usd:.2f} USD) disponibles."
        )

    amount_usd = round(payload.amount_cop / EXCHANGE_RATE, 4)
    if amount_usd > available_usd:
        amount_usd = available_usd

    locked_user.available_balance = max(0.0, round(available_usd - amount_usd, 4))
    locked_user.verified_balance = round((locked_user.verified_balance or 0.0) + amount_usd, 4)

    tx = PaymentTransaction(
        amount=payload.amount_cop,
        currency="COP",
        status="approved",
        provider="driver_to_banco",
        metadata_json={
            "user_id": locked_user.id,
            "amount_usd": amount_usd,
            "type": "transfer_to_tei_bank"
        },
        order_id=None
    )
    db.add(tx)
    db.commit()
    db.refresh(locked_user)

    return {
        "message": f"¡Transferencia exitosa! Se pasaron ${payload.amount_cop:,.0f} COP (${amount_usd:.2f} USD) desde tu Saldo Disponible para Viajes hacia tu Saldo Banco TEI.",
        "amount_cop": payload.amount_cop,
        "amount_usd": amount_usd,
        "new_available_balance_cop": round((locked_user.available_balance or 0.0) * EXCHANGE_RATE),
        "new_available_balance_usd": locked_user.available_balance,
        "new_banco_balance_cop": round((locked_user.verified_balance or 0.0) * EXCHANGE_RATE),
        "new_banco_balance_usd": locked_user.verified_balance
    }


@router.post("/recharge", response_model=dict)
def recharge_wallet(payload: RechargeRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Generate a Wompi checkout URL to recharge the driver's wallet. First recharge minimum is $38.000 COP. """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get('id')
    
    # Check if driver has active debt
    active_credit = db.query(DriverCredit).filter(
        DriverCredit.driver_id == user_id,
        DriverCredit.status == "active"
    ).first()

    if active_credit:
        now = datetime.utcnow()
        diff_sec = (now - active_credit.created_at).total_seconds()
        days_elapsed = max(1, math.ceil(diff_sec / 86400))
        admin_fee_cop = 450.0
        overdue_fee_cop = 2000.0 if days_elapsed >= 4 else 0.0
        total_due_cop = active_credit.principal_cop + admin_fee_cop + overdue_fee_cop
        min_required = total_due_cop + 4500.0  # Deuda total + 1 Dólar TEI
    else:
        all_recharges_tx = db.query(PaymentTransaction).filter(
            PaymentTransaction.provider.in_(["wompi", "internal_banco", "internal_credit"])
        ).all()
        user_approved = [
            r for r in all_recharges_tx 
            if r.metadata_json and isinstance(r.metadata_json, dict) and r.metadata_json.get("user_id") == user_id and str(r.status).lower() == "approved"
        ]
        has_activation_loan = bool(db.query(DriverCredit).filter(
            DriverCredit.driver_id == user_id,
            DriverCredit.credit_type == "activation"
        ).first())
        is_first_recharge = (len(user_approved) == 0 and not has_activation_loan)
        min_required = 38000.0 if is_first_recharge else 10000.0

    if payload.amount_cop < min_required:
        if active_credit:
            raise HTTPException(
                status_code=400,
                detail=f"Tienes un crédito activo por ${total_due_cop:,.0f} COP. Para recargar debes cubrir la deuda más 1 Dólar TEI ($4.500 COP) para saldo activo. Recarga mínima requerida: ${min_required:,.0f} COP."
            )
        elif is_first_recharge:
            raise HTTPException(
                status_code=400, 
                detail="La primera recarga obligatoria para operar como conductor en TEI RIDE debe ser de mínimo $38.000 COP."
            )
        else:
            raise HTTPException(
                status_code=400, 
                detail=f"El monto mínimo de recarga es de ${min_required:,.0f} COP."
            )
        
    amount_in_cents = int(payload.amount_cop * 100)
    # Prefix TRRECH (Transport Recharge) to distinguish in Wompi webhook
    reference = f"TRRECH_{user_id}_{int(datetime.utcnow().timestamp())}"
    
    # Register transaction as pending
    tx = PaymentTransaction(
        amount=payload.amount_cop,
        currency="COP",
        status="pending",
        provider="wompi",
        metadata_json={"user_id": current_user.id, "reference": reference},
        order_id=None 
    )
    db.add(tx)
    db.commit()
    
    # Generate Wompi Signature (no hardcoded production secrets)
    public_key = os.getenv("WOMPI_PUBLIC_KEY", "").strip()
    integrity_secret = os.getenv("WOMPI_INTEGRITY_SECRET", "").strip()
    if not public_key or not integrity_secret:
        raise HTTPException(status_code=503, detail="Wompi no está configurado en este entorno.")
    
    signature_string = f"{reference}{amount_in_cents}COP{integrity_secret}"
    signature = hashlib.sha256(signature_string.encode('utf-8')).hexdigest()
    
    redirect_url = os.getenv("FRONTEND_URL", "https://tuempresainternacional.com") + "/transport/driver/wallet"
    
    params = {
        "public-key": public_key,
        "currency": "COP",
        "amount-in-cents": amount_in_cents,
        "reference": reference,
        "signature:integrity": signature,
        "redirect-url": redirect_url
    }
    
    checkout_url = f"https://checkout.wompi.co/p/?{urlencode(params)}"
    
    return {
        "checkout_url": checkout_url,
        "reference": reference,
        "amount_cop": payload.amount_cop,
        "public_key": public_key,
        "signature": signature
    }


class DriverWithdrawRequest(BaseModel):
    amount_cop: float
    pin: str
    bank_name: Optional[str] = None
    account_type: Optional[str] = None
    account_number: Optional[str] = None
    account_holder: Optional[str] = None
    document_id: Optional[str] = None


@router.post("/driver-wallet/withdraw")
def withdraw_driver_wallet(
    payload: DriverWithdrawRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Permite al conductor retirar sus ganancias en cualquier momento hacia su cuenta bancaria o Nequi/Daviplata.
    SEGURIDAD BANCARIA REQUERIDA:
    1. Verificación de identidad y antecedentes aprobada (KYC Aprobado).
    2. Segunda Clave de Retiros (PIN de seguridad) configurada y validada con hash.
    3. Destino restringido exclusivamente a la cuenta bancaria certificada del titular.
    """
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    MIN_WITHDRAW_COP = 49500.0  # $11.00 USD ($49.500 COP)
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()

    # 1. Validación Obligatoria de KYC
    from ..database.models.compliance_record import ComplianceRecord
    comp_record = db.query(ComplianceRecord).filter(ComplianceRecord.user_id == current_user.id).first()
    is_kyc_verified = bool(current_user.is_kyc_verified or (comp_record and comp_record.status == "approved"))
    if not is_kyc_verified:
        raise HTTPException(
            status_code=403,
            detail="Verificación KYC Requerida: Debes tener tu verificación de identidad y documentos aprobada para poder retirar fondos a cuentas bancarias."
        )

    # 2. Validación de Bloqueo por Intentos Fallidos de Segunda Clave (Máximo 3 intentos / 24 Horas)
    now_utc = datetime.utcnow()
    pin_locked_until = getattr(current_user, "pin_locked_until", None)
    if pin_locked_until and pin_locked_until > now_utc:
        remaining_seconds = (pin_locked_until - now_utc).total_seconds()
        remaining_hours = max(1, math.ceil(remaining_seconds / 3600))
        remaining_mins = max(1, math.ceil(remaining_seconds / 60))
        time_msg = f"{remaining_hours} hora(s)" if remaining_hours > 1 else f"{remaining_mins} minuto(s)"
        raise HTTPException(
            status_code=403,
            detail=f"Seguridad Activada: Tu función de retiros ha sido bloqueada temporalmente por registrar 3 intentos fallidos con tu Segunda Clave. Podrás intentar nuevamente en {time_msg}."
        )

    # Si el tiempo de bloqueo ya expiró, restablecer contador de intentos
    if pin_locked_until and pin_locked_until <= now_utc:
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()

    if not current_user.transaction_pin:
        raise HTTPException(
            status_code=400,
            detail="Debes configurar tu Segunda Clave de Retiros (PIN de seguridad) en la sección 'Seguridad' antes de poder retirar fondos."
        )
    if not payload.pin or not payload.pin.strip():
        raise HTTPException(
            status_code=400,
            detail="La Segunda Clave de Retiros es obligatoria para autorizar la transacción."
        )

    from .auth import pwd_context
    if not pwd_context.verify(payload.pin.strip(), current_user.transaction_pin):
        failed_count = (getattr(current_user, "pin_failed_attempts", 0) or 0) + 1
        current_user.pin_failed_attempts = failed_count
        if failed_count >= 3:
            current_user.pin_locked_until = now_utc + timedelta(hours=24)
            db.commit()
            raise HTTPException(
                status_code=403,
                detail="Has superado el límite de 3 intentos fallidos con tu Segunda Clave. Por seguridad de tu cuenta, los retiros han sido bloqueados temporalmente por 24 horas."
            )
        else:
            attempts_left = 3 - failed_count
            db.commit()
            raise HTTPException(
                status_code=401,
                detail=f"Segunda Clave de Retiros incorrecta. Te queda(n) {attempts_left} intento(s) antes de que la función de retiros sea bloqueada por 24 horas."
            )

    # Si la clave fue correcta, reiniciar contador de fallos
    if getattr(current_user, "pin_failed_attempts", 0):
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()

    # 3. Validación de Cuenta Bancaria Registrada y Certificada en KYC
    kyc_bank = (comp_record.bank_name or comp_record.input_bank_name) if comp_record else None
    kyc_acc_num = (comp_record.bank_account_number or comp_record.input_bank_account_number) if comp_record else None
    kyc_acc_type = (comp_record.bank_account_type or comp_record.input_bank_account_type) if comp_record else "Ahorros"
    kyc_holder = comp_record.input_full_name_cedula if (comp_record and comp_record.input_full_name_cedula) else current_user.name
    kyc_doc = comp_record.input_document_id_rut if (comp_record and comp_record.input_document_id_rut) else current_user.document_id

    if not kyc_acc_num:
        raise HTTPException(
            status_code=400,
            detail="No tienes una cuenta bancaria o billetera registrada y certificada en tu expediente KYC. Por favor actualiza tu certificación bancaria en tu perfil."
        )

    # Blindaje contra robo de fondos: solo se puede transferir a la cuenta bancaria del titular verificada en KYC
    if payload.account_number and payload.account_number.strip() != kyc_acc_num.strip():
        raise HTTPException(
            status_code=400,
            detail="Por seguridad de tu dinero, los retiros únicamente pueden realizarse hacia la cuenta bancaria certificada y verificada en tu expediente KYC."
        )

    final_bank = kyc_bank or payload.bank_name or "Banco Certificado"
    final_acc_type = kyc_acc_type or payload.account_type or "Ahorros"
    final_acc_num = kyc_acc_num
    final_holder = kyc_holder or payload.account_holder or current_user.name
    final_doc = kyc_doc or payload.document_id or current_user.document_id

    # 4. Validación de Monto y Tarifa de Uso del Sistema Escalonada
    if payload.amount_cop < MIN_WITHDRAW_COP:
        raise HTTPException(
            status_code=400,
            detail=f"El monto mínimo de retiro a Banco Personal es de ${MIN_WITHDRAW_COP:,.0f} COP ($11.00 USD)."
        )

    if payload.amount_cop > 2000000:
        fee_usd = 2.20
    elif payload.amount_cop > 1200000:
        fee_usd = 1.10
    elif payload.amount_cop > 200000:
        fee_usd = 0.50
    else:
        fee_usd = 0.0
    fee_cop = round(fee_usd * EXCHANGE_RATE)
        
    withdraw_usd = payload.amount_cop / EXCHANGE_RATE
    current_balance_usd = current_user.available_balance or 0.0
    current_balance_cop = round(current_balance_usd * EXCHANGE_RATE)
    
    if current_balance_cop < payload.amount_cop:
        raise HTTPException(
            status_code=400,
            detail=f"Saldo insuficiente para retirar. Saldo disponible: ${current_balance_cop:,.0f} COP (${current_balance_usd:.2f} USD)."
        )

    # Si tiene saldo suficiente para cubrir monto + tarifa, se descuenta monto + tarifa.
    # Si ingresó el 100% de su saldo disponible, se descuenta la tarifa del monto retirado.
    if current_balance_cop >= (payload.amount_cop + fee_cop):
        actual_deduct_usd = (payload.amount_cop + fee_cop) / EXCHANGE_RATE
        final_withdraw_cop = payload.amount_cop
        final_withdraw_usd = withdraw_usd
    else:
        actual_deduct_usd = current_balance_usd
        final_withdraw_cop = current_balance_cop - fee_cop
        final_withdraw_usd = final_withdraw_cop / EXCHANGE_RATE
        if final_withdraw_cop < MIN_WITHDRAW_COP:
            raise HTTPException(
                status_code=400,
                detail=f"Saldo insuficiente para cubrir el monto de retiro (${payload.amount_cop:,.0f} COP) más la tarifa de uso del sistema (+${fee_cop:,.0f} COP / ${fee_usd:.2f} USD)."
            )
        
    # Descontar del saldo disponible
    current_user.available_balance = max(0.0, round(current_balance_usd - actual_deduct_usd, 4))
    
    import json
    from ..database.models.withdrawal import WithdrawalRequest
    
    payment_details = {
        "bank_name": final_bank,
        "account_type": final_acc_type,
        "account_number": final_acc_num,
        "account_holder": final_holder,
        "document_id": final_doc,
        "amount_cop": final_withdraw_cop,
        "amount_usd": final_withdraw_usd,
        "system_fee_cop": fee_cop,
        "system_fee_usd": fee_usd,
        "kyc_verified": True,
        "pin_verified": True,
        "requested_at": datetime.utcnow().isoformat()
    }
    
    withdrawal = WithdrawalRequest(
        user_id=current_user.id,
        amount=final_withdraw_usd,
        source_type="driver_wallet",
        status="pending",
        payment_info=json.dumps(payment_details)
    )
    db.add(withdrawal)
    db.commit()
    db.refresh(withdrawal)
    
    fee_note = f" (Tarifa de uso del sistema: +${fee_cop:,.0f} COP / ${fee_usd:.2f} USD)" if fee_cop > 0 else ""
    return {
        "message": f"Solicitud de retiro por ${final_withdraw_cop:,.0f} COP registrada exitosamente y autenticada con tu Segunda Clave{fee_note}. Entra en proceso de validación con un plazo de hasta 24 horas para hacerse efectiva en tu cuenta bancaria.",
        "withdrawal_id": withdrawal.id,
        "amount_cop": final_withdraw_cop,
        "amount_usd": final_withdraw_usd,
        "system_fee_cop": fee_cop,
        "system_fee_usd": fee_usd,
        "remaining_balance_cop": round(current_user.available_balance * EXCHANGE_RATE),
        "status": "pending",
        "processing_time": "Hasta 24 horas"
    }


@router.post("/driver-wallet/withdraw/{withdrawal_id}/cancel")
def cancel_driver_withdrawal(
    withdrawal_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Permite al conductor cancelar una solicitud de retiro que se encuentre en estado pendiente
    y reintegrar inmediatamente el saldo a su billetera.
    """
    from ..database.models.withdrawal import WithdrawalRequest
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    req = db.query(WithdrawalRequest).filter(
        WithdrawalRequest.id == withdrawal_id,
        WithdrawalRequest.user_id == current_user.id
    ).with_for_update().first()
    if not req:
        raise HTTPException(status_code=404, detail="Solicitud de retiro no encontrada.")
    if req.status != "pending":
        raise HTTPException(status_code=400, detail="Solo se pueden cancelar solicitudes de retiro en estado pendiente.")

    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    refund_usd = req.amount or 0.0
    current_user.available_balance = (current_user.available_balance or 0.0) + refund_usd
    req.status = "cancelled"
    req.rejection_reason = "Cancelado por el conductor / Reintegro de saldo"
    req.processed_at = datetime.utcnow()
    db.commit()

    return {
        "message": f"Solicitud cancelada. Se han reintegrado ${round(refund_usd * EXCHANGE_RATE):,.0f} COP a tu saldo disponible.",
        "remaining_balance_cop": round(current_user.available_balance * EXCHANGE_RATE)
    }


@router.post("/driver-wallet/revert-unverified-withdrawal")
def revert_unverified_withdrawal(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Permite al usuario revertir y reintegrar inmediatamente su retiro de prueba o cualquier retiro
    que haya quedado pendiente sin validación de Segunda Clave.
    """
    from ..database.models.withdrawal import WithdrawalRequest
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    pending_w = db.query(WithdrawalRequest).filter(
        WithdrawalRequest.user_id == current_user.id,
        WithdrawalRequest.source_type == "driver_wallet",
        WithdrawalRequest.status == "pending"
    ).order_by(WithdrawalRequest.id.desc()).with_for_update().first()

    if not pending_w:
        return {"message": "No tienes retiros pendientes por reintegrar.", "reverted": False}

    refund_usd = pending_w.amount or 0.0
    current_user.available_balance = (current_user.available_balance or 0.0) + refund_usd
    pending_w.status = "cancelled"
    pending_w.rejection_reason = "Reversado por solicitud del conductor (Prueba sin Segunda Clave)"
    pending_w.processed_at = datetime.utcnow()
    db.commit()

    return {
        "message": f"Se han reintegrado con éxito ${round(refund_usd * EXCHANGE_RATE):,.0f} COP a tu saldo de billetera.",
        "reverted": True,
        "remaining_balance_cop": round(current_user.available_balance * EXCHANGE_RATE)
    }
