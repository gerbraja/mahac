"""
Forced Matrix Router (Legacy Adapter)
Handles the mapping between Frontend "Level 1-9" and Database "Matrix IDs" (27, 77, etc.)
"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func, text
from backend.database.connection import get_db
from backend.database.models.matrix import MatrixMember, MatrixCommission
from backend.database.models.forced_matrix import ForcedMatrixMember
from backend.database.models.user import User
from backend.mlm.services.matrix_service import MatrixService
from backend.utils.auth import get_current_user, require_owner_or_admin
from datetime import datetime
from typing import Optional

router = APIRouter(
    prefix="/api/forced-matrix",
    tags=["Forced Matrix"]
)

# MAPPING: Frontend Level -> Database Matrix ID
LEVEL_TO_ID = {
    1: 27,      # CONSUMIDOR ($77)
    2: 77,      # BRONCE ($277)
    3: 277,     # PLATA ($877)
    4: 877,     # ORO ($3000)
    5: 3000,    # PLATINO ($9700)
    6: 9700,    # RUBÍ ($25000)
    7: 25000,   # ESMERALDA ($77000)
    8: 77000,   # DIAMANTE ($270000)
    9: 270000   # DIAMANTE AZUL ($970000)
}

# Reverse mapping for lookups
ID_TO_LEVEL = {v: k for k, v in LEVEL_TO_ID.items()}

# Configuration for Frontend Display
MATRIX_CONFIG = {
    1: {"name": "CONSUMIDOR", "amount": 77, "reentry": 27, "next": 2, "usd": 77, "crypto": 0, "bonus": None},
    2: {"name": "BRONCE", "amount": 277, "reentry": 77, "next": 3, "usd": 277, "crypto": 0, "bonus": None},
    3: {"name": "PLATA", "amount": 877, "reentry": 277, "next": 4, "usd": 877, "crypto": 0, "bonus": 147},
    4: {"name": "ORO", "amount": 3000, "reentry": 877, "next": 5, "usd": 1500, "crypto": 1500, "bonus": 500},
    5: {"name": "PLATINO", "amount": 9700, "reentry": 3000, "next": 6, "usd": 4850, "crypto": 4850, "bonus": 1700},
    6: {"name": "RUBÍ", "amount": 25000, "reentry": 9700, "next": 7, "usd": 12500, "crypto": 12500, "bonus": 4000},
    7: {"name": "ESMERALDA", "amount": 77000, "reentry": 25000, "next": 8, "usd": 38500, "crypto": 38500, "bonus": 7700},
    8: {"name": "DIAMANTE", "amount": 270000, "reentry": 80000, "next": 9, "usd": 135000, "crypto": 135000, "bonus": 47000},
    9: {"name": "DIAMANTE AZUL", "amount": 970000, "reentry": 270000, "next": None, "usd": 485000, "crypto": 485000, "bonus": 77000}
}

@router.get("/status/{user_id}")
def get_forced_matrix_status(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get user's status across all 9 matrices (Mapped from DB IDs)
    """
    require_owner_or_admin(current_user, user_id)
    # Query all memberships for this user in Matrix table
    memberships = db.query(MatrixMember).filter(
        MatrixMember.user_id == user_id,
        MatrixMember.is_active == True
    ).all()
    
    if not memberships:
        return {"status": "not_registered", "matrices": []}
    
    result = {
        "status": "active",
        "user_id": user_id,
        "matrices": []
    }
    
    for member in memberships:
        # Map DB ID -> Frontend Level
        level = ID_TO_LEVEL.get(member.matrix_id)
        if not level:
            continue # Skip unknown matrix IDs
            
        config = MATRIX_CONFIG.get(level, {})
        
        result["matrices"].append({
            "matrix_level": level, # Frontend expects 'matrix_level'
            "name": config.get("name", "Unknown"),
            "global_position": member.id, # Using ID as position proxy if global_pos not stored
            "position": member.position,
            "cycles_completed": 0, # TODO: Implement cycles in MatrixMember if needed
            "is_active": member.is_active,
            "created_at": member.created_at.isoformat() if member.created_at else None,
            "last_cycle_at": None
        })
    
    return result

@router.get("/stats/{user_id}")
def get_forced_matrix_stats(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get detailed statistics for all matrices (Mapped)
    """
    require_owner_or_admin(current_user, user_id)
    stats = {
        "user_id": user_id,
        "matrices": {}, # Frontend expects object keyed by ID or array? MatrixView.jsx: matrixStats.matrices?.[matrixId]
        "totals": {
            "total_earned_usd": 0.0,
            "total_earned_crypto": 0.0,
            "total_bonuses": 0.0,
            "total_cycles": 0
        }
    }
    # Fix: Frontend expects `matrices` to be an object keyed by Level ID (1, 2, 3...) based on `MatrixView.jsx` usage
    # "const statsData = matrixStats.matrices?.[matrixId] || {};"
    
    # 1. Fetch all memberships for this user across the 9 matrices in a single query
    valid_matrix_ids = list(LEVEL_TO_ID.values())
    user_memberships = (
        db.query(MatrixMember)
        .filter(
            MatrixMember.user_id == user_id,
            MatrixMember.matrix_id.in_(valid_matrix_ids),
        )
        .all()
    )
    member_by_matrix = {m.matrix_id: m for m in user_memberships}
    root_member_ids = [m.id for m in user_memberships]

    # 2. Fetch all direct children (Level 2) for those root memberships in a single query
    children_by_upline = {}
    all_child_ids = []
    child_to_root = {}
    if root_member_ids:
        children_rows = (
            db.query(MatrixMember.id, MatrixMember.upline_id)
            .filter(MatrixMember.upline_id.in_(root_member_ids))
            .all()
        )
        for cid, up_id in children_rows:
            children_by_upline[up_id] = children_by_upline.get(up_id, 0) + 1
            all_child_ids.append(cid)
            child_to_root[cid] = up_id

    # 3. Fetch all grandchildren (Level 3) counts in a single query
    grandchildren_by_root = {}
    if all_child_ids:
        gc_rows = (
            db.query(MatrixMember.upline_id, func.count(MatrixMember.id))
            .filter(MatrixMember.upline_id.in_(all_child_ids))
            .group_by(MatrixMember.upline_id)
            .all()
        )
        for child_id, cnt in gc_rows:
            r_id = child_to_root.get(child_id)
            if r_id is not None:
                grandchildren_by_root[r_id] = grandchildren_by_root.get(r_id, 0) + int(cnt or 0)

    # 4. Fetch all matrix commission sums grouped by matrix_id in a single query
    earnings_by_matrix = {}
    try:
        comm_rows = (
            db.query(MatrixCommission.matrix_id, func.sum(MatrixCommission.amount))
            .filter(
                MatrixCommission.user_id == user_id,
                MatrixCommission.matrix_id.in_(valid_matrix_ids),
            )
            .group_by(MatrixCommission.matrix_id)
            .all()
        )
        earnings_by_matrix = {mid: float(amt or 0.0) for mid, amt in comm_rows}
    except Exception as e:
        db.rollback()
        print(f"Warning: Could not fetch matrix commissions for user {user_id}: {e}")

    for level in range(1, 10):
        db_matrix_id = LEVEL_TO_ID.get(level)
        config = MATRIX_CONFIG[level]
        
        member = member_by_matrix.get(db_matrix_id)
        if not member:
            continue
            
        level2_count = children_by_upline.get(member.id, 0)
        level3_count = grandchildren_by_root.get(member.id, 0)
        active_count = level2_count + level3_count
        earnings = earnings_by_matrix.get(db_matrix_id, 0.0)
        
        stats["matrices"][str(level)] = {
            "level": level,
            "name": config["name"],
            "status": "active",
            "active_members": active_count,  # Total (for backwards compatibility)
            "level2_count": level2_count,    # Direct children
            "level3_count": level3_count,    # Grandchildren
            "earned_usd": earnings,
            "earned_crypto": 0.0,
            "total_earned_usd": earnings,
            "total_earned_crypto": 0.0
        }
        
        stats["totals"]["total_earned_usd"] += earnings

    return stats
