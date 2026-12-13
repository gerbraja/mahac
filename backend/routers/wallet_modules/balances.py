from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func
from datetime import datetime, timedelta, date
from pydantic import BaseModel
from typing import Optional
from backend.database.connection import get_db
from backend.utils.auth import get_current_user
from backend.utils.pagination import (
    apply_pagination_headers,
    build_paginated_payload,
    resolve_pagination,
)
from backend.database.models.user import User
from backend.database.models.frozen_balance import FrozenBalance
from backend.database.models.qualified_rank import UserQualifiedRank
from backend.database.models.honor_rank import UserHonor
from backend.database.models.global_pool import GlobalPoolPayout, GlobalPoolDistribution
from backend.database.models.sponsorship import SponsorshipCommission
from backend.database.models.binary import BinaryCommission
from backend.database.models.unilevel import UnilevelCommission
from backend.database.models.binary_global import BinaryGlobalCommission
from backend.database.models.matrix import MatrixCommission
from backend.database.models.withdrawal import WithdrawalRequest
from backend.database.models.special_bonuses import SpecialBonus, TravelBonus, BonusType, BonusStatus
from backend.database.models.withholding import WithholdingTaxConfig, WithholdingRecord
from backend.routers.wallet_modules.common import (
    BANK_TRANSFER_MINIMUM_USD,
    BANK_WITHDRAWAL_MINIMUM_USD,
    P2P_DAILY_MAX_USD,
    P2P_TRANSFER_MINIMUM_USD,
    _apply_withholding,
    _calculate_system_usage_fee_usd,
    compute_pending_releases_for_user,
    execute_user_release_to_vault,
)
from backend.services.exchange_rate_service import ExchangeRateService
from backend.services.wallet_ledger_service import LedgerLeg, WalletLedgerService
from backend.utils.concurrency import verify_transaction_pin
from backend.utils.money import ZERO, to_cents, to_decimal
from backend.utils.timezone import now_bogota
from backend.utils.timezone import utc_now

router = APIRouter()


@router.get("/summary")
def get_wallet_summary(
    tx_limit: int = Query(default=50, ge=1, le=500),
    tx_offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # 1. Frozen Balance Sum & Details (pure read-only endpoint)
    frozen_records = db.query(FrozenBalance).filter(
        FrozenBalance.user_id == user.id,
        FrozenBalance.status == "locked"
    ).all()
    
    frozen_sum = sum(r.amount for r in frozen_records)
    
    frozen_details = [{
        "amount": r.amount,
        "frozen_until": r.frozen_until,
        "reason": r.reason,
        "days_remaining": (r.frozen_until - utc_now()).days
    } for r in frozen_records]

    # 2. Binary Global Commissions (Standard Binary + Global 2x2)
    binary_commissions = db.query(BinaryCommission).filter(
        BinaryCommission.user_id == user.id,
        BinaryCommission.type != 'millionaire_level_bonus'
    ).all()
    binary_global_commissions = db.query(BinaryGlobalCommission).filter(
        BinaryGlobalCommission.user_id == user.id
    ).all()
    
    binary_total = sum(c.commission_amount for c in binary_commissions) + sum(c.commission_amount for c in binary_global_commissions)
    
    binary_data = [{
        "amount": c.commission_amount,
        "type": c.type,
        "level": c.level,
        "date": c.created_at
    } for c in binary_commissions]
    
    # Merge global commissions into the list
    for bg in binary_global_commissions:
        binary_data.append({
            "amount": bg.commission_amount,
            "type": "binary_global_2x2",
            "level": bg.level,
            "date": bg.paid_at
        })
    
    # Sort by date desc
    binary_data.sort(key=lambda x: x["date"] or datetime.min, reverse=True)

    # 3. Binary Millionaire Commissions
    millionaire_commissions = db.query(BinaryCommission).filter(
        BinaryCommission.user_id == user.id,
        BinaryCommission.type == 'millionaire_level_bonus'
    ).order_by(BinaryCommission.created_at.desc(), BinaryCommission.id.desc()).all()
    millionaire_total = sum(c.commission_amount for c in millionaire_commissions)
    millionaire_data = [{
        "amount": c.commission_amount,
        "level": c.level,
        "date": c.created_at
    } for c in millionaire_commissions]

    # 4. Unilevel Commissions (normal + Comercios Aliados / TEI RIDE)
    unilevel_commissions = db.query(UnilevelCommission).filter(
        UnilevelCommission.user_id == user.id,
        UnilevelCommission.type.in_([
            'unilevel',
            'physical_unilevel',
            'physical_cashback',
            'physical_direct_sponsor',
            'physical_merchant_sponsor'
        ])
    ).order_by(UnilevelCommission.created_at.desc(), UnilevelCommission.id.desc()).all()
    unilevel_total = sum(c.commission_amount for c in unilevel_commissions)
    unilevel_data = [{
        "amount": c.commission_amount,
        "level": c.level,
        "type": c.type,
        "sale_amount": c.sale_amount,
        "date": c.created_at
    } for c in unilevel_commissions]

    # 5. Matching Bonus (50% de comisiones de directos)
    matching_commissions = db.query(UnilevelCommission).filter(
        UnilevelCommission.user_id == user.id,
        UnilevelCommission.type.in_(['matching', 'physical_matching', 'matching_monthly_closing'])
    ).order_by(UnilevelCommission.created_at.desc(), UnilevelCommission.id.desc()).all()
    matching_total = sum(c.commission_amount for c in matching_commissions)
    matching_data = [{
        "amount": c.commission_amount,
        "sale_amount": c.sale_amount,
        "date": c.created_at
    } for c in matching_commissions]

    # 6. Forced Matrix Rewards
    matrix_commissions = db.query(MatrixCommission).filter(
        MatrixCommission.user_id == user.id
    ).order_by(MatrixCommission.created_at.desc(), MatrixCommission.id.desc()).all()
    matrix_total = sum(c.amount for c in matrix_commissions)
    matrix_data = [{
        "amount": c.amount,
        "matrix_level": c.matrix_id, # Using matrix_id as level/type identifier
        "reward_type": c.reason,
        "date": c.created_at
    } for c in matrix_commissions]

    # 7. Qualified Ranks Bonuses (Bonos por Matrices Cerradas)
    qualified_ranks = db.query(UserQualifiedRank).options(
        joinedload(UserQualifiedRank.rank)
    ).filter(UserQualifiedRank.user_id == user.id).all()
    qualified_total = sum(qr.rank.reward_amount for qr in qualified_ranks if qr.rank and qr.rank.reward_amount)
    qualified_data = [{
        "rank": qr.rank.name,
        "reward": qr.rank.reward_amount,
        "date": qr.achieved_at
    } for qr in qualified_ranks if qr.rank]

    # 8. Honor Ranks Bonuses (Bonos por Rangos de Honor)
    honor_ranks = db.query(UserHonor).options(
        joinedload(UserHonor.rank)
    ).filter(UserHonor.user_id == user.id).all()
    honor_data = [{
        "rank": hr.rank.name,
        "reward": hr.rank.reward_description,
        "date": hr.achieved_at
    } for hr in honor_ranks if hr.rank]

    # 9. Global Pool Commissions
    # Join Payout -> Distribution to get rank info
    pool_commissions = db.query(GlobalPoolPayout, GlobalPoolDistribution).join(
        GlobalPoolDistribution, GlobalPoolPayout.distribution_id == GlobalPoolDistribution.id
    ).filter(GlobalPoolPayout.user_id == user.id).order_by(
        GlobalPoolPayout.created_at.desc(), GlobalPoolPayout.id.desc()
    ).all()
    
    pool_total = sum(pc[0].amount for pc in pool_commissions)
    pool_data = [{
        "amount": pc[0].amount,
        "rank": pc[1].rank_name,
        "period": pc[1].distribution_date.strftime("%Y-%m"), 
        "date": pc[0].created_at
    } for pc in pool_commissions]

    # 10. Sponsorship Commissions ($9.7 per direct referral) - batch user lookup (no N+1)
    sponsorship_commissions = db.query(SponsorshipCommission).filter(
        SponsorshipCommission.sponsor_id == user.id
    ).order_by(SponsorshipCommission.created_at.desc(), SponsorshipCommission.id.desc()).all()
    sponsorship_total = sum(sc.commission_amount for sc in sponsorship_commissions if sc.status == 'paid')
    new_member_ids = {
        sc.new_member_id for sc in sponsorship_commissions if sc.new_member_id
    }
    member_name_map = {}
    if new_member_ids:
        member_name_map = {
            uid: name
            for uid, name in db.query(User.id, User.name).filter(User.id.in_(new_member_ids)).all()
        }
    sponsorship_data = [{
        "amount": sc.commission_amount,
        "new_member_name": member_name_map.get(sc.new_member_id) or "Unknown",
        "package_amount": sc.package_amount,
        "date": sc.created_at,
        "status": sc.status
    } for sc in sponsorship_commissions]

    def _slice_tx(items_list):
        sliced = items_list[tx_offset : tx_offset + tx_limit]
        return sliced, (tx_offset + len(sliced)) < len(items_list)

    binary_page, binary_has_more = _slice_tx(binary_data)
    millionaire_page, millionaire_has_more = _slice_tx(millionaire_data)
    unilevel_page, unilevel_has_more = _slice_tx(unilevel_data)
    matching_page, matching_has_more = _slice_tx(matching_data)
    matrix_page, matrix_has_more = _slice_tx(matrix_data)
    pool_page, pool_has_more = _slice_tx(pool_data)
    sponsorship_page, sponsorship_has_more = _slice_tx(sponsorship_data)

    # 11. Calculate Total Earnings from all sources
    total_earnings = (
        binary_total +
        millionaire_total +
        unilevel_total +
        matching_total +
        matrix_total +
        qualified_total +
        pool_total +
        sponsorship_total
    )

    # 11. Special Bonuses (Productos, Auto, Apartamento, Viajes)
    special_bonuses = db.query(SpecialBonus).filter(SpecialBonus.user_id == user.id).all()
    
    # Separar por tipo
    product_bonuses = [b for b in special_bonuses if b.bonus_type == BonusType.PRODUCT_PURCHASE]
    car_bonuses = [b for b in special_bonuses if b.bonus_type == BonusType.CAR_PURCHASE]
    apartment_bonuses = [b for b in special_bonuses if b.bonus_type == BonusType.APARTMENT_PURCHASE]
    travel_bonuses_special = [b for b in special_bonuses if b.bonus_type == BonusType.TRAVEL]
    
    # Totales de bonos especiales
    product_bonus_total = sum(b.bonus_value for b in product_bonuses if b.status in [BonusStatus.ACTIVE, BonusStatus.PENDING])
    car_bonus_total = sum(b.bonus_value for b in car_bonuses if b.status in [BonusStatus.ACTIVE, BonusStatus.PENDING])
    apartment_bonus_total = sum(b.bonus_value for b in apartment_bonuses if b.status in [BonusStatus.ACTIVE, BonusStatus.PENDING])
    
    # Bonos de viajes (detallado)
    travel_bonuses_detail = db.query(TravelBonus).filter(TravelBonus.user_id == user.id).all()
    total_trips = sum(tb.trips_count for tb in travel_bonuses_detail)
    trips_used = sum(tb.trips_used for tb in travel_bonuses_detail)
    trips_available = total_trips - trips_used
    
    special_bonuses_data = {
        "product_purchase": {
            "total_value": float(product_bonus_total),
            "bonuses": [{
                "id": b.id,
                "value": b.bonus_value,
                "status": b.status,
                "description": b.description,
                "awarded_for": b.awarded_for,
                "awarded_at": b.awarded_at,
                "expires_at": b.expires_at
            } for b in product_bonuses],
            "count": len(product_bonuses)
        },
        "car_purchase": {
            "total_value": float(car_bonus_total),
            "bonuses": [{
                "id": b.id,
                "value": b.bonus_value,
                "status": b.status,
                "description": b.description,
                "awarded_for": b.awarded_for,
                "awarded_at": b.awarded_at
            } for b in car_bonuses],
            "count": len(car_bonuses)
        },
        "apartment_purchase": {
            "total_value": float(apartment_bonus_total),
            "bonuses": [{
                "id": b.id,
                "value": b.bonus_value,
                "status": b.status,
                "description": b.description,
                "awarded_for": b.awarded_for,
                "awarded_at": b.awarded_at
            } for b in apartment_bonuses],
            "count": len(apartment_bonuses)
        },
        "travel": {
            "total_trips": total_trips,
            "trips_used": trips_used,
            "trips_available": trips_available,
            "bonuses": [{
                "id": tb.id,
                "trips_count": tb.trips_count,
                "trips_used": tb.trips_used,
                "trips_remaining": tb.trips_count - tb.trips_used,
                "destination_category": tb.destination_category,
                "estimated_value_per_trip": tb.estimated_value_per_trip,
                "status": tb.status,
                "awarded_at": tb.awarded_at,
                "expires_at": tb.expires_at
            } for tb in travel_bonuses_detail],
            "count": len(travel_bonuses_detail)
        }
    }

    pending_rel_summary = compute_pending_releases_for_user(db, user)

    return {
        "available_balance": user.available_balance or 0,
        "bank_balance": user.bank_balance or 0,          # 🟡 Caja Fuerte
        "verified_balance": user.verified_balance or 0,  # 🟢 Banco (requiere KYC + $50)
        "pending_release_to_vault": round(pending_rel_summary["total_available_to_release"], 2),
        "is_kyc_verified": user.is_kyc_verified or False,
        "purchase_balance": user.purchase_balance or 0,
        "crypto_balance": user.crypto_balance or 0,
        "frozen_crypto_balance": frozen_sum,
        "frozen_details": frozen_details,
        "total_earnings": total_earnings,
        
        # Special Bonuses
        "special_bonuses": special_bonuses_data,
        
        # Earnings breakdown by source
        "earnings_by_source": {
            "binary_global": {
                "total": float(binary_total),
                "transactions": binary_page,
                "count": len(binary_commissions) + len(binary_global_commissions),
                "has_more": binary_has_more,
            },
            "binary_millionaire": {
                "total": float(millionaire_total),
                "transactions": millionaire_page,
                "count": len(millionaire_commissions),
                "has_more": millionaire_has_more,
            },
            "unilevel": {
                "total": float(unilevel_total),
                "transactions": unilevel_page,
                "count": len(unilevel_commissions),
                "has_more": unilevel_has_more,
            },
            "matching_bonus": {
                "total": float(matching_total),
                "transactions": matching_page,
                "count": len(matching_commissions),
                "has_more": matching_has_more,
            },
            "forced_matrix": {
                "total": float(matrix_total),
                "transactions": matrix_page,
                "count": len(matrix_commissions),
                "has_more": matrix_has_more,
            },
            "qualified_ranks": {
                "total": float(qualified_total),
                "bonuses": qualified_data,
                "count": len(qualified_ranks)
            },
            "honor_ranks": {
                "bonuses": honor_data,
                "count": len(honor_ranks)
            },
            "global_pool": {
                "total": float(pool_total),
                "transactions": pool_page,
                "count": len(pool_commissions),
                "has_more": pool_has_more,
            },
            "sponsorship": {
                "total": float(sponsorship_total),
                "transactions": sponsorship_page,
                "count": len(sponsorship_commissions),
                "has_more": sponsorship_has_more,
            }
        },
        "pagination": {
            "tx_limit": tx_limit,
            "tx_offset": tx_offset,
        },
        
        # Legacy fields for compatibility
        "qualified_ranks": qualified_data,
        "honor_ranks": honor_data,
        "global_pool": pool_page
    }


@router.get("/withdrawal-status")
def get_withdrawal_status(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Returns the status of withdrawals:
    - active_window: bool (if today is within 13-16, 23-26, 3-6)
    - max_withdrawable: float (user.verified_balance)
    - message: string
    """
    today = now_bogota().day
    
    # Windows: 13-16, 23-26, 3-6 (Retiros días 13, 23 y 03)
    is_active = (13 <= today <= 16) or (23 <= today <= 26) or (3 <= today <= 6)
    
    msg = "Retiros Habilitados"
    if not is_active:
        # Calculate next window
        if today < 3: next_date = "3"
        elif today < 13: next_date = "13"
        elif today < 23: next_date = "23"
        else: next_date = "3 del próximo mes"
        msg = f"Próxima fecha de retiro: Día {next_date}"

    return {
        "active_window": is_active,
        "message": msg,
        "max_withdrawable": float(current_user.verified_balance or 0.0)
    }


class ReleaseStatus(BaseModel):
    current_date: str
    active_window: Optional[str] # matrix, millionaire, general, or None
    available_to_release: float
    bank_balance: float
    message: str


class ReleaseRequest(BaseModel):
    confirm: bool


class WithdrawalCreate(BaseModel):
    amount: float
    payment_info: str
    pin: str


@router.post("/transfer-to-bank")
def transfer_to_bank(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Transfiere el saldo de Caja Fuerte (bank_balance) al Banco (verified_balance).
    Requisitos:
      1. KYC aprobado (is_kyc_verified = True)
      2. bank_balance >= $11 USD
    Las retenciones (ReteFuente + ReteICA) se aplican aquí.
    """
    from fastapi import HTTPException
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()

    # 1. Check KYC
    if not current_user.is_kyc_verified:
        raise HTTPException(
            status_code=400,
            detail="Debes completar y tener aprobado tu KYC antes de usar el Banco."
        )

    gross_dec = to_decimal(current_user.bank_balance or 0)
    gross = float(gross_dec)

    # 2. Check minimum
    exchange_rate = ExchangeRateService.get_internal_rate(db)
    if to_cents(gross_dec) < to_cents(BANK_TRANSFER_MINIMUM_USD):
        min_cop = int(round(BANK_TRANSFER_MINIMUM_USD * exchange_rate))
        raise HTTPException(
            status_code=400,
            detail=f"El saldo en Caja Fuerte debe ser de al menos ${BANK_TRANSFER_MINIMUM_USD:.2f} USD (${min_cop:,} COP) para transferir al Banco. "
                   f"Tu saldo actual es ${gross:.2f} USD."
        )

    # 3. Apply withholding (ReteFuente + ReteICA)
    today_year = now_bogota().year
    net_dec = to_decimal(_apply_withholding(db, current_user, gross, 'vault_to_bank', today_year))
    net_amount = float(net_dec)
    withheld_dec = to_decimal(gross_dec - net_dec)

    # 4. Move funds via immutable double-entry ledger
    legs = [
        LedgerLeg(
            account_code="user_vault",
            signed_amount=-gross_dec,
            user=current_user,
            description="Transferencia de Caja Fuerte a Banco TEI",
        )
    ]
    if net_dec > ZERO:
        legs.append(
            LedgerLeg(
                account_code="user_verified",
                signed_amount=net_dec,
                user=current_user,
                description="Abono neto a Banco TEI tras retenciones",
            )
        )
    if withheld_dec > ZERO:
        legs.append(
            LedgerLeg(
                account_code="system_tax_withholding",
                signed_amount=withheld_dec,
                description="Retenciones fiscales (ReteFuente / ReteICA)",
            )
        )
    WalletLedgerService.post_journal(
        db,
        event_type="vault_to_bank",
        legs=legs,
        reference_type="user",
        reference_id=str(current_user.id),
        description="Traslado manual Caja Fuerte -> Banco TEI",
        actor_user_id=current_user.id,
    )

    db.commit()
    db.refresh(current_user)

    withheld = float(withheld_dec)

    return {
        "message": "✅ Fondos transferidos al Banco exitosamente.",
        "gross_amount": gross,
        "withheld": withheld,
        "net_transferred": net_amount,
        "new_verified_balance": current_user.verified_balance,
    }


@router.get("/release-status")
def get_release_status(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Check availability to RELEASE funds to Bank Balance.
    Day 11: Matrix & Trips
    Day 21: Millionaire
    Day 01: General & Unilevel
    """
    import math
    from backend.database.models.wallet_transfer import WalletTransfer
    today = now_bogota()
    day = today.day
    exchange_rate = ExchangeRateService.get_internal_rate(db)

    rel = compute_pending_releases_for_user(db, current_user, now=today)
    active_window = rel["active_window"]
    available_to_release = rel["total_available_to_release"]

    window_labels = {
        "matrix": "Ganancias de Matrices y Viajes",
        "millionaire": "Bono Binario Millonario",
        "general": "Ganancias Generales y Unilevel",
        "multi": "Ganancias Pendientes de Cortes Anteriores",
    }

    if available_to_release > 0:
        source_name = window_labels.get(active_window, "Ganancias")
        msg = f"Hoy es día {day}. Puedes LIBERAR {source_name}."
    elif day in (1, 11, 21):
        source_name = window_labels.get(active_window, "Ganancias")
        msg = f"Hoy es día {day}. No tienes nuevas ganancias de {source_name} para liberar."
    else:
        if day < 11:
            next_date = 11
        elif day < 21:
            next_date = 21
        else:
            next_date = "1 del próximo mes"
        msg = f"Liberación de fondos cerrada. Próxima fecha: día {next_date} a las 00:01."

    # Fetch bank details if verified
    bank_name = None
    bank_account_number = None
    bank_account_type = None
    
    if current_user.is_kyc_verified:
        from backend.database.models.compliance_record import ComplianceRecord
        record = db.query(ComplianceRecord).filter(ComplianceRecord.user_id == current_user.id).first()
        if record:
            bank_name = record.bank_name
            bank_account_number = record.bank_account_number
            bank_account_type = record.bank_account_type

    now_utc = utc_now()
    is_pin_locked = bool(current_user.pin_locked_until and current_user.pin_locked_until > now_utc)
    pin_locked_hours = max(1, math.ceil((current_user.pin_locked_until - now_utc).total_seconds() / 3600)) if is_pin_locked else 0

    # Calculate 24h P2P transfers sent by this user
    since_24h = now_utc - timedelta(hours=24)
    transferred_today_usd = float(
        db.query(func.sum(WalletTransfer.amount)).filter(
            WalletTransfer.sender_id == current_user.id,
            WalletTransfer.transfer_type.in_(["p2p", "p2p_consumption"]),
            WalletTransfer.status == "completed",
            WalletTransfer.created_at >= since_24h
        ).scalar() or 0.0
    )
    transferred_today_usd = round(transferred_today_usd, 2)
    remaining_daily_transfer_usd = round(max(0.0, P2P_DAILY_MAX_USD - transferred_today_usd), 2)

    verified_bal = float(f"{current_user.verified_balance or 0.0:.2f}")
    vault_bal = float(f"{current_user.bank_balance or 0.0:.2f}")
    avail_bal = float(f"{current_user.available_balance or 0.0:.2f}")

    return {
        "current_date": today.strftime("%Y-%m-%d"),
        "active_window": active_window,
        "available_to_release": float(f"{available_to_release:.2f}"),
        "bank_balance": verified_bal,
        "verified_balance": verified_bal,
        "vault_balance": vault_bal,
        "available_balance": avail_bal,
        "transferable_balance": verified_bal,
        "consumption_transferable_balance": avail_bal,
        "p2p_bank_requires_kyc": True,
        "exchange_rate_cop": exchange_rate,
        "min_withdrawal_usd": BANK_WITHDRAWAL_MINIMUM_USD,
        "min_transfer_usd": P2P_TRANSFER_MINIMUM_USD,
        "max_daily_transfer_usd": P2P_DAILY_MAX_USD,
        "transferred_today_usd": transferred_today_usd,
        "remaining_daily_transfer_usd": remaining_daily_transfer_usd,
        "kyc_verified": current_user.is_kyc_verified,
        "has_transaction_pin": bool(current_user.transaction_pin),
        "is_pin_locked": is_pin_locked,
        "pin_locked_hours": pin_locked_hours,
        "message": msg,
        "verified_bank_name": bank_name,
        "verified_bank_account_number": bank_account_number,
        "verified_bank_account_type": bank_account_type
    }


@router.post("/release")
def release_funds(
    data: ReleaseRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if not data.confirm:
        raise HTTPException(status_code=400, detail="Debes confirmar la liberación de fondos.")

    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    if not current_user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")

    # KYC Check
    if not current_user.is_kyc_verified:
        raise HTTPException(
            status_code=400,
            detail="Debes verificar tu identidad (KYC) antes de liberar fondos. Sube tus documentos en 'Mi Perfil'."
        )

    res = execute_user_release_to_vault(db, current_user)
    amount = res["released_total"]

    if amount <= 0:
        raise HTTPException(status_code=400, detail="No hay fondos disponibles para liberar hoy.")

    try:
        db.commit()
        db.refresh(current_user)
        return {
            "message": f"Se han liberado ${amount:,.2f} a tu Caja Fuerte.",
            "released_amount": amount,
            "breakdown": res["breakdown"],
            "new_bank_balance": current_user.bank_balance,
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/withdraw")
def request_withdrawal(
    data: WithdrawalCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    verify_transaction_pin(db, current_user, data.pin, action_label="el retiro a banco personal")

    # 0. Date Validation (America/Bogota)
    today = now_bogota()
    day = today.day
    exchange_rate = ExchangeRateService.get_internal_rate(db)
    if not ((13 <= day <= 16) or (23 <= day <= 26) or (3 <= day <= 6)):
        raise HTTPException(
            status_code=400,
            detail=f"Las solicitudes de retiro solo están habilitadas en las ventanas: 13-16, 23-26 y 03-06. Hoy es día {day}."
        )

    # KYC Check
    if not current_user.is_kyc_verified:
        raise HTTPException(
            status_code=400, 
            detail="Debes verificar tu identidad (KYC) antes de solicitar un retiro. Sube tus documentos en 'Mi Perfil'."
        )

    # Minimum Amount Check ($11 USD)
    if round(data.amount, 2) < BANK_WITHDRAWAL_MINIMUM_USD:
        min_cop = int(round(BANK_WITHDRAWAL_MINIMUM_USD * exchange_rate))
        raise HTTPException(
            status_code=400, 
            detail=f"El monto mínimo de retiro a Banco Personal es de ${BANK_WITHDRAWAL_MINIMUM_USD:.2f} USD (${min_cop:,} COP)."
        )

    # 1. Validate against BANK BALANCE (verified_balance) + Tiered System Usage Fee
    if data.amount <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0.")

    user_verified_exact = to_decimal(current_user.verified_balance or 0)
    verified_bal_dec = to_cents(user_verified_exact)
    req_amount_dec = to_cents(data.amount)
    verified_bal = float(verified_bal_dec)
    req_amount = float(req_amount_dec)
    system_fee_dec = to_cents(_calculate_system_usage_fee_usd(req_amount, exchange_rate=exchange_rate))
    system_fee_usd = float(system_fee_dec)
    total_required_dec = to_cents(req_amount_dec + system_fee_dec)
    total_required_usd = float(total_required_dec)

    if req_amount_dec > verified_bal_dec:
        raise HTTPException(status_code=400, detail=f"Saldo en Banco insuficiente (${verified_bal:.2f} USD). Asegúrate de tener los fondos en Banco listos para retirar.")

    try:
        # Si el usuario tiene saldo para cubrir monto + tarifa del sistema, se cobra la tarifa adicional.
        # Si el usuario ingresó exactamente todo su saldo disponible y no alcanza para la tarifa aparte,
        # se descuenta la tarifa del monto retirado para que pueda retirar el 100% de su saldo sin bloqueo.
        if total_required_dec <= verified_bal_dec:
            actual_deduct_dec = min(to_decimal(to_decimal(data.amount) + system_fee_dec), user_verified_exact)
            withdrawal_amount_dec = req_amount_dec
        else:
            actual_deduct_dec = user_verified_exact
            withdrawal_amount_dec = to_cents(verified_bal_dec - system_fee_dec)
            if withdrawal_amount_dec < to_cents(BANK_WITHDRAWAL_MINIMUM_USD):
                raise HTTPException(
                    status_code=400,
                    detail=f"Saldo insuficiente para cubrir el monto de retiro (${req_amount:.2f} USD) más la tarifa de uso del sistema (+${system_fee_usd:.2f} USD). Total requerido: ${total_required_usd:.2f} USD."
                )

        # Deduct pending POS Cash commissions if user is a merchant
        from backend.database.models.merchant import Merchant
        from backend.database.models.physical_transaction import PhysicalTransaction

        merchant_profile = db.query(Merchant).filter(Merchant.user_id == current_user.id).first()
        if merchant_profile:
            pending_txs = db.query(PhysicalTransaction).filter(
                PhysicalTransaction.merchant_id == merchant_profile.id,
                PhysicalTransaction.status == "pending_merchant_payment"
            ).all()

            total_pending_cop = sum(tx.commission_amount for tx in pending_txs)
            total_pending_usd_dec = to_decimal(total_pending_cop / exchange_rate)

            if total_pending_usd_dec > ZERO:
                if withdrawal_amount_dec >= total_pending_usd_dec:
                    withdrawal_amount_dec = to_cents(withdrawal_amount_dec - total_pending_usd_dec)
                    for tx in pending_txs:
                        tx.status = "paid_by_merchant"
                        tx.paid_at = utc_now()
                else:
                    raise HTTPException(status_code=400, detail=f"Tu deuda de comisiones por ventas en efectivo (${float(total_pending_usd_dec):.2f} USD) supera el monto que intentas retirar. Por favor liquida tu deuda primero o aumenta el monto de retiro.")

        withdrawal_amount = float(withdrawal_amount_dec)

        # Fetch compliance record for verified bank details
        from backend.database.models.compliance_record import ComplianceRecord
        kyc_record = db.query(ComplianceRecord).filter(ComplianceRecord.user_id == current_user.id).first()

        if kyc_record and kyc_record.bank_name and kyc_record.bank_account_number:
            verified_payment_info = (
                f"Banco: {kyc_record.bank_name} | "
                f"Cuenta: {kyc_record.bank_account_type or 'Ahorros'} No. {kyc_record.bank_account_number} | "
                f"Titular: {current_user.name} | "
                f"NIT/CC: {kyc_record.rut_nit or current_user.document_id}"
            )
        else:
            verified_payment_info = data.payment_info or "Información bancaria no encontrada."

        if system_fee_usd > 0:
            verified_payment_info += f" | Tarifa uso sistema: ${system_fee_usd:.2f} USD"

        # Create Request first to get its primary key for immutable ledger reference
        req = WithdrawalRequest(
            user_id=current_user.id,
            amount=withdrawal_amount,
            source_type="bank_withdrawal",
            status="pending",
            payment_info=verified_payment_info
        )
        db.add(req)
        db.flush()

        # Debit verified_balance via immutable double-entry ledger
        if actual_deduct_dec > ZERO:
            fee_portion = min(system_fee_dec, actual_deduct_dec)
            treasury_portion = to_decimal(actual_deduct_dec - fee_portion)
            legs = [
                LedgerLeg(
                    account_code="user_verified",
                    signed_amount=-actual_deduct_dec,
                    user=current_user,
                    description=f"Retiro a banco personal #{req.id}",
                )
            ]
            if fee_portion > ZERO:
                legs.append(
                    LedgerLeg(
                        account_code="system_fees",
                        signed_amount=fee_portion,
                        description=f"Tarifa de uso del sistema retiro #{req.id}",
                    )
                )
            if treasury_portion > ZERO:
                legs.append(
                    LedgerLeg(
                        account_code="system_treasury",
                        signed_amount=treasury_portion,
                        description=f"Obligación de pago retiro #{req.id}",
                    )
                )
            WalletLedgerService.post_journal(
                db,
                event_type="withdrawal_request",
                legs=legs,
                reference_type="withdrawal_request",
                reference_id=str(req.id),
                idempotency_key=f"withdrawal_request:{req.id}",
                description=f"Solicitud de retiro #{req.id}",
                actor_user_id=current_user.id,
            )

        db.commit()
        
        fee_msg = f" (Tarifa de uso del sistema aplicada: +${system_fee_usd:.2f} USD)." if system_fee_usd > 0 else "."
        return {
            "message": f"Solicitud de retiro por ${withdrawal_amount:.2f} USD enviada exitosamente{fee_msg} Se encuentra en validación y se hará efectiva en tu cuenta en un plazo de hasta 24 horas.",
            "new_bank_balance": current_user.verified_balance,
            "system_fee_usd": system_fee_usd,
            "withdrawal_amount": withdrawal_amount
        }
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


class WalletMsg(BaseModel):
    orderId: int
    pin: str
    payment_source: Optional[str] = None


@router.post("/pay-order")
def pay_order(
    payload: WalletMsg,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from backend.database.models.order import Order
    from backend.database.models.payment_transaction import PaymentTransaction
    from backend.mlm.services.payment_service import process_successful_payment

    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    verify_transaction_pin(db, current_user, payload.pin, action_label="el pago de tu orden")

    # 2. Get Order (under FOR UPDATE lock)
    order = db.query(Order).filter(Order.id == payload.orderId).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado.")
    
    if order.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No autorizado.")

    # Check status
    if order.status in ["paid", "completado", "enviado", "pendiente_envio"]:
        raise HTTPException(status_code=400, detail="Este pedido ya ha sido pagado.")

    # 3. Check Balance
    exchange_rate = ExchangeRateService.get_internal_rate(db)
    amount_dec = to_decimal(order.total_usd)

    # SAFETY: Force recalculation if total_usd is missing or zero
    if amount_dec <= ZERO and to_decimal(order.total_cop) > ZERO:
        amount_dec = to_decimal(to_decimal(order.total_cop) / to_decimal(exchange_rate))

    if amount_dec <= ZERO:
        raise HTTPException(status_code=400, detail="Monto del pedido inválido (0 USD). Contacte soporte.")

    source = (payload.payment_source or getattr(order, "payment_method", "") or "wallet_bank").lower()
    loyalty_dec = to_decimal(current_user.purchase_balance or 0)
    verified_dec = to_decimal(current_user.verified_balance or 0)
    vault_dec = to_decimal(current_user.bank_balance or 0)
    amount_to_deduct = float(amount_dec)

    if source in ["loyalty_bag", "bolsa_fidelizacion", "purchase_balance"]:
        if to_cents(loyalty_dec) < to_cents(amount_dec):
            loyalty_bal = float(loyalty_dec)
            raise HTTPException(
                status_code=400,
                detail=f"Saldo insuficiente en Bolsa de Fidelización TEI. Tienes ${loyalty_bal:.2f} USD (${loyalty_bal*exchange_rate:,.0f} COP) y necesitas ${amount_to_deduct:.2f} USD (${amount_to_deduct*exchange_rate:,.0f} COP)."
            )
    else:
        total_usable = float(to_cents(verified_dec + vault_dec + loyalty_dec))
        if to_cents(verified_dec + vault_dec + loyalty_dec) < to_cents(amount_dec):
            raise HTTPException(status_code=400, detail=f"Saldo insuficiente en Banco TEI. Tienes ${total_usable:.2f} USD, necesitas ${amount_to_deduct:.2f} USD.")

    try:
        provider_used = "wallet_bank"
        legs = []
        if source in ["loyalty_bag", "bolsa_fidelizacion", "purchase_balance"]:
            deduct_loyalty = min(amount_dec, loyalty_dec)
            if deduct_loyalty > ZERO:
                legs.append(
                    LedgerLeg(
                        account_code="user_purchase",
                        signed_amount=-deduct_loyalty,
                        user=current_user,
                        description=f"Pago Orden #{order.id} con Bolsa de Fidelización",
                    )
                )
            total_debited_dec = deduct_loyalty
            provider_used = "loyalty_bag"
        else:
            rem = amount_dec
            deduct_verified = min(verified_dec, rem)
            rem = to_decimal(rem - deduct_verified)
            deduct_vault = min(vault_dec, rem)
            rem = to_decimal(rem - deduct_vault)
            deduct_loyalty = min(loyalty_dec, rem)
            total_debited_dec = to_decimal(deduct_verified + deduct_vault + deduct_loyalty)

            if deduct_verified > ZERO:
                legs.append(
                    LedgerLeg(
                        account_code="user_verified",
                        signed_amount=-deduct_verified,
                        user=current_user,
                        description=f"Pago Orden #{order.id} desde Banco TEI",
                    )
                )
            if deduct_vault > ZERO:
                legs.append(
                    LedgerLeg(
                        account_code="user_vault",
                        signed_amount=-deduct_vault,
                        user=current_user,
                        description=f"Pago Orden #{order.id} desde Caja Fuerte",
                    )
                )
            if deduct_loyalty > ZERO:
                legs.append(
                    LedgerLeg(
                        account_code="user_purchase",
                        signed_amount=-deduct_loyalty,
                        user=current_user,
                        description=f"Pago Orden #{order.id} desde Bolsa de Fidelización",
                    )
                )

        if total_debited_dec > ZERO:
            legs.append(
                LedgerLeg(
                    account_code="system_treasury",
                    signed_amount=total_debited_dec,
                    description=f"Ingreso tesorería por Orden #{order.id}",
                )
            )
            WalletLedgerService.post_journal(
                db,
                event_type="order_payment",
                legs=legs,
                reference_type="order",
                reference_id=str(order.id),
                idempotency_key=f"order_wallet_payment:{order.id}",
                description=f"Pago Orden #{order.id} ({provider_used})",
                actor_user_id=current_user.id,
            )

        deducted_float = float(total_debited_dec)
        # 5. Create Transaction Record
        tx = PaymentTransaction(
            order_id=order.id,
            provider=provider_used,
            amount=deducted_float,
            currency="USD",
            status="approved",
            metadata_json={"deducted_usd": deducted_float, "original_cop": float(order.total_cop or 0.0), "source": provider_used}
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        
        # 6. Process Payment (Trigger Commissions, Update Order Status)
        process_successful_payment(db, order.id, tx.id)
        
        return {
            "success": True,
            "message": "Pago realizado con éxito con Bolsa de Fidelización TEI." if provider_used == "loyalty_bag" else "Pago realizado con éxito.",
            "new_balance": current_user.verified_balance,
            "new_loyalty_balance": current_user.purchase_balance
        }

    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/withholding/history")
def get_withholding_history(
    response: Response,
    year: Optional[int] = Query(default=None, ge=2020, le=2100),
    limit: Optional[int] = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    paginated: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Returns the withholding deduction history for the current user with optional pagination."""
    eff_limit, eff_offset = resolve_pagination(limit, offset, paginated)

    base_query = db.query(WithholdingRecord).filter(
        WithholdingRecord.user_id == current_user.id
    )
    if year is not None:
        base_query = base_query.filter(WithholdingRecord.fiscal_year == year)

    total = base_query.with_entities(func.count(WithholdingRecord.id)).scalar() or 0
    data_query = base_query.order_by(
        WithholdingRecord.created_at.desc(), WithholdingRecord.id.desc()
    )
    if eff_offset > 0:
        data_query = data_query.offset(eff_offset)
    if eff_limit is not None:
        data_query = data_query.limit(eff_limit)

    records = data_query.all()

    items = [
        {
            "id": r.id,
            "fiscal_year": r.fiscal_year,
            "release_type": r.release_type,
            "gross_amount": float(r.gross_amount or 0),
            "retefuente_pct": float(r.retefuente_pct or 0),
            "retefuente_amount": float(r.retefuente_amount or 0),
            "reteica_pct": float(r.reteica_pct or 0),
            "reteica_amount": float(r.reteica_amount or 0),
            "total_withheld": float(r.total_withheld or 0),
            "net_amount": float(r.net_amount or 0),
            "city": r.city,
            "country": r.country,
            "date": r.created_at,
        }
        for r in records
    ]

    apply_pagination_headers(
        response,
        total=total,
        limit=eff_limit,
        offset=eff_offset,
        count_returned=len(items),
    )
    if paginated:
        return build_paginated_payload(
            items,
            total=total,
            limit=eff_limit,
            offset=eff_offset,
        )
    return items


@router.get("/withholding/certificate/{year}")
def get_withholding_certificate(
    year: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Returns the annual withholding summary for the user.
    Available from January of the following fiscal year.
    Used by the frontend to render the downloadable certificate.
    """
    current_year = now_bogota().year

    # Certificate only available for completed fiscal years
    if year >= current_year:
        from fastapi import HTTPException
        raise HTTPException(
            status_code=400,
            detail=f"El certificado del año {year} estará disponible a partir de enero del {year + 1}."
        )

    records = db.query(WithholdingRecord).filter(
        WithholdingRecord.user_id == current_user.id,
        WithholdingRecord.fiscal_year == year
    ).order_by(WithholdingRecord.created_at.asc()).all()

    total_gross = sum(r.gross_amount for r in records)
    total_retefuente = sum(r.retefuente_amount for r in records)
    total_reteica = sum(r.reteica_amount for r in records)
    total_withheld = sum(r.total_withheld for r in records)
    total_net = sum(r.net_amount for r in records)

    return {
        "fiscal_year": year,
        "user": {
            "id": current_user.id,
            "name": current_user.name,
            "document_id": current_user.document_id,
            "email": current_user.email,
            "country": current_user.country,
            "city": current_user.city,
        },
        "company": {
            "name": "TEI S.A.S. — Tu Empresa Internacional",
            "nit": "902045325-4",
            "address": "Colombia",
        },
        "summary": {
            "total_gross_income": round(total_gross, 2),
            "total_retefuente": round(total_retefuente, 2),
            "total_reteica": round(total_reteica, 2),
            "total_withheld": round(total_withheld, 2),
            "total_net_received": round(total_net, 2),
        },
        "transactions": [
            {
                "date": r.created_at,
                "release_type": r.release_type,
                "gross_amount": r.gross_amount,
                "retefuente_pct": r.retefuente_pct,
                "retefuente_amount": r.retefuente_amount,
                "reteica_pct": r.reteica_pct,
                "reteica_amount": r.reteica_amount,
                "net_amount": r.net_amount,
            }
            for r in records
        ],
        "generated_at": now_bogota().isoformat(),
    }
