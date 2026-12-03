from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime, timedelta, date
from pydantic import BaseModel
from typing import Optional
from backend.database.connection import get_db
from backend.utils.auth import get_current_user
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
)

router = APIRouter()


@router.get("/summary")
def get_wallet_summary(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # 0. Auto-Release Logic (Triggered on View)
    # Check if today is a payment day (or after) and move funds if eligible
    try:
        today_day = datetime.now().day
        today_month = datetime.now().month
        today_year = datetime.now().year
        
        auto_release_made = False
        
        now = datetime.now()
        
        # Matrix y Viajes (Día 11+) -> Cutoff: Día 11 del mes actual 00:01:00
        cutoff_matrix = datetime(today_year, today_month, 11, 0, 1, 0)
        if now >= cutoff_matrix:
            cutoff = cutoff_matrix
            matrix_total = db.query(func.sum(MatrixCommission.amount))\
                .filter(MatrixCommission.user_id == user.id, MatrixCommission.created_at <= cutoff).scalar() or 0.0
            
            pending_matrix = matrix_total - (user.released_matrix or 0.0)
            pending_matrix = min(pending_matrix, user.available_balance or 0.0)
            
            if pending_matrix > 0:
                user.bank_balance = (user.bank_balance or 0.0) + pending_matrix
                user.released_matrix = (user.released_matrix or 0.0) + pending_matrix
                user.available_balance -= pending_matrix
                if user.available_balance < 0: user.available_balance = 0
                auto_release_made = True

        # Binario Millonario (Día 21+) -> Cutoff: Día 21 del mes actual 00:01:00
        cutoff_millionaire = datetime(today_year, today_month, 21, 0, 1, 0)
        if now >= cutoff_millionaire:
             cutoff = cutoff_millionaire
             millionaire_total = db.query(func.sum(BinaryCommission.commission_amount))\
                .filter(BinaryCommission.user_id == user.id, 
                        BinaryCommission.type == 'millionaire_level_bonus',
                        BinaryCommission.created_at <= cutoff).scalar() or 0.0
                        
             pending_millionaire = millionaire_total - (user.released_millionaire or 0.0)
             pending_millionaire = min(pending_millionaire, user.available_balance or 0.0)
             
             if pending_millionaire > 0:
                user.bank_balance = (user.bank_balance or 0.0) + pending_millionaire
                user.released_millionaire = (user.released_millionaire or 0.0) + pending_millionaire
                user.available_balance -= pending_millionaire
                if user.available_balance < 0: user.available_balance = 0
                auto_release_made = True

        # Cierre General y Unilevel (Día 01+) -> Cutoff: Día 01 del mes actual 00:01:00
        cutoff_general = datetime(today_year, today_month, 1, 0, 1, 0)
        if now >= cutoff_general:
            cutoff = cutoff_general
            
            # Binary Normal
            bin_gen = db.query(func.sum(BinaryCommission.commission_amount))\
                .filter(BinaryCommission.user_id == user.id, 
                        BinaryCommission.type != 'millionaire_level_bonus',
                        BinaryCommission.created_at <= cutoff).scalar() or 0.0
            
            # Binary Global
            bin_global = db.query(func.sum(BinaryGlobalCommission.commission_amount))\
                .filter(BinaryGlobalCommission.user_id == user.id,
                        BinaryGlobalCommission.paid_at <= cutoff).scalar() or 0.0
            
            uni_gen = db.query(func.sum(UnilevelCommission.commission_amount))\
                .filter(UnilevelCommission.user_id == user.id, UnilevelCommission.created_at <= cutoff).scalar() or 0.0
                
            spon_gen = db.query(func.sum(SponsorshipCommission.commission_amount))\
                .filter(SponsorshipCommission.sponsor_id == user.id, SponsorshipCommission.created_at <= cutoff).scalar() or 0.0
                
            pool_gen = db.query(func.sum(GlobalPoolPayout.amount))\
                .filter(GlobalPoolPayout.user_id == user.id, GlobalPoolPayout.created_at <= cutoff).scalar() or 0.0
            
            # Rank (Qualified)
            rank_gen = sum(qr.rank.reward_amount for qr in db.query(UserQualifiedRank)
                           .filter(UserQualifiedRank.user_id == user.id, UserQualifiedRank.achieved_at <= cutoff).all() 
                           if qr.rank and qr.rank.reward_amount)
            
            total_general = bin_gen + bin_global + uni_gen + spon_gen + pool_gen + rank_gen
            pending_general = total_general - (user.released_general or 0.0)
            pending_general = min(pending_general, user.available_balance or 0.0)
            
            if pending_general > 0:
                user.bank_balance = (user.bank_balance or 0.0) + pending_general
                user.released_general = (user.released_general or 0.0) + pending_general
                user.available_balance -= pending_general
                if user.available_balance < 0: user.available_balance = 0
                auto_release_made = True
                
        if auto_release_made:
            db.commit()
            db.refresh(user)
            
    except Exception as e:
        print(f"Auto-release error: {e}")
        db.rollback()

    # 1. Frozen Balance Sum & Details
    frozen_records = db.query(FrozenBalance).filter(
        FrozenBalance.user_id == user.id,
        FrozenBalance.status == "locked"
    ).all()
    
    frozen_sum = sum(r.amount for r in frozen_records)
    
    frozen_details = [{
        "amount": r.amount,
        "frozen_until": r.frozen_until,
        "reason": r.reason,
        "days_remaining": (r.frozen_until - datetime.utcnow()).days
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
    binary_data.sort(key=lambda x: x["date"], reverse=True)

    # 3. Binary Millionaire Commissions
    millionaire_commissions = db.query(BinaryCommission).filter(
        BinaryCommission.user_id == user.id,
        BinaryCommission.type == 'millionaire_level_bonus'
    ).all()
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
    ).all()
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
        UnilevelCommission.type.in_(['matching', 'physical_matching'])
    ).all()
    matching_total = sum(c.commission_amount for c in matching_commissions)
    matching_data = [{
        "amount": c.commission_amount,
        "sale_amount": c.sale_amount,
        "date": c.created_at
    } for c in matching_commissions]

    # 6. Forced Matrix Rewards
    matrix_commissions = db.query(MatrixCommission).filter(MatrixCommission.user_id == user.id).all()
    matrix_total = sum(c.amount for c in matrix_commissions)
    matrix_data = [{
        "amount": c.amount,
        "matrix_level": c.matrix_id, # Using matrix_id as level/type identifier
        "reward_type": c.reason,
        "date": c.created_at
    } for c in matrix_commissions]

    # 7. Qualified Ranks Bonuses (Bonos por Matrices Cerradas)
    qualified_ranks = db.query(UserQualifiedRank).filter(UserQualifiedRank.user_id == user.id).all()
    qualified_total = sum(qr.rank.reward_amount for qr in qualified_ranks if qr.rank and qr.rank.reward_amount)
    qualified_data = [{
        "rank": qr.rank.name,
        "reward": qr.rank.reward_amount,
        "date": qr.achieved_at
    } for qr in qualified_ranks if qr.rank]

    # 8. Honor Ranks Bonuses (Bonos por Rangos de Honor)
    honor_ranks = db.query(UserHonor).filter(UserHonor.user_id == user.id).all()
    honor_data = [{
        "rank": hr.rank.name,
        "reward": hr.rank.reward_description,
        "date": hr.achieved_at
    } for hr in honor_ranks if hr.rank]

    # 9. Global Pool Commissions
    # Join Payout -> Distribution to get rank info
    pool_commissions = db.query(GlobalPoolPayout, GlobalPoolDistribution).join(
        GlobalPoolDistribution, GlobalPoolPayout.distribution_id == GlobalPoolDistribution.id
    ).filter(GlobalPoolPayout.user_id == user.id).all()
    
    pool_total = sum(pc[0].amount for pc in pool_commissions)
    pool_data = [{
        "amount": pc[0].amount,
        "rank": pc[1].rank_name,
        "period": pc[1].distribution_date.strftime("%Y-%m"), 
        "date": pc[0].created_at
    } for pc in pool_commissions]

    # 10. Sponsorship Commissions ($9.7 per direct referral)
    sponsorship_commissions = db.query(SponsorshipCommission).filter(
        SponsorshipCommission.sponsor_id == user.id
    ).all()
    sponsorship_total = sum(sc.commission_amount for sc in sponsorship_commissions if sc.status == 'paid')
    sponsorship_data = []
    for sc in sponsorship_commissions:
        new_member = db.query(User).filter(User.id == sc.new_member_id).first()
        sponsorship_data.append({
            "amount": sc.commission_amount,
            "new_member_name": new_member.name if new_member else "Unknown",
            "package_amount": sc.package_amount,
            "date": sc.created_at,
            "status": sc.status
        })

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

    return {
        "available_balance": user.available_balance or 0,
        "bank_balance": user.bank_balance or 0,          # 🟡 Caja Fuerte
        "verified_balance": user.verified_balance or 0,  # 🟢 Banco (requiere KYC + $50)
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
                "transactions": binary_data,
                "count": len(binary_commissions) + len(binary_global_commissions)
            },
            "binary_millionaire": {
                "total": float(millionaire_total),
                "transactions": millionaire_data,
                "count": len(millionaire_commissions)
            },
            "unilevel": {
                "total": float(unilevel_total),
                "transactions": unilevel_data,
                "count": len(unilevel_commissions)
            },
            "matching_bonus": {
                "total": float(matching_total),
                "transactions": matching_data,
                "count": len(matching_commissions)
            },
            "forced_matrix": {
                "total": float(matrix_total),
                "transactions": matrix_data,
                "count": len(matrix_commissions)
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
                "transactions": pool_data,
                "count": len(pool_commissions)
            },
            "sponsorship": {
                "total": float(sponsorship_total),
                "transactions": sponsorship_data,
                "count": len(sponsorship_commissions)
            }
        },
        
        # Legacy fields for compatibility
        "qualified_ranks": qualified_data,
        "honor_ranks": honor_data,
        "global_pool": pool_data
    }


@router.get("/withdrawal-status")
def get_withdrawal_status(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Returns the status of withdrawals:
    - active_window: bool (if today is within 13-16, 23-26, 3-6)
    - max_withdrawable: float (user.verified_balance)
    - message: string
    """
    today = datetime.now().day
    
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

    gross = round(current_user.bank_balance or 0.0, 4)

    # 2. Check minimum
    if round(gross, 2) < BANK_TRANSFER_MINIMUM_USD:
        raise HTTPException(
            status_code=400,
            detail=f"El saldo en Caja Fuerte debe ser de al menos ${BANK_TRANSFER_MINIMUM_USD:.2f} USD ($49.500 COP) para transferir al Banco. "
                   f"Tu saldo actual es ${gross:.2f} USD."
        )

    # 3. Apply withholding (ReteFuente + ReteICA)
    today_year = datetime.now().year
    net_amount = _apply_withholding(db, current_user, gross, 'vault_to_bank', today_year)

    # 4. Move funds
    current_user.bank_balance = 0.0
    current_user.verified_balance = round((current_user.verified_balance or 0.0) + net_amount, 4)

    db.commit()
    db.refresh(current_user)

    withheld = round(gross - net_amount, 4)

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
    today = datetime.now()
    day = today.day
    
    active_window = None
    available_to_release = 0.0
    source_name = ""
    cutoff = None
    
    # 1. Determine Window
    if day == 11:
        active_window = "matrix"
        source_name = "Ganancias de Matrices y Viajes"
        cutoff = datetime(today.year, today.month, 11, 0, 1, 0)
    elif day == 21:
        active_window = "millionaire"
        source_name = "Bono Binario Millonario"
        cutoff = datetime(today.year, today.month, 21, 0, 1, 0)
    elif day == 1:
        active_window = "general"
        source_name = "Ganancias Generales y Unilevel"
        cutoff = datetime(today.year, today.month, 1, 0, 1, 0)
        
    # 2. Calculate Available to Release
    if active_window:
        total_earned_source = 0.0
        already_released = 0.0
        
        if active_window == "matrix":
            total_earned_source = db.query(func.sum(MatrixCommission.amount))\
                .filter(MatrixCommission.user_id == current_user.id, MatrixCommission.created_at <= cutoff).scalar() or 0.0
            already_released = current_user.released_matrix or 0.0
                
        elif active_window == "millionaire":
            total_earned_source = db.query(func.sum(BinaryCommission.commission_amount))\
                .filter(BinaryCommission.user_id == current_user.id, 
                        BinaryCommission.type == 'millionaire_level_bonus',
                        BinaryCommission.created_at <= cutoff).scalar() or 0.0
            already_released = current_user.released_millionaire or 0.0
                        
        elif active_window == "general":
            # Binary Normal
            bin_gen = db.query(func.sum(BinaryCommission.commission_amount))\
                .filter(BinaryCommission.user_id == current_user.id, 
                        BinaryCommission.type != 'millionaire_level_bonus',
                        BinaryCommission.created_at <= cutoff).scalar() or 0.0
            # Binary Global
            bin_global = db.query(func.sum(BinaryGlobalCommission.commission_amount))\
                .filter(BinaryGlobalCommission.user_id == current_user.id,
                        BinaryGlobalCommission.paid_at <= cutoff).scalar() or 0.0
            # Unilevel
            uni_gen = db.query(func.sum(UnilevelCommission.commission_amount))\
                .filter(UnilevelCommission.user_id == current_user.id,
                        UnilevelCommission.created_at <= cutoff).scalar() or 0.0
            # Sponsorship
            spon_gen = db.query(func.sum(SponsorshipCommission.commission_amount))\
                .filter(SponsorshipCommission.sponsor_id == current_user.id,
                        SponsorshipCommission.created_at <= cutoff).scalar() or 0.0
            # Global Pool
            pool_gen = db.query(func.sum(GlobalPoolPayout.amount))\
                .filter(GlobalPoolPayout.user_id == current_user.id,
                        GlobalPoolPayout.created_at <= cutoff).scalar() or 0.0
            # Ranks
            rank_gen = sum(qr.rank.reward_amount for qr in db.query(UserQualifiedRank)
                           .filter(UserQualifiedRank.user_id == current_user.id, UserQualifiedRank.achieved_at <= cutoff).all() 
                           if qr.rank and qr.rank.reward_amount)
            
            total_earned_source = bin_gen + bin_global + uni_gen + spon_gen + pool_gen + rank_gen
            already_released = current_user.released_general or 0.0

        # Delta
        available_to_release = total_earned_source - already_released
        if available_to_release < 0: available_to_release = 0
        
        # Security cap: Cannot release more than global wallet balance
        available_to_release = min(available_to_release, current_user.available_balance or 0.0)
        
        if available_to_release > 0:
            msg = f"Hoy es día {day}. Puedes LIBERAR {source_name}."
        else:
            msg = f"Hoy es día {day}. No tienes nuevas ganancias de {source_name} para liberar."
            
    else:
        # Check when is next
        if day < 11: next_date = 11
        elif day < 21: next_date = 21
        else: next_date = "1 del próximo mes"
        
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

    now_utc = datetime.utcnow()
    is_pin_locked = bool(current_user.pin_locked_until and current_user.pin_locked_until > now_utc)
    pin_locked_hours = max(1, math.ceil((current_user.pin_locked_until - now_utc).total_seconds() / 3600)) if is_pin_locked else 0

    # Calculate 24h P2P transfers sent by this user
    since_24h = now_utc - timedelta(hours=24)
    transferred_today_usd = float(
        db.query(func.sum(WalletTransfer.amount)).filter(
            WalletTransfer.sender_id == current_user.id,
            WalletTransfer.transfer_type == "p2p",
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
        "transferable_balance": float(f"{verified_bal + avail_bal:.2f}"),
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
    from fastapi import HTTPException
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    
    # KYC Check
    if not current_user.is_kyc_verified:
        raise HTTPException(
            status_code=400, 
            detail="Debes verificar tu identidad (KYC) antes de liberar fondos. Sube tus documentos en 'Mi Perfil'."
        )

    status = get_release_status(db, current_user)
    amount = status["available_to_release"]
    window = status["active_window"]
    
    if not window or amount <= 0:
         raise HTTPException(status_code=400, detail="No hay fondos disponibles para liberar hoy.")
         
    try:
        # Move funds logic
        current_user.bank_balance = (current_user.bank_balance or 0.0) + amount
        current_user.available_balance = max(0.0, (current_user.available_balance or 0.0) - amount)
        
        if window == "matrix":
            current_user.released_matrix = (current_user.released_matrix or 0.0) + amount
        elif window == "millionaire":
            current_user.released_millionaire = (current_user.released_millionaire or 0.0) + amount
        elif window == "general":
            current_user.released_general = (current_user.released_general or 0.0) + amount
            
        db.commit()
        
        return {"message": f"Se han liberado ${amount:,.2f} a tu Caja Fuerte.", "new_bank_balance": current_user.bank_balance}

    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/withdraw")
def request_withdrawal(
    data: WithdrawalCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from fastapi import HTTPException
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
            detail=f"Seguridad Activada: Tu función de retiros ha sido bloqueada temporalmente por registrar 3 intentos fallidos con tu Segunda Clave. Podrás intentar nuevamente en {time_msg}."
        )

    # Si el tiempo de bloqueo ya expiró, restablecer contador de intentos
    if pin_locked_until and pin_locked_until <= now_utc:
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()

    from backend.routers.auth import pwd_context
    if not current_user.transaction_pin:
        raise HTTPException(status_code=400, detail="Debes configurar tu Segunda Clave de Retiros (PIN) en la sección de Seguridad antes de retirar.")
    if not data.pin or not data.pin.strip():
        raise HTTPException(status_code=400, detail="La Segunda Clave de Retiros es requerida para validar la transacción.")
    if not pwd_context.verify(data.pin.strip(), current_user.transaction_pin):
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
                detail=f"Segunda Clave incorrecta. Te queda(n) {attempts_left} intento(s) antes de que la función de retiros sea bloqueada por 24 horas."
            )

    # Si la clave fue correcta, reiniciar contador de fallos
    if getattr(current_user, "pin_failed_attempts", 0):
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()

    # 0. Date Validation
    today = datetime.now()
    day = today.day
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

    # Minimum Amount Check ($11 USD / $49,500 COP)
    if round(data.amount, 2) < BANK_WITHDRAWAL_MINIMUM_USD:
        raise HTTPException(
            status_code=400, 
            detail=f"El monto mínimo de retiro a Banco Personal es de ${BANK_WITHDRAWAL_MINIMUM_USD:.2f} USD ($49.500 COP)."
        )

    # 1. Validate against BANK BALANCE (verified_balance) + Tiered System Usage Fee
    if data.amount <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a 0.")
        
    verified_bal = round(current_user.verified_balance or 0.0, 2)
    req_amount = round(data.amount, 2)
    system_fee_usd = _calculate_system_usage_fee_usd(req_amount)
    total_required_usd = round(req_amount + system_fee_usd, 2)

    if req_amount > verified_bal:
        raise HTTPException(status_code=400, detail=f"Saldo en Banco insuficiente (${verified_bal:.2f} USD). Asegúrate de tener los fondos en Banco listos para retirar.")

    try:
        # Si el usuario tiene saldo para cubrir monto + tarifa del sistema, se cobra la tarifa adicional.
        # Si el usuario ingresó exactamente todo su saldo disponible y no alcanza para la tarifa aparte,
        # se descuenta la tarifa del monto retirado para que pueda retirar el 100% de su saldo sin bloqueo.
        if total_required_usd <= verified_bal:
            actual_deduct = min(round(data.amount + system_fee_usd, 4), current_user.verified_balance or 0.0)
            withdrawal_amount = round(data.amount, 2)
        else:
            actual_deduct = current_user.verified_balance or 0.0
            withdrawal_amount = round(verified_bal - system_fee_usd, 2)
            if withdrawal_amount < BANK_WITHDRAWAL_MINIMUM_USD:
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
            total_pending_usd = total_pending_cop / 4500.0
            
            if total_pending_usd > 0:
                if withdrawal_amount >= total_pending_usd:
                    withdrawal_amount = round(withdrawal_amount - total_pending_usd, 2)
                    # Mark as paid
                    for tx in pending_txs:
                        tx.status = "paid_by_merchant"
                        tx.paid_at = datetime.now()
                else:
                    raise HTTPException(status_code=400, detail=f"Tu deuda de comisiones por ventas en efectivo (${total_pending_usd:.2f} USD) supera el monto que intentas retirar. Por favor liquida tu deuda primero o aumenta el monto de retiro.")

        # Deduct from verified_balance (Banco)
        current_user.verified_balance = max(0.0, round((current_user.verified_balance or 0.0) - actual_deduct, 4))
        
        # Fetch compliance record for verified bank details
        from backend.database.models.compliance_record import ComplianceRecord
        kyc_record = db.query(ComplianceRecord).filter(ComplianceRecord.user_id == current_user.id).first()
        
        verified_payment_info = ""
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

        # Create Request
        req = WithdrawalRequest(
            user_id=current_user.id,
            amount=withdrawal_amount,
            source_type="bank_withdrawal",
            status="pending",
            payment_info=verified_payment_info
        )
        db.add(req)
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
    from fastapi import HTTPException
    from backend.routers.auth import pwd_context
    from backend.database.models.order import Order
    from backend.database.models.payment_transaction import PaymentTransaction
    from backend.mlm.services.payment_service import process_successful_payment

    import math
    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()

    # 1. Verify PIN with 3-attempt 24h lockout
    now_utc = datetime.utcnow()
    pin_locked_until = getattr(current_user, "pin_locked_until", None)
    if pin_locked_until and pin_locked_until > now_utc:
        remaining_seconds = (pin_locked_until - now_utc).total_seconds()
        remaining_hours = max(1, math.ceil(remaining_seconds / 3600))
        raise HTTPException(
            status_code=403,
            detail=f"Seguridad Activada: Las transacciones con Segunda Clave están bloqueadas por 3 intentos fallidos. Intenta nuevamente en {remaining_hours} hora(s)."
        )
    if pin_locked_until and pin_locked_until <= now_utc:
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()

    if not current_user.transaction_pin:
        raise HTTPException(status_code=400, detail="No tienes configurada tu Segunda Clave (PIN de Transacciones).")
    
    if not payload.pin or not pwd_context.verify(payload.pin.strip(), current_user.transaction_pin):
        failed_count = (getattr(current_user, "pin_failed_attempts", 0) or 0) + 1
        current_user.pin_failed_attempts = failed_count
        if failed_count >= 3:
            current_user.pin_locked_until = now_utc + timedelta(hours=24)
            db.commit()
            raise HTTPException(
                status_code=403,
                detail="Has superado el límite de 3 intentos fallidos con tu Segunda Clave. Por seguridad, las transacciones han sido bloqueadas por 24 horas."
            )
        attempts_left = 3 - failed_count
        db.commit()
        raise HTTPException(status_code=400, detail=f"Segunda Clave (PIN de transacciones) incorrecta. Te queda(n) {attempts_left} intento(s).")

    if getattr(current_user, "pin_failed_attempts", 0):
        current_user.pin_failed_attempts = 0
        current_user.pin_locked_until = None
        db.commit()

    # 2. Get Order
    order = db.query(Order).filter(Order.id == payload.orderId).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado.")
    
    if order.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="No autorizado.")

    # Check status
    if order.status in ["paid", "completado", "enviado", "pendiente_envio"]:
        raise HTTPException(status_code=400, detail="Este pedido ya ha sido pagado.")

    # 3. Check Balance
    amount_to_deduct = order.total_usd

    # SAFETY: Force recalculation if total_usd is missing or zero
    if amount_to_deduct <= 0 and order.total_cop > 0:
         amount_to_deduct = order.total_cop / 4500.0
    
    if amount_to_deduct <= 0:
         raise HTTPException(status_code=400, detail="Monto del pedido inválido (0 USD). Contacte soporte.")

    source = (payload.payment_source or getattr(order, "payment_method", "") or "wallet_bank").lower()
    loyalty_bal = float(current_user.purchase_balance or 0.0)
    verified_bal = float(current_user.verified_balance or 0.0)
    vault_bal = float(current_user.bank_balance or 0.0)

    if source in ["loyalty_bag", "bolsa_fidelizacion", "purchase_balance"]:
        if round(loyalty_bal, 2) < round(amount_to_deduct, 2):
            raise HTTPException(
                status_code=400,
                detail=f"Saldo insuficiente en Bolsa de Fidelización TEI. Tienes ${loyalty_bal:.2f} USD (${loyalty_bal*4500:,.0f} COP) y necesitas ${amount_to_deduct:.2f} USD (${amount_to_deduct*4500:,.0f} COP)."
            )
    else:
        total_usable = round(verified_bal + vault_bal + loyalty_bal, 2)
        if total_usable < round(amount_to_deduct, 2):
            raise HTTPException(status_code=400, detail=f"Saldo insuficiente en Banco TEI. Tienes ${total_usable:.2f} USD, necesitas ${amount_to_deduct:.2f} USD.")

    try:
        provider_used = "wallet_bank"
        if source in ["loyalty_bag", "bolsa_fidelizacion", "purchase_balance"]:
            current_user.purchase_balance = max(0.0, round(loyalty_bal - amount_to_deduct, 4))
            provider_used = "loyalty_bag"
        else:
            # 4. Deduct Balance (prioritize verified_balance, then bank_balance, then purchase_balance)
            if verified_bal >= amount_to_deduct:
                current_user.verified_balance = max(0.0, round(verified_bal - amount_to_deduct, 4))
            elif (verified_bal + vault_bal) >= amount_to_deduct:
                rem = round(amount_to_deduct - verified_bal, 4)
                current_user.verified_balance = 0.0
                current_user.bank_balance = max(0.0, round(vault_bal - rem, 4))
            else:
                rem = round(amount_to_deduct - verified_bal - vault_bal, 4)
                current_user.verified_balance = 0.0
                current_user.bank_balance = 0.0
                current_user.purchase_balance = max(0.0, round(loyalty_bal - rem, 4))
        
        # 5. Create Transaction Record
        tx = PaymentTransaction(
            order_id=order.id,
            provider=provider_used,
            amount=amount_to_deduct,
            currency="USD",
            status="approved",
            metadata_json={"deducted_usd": amount_to_deduct, "original_cop": order.total_cop, "source": provider_used}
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
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Returns the full withholding deduction history for the current user."""
    records = db.query(WithholdingRecord).filter(
        WithholdingRecord.user_id == current_user.id
    ).order_by(WithholdingRecord.created_at.desc()).all()

    return [
        {
            "id": r.id,
            "fiscal_year": r.fiscal_year,
            "release_type": r.release_type,
            "gross_amount": r.gross_amount,
            "retefuente_pct": r.retefuente_pct,
            "retefuente_amount": r.retefuente_amount,
            "reteica_pct": r.reteica_pct,
            "reteica_amount": r.reteica_amount,
            "total_withheld": r.total_withheld,
            "net_amount": r.net_amount,
            "city": r.city,
            "country": r.country,
            "date": r.created_at,
        }
        for r in records
    ]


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
    from datetime import datetime
    current_year = datetime.now().year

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
        "generated_at": datetime.now().isoformat(),
    }
