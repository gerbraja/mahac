from datetime import datetime
from typing import Optional
from sqlalchemy.orm import Session
from sqlalchemy import func
from backend.database.models.global_pool import GlobalPool, GlobalPoolDistribution, GlobalPoolPayout
from backend.database.models.user import User
from backend.database.models.qualified_rank import UserQualifiedRank, QualifiedRank
from backend.mlm.services.closing_service import _acquire_closing_run, _resolve_period_bounds
from backend.utils.concurrency import lock_users_ordered
from backend.utils.timezone import utc_now

MASTER_POOL_NAME = "Master Pool"

def accumulate_global_pool(db: Session, amount: float):
    """
    Add 1% of the transaction amount to the Master Pool.
    Amount should be the Total Sales (Gross) of the order.
    """
    contribution = amount * 0.01
    
    pool = db.query(GlobalPool).filter_by(name=MASTER_POOL_NAME).with_for_update().first()
    if not pool:
        # Auto-create if missing (safety net)
        pool = GlobalPool(name=MASTER_POOL_NAME, total_accumulated=0.0, current_balance=0.0)
        db.add(pool)
    
    pool.total_accumulated += contribution
    pool.current_balance += contribution
    db.add(pool)
    
    # We commit in the caller (payment_service) to keep it atomic with the order
    
    print(f"🌍 Global Pool: Added ${contribution} (1% of ${amount}) to {MASTER_POOL_NAME}. New Balance: ${pool.current_balance}")
    return contribution

def get_qualified_users_for_rank(db: Session, rank_name: str) -> list[User]:
    """
    Get all users who hold a specific rank.
    In a real system, this might check 'Active Qualification' for the month.
    For now, we check 'Lifetime Rank' via UserQualifiedRank.
    """
    # Join UserQualifiedRank -> QualifiedRank
    users = db.query(User).join(UserQualifiedRank).join(QualifiedRank).filter(
        QualifiedRank.name == rank_name
    ).all()
    return users

def distribute_monthly_pools(db: Session, period: Optional[str] = None):
    """
    Distribute 7% of the Master Pool to each Leadership Rank (Diamond -> Crown Diamond Black)
    at most once per YYYY-MM period.
    """
    period_str, _, _ = _resolve_period_bounds(period)
    run = _acquire_closing_run(db, "global_pool", period_str)
    now = utc_now()

    pool = db.query(GlobalPool).filter_by(name=MASTER_POOL_NAME).with_for_update().first()
    if not pool or pool.current_balance <= 0:
        print("Global Pool empty or missing. No distribution.")
        run.status = "completed"
        run.processed_count = 0
        run.total_distributed_usd = 0.0
        run.executed_at = now
        db.commit()
        return {"period": period_str, "distributions": [], "total_deducted": 0.0}

    base_pool_amount = pool.current_balance

    ranks_to_distribute = [
        "Diamante",
        "Diamante Azul",
        "Diamante Rojo",
        "Diamante Negro",
        "Diamante Corona",
        "Diamante Corona Azul",
        "Diamante Corona Rojo",
        "Diamante Corona Negro",
    ]

    rank_candidates = []
    all_user_ids = []
    for rank in ranks_to_distribute:
        candidates = get_qualified_users_for_rank(db, rank)
        if not candidates:
            print(f"Skipping {rank}: No qualified members.")
            continue
        rank_candidates.append((rank, candidates))
        all_user_ids.extend(u.id for u in candidates)

    locked_users = lock_users_ordered(db, all_user_ids)
    total_deducted = 0.0
    payout_count = 0
    distributions = []

    for rank, candidates in rank_candidates:
        share_amount = base_pool_amount * 0.07
        count = len(candidates)
        amount_per_user = share_amount / count

        print(f"Distributing ${share_amount} (7%) to {count} {rank}s (${amount_per_user} each)")

        dist_record = GlobalPoolDistribution(
            pool_id=pool.id,
            rank_name=rank,
            distribution_date=now,
            total_distributed=share_amount,
            amount_per_user=amount_per_user,
            user_count=count,
            created_at=now,
        )
        db.add(dist_record)
        db.flush()

        for user in candidates:
            u = locked_users.get(user.id)
            if not u:
                continue
            u.available_balance = (u.available_balance or 0.0) + amount_per_user
            u.total_earnings = (u.total_earnings or 0.0) + amount_per_user
            u.monthly_earnings = (u.monthly_earnings or 0.0) + amount_per_user

            payout = GlobalPoolPayout(
                distribution_id=dist_record.id,
                user_id=u.id,
                amount=amount_per_user,
                created_at=now,
            )
            db.add(payout)
            payout_count += 1

        total_deducted += share_amount
        distributions.append({"rank": rank, "count": count, "share_amount": share_amount})

    if total_deducted > 0:
        pool.current_balance -= total_deducted
        db.add(pool)
        print(f"Global Pool Distribution Complete. Deducted: ${total_deducted}. Remaining: ${pool.current_balance}")
    else:
        print("No distributions made (no qualified ranks).")

    run.status = "completed"
    run.processed_count = payout_count
    run.total_distributed_usd = round(total_deducted, 4)
    run.executed_at = now
    db.commit()
    return {"period": period_str, "distributions": distributions, "total_deducted": round(total_deducted, 4)}
        
