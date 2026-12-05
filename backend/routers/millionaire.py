from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy import func, text
from datetime import datetime
from backend.database.connection import get_db
from backend.mlm.services.binary_millionaire_service import register_in_millionaire, distribute_millionaire_commissions
from backend.database.models.binary_millionaire import BinaryMillionaireMember
from backend.database.models.binary import BinaryCommission
from backend.database.models.user import User
from backend.utils.auth import get_current_user, require_superadmin, require_owner_or_admin
from backend.utils.timezone import bogota_datetime_to_utc_naive, now_bogota

router = APIRouter(prefix="/api/binary-millionaire", tags=["Binary Millionaire"])

class JoinRequest(BaseModel):
    user_id: int
    amount: float = Field(..., gt=0) # Cost of entry/package

@router.post("/join")
def join_millionaire(
    payload: JoinRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Join the Millionaire Binary Plan (Superadmin only).
    1. Places user in the Global 2x2 tree.
    2. Distributes commissions to upline (Levels 1-27).
    """
    require_superadmin(current_user)
    try:
        member = register_in_millionaire(db, payload.user_id)
        distribute_millionaire_commissions(db, member, payload.amount)
        return {
            "message": "Joined Millionaire Plan successfully",
            "global_position": member.global_position
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.get("/tree/{user_id}")
def get_millionaire_tree(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get the immediate 2x2 structure for a user."""
    require_owner_or_admin(current_user, user_id)
    root = db.query(BinaryMillionaireMember).filter(BinaryMillionaireMember.user_id == user_id).first()
    if not root:
        return {"error": "User not found in Millionaire Plan"}
    
    def build_tree(node, depth=0):
        if depth > 2: return None
        children = db.query(BinaryMillionaireMember).filter(BinaryMillionaireMember.upline_id == node.id).all()
        return {
            "user_id": node.user_id,
            "position": node.position,
            "children": [build_tree(c, depth+1) for c in children]
        }

    return build_tree(root)

@router.get("/status/{user_id}")
def get_millionaire_status(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get user status in Binary Millionaire plan."""
    require_owner_or_admin(current_user, user_id)
    member = db.query(BinaryMillionaireMember).filter(
        BinaryMillionaireMember.user_id == user_id
    ).first()
    
    if not member:
        # SELF-HEALING: Auto-register if missing
        try:
            from backend.mlm.services.binary_millionaire_service import register_in_millionaire
            member = register_in_millionaire(db, user_id)
            db.commit()
            db.refresh(member)
        except Exception as e:
            print(f"Error auto-registering Millionaire: {e}")
            return {"status": "not_registered"}
    
    return {
        "status": "active" if member.is_active else "inactive",
        "global_position": member.global_position,
        "position": member.position,
        "upline_id": member.upline_id,
        "is_active": member.is_active,
        "created_at": member.created_at.isoformat() if member.created_at else None
    }

@router.get("/stats/{user_id}")
def get_millionaire_stats(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get detailed statistics for user's Binary Millionaire network."""
    require_owner_or_admin(current_user, user_id)
    member = db.query(BinaryMillionaireMember).filter(
        BinaryMillionaireMember.user_id == user_id
    ).first()
    
    if not member:
        return {"error": "User not registered in Binary Millionaire"}
    
    # Calculate level statistics (only odd levels 1-27)
    level_stats = []
    odd_levels = [1, 3, 5, 7, 9, 11, 13, 15, 17, 19, 21, 23, 25, 27]
    now = now_bogota()
    year_start = bogota_datetime_to_utc_naive(now.year, 1, 1, 0, 0, 0)
    
    # Cycle logic: 18th to 17th (Colombia Time -> UTC naive for DB)
    if now.day >= 18:
        cycle_start = bogota_datetime_to_utc_naive(now.year, now.month, 18, 0, 0, 0)
    else:
        # Previous month
        if now.month == 1:
            cycle_start = bogota_datetime_to_utc_naive(now.year - 1, 12, 18, 0, 0, 0)
        else:
            cycle_start = bogota_datetime_to_utc_naive(now.year, now.month - 1, 18, 0, 0, 0)
    
    # 1. Single recursive query to count members at all levels up to 27
    level_rows = db.execute(text("""
        WITH RECURSIVE downline AS (
            SELECT id, user_id, upline_id, 0 as depth
            FROM binary_millionaire_members
            WHERE user_id = :user_id
            
            UNION ALL
            
            SELECT m.id, m.user_id, m.upline_id, d.depth + 1
            FROM binary_millionaire_members m
            INNER JOIN downline d ON m.upline_id = d.id
            WHERE d.depth < 27
        )
        SELECT depth, COUNT(*) as count
        FROM downline
        WHERE depth >= 1
        GROUP BY depth
    """), {"user_id": user_id}).fetchall()
    counts_by_level = {row[0]: int(row[1]) for row in level_rows}

    # 2. Single grouped query for earnings and PV per level in the current cycle
    comm_rows = (
        db.query(
            BinaryCommission.level,
            func.sum(BinaryCommission.commission_amount),
            func.sum(BinaryCommission.sale_amount),
        )
        .filter(
            BinaryCommission.user_id == user_id,
            BinaryCommission.type == "millionaire_level_bonus",
            BinaryCommission.created_at >= cycle_start,
        )
        .group_by(BinaryCommission.level)
        .all()
    )
    comm_by_level = {
        lvl: (float(earned or 0.0), float(pv or 0.0))
        for lvl, earned, pv in comm_rows
    }

    for level in odd_levels:
        count = counts_by_level.get(level, 0)
        
        # Get commission percentage
        if level <= 9:
            percent = 3.0
        elif level <= 17:
            percent = 2.0
        elif level <= 23:
            percent = 1.0
        else:  # 25, 27
            percent = 0.5
        
        earned, total_pv = comm_by_level.get(level, (0.0, 0.0))
        
        level_stats.append({
            "level": level,
            "percent": percent,
            "active_members": count,
            "total_pv": int(total_pv),
            "earned_amount": float(earned)
        })
    
    # Calculate total earnings
    total_this_year = db.query(func.sum(BinaryCommission.commission_amount)).filter(
        BinaryCommission.user_id == user_id,
        BinaryCommission.type == "millionaire_level_bonus",
        BinaryCommission.created_at >= year_start
    ).scalar() or 0.0
    
    total_all_time = db.query(func.sum(BinaryCommission.commission_amount)).filter(
        BinaryCommission.user_id == user_id,
        BinaryCommission.type == "millionaire_level_bonus"
    ).scalar() or 0.0
    
    # Total PV
    total_pv = db.query(func.sum(BinaryCommission.sale_amount)).filter(
        BinaryCommission.user_id == user_id,
        BinaryCommission.type == "millionaire_level_bonus"
    ).scalar() or 0.0
    
    # Count left and right lines
    left_member = db.query(BinaryMillionaireMember).filter(
        BinaryMillionaireMember.upline_id == member.id,
        BinaryMillionaireMember.position == 'left'
    ).first()
    
    right_member = db.query(BinaryMillionaireMember).filter(
        BinaryMillionaireMember.upline_id == member.id,
        BinaryMillionaireMember.position == 'right'
    ).first()
    
    left_count = 0
    right_count = 0
    
    if left_member:
        left_subtree = db.execute(text("""
            WITH RECURSIVE downline AS (
                SELECT id FROM binary_millionaire_members WHERE id = :member_id
                UNION ALL
                SELECT m.id FROM binary_millionaire_members m
                INNER JOIN downline d ON m.upline_id = d.id
            )
            SELECT COUNT(*) FROM downline
        """), {"member_id": left_member.id}).fetchone()
        left_count = left_subtree[0] if left_subtree else 0
    
    if right_member:
        right_subtree = db.execute(text("""
            WITH RECURSIVE downline AS (
                SELECT id FROM binary_millionaire_members WHERE id = :member_id
                UNION ALL
                SELECT m.id FROM binary_millionaire_members m
                INNER JOIN downline d ON m.upline_id = d.id
            )
            SELECT COUNT(*) FROM downline
        """), {"member_id": right_member.id}).fetchone()
        right_count = right_subtree[0] if right_subtree else 0
    
    return {
        "level_stats": level_stats,
        "total_earnings_this_year": float(total_this_year),
        "total_earnings_all_time": float(total_all_time),
        "total_pv": int(total_pv),
        "left_line_count": left_count,
        "right_line_count": right_count
    }

