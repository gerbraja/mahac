from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime
from backend.database.connection import get_db
from backend.utils.auth import get_current_user, require_superadmin
from backend.database.models.user import User
from backend.database.models.qualified_rank import UserQualifiedRank
from backend.database.models.global_pool import GlobalPoolPayout
from backend.database.models.sponsorship import SponsorshipCommission
from backend.database.models.binary import BinaryCommission
from backend.database.models.unilevel import UnilevelCommission
from backend.database.models.binary_global import BinaryGlobalCommission
from backend.database.models.matrix import MatrixCommission
from backend.database.models.withholding import WithholdingRecord
from backend.routers.wallet_modules.common import (
    BANK_TRANSFER_MINIMUM_USD,
    _apply_withholding,
    _require_superadmin_debug_key,
    _verify_cron_or_admin,
)

router = APIRouter()


@router.get("/check-duplicates")
def check_duplicates(
    key: str,
    fix: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_superadmin_debug_key(current_user, key)
    
    # query duplicates
    # Use raw sql or sqlalchemy group by
    from sqlalchemy import func
    
    # Find sponsor_id, new_member_id with count > 1
    subq = db.query(
        SponsorshipCommission.sponsor_id, 
        SponsorshipCommission.new_member_id, 
        func.count('*').label('cnt')
    ).group_by(
        SponsorshipCommission.sponsor_id, 
        SponsorshipCommission.new_member_id
    ).having(func.count('*') > 1).all()
    
    duplicates = []
    
    for row in subq:
        sponsor_id = row.sponsor_id
        new_member_id = row.new_member_id
        count = row.cnt
        
        duplicates.append({
            "sponsor_id": sponsor_id,
            "new_member_id": new_member_id,
            "count": count
        })
        
        if fix:
            # Fetch all entries
            entries = db.query(SponsorshipCommission).filter(
                SponsorshipCommission.sponsor_id == sponsor_id,
                SponsorshipCommission.new_member_id == new_member_id
            ).order_by(SponsorshipCommission.id).all()
            
            # Keep first
            if len(entries) > 1:
                to_delete = entries[1:]
                
                user = db.query(User).filter(User.id == sponsor_id).first()
                
                for item in to_delete:
                    amount = item.commission_amount or 0.0
                    
                    # Deduct from balance 
                    if user and user.available_balance:
                         user.available_balance -= amount
                         if user.available_balance < 0:
                             user.available_balance = 0
                        
                    db.delete(item)
                    
                db.commit()
            
    return {"found_groups": len(duplicates), "duplicates": duplicates, "fixed": fix}


@router.get("/debug-inspector")
def debug_wallet_inspector(
    key: str,
    username: str = "admin",
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_superadmin_debug_key(current_user, key)
    
    user = db.query(User).filter(User.username == username).first()
    if not user:
        return {"error": "User not found"}

    # Raw Sums
    binary_sum = db.query(func.sum(BinaryCommission.commission_amount)).filter(BinaryCommission.user_id == user.id).scalar() or 0
    unilevel_sum = db.query(func.sum(UnilevelCommission.commission_amount)).filter(UnilevelCommission.user_id == user.id).scalar() or 0
    matrix_sum = db.query(func.sum(MatrixCommission.amount)).filter(MatrixCommission.user_id == user.id).scalar() or 0
    sponsor_sum = db.query(func.sum(SponsorshipCommission.commission_amount)).filter(SponsorshipCommission.sponsor_id == user.id).scalar() or 0
    
    # Base Response
    res = {
        "_version": "v3",
        "user": user.username,
        "balance_available": user.available_balance,
        "bank_balance": user.bank_balance,
        "verified_balance": user.verified_balance,
        "purchase_balance": user.purchase_balance,
        "total_earnings": user.total_earnings,
        "balance_crypto": user.crypto_balance,
        "raw_sums": {
            "binary": binary_sum,
            "binary_global": db.query(func.sum(BinaryGlobalCommission.commission_amount)).filter(BinaryGlobalCommission.user_id == user.id).scalar() or 0,
            "unilevel": unilevel_sum,
            "matrix": matrix_sum,
            "sponsor": sponsor_sum,
            "total_calc": binary_sum + unilevel_sum + matrix_sum + sponsor_sum
        },
        "sample_binary": [{"amount": c.commission_amount, "type": c.type, "date": str(c.created_at)} for c in db.query(BinaryCommission).filter(BinaryCommission.user_id == user.id).limit(10).all()],
        "sample_unilevel": [{"amount": c.commission_amount, "type": c.type} for c in db.query(UnilevelCommission).filter(UnilevelCommission.user_id == user.id).limit(5).all()],
        "sample_sponsorship": []
    }
    
    # Deep Debug Sponsorship
    try:
        spon_comm = db.query(SponsorshipCommission).filter(SponsorshipCommission.sponsor_id == user.id).limit(5).all()
        for sc in spon_comm:
            nm = db.query(User).filter(User.id == sc.new_member_id).first()
            if not nm:
                nm_name = "Unknown (User ID: {})".format(sc.new_member_id)
            else:
                nm_name = nm.name if nm.name else nm.username
                
            debug_entry = {
                "amount": sc.commission_amount,
                "status": sc.status,
                "nm_id": sc.new_member_id,
                "nm_name": nm_name
            }
            res["sample_sponsorship"].append(debug_entry)
    except Exception as e:
        res["sample_sponsorship"].append({"error": str(e)})

    return res


@router.get("/fix-duplicates")
def fix_duplicates(
    key: str,
    username: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_superadmin_debug_key(current_user, key)
    
    try:
        user = db.query(User).filter(User.username == username).first()
        if not user:
            return {"error": "User not found"}
            
        # Ensure balance is float
        if user.available_balance is None:
            user.available_balance = 0.0
            
        # Logic: Keep FIRST id for unique combination of (amount, type, date)
        deleted_count = 0
        
        # 1. Binary Duplicates
        all_binary = db.query(BinaryCommission).filter(BinaryCommission.user_id == user.id).order_by(BinaryCommission.id).all()
        seen = set()
        to_delete = []
        
        for c in all_binary:
            # Key: amount + type
            key = (c.commission_amount, c.type)
            if key in seen:
                to_delete.append(c.id)
            else:
                seen.add(key)
                
        if to_delete:
            db.query(BinaryCommission).filter(BinaryCommission.id.in_(to_delete)).delete(synchronize_session=False)
            deleted_count = len(to_delete)
            
            # Recalculate User Balance
            total_deleted_value = sum(c.commission_amount for c in all_binary if c.id in to_delete)
            user.available_balance -= float(total_deleted_value)
            if user.available_balance < 0: 
                user.available_balance = 0.0
            
            db.commit()
        
        return {
            "message": "Duplicates fixed",
            "deleted_count": deleted_count,
            "new_balance": user.available_balance
        }
    except Exception as e:
        db.rollback()
        import traceback
        return {"error": str(e), "trace": traceback.format_exc()}


@router.get("/fix-millionaire-currency")
def fix_millionaire_currency(
    key: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Migration: Divide 'millionaire_level_bonus' commissions by 4500.
    These were accidentally stored as COP but treated as USD.
    """
    _require_superadmin_debug_key(current_user, key)
    
    try:
        # 1. Find all inflated commissions
        # We assume anything > 10 USD (which would be 45,000 COP) is suspicious for this specific bonus type
        bad_commissions = db.query(BinaryCommission).filter(
            BinaryCommission.type == 'millionaire_level_bonus',
            BinaryCommission.commission_amount > 10  
        ).all()
        
        updated_count = 0
        users_affected = set()
        
        for c in bad_commissions:
            old_amount = c.commission_amount
            new_amount = old_amount / 4500.0
            
            # Update commission
            c.commission_amount = new_amount
            updated_count += 1
            
            # Update User Balance
            user = db.query(User).filter(User.id == c.user_id).first()
            if user:
                # We need to subtract the difference
                diff = old_amount - new_amount
                user.available_balance = (user.available_balance or 0.0) - diff
                if user.available_balance < 0: user.available_balance = 0.0
                
                user.total_earnings = (user.total_earnings or 0.0) - diff
                users_affected.add(user.username)
        
        db.commit()
        
        return {
            "message": "Millionaire currency fixed",
            "count": updated_count,
            "users_affected": list(users_affected)
        }
            
    except Exception as e:
        db.rollback()


@router.get("/sync-balance")
def sync_user_balance(
    key: str,
    username: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Force recalculate user's available_balance based on the sum of all their commissions.
    Removes 'phantom' balance.
    """
    _require_superadmin_debug_key(current_user, key)
    
    user = db.query(User).filter(User.username == username).first()
    if not user:
        return {"error": "User not found"}
        
    try:
        # Sum all sources
        binary_sum = db.query(func.sum(BinaryCommission.commission_amount)).filter(BinaryCommission.user_id == user.id).scalar() or 0
        binary_global_sum = db.query(func.sum(BinaryGlobalCommission.commission_amount)).filter(BinaryGlobalCommission.user_id == user.id).scalar() or 0
        unilevel_sum = db.query(func.sum(UnilevelCommission.commission_amount)).filter(UnilevelCommission.user_id == user.id).scalar() or 0
        matrix_sum = db.query(func.sum(MatrixCommission.amount)).filter(MatrixCommission.user_id == user.id).scalar() or 0
        sponsor_sum = db.query(func.sum(SponsorshipCommission.commission_amount)).filter(SponsorshipCommission.sponsor_id == user.id).scalar() or 0
        # Add other sources if they pay to available_balance (e.g. Pool, Matching, Ranks)
        # Note: Unilevel table handles Matching via 'type'. 
        global_pool_sum = db.query(func.sum(GlobalPoolPayout.amount)).filter(GlobalPoolPayout.user_id == user.id).scalar() or 0
        
        # Qualified/Honor ranks might be just records or paid? Assuming paid if in wallet.
        # Checking implementation: QualifiedRank has 'reward_amount'.
        qualified_sum = 0
        q_ranks = db.query(UserQualifiedRank).filter(UserQualifiedRank.user_id == user.id).all()
        for qr in q_ranks:
            if qr.rank and qr.rank.reward_amount:
                qualified_sum += qr.rank.reward_amount

        total_real_earnings = binary_sum + binary_global_sum + unilevel_sum + matrix_sum + sponsor_sum + global_pool_sum + qualified_sum
        
        old_balance = user.available_balance
        
        # Update User
        # NOTE: We assume 'available_balance' == 'total_earnings' - 'withdrawals'.
        # If there are withdrawals, we must account for them.
        # For now, assuming no withdrawals in this dev phase.
        user.available_balance = total_real_earnings
        user.total_earnings = total_real_earnings
        
        db.commit()
        
        return {
            "message": "Balance synced",
            "old_balance": old_balance,
            "new_balance": user.available_balance,
            "breakdown": {
                "binary": binary_sum,
                "unilevel": unilevel_sum,
                "matrix": matrix_sum,
                "sponsor": sponsor_sum,
                "pool": global_pool_sum,
                "ranks": qualified_sum
            }
        }
    except Exception as e:
        db.rollback()
        return {"error": str(e)}


@router.get("/fix-bank-zero")
def fix_bank_zero(
    key: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Emergency Fix: If Released Balance > 0 but Bank Balance is 0,
    restore Bank Balance to match Released Balance.
    """
    _require_superadmin_debug_key(current_user, key)
    
    try:
        users = db.query(User).all()
        fixed_count = 0
        details = []
        
        for user in users:
            released_total = (user.released_general or 0.0) + \
                             (user.released_matrix or 0.0) + \
                             (user.released_millionaire or 0.0)
            
            # If we have released funds history, they should be in the bank (if not withdrawn).
            # If Bank is 0, they are missing.
            if released_total > 0 and (user.bank_balance or 0.0) < released_total:
                old_bank = user.bank_balance
                user.bank_balance = released_total
                fixed_count += 1
                details.append(f"{user.username}: ${old_bank} -> ${released_total}")
        
        db.commit()
        return {
            "message": f"Fixed Bank Balances for {fixed_count} users",
            "details": details
        }
    except Exception as e:
        db.rollback()
        return {"error": str(e)}


@router.post("/debug-fix-currency")
def run_fix_currency_cleanup(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Temporary endpoint to fix currency commission issues.
    Superadmin only.
    """
    require_superadmin(current_user)
         
    try:
        from backend.fix_currency_commissions import fix_commissions
        fix_commissions(db)
        return {"message": "Cleanup executed successfully"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/debug-migrate-product")
def run_product_migration(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Temporary endpoint to run product table migration.
    Superadmin only.
    """
    require_superadmin(current_user)
         
    try:
        from sqlalchemy import text
        # Run raw SQL to ensure column exists
        db.execute(text("ALTER TABLE products ADD COLUMN IF NOT EXISTS direct_bonus_pv INTEGER DEFAULT 0"))
        db.commit()
        return {"message": "Migration executed successfully"}
    except Exception as e:
        db.rollback()
        # If error implies column exists, ignore
        if "already exists" in str(e):
             return {"message": "Column already exists"}
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/cron/process-releases")
def cron_process_releases(db: Session = Depends(get_db), _auth: bool = Depends(_verify_cron_or_admin)):
    """
    Cron job para ejecutarse periódicamente (programado para los días 11, 21 y 01 a las 00:01).
    Procesa todas las comisiones pendientes y las transfiere a Caja Fuerte si es día 11, 21 o 01.
    Si el usuario tiene KYC y supera el mínimo, transfiere automáticamente de Caja Fuerte a Banco (cobrando impuestos).
    """
    today = datetime.now()
    day = today.day
    
    if day not in [11, 21, 1]:
        return {"message": f"Hoy es día {day}. No es fecha de corte (11, 21, 01). No hay acción requerida."}
        
    active_window = "matrix" if day == 11 else "millionaire" if day == 21 else "general"
    cutoff = datetime(today.year, today.month, day, 0, 1, 0)
    
    users = db.query(User).all()
    processed_count = 0
    auto_transferred = 0
    
    for current_user in users:
        # 1. Liberar a Caja Fuerte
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
            bin_gen = db.query(func.sum(BinaryCommission.commission_amount))\
                .filter(BinaryCommission.user_id == current_user.id, 
                        BinaryCommission.type != 'millionaire_level_bonus',
                        BinaryCommission.created_at <= cutoff).scalar() or 0.0
            bin_global = db.query(func.sum(BinaryGlobalCommission.commission_amount))\
                .filter(BinaryGlobalCommission.user_id == current_user.id,
                        BinaryGlobalCommission.paid_at <= cutoff).scalar() or 0.0
            uni_gen = db.query(func.sum(UnilevelCommission.commission_amount))\
                .filter(UnilevelCommission.user_id == current_user.id,
                        UnilevelCommission.created_at <= cutoff).scalar() or 0.0
            spon_gen = db.query(func.sum(SponsorshipCommission.commission_amount))\
                .filter(SponsorshipCommission.sponsor_id == current_user.id,
                        SponsorshipCommission.created_at <= cutoff).scalar() or 0.0
            pool_gen = db.query(func.sum(GlobalPoolPayout.amount))\
                .filter(GlobalPoolPayout.user_id == current_user.id,
                        GlobalPoolPayout.created_at <= cutoff).scalar() or 0.0
            rank_gen = sum(qr.rank.reward_amount for qr in db.query(UserQualifiedRank)
                           .filter(UserQualifiedRank.user_id == current_user.id, UserQualifiedRank.achieved_at <= cutoff).all() 
                           if qr.rank and qr.rank.reward_amount)
            
            total_earned_source = bin_gen + bin_global + uni_gen + spon_gen + pool_gen + rank_gen
            already_released = current_user.released_general or 0.0

        available_to_release = total_earned_source - already_released
        if available_to_release < 0: available_to_release = 0
        
        available_to_release = min(available_to_release, current_user.available_balance or 0.0)
        
        if available_to_release > 0:
            current_user.bank_balance = round((current_user.bank_balance or 0.0) + available_to_release, 4)
            current_user.available_balance = max(0.0, round((current_user.available_balance or 0.0) - available_to_release, 4))
            
            if active_window == "matrix":
                current_user.released_matrix = (current_user.released_matrix or 0.0) + available_to_release
            elif active_window == "millionaire":
                current_user.released_millionaire = (current_user.released_millionaire or 0.0) + available_to_release
            elif active_window == "general":
                current_user.released_general = (current_user.released_general or 0.0) + available_to_release
            
            processed_count += 1

        # 2. Transferir a Banco automáticamente si cumple KYC y monto mínimo ($11 USD)
        if current_user.is_kyc_verified and round(current_user.bank_balance or 0, 2) >= BANK_TRANSFER_MINIMUM_USD:
            gross = round(current_user.bank_balance, 4)
            net_amount = _apply_withholding(db, current_user, gross, 'vault_to_bank', today.year)
            
            current_user.bank_balance = 0.0
            current_user.verified_balance = round((current_user.verified_balance or 0.0) + net_amount, 4)
            auto_transferred += 1

    try:
        db.commit()
    except Exception as e:
        db.rollback()
        return {"error": str(e)}

    return {
        "message": f"Cron ejecutado exitosamente para el día {day} ({active_window}).",
        "users_released_to_vault": processed_count,
        "users_auto_transferred_to_bank": auto_transferred
    }


@router.post("/cron/cleanup-history")
def cleanup_transaction_history(db: Session = Depends(get_db), _auth: bool = Depends(_verify_cron_or_admin)):
    from backend.database.models.wallet_transfer import WalletTransfer
    import datetime
    
    cutoff_date = datetime.datetime.utcnow() - datetime.timedelta(days=365)
    
    # Delete wallet transfers older than 365 days
    deleted_count = db.query(WalletTransfer).filter(WalletTransfer.created_at < cutoff_date).delete()
    db.commit()
    
    return {"success": True, "deleted_transfers": deleted_count}
