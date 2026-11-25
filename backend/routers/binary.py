from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import List
from sqlalchemy.orm import Session
from sqlalchemy import func, text
from backend.database.models.activation import ActivationLog
from backend.database.connection import get_db
from backend.mlm.services.binary_service import register_in_binary_global, activate_binary_global, check_expirations
from backend.mlm.services.arrival_service import apply_arrival_bonus_rules
from backend.mlm.services.activation_service import process_activation
from backend.mlm.services.plan_loader import PLANS_DIR
from backend.database.models.user import User
from backend.utils.auth import get_current_user, require_superadmin, require_owner_or_admin

router = APIRouter(prefix="/binary", tags=["Binary"])


class BinaryRequest(BaseModel):
    seller_id: int
    package_amount: float
    signup_percent: float | None = None


@router.post("/pre-register/{user_id}")
def pre_register_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Pre-register a user in the Binary Global 2x2 plan (Superadmin only)."""
    require_superadmin(current_user)
    try:
        member = register_in_binary_global(db, user_id)
        return {
            "message": "User pre-registered successfully",
            "global_position": member.global_position,
            "activation_deadline": member.activation_deadline
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/activate-global/{user_id}")
def activate_global_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Activate a user in the Binary Global plan (Superadmin only)."""
    require_superadmin(current_user)
    try:
        activate_binary_global(db, user_id)
        return {"message": "User activated in Binary Global"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/run-expirations")
def run_expiration_check(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Manually trigger expiration check (Superadmin only)."""
    require_superadmin(current_user)
    try:
        check_expirations(db)
        return {"message": "Expiration check completed"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/global/{user_id}")
def get_global_status(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get user status in Binary Global 2x2."""
    require_owner_or_admin(current_user, user_id)
    from backend.database.models.binary_global import BinaryGlobalMember
    member = db.query(BinaryGlobalMember).filter(BinaryGlobalMember.user_id == user_id).first()
    if not member:
        return {"status": "not_registered"}
    
    # Use member.id as fallback if global_position is NULL
    display_position = member.global_position if member.global_position is not None else member.id
    
    return {
        "status": "active" if member.is_active else "pre_registered",
        "global_position": display_position,
        "activation_deadline": member.activation_deadline.isoformat() if member.activation_deadline else None,
        "earning_deadline": member.earning_deadline.isoformat() if member.earning_deadline else None,
        "activated_at": member.activated_at.isoformat() if member.activated_at else None,
        "registered_at": member.registered_at.isoformat() if member.registered_at else None,
        "position": member.position,
        "upline_id": member.upline_id,
        "is_active": member.is_active
    }


@router.get("/global/stats/{user_id}")
def get_global_stats(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get detailed statistics for user's Binary Global network."""
    require_owner_or_admin(current_user, user_id)
    from backend.database.models.binary_global import BinaryGlobalMember, BinaryGlobalCommission
    from datetime import datetime
    
    member = db.query(BinaryGlobalMember).filter(BinaryGlobalMember.user_id == user_id).first()
    if not member:
        return {"error": "User not registered in Binary Global"}
    
    # Calculate level statistics
    level_stats = []
    total_members_in_network = 0
    
    # Cycle logic: 28th to 27th (Colombia Time)
    now = datetime.now()
    if now.day >= 28:
        cycle_start = datetime(now.year, now.month, 28)
    else:
        # Previous month
        if now.month == 1:
            cycle_start = datetime(now.year - 1, 12, 28)
        else:
            cycle_start = datetime(now.year, now.month - 1, 28)
    
    # 1. Single recursive query to count ACTIVE members at all levels (1..21)
    level_rows = db.execute(text("""
        WITH RECURSIVE downline AS (
            SELECT id, user_id, upline_id, 0 as depth
            FROM binary_global_members
            WHERE user_id = :user_id
            
            UNION ALL
            
            SELECT m.id, m.user_id, m.upline_id, d.depth + 1
            FROM binary_global_members m
            INNER JOIN downline d ON m.upline_id = d.id
            WHERE d.depth < 21
        )
        SELECT d.depth, COUNT(d.id) as count
        FROM downline d
        JOIN binary_global_members m ON d.id = m.id
        WHERE d.depth >= 1 AND m.is_active = true
        GROUP BY d.depth
    """), {"user_id": user_id}).fetchall()
    counts_by_level = {row[0]: int(row[1]) for row in level_rows}

    # 2. Single grouped query to sum earnings per level for the current cycle
    earnings_rows = (
        db.query(
            BinaryGlobalCommission.level,
            func.sum(BinaryGlobalCommission.commission_amount),
        )
        .filter(
            BinaryGlobalCommission.user_id == user_id,
            BinaryGlobalCommission.paid_at >= cycle_start,
        )
        .group_by(BinaryGlobalCommission.level)
        .all()
    )
    earnings_by_level = {lvl: float(amt or 0.0) for lvl, amt in earnings_rows}

    for level in range(1, 22):  # Levels 1-21
        count = counts_by_level.get(level, 0)
        total_members_in_network += count
        
        # Calculate earnings for this level (only odd levels pay)
        pays = level % 2 == 1 and level >= 3
        commission_rate = 1.00 if level >= 15 else 0.50
        
        earned_this_year = earnings_by_level.get(level, 0.0) if pays else 0.0
        
        level_stats.append({
            "level": level,
            "pays": pays,
            "commission_per_person": commission_rate if pays else 0.0,
            "possible_members": 2 ** level,
            "active_members": count,
            "earned_this_year": earned_this_year,
            "potential_max": (2 ** level * commission_rate) if pays else 0.0
        })
    
    # Calculate total earnings
    total_this_year = db.query(func.sum(BinaryGlobalCommission.commission_amount)).filter(
        BinaryGlobalCommission.user_id == user_id,
        BinaryGlobalCommission.paid_at >= cycle_start
    ).scalar()
    
    total_all_time = db.query(func.sum(BinaryGlobalCommission.commission_amount)).filter(
        BinaryGlobalCommission.user_id == user_id
    ).scalar()
    
    # Count left and right direct children
    left_member = db.query(BinaryGlobalMember).filter(
        BinaryGlobalMember.upline_id == member.id,
        BinaryGlobalMember.position == 'left'
    ).first()
    
    right_member = db.query(BinaryGlobalMember).filter(
        BinaryGlobalMember.upline_id == member.id,
        BinaryGlobalMember.position == 'right'
    ).first()
    
    # Count total in left and right subtrees
    left_count = 0
    right_count = 0
    
    if left_member:
        left_subtree = db.execute(text("""
            WITH RECURSIVE downline AS (
                SELECT id FROM binary_global_members WHERE id = :member_id
                UNION ALL
                SELECT m.id FROM binary_global_members m
                INNER JOIN downline d ON m.upline_id = d.id
            )
            SELECT COUNT(*) FROM downline
        """), {"member_id": left_member.id}).fetchone()
        left_count = left_subtree[0] if left_subtree else 0
    
    if right_member:
        right_subtree = db.execute(text("""
            WITH RECURSIVE downline AS (
                SELECT id FROM binary_global_members WHERE id = :member_id
                UNION ALL
                SELECT m.id FROM binary_global_members m
                INNER JOIN downline d ON m.upline_id = d.id
            )
            SELECT COUNT(*) FROM downline
        """), {"member_id": right_member.id}).fetchone()
        right_count = right_subtree[0] if right_subtree else 0
    
    return {
        "level_stats": level_stats,
        "total_earnings_this_year": float(total_this_year) if total_this_year else 0.0,
        "total_earnings_all_time": float(total_all_time) if total_all_time else 0.0,
        "total_network_members": total_members_in_network,
        "left_line_count": left_count,
        "right_line_count": right_count
    }


class ArrivalRequest(BaseModel):
    new_user_id: int
    plan_file: str | None = None


@router.post("/arrival", response_model=List[dict])
def arrival_trigger(
    payload: ArrivalRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Trigger arrival bonus processing for a newly entered member (Superadmin only)."""
    require_superadmin(current_user)
    plan_file = payload.plan_file or "binario_global/plan_template.yml"
    plans_root = PLANS_DIR.resolve()
    candidate = (plans_root / plan_file).resolve()
    if ".." in Path(plan_file).parts or not candidate.is_relative_to(plans_root) or candidate.suffix.lower() not in (".yml", ".yaml"):
        raise HTTPException(status_code=400, detail="Invalid plan_file path")
    try:
        commissions = apply_arrival_bonus_rules(db, payload.new_user_id, plan_file=plan_file)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    result = []
    for c in commissions:
        created = getattr(c, 'created_at', None)
        result.append({
            'id': getattr(c, 'id', None),
            'user_id': c.user_id,
            'sale_amount': float(c.sale_amount) if c.sale_amount is not None else None,
            'commission_amount': float(c.commission_amount) if c.commission_amount is not None else None,
            'level': c.level,
            'type': c.type,
            'created_at': created.isoformat() if created is not None else None,
        })

    return result






