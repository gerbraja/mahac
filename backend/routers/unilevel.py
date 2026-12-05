from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from typing import List, Dict, Any
from sqlalchemy.orm import Session
from sqlalchemy import func, text
from backend.database.connection import get_db
from backend.mlm.services.unilevel_service import calculate_unilevel_commissions
from backend.database.models.unilevel import UnilevelMember, UnilevelCommission
from backend.database.models.user import User
from backend.database.models.sponsorship import SponsorshipCommission
from backend.utils.auth import get_current_user, require_superadmin, require_owner_or_admin
from backend.utils.timezone import bogota_datetime_to_utc_naive, now_bogota

router = APIRouter(prefix="/api/unilevel", tags=["Unilevel"])


class UnilevelRequest(BaseModel):
    seller_id: int
    sale_amount: float = Field(..., gt=0)
    max_levels: int = Field(7, ge=1, le=7)


@router.post("/calculate", response_model=List[dict])
def generate_commission(
    payload: UnilevelRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Accept JSON body with seller_id and sale_amount and return serialized commissions."""
    require_superadmin(current_user)
    try:
        commissions = calculate_unilevel_commissions(db, payload.seller_id, payload.sale_amount, payload.max_levels)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    # Serialize SQLAlchemy objects into plain dicts for JSON response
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


@router.get("/status/{user_id}")
def get_unilevel_status(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get user's status in the Unilevel network
    """
    require_owner_or_admin(current_user, user_id)
    member = db.query(UnilevelMember).filter(
        UnilevelMember.user_id == user_id
    ).first()
    
    if not member:
        # SELF-HEALING: Auto-register if missing
        try:
            user = db.query(User).filter(User.id == user_id).first()
            if not user:
                return {"status": "not_registered", "user_id": user_id}
                
            # Find sponsor's unilevel node
            sponsor_id = user.referred_by_id
            uni_sponsor = None
            if sponsor_id:
                uni_sponsor = db.query(UnilevelMember).filter(UnilevelMember.user_id == sponsor_id).first()
            
            new_uni = UnilevelMember(
                user_id=user.id,
                sponsor_id=uni_sponsor.id if uni_sponsor else None,
                level=(uni_sponsor.level + 1) if uni_sponsor else 1
            )
            db.add(new_uni)
            db.commit()
            db.refresh(new_uni)
            member = new_uni
            # Continue to return active status below...
        except Exception as e:
            print(f"Error auto-registering Unilevel: {e}")
            return {"status": "not_registered", "user_id": user_id}
    
    # Get sponsor info
    sponsor_info = None
    if member.sponsor:
        sponsor_user = db.query(User).filter(User.id == member.sponsor.user_id).first()
        sponsor_info = {
            "id": member.sponsor.user_id,
            "name": sponsor_user.name if sponsor_user else "Unknown",
            "email": sponsor_user.email if sponsor_user else None
        }
    
    return {
        "status": "active",
        "user_id": user_id,
        "member_id": member.id,
        "level": member.level,
        "sponsor": sponsor_info
    }


@router.get("/stats/{user_id}")
def get_unilevel_stats(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get detailed statistics for user's Unilevel network
    """
    require_owner_or_admin(current_user, user_id)
    member = db.query(UnilevelMember).filter(
        UnilevelMember.user_id == user_id
    ).first()
    
    if not member:
        # Even if not in unilevel_members, calculate Quick Start Bonus
        quick_start_bonus = db.query(func.sum(SponsorshipCommission.commission_amount)).filter(
            SponsorshipCommission.sponsor_id == user_id
        ).scalar() or 0
        
        return {
            "user_id": user_id,
            "total_earnings": 0,
            "monthly_earnings": 0,
            "matching_bonus": 0,
            "quick_start_bonus": float(quick_start_bonus),
            "total_downline": 0,
            "active_downline": 0,
            "total_volume": 0,
            "levels": {}
        }
    
    # Get total earnings (excluding matching bonus)
    total_earnings = db.query(func.sum(UnilevelCommission.commission_amount)).filter(
        UnilevelCommission.user_id == user_id,
        UnilevelCommission.type == 'unilevel'
    ).scalar() or 0
    
    # Get matching bonus earnings
    matching_bonus = db.query(func.sum(UnilevelCommission.commission_amount)).filter(
        UnilevelCommission.user_id == user_id,
        UnilevelCommission.type == 'matching'
    ).scalar() or 0
    
    # Get Quick Start Bonus (Sponsorship Commissions)
    quick_start_bonus = db.query(func.sum(SponsorshipCommission.commission_amount)).filter(
        SponsorshipCommission.sponsor_id == user_id
    ).scalar() or 0
    
    # Get monthly earnings (current month in America/Bogota)
    now_co = now_bogota()
    month_start = bogota_datetime_to_utc_naive(now_co.year, now_co.month, 1, 0, 0, 0)
    next_month_start = (
        bogota_datetime_to_utc_naive(now_co.year + 1, 1, 1, 0, 0, 0)
        if now_co.month == 12
        else bogota_datetime_to_utc_naive(now_co.year, now_co.month + 1, 1, 0, 0, 0)
    )

    monthly_earnings = db.query(func.sum(UnilevelCommission.commission_amount)).filter(
        UnilevelCommission.user_id == user_id,
        UnilevelCommission.created_at >= month_start,
        UnilevelCommission.created_at < next_month_start,
    ).scalar() or 0
    
    
    # Get total volume (sum of all unilevel commissions' sale_amount)
    total_volume = db.query(func.sum(UnilevelCommission.sale_amount)).filter(
        UnilevelCommission.user_id == user_id,
        UnilevelCommission.type == 'unilevel'
    ).scalar() or 0

    # 1. Single recursive query to get total & active members per level (1..7)
    level_member_rows = db.execute(text("""
        WITH RECURSIVE downline AS (
            SELECT id, user_id, 1 as depth
            FROM unilevel_members
            WHERE sponsor_id = :member_id
            
            UNION ALL
            
            SELECT m.id, m.user_id, d.depth + 1
            FROM unilevel_members m
            INNER JOIN downline d ON m.sponsor_id = d.id
            WHERE d.depth < 7
        )
        SELECT d.depth,
               COUNT(d.id) as total_members,
               COALESCE(SUM(CASE WHEN u.status = 'active' THEN 1 ELSE 0 END), 0) as active_members
        FROM downline d
        LEFT JOIN users u ON u.id = d.user_id
        GROUP BY d.depth
    """), {"member_id": member.id}).fetchall()
    members_by_level = {
        row[0]: (int(row[1] or 0), int(row[2] or 0))
        for row in level_member_rows
    }
    total_downline = sum(v[0] for v in members_by_level.values())
    active_downline = sum(v[1] for v in members_by_level.values())

    # 2. Single grouped query to get unilevel earnings & volume per level
    comm_rows = (
        db.query(
            UnilevelCommission.level,
            func.sum(UnilevelCommission.commission_amount),
            func.sum(UnilevelCommission.sale_amount),
        )
        .filter(
            UnilevelCommission.user_id == user_id,
            UnilevelCommission.type == 'unilevel',
        )
        .group_by(UnilevelCommission.level)
        .all()
    )
    comm_by_level = {
        lvl: (float(earn or 0.0), float(vol or 0.0))
        for lvl, earn, vol in comm_rows
    }

    # 3. Matching bonus for level 1
    level1_matching = db.query(func.sum(UnilevelCommission.commission_amount)).filter(
        UnilevelCommission.user_id == user_id,
        UnilevelCommission.level == 1,
        UnilevelCommission.type == 'matching'
    ).scalar() or 0

    # Get stats by level
    levels_stats = {}
    for level_num in range(1, 8):
        total_at_level, active_at_level = members_by_level.get(level_num, (0, 0))
        level_earnings, level_volume = comm_by_level.get(level_num, (0.0, 0.0))
        level_matching = level1_matching if level_num == 1 else 0

        levels_stats[level_num] = {
            "total_members": total_at_level,
            "active_members": active_at_level,
            "total_earnings": float(level_earnings),
            "total_volume": float(level_volume),
            "matching_bonus": float(level_matching)
        }
    
    return {
        "user_id": user_id,
        "total_earnings": float(total_earnings),
        "monthly_earnings": float(monthly_earnings),
        "matching_bonus": float(matching_bonus),
        "quick_start_bonus": float(quick_start_bonus),
        "total_downline": total_downline,
        "active_downline": active_downline,
        "total_volume": float(total_volume),
        "levels": levels_stats
    }


@router.get("/directs/{user_id}")
def get_directs(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get all direct referred users (based on User.referred_by_id).
    Each entry now includes rank progress data so the frontend can
    render Honor Rank and Qualification Rank progress bars without
    making extra API calls.
    """
    require_owner_or_admin(current_user, user_id)
    from backend.database.models.order import Order
    from backend.database.models.order_item import OrderItem
    from sqlalchemy import func as sqlfunc

    # Honor Rank thresholds (commission accumulated in USD)
    HONOR_RANKS = [
        {"name": "Silver",              "emoji": "🥈", "commission": 1_000},
        {"name": "Gold",                "emoji": "🥇", "commission": 4_700},
        {"name": "Platinum",            "emoji": "💎", "commission": 8_700},
        {"name": "Rubí",                "emoji": "💍", "commission": 19_700},
        {"name": "Esmeralda",           "emoji": "💚", "commission": 39_700},
        {"name": "Diamond",             "emoji": "✨", "commission": 77_700},
        {"name": "Blue Diamond",        "emoji": "🔷", "commission": 127_700},
        {"name": "Diamante Rojo",       "emoji": "🔴", "commission": 277_700},
        {"name": "Diamante Negro",      "emoji": "🖤", "commission": 477_700},
        {"name": "Diamante Corona",     "emoji": "👑", "commission": 777_700},
        {"name": "Diamante Corona Azul","emoji": "💠", "commission": 1_777_700},
        {"name": "Diamante Corona Rojo","emoji": "❤️‍🔥","commission": 7_777_700},
        {"name": "Diamante Corona Negro","emoji": "🏆", "commission": 37_777_700},
    ]

    # Qualification Rank thresholds (number of completed matrices)
    QUALIFICATION_RANKS = [
        {"name": "Consumidor", "emoji": "👤",  "matrix_id": 27},
        {"name": "Bronce",     "emoji": "🥉",  "matrix_id": 77},
        {"name": "Plata",      "emoji": "🥈",  "matrix_id": 277},
        {"name": "Oro",        "emoji": "🥇",  "matrix_id": 877},
        {"name": "Platino",    "emoji": "💎",  "matrix_id": 3_000},
        {"name": "Rubí",       "emoji": "💍",  "matrix_id": 9_700},
        {"name": "Esmeralda",  "emoji": "💚",  "matrix_id": 30_000},
        {"name": "Diamante",   "emoji": "✨",  "matrix_id": 100_000},
    ]

    # Get the current user's username and referral code for fallback lookup
    sponsor_user = db.query(User).filter(User.id == user_id).first()
    if not sponsor_user:
        return {
            "user_id": user_id,
            "total_directs": 0,
            "total_network": 0,
            "directs": [],
        }

    # Primary lookup: by referred_by_id (preferred, set for all new registrations)
    # Fallback: by referred_by text field matching the sponsor's username (legacy registrations)
    sponsor_username = (sponsor_user.username or "").lower().strip()
    sponsor_refcode = (sponsor_user.referral_code or "").lower().strip()

    from sqlalchemy import or_, func as sqlfunc2

    direct_referrals = db.query(User).filter(
        or_(
            User.referred_by_id == user_id,
            # Legacy fallback: referred_by field stored the sponsor's username as plain text
            sqlfunc2.lower(sqlfunc2.trim(User.referred_by)) == sponsor_username,
            sqlfunc2.lower(sqlfunc2.trim(User.referred_by)) == sponsor_refcode,
        )
    ).filter(User.id != user_id).all()  # Exclude self-reference just in case

    directs_list = []
    direct_ids = [du.id for du in direct_referrals]
    matrix_counts_by_user = {}
    if direct_ids:
        try:
            from backend.database.models.matrix import MatrixMember
            mc_rows = (
                db.query(MatrixMember.user_id, func.count(MatrixMember.id))
                .filter(MatrixMember.user_id.in_(direct_ids))
                .group_by(MatrixMember.user_id)
                .all()
            )
            matrix_counts_by_user = {uid: int(cnt or 0) for uid, cnt in mc_rows}
        except Exception:
            pass

    for du in direct_referrals:
        # ── Honor Rank: total lifetime earnings ──────────────
        total_earned = float(du.total_earnings or 0.0)

        # Current honor rank (highest threshold exceeded)
        current_honor = None
        next_honor = None
        for i, rank in enumerate(HONOR_RANKS):
            if total_earned >= rank["commission"]:
                current_honor = rank
            else:
                next_honor = rank
                break

        honor_progress_pct = 0.0
        if next_honor:
            prev_threshold = current_honor["commission"] if current_honor else 0
            span = next_honor["commission"] - prev_threshold
            honor_progress_pct = round(
                min(100, max(0, (total_earned - prev_threshold) / span * 100)), 1
            ) if span > 0 else 0

        # ── Qualification Rank: matrix completions ───────────────────────
        matrix_count = matrix_counts_by_user.get(du.id, 0)

        current_qual = None
        next_qual = None
        for i, rank in enumerate(QUALIFICATION_RANKS):
            if matrix_count >= rank["matrix_id"]:
                current_qual = rank
            else:
                next_qual = rank
                break

        qual_progress_pct = 0.0
        if next_qual:
            prev_threshold = current_qual["matrix_id"] if current_qual else 0
            span = next_qual["matrix_id"] - prev_threshold
            qual_progress_pct = round(
                min(100, max(0, (matrix_count - prev_threshold) / span * 100)), 1
            ) if span > 0 else 0

        directs_list.append({
            "user_id": du.id,
            "name": du.name or "Unknown",
            "email": du.email or None,
            "status": du.status or "inactive",
            "username": du.username or None,
            "membership_code": du.membership_code or None,
            # Honor Rank progress
            "total_earned_usd": total_earned,
            "honor_rank": current_honor,
            "next_honor_rank": next_honor,
            "honor_progress_pct": honor_progress_pct,
            # Qualification Rank progress
            "matrix_count": matrix_count,
            "qualification_rank": current_qual,
            "next_qualification_rank": next_qual,
            "qualification_progress_pct": qual_progress_pct,
        })


    # Count total network (all downlines recursively) using a single SQL recursive CTE
    net_row = db.execute(text("""
        WITH RECURSIVE referral_tree AS (
            SELECT id, username, referral_code
            FROM users
            WHERE id = :user_id
            UNION
            SELECT u.id, u.username, u.referral_code
            FROM users u
            INNER JOIN referral_tree rt ON (
                u.referred_by_id = rt.id
                OR (u.referred_by IS NOT NULL AND u.referred_by != '' AND (
                    LOWER(TRIM(u.referred_by)) = LOWER(TRIM(COALESCE(rt.username, '')))
                    OR (rt.referral_code IS NOT NULL AND rt.referral_code != '' AND LOWER(TRIM(u.referred_by)) = LOWER(TRIM(rt.referral_code)))
                ))
            )
            WHERE u.id != rt.id
        )
        SELECT COUNT(*) - 1 FROM referral_tree
    """), {"user_id": user_id}).fetchone()

    total_network = max(0, int(net_row[0])) if net_row and net_row[0] is not None else 0

    return {
        "user_id": user_id,
        "total_directs": len(directs_list),
        "total_network": total_network,
        "directs": directs_list,
    }

