from datetime import datetime
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.database.models.global_pool import (
    GlobalPool,
    GlobalPoolDistribution,
    GlobalPoolPayout,
)
from backend.database.models.monthly_closing_run import MonthlyClosingRun
from backend.database.models.order import Order
from backend.database.models.qualified_rank import QualifiedRank, UserQualifiedRank
from backend.database.models.unilevel import UnilevelCommission, UnilevelMember
from backend.database.models.user import User
from backend.services.wallet_ledger_service import WalletLedgerService
from backend.utils.concurrency import lock_users_ordered
from backend.utils.money import ZERO, to_decimal
from backend.utils.timezone import bogota_datetime_to_utc_naive, now_bogota
from backend.utils.timezone import utc_now


class ClosingAlreadyExecutedError(Exception):
    """Raised when a monthly closing run is attempted more than once for the same YYYY-MM period."""


MASTER_POOL_NAME = "Master Pool"


def _resolve_period_bounds(period: Optional[str] = None) -> tuple[str, datetime, datetime]:
    if period is not None:
        raw = period.strip()
        parts = raw.split("-")
        if len(parts) != 2 or len(parts[0]) != 4 or len(parts[1]) != 2:
            raise ValueError(f"Periodo inválido '{period}'. Formato esperado YYYY-MM.")
        year = int(parts[0])
        month = int(parts[1])
        if not (1 <= month <= 12):
            raise ValueError(f"Mes inválido en periodo '{period}'.")
    else:
        now_co = now_bogota()
        year, month = now_co.year, now_co.month

    period_str = f"{year:04d}-{month:02d}"
    start_dt = bogota_datetime_to_utc_naive(year, month, 1, 0, 0, 0)
    if month == 12:
        end_dt = bogota_datetime_to_utc_naive(year + 1, 1, 1, 0, 0, 0)
    else:
        end_dt = bogota_datetime_to_utc_naive(year, month + 1, 1, 0, 0, 0)
    return period_str, start_dt, end_dt


def _acquire_closing_run(db: Session, closing_type: str, period: str) -> MonthlyClosingRun:
    existing = (
        db.query(MonthlyClosingRun)
        .filter(
            MonthlyClosingRun.closing_type == closing_type,
            MonthlyClosingRun.period == period,
        )
        .first()
    )
    if existing:
        raise ClosingAlreadyExecutedError(
            f"El cierre '{closing_type}' del periodo {period} ya fue ejecutado."
        )

    run = MonthlyClosingRun(
        closing_type=closing_type,
        period=period,
        status="running",
        processed_count=0,
        total_distributed_usd=0.0,
        executed_at=utc_now(),
    )
    db.add(run)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ClosingAlreadyExecutedError(
            f"El cierre '{closing_type}' del periodo {period} ya fue ejecutado."
        ) from exc
    return run


def process_monthly_closing(db: Session, period: Optional[str] = None):
    """
    Executes the Monthly Closing process (Matching Bonus 50% + Crypto Bonus 10%)
    at most once per YYYY-MM period.
    """
    period_str, start_dt, end_dt = _resolve_period_bounds(period)
    run = _acquire_closing_run(db, "unilevel_matching", period_str)
    now = utc_now()

    members = db.query(UnilevelMember).all()
    pending_entries = []

    for member in members:
        total_earnings = (
            db.query(func.sum(UnilevelCommission.commission_amount))
            .filter(
                UnilevelCommission.user_id == member.user_id,
                UnilevelCommission.type == "unilevel",
                UnilevelCommission.created_at >= start_dt,
                UnilevelCommission.created_at < end_dt,
            )
            .scalar()
            or 0.0
        )

        if total_earnings > 0 and member.sponsor:
            pending_entries.append(
                {
                    "beneficiary_id": member.user_id,
                    "sponsor_id": member.sponsor.user_id,
                    "base_earnings": float(total_earnings),
                    "matching_bonus": round(float(total_earnings) * 0.50, 4),
                    "crypto_bonus": round(float(total_earnings) * 0.10, 4),
                }
            )

    locked_sponsors = lock_users_ordered(db, [e["sponsor_id"] for e in pending_entries])
    results = []
    total_matching_usd = 0.0

    for entry in pending_entries:
        sponsor_id = entry["sponsor_id"]
        matching_bonus = entry["matching_bonus"]
        crypto_bonus = entry["crypto_bonus"]
        base_earnings = entry["base_earnings"]

        db.add(
            UnilevelCommission(
                user_id=sponsor_id,
                sale_amount=base_earnings,
                commission_amount=matching_bonus,
                level=1,
                type="matching_monthly_closing",
                created_at=now,
            )
        )
        db.add(
            UnilevelCommission(
                user_id=sponsor_id,
                sale_amount=base_earnings,
                commission_amount=crypto_bonus,
                level=1,
                type="crypto_bonus",
                created_at=now,
            )
        )

        sponsor_user = locked_sponsors.get(sponsor_id)
        if sponsor_user:
            matching_dec = to_decimal(matching_bonus)
            crypto_dec = to_decimal(crypto_bonus)
            if matching_dec > ZERO:
                WalletLedgerService.record_movement(
                    db,
                    user=sponsor_user,
                    account_code="user_available",
                    delta=matching_dec,
                    event_type="mlm_closing_matching",
                    counterparty_account="system_treasury",
                    reference_type="monthly_closing_run",
                    reference_id=f"{period_str}:{sponsor_id}:{entry['beneficiary_id']}",
                    idempotency_key=f"closing_matching:{period_str}:{sponsor_id}:{entry['beneficiary_id']}",
                    description=f"Bono Matching Cierre Mensual {period_str}",
                )
            if crypto_dec > ZERO:
                WalletLedgerService.record_movement(
                    db,
                    user=sponsor_user,
                    account_code="user_crypto",
                    delta=crypto_dec,
                    event_type="mlm_closing_crypto",
                    counterparty_account="system_treasury",
                    reference_type="monthly_closing_run",
                    reference_id=f"{period_str}:{sponsor_id}:{entry['beneficiary_id']}",
                    idempotency_key=f"closing_crypto:{period_str}:{sponsor_id}:{entry['beneficiary_id']}",
                    description=f"Bono Crypto Fidelización Cierre Mensual {period_str}",
                )
            sponsor_user.monthly_earnings = float(
                to_decimal(sponsor_user.monthly_earnings or 0) + matching_dec
            )
            sponsor_user.total_earnings = float(
                to_decimal(sponsor_user.total_earnings or 0) + matching_dec
            )

        total_matching_usd += matching_bonus
        results.append(entry)

    run.status = "completed"
    run.processed_count = len(results)
    run.total_distributed_usd = round(total_matching_usd, 4)
    run.executed_at = now
    db.commit()
    return results


def process_global_pool(db: Session, period: Optional[str] = None):
    """
    Calculate and distribute the Global Pool Bonus (10% of Global PV, 7% per Diamond Rank)
    at most once per YYYY-MM period using GlobalPoolDistribution and GlobalPoolPayout.
    """
    period_str, start_dt, end_dt = _resolve_period_bounds(period)
    run = _acquire_closing_run(db, "global_pool", period_str)
    now = utc_now()

    pool = (
        db.query(GlobalPool)
        .filter(GlobalPool.name == MASTER_POOL_NAME)
        .with_for_update()
        .first()
    )
    if not pool:
        pool = GlobalPool(name=MASTER_POOL_NAME, total_accumulated=0.0, current_balance=0.0)
        db.add(pool)
        db.flush()

    total_pv = float(
        db.query(func.sum(Order.total_pv))
        .filter(
            Order.status.in_(
                ["paid", "en_preparacion", "pendiente_envio", "enviado", "completado"]
            ),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        )
        .scalar()
        or 0.0
    )
    pool_amount = round(total_pv * 0.10, 4)

    results = {
        "period": period_str,
        "total_pv": total_pv,
        "pool_amount": pool_amount,
        "distributions": [],
    }

    if pool_amount <= 0:
        run.status = "completed"
        run.processed_count = 0
        run.total_distributed_usd = 0.0
        run.executed_at = now
        db.commit()
        return results

    diamond_ranks = [
        "Diamante",
        "Diamante Azul",
        "Diamante Rojo",
        "Diamante Negro",
        "Diamante Corona",
        "Diamante Corona Azul",
        "Diamante Corona Rojo",
        "Diamante Corona Negro",
    ]

    rank_batches = []
    all_user_ids = []
    for rank_name in diamond_ranks:
        rank = db.query(QualifiedRank).filter(QualifiedRank.name == rank_name).first()
        if not rank:
            continue
        qualified_users = (
            db.query(UserQualifiedRank)
            .filter(UserQualifiedRank.rank_id == rank.id)
            .all()
        )
        if qualified_users:
            rank_batches.append((rank_name, qualified_users))
            all_user_ids.extend(uqr.user_id for uqr in qualified_users)

    locked_users = lock_users_ordered(db, all_user_ids)
    total_distributed_usd = 0.0
    payout_count = 0

    for rank_name, qualified_users in rank_batches:
        count = len(qualified_users)
        share_pool = round(pool_amount * 0.07, 4)
        amount_per_user = round(share_pool / count, 4)

        dist_record = GlobalPoolDistribution(
            pool_id=pool.id,
            rank_name=rank_name,
            distribution_date=now,
            total_distributed=share_pool,
            amount_per_user=amount_per_user,
            user_count=count,
            created_at=now,
        )
        db.add(dist_record)
        db.flush()

        for uqr in qualified_users:
            amount_per_user_dec = to_decimal(amount_per_user)
            db.add(
                GlobalPoolPayout(
                    distribution_id=dist_record.id,
                    user_id=uqr.user_id,
                    amount=float(amount_per_user_dec),
                    created_at=now,
                )
            )
            user = locked_users.get(uqr.user_id)
            if user and amount_per_user_dec > ZERO:
                WalletLedgerService.record_movement(
                    db,
                    user=user,
                    account_code="user_available",
                    delta=amount_per_user_dec,
                    event_type="mlm_global_pool",
                    counterparty_account="system_pool_reserve",
                    reference_type="global_pool_distribution",
                    reference_id=str(dist_record.id),
                    idempotency_key=f"closing_global_pool:{period_str}:{dist_record.id}:{user.id}",
                    description=f"Bono Global Pool {period_str} ({rank_name})",
                )
                user.total_earnings = float(
                    to_decimal(user.total_earnings or 0) + amount_per_user_dec
                )
                user.monthly_earnings = float(
                    to_decimal(user.monthly_earnings or 0) + amount_per_user_dec
                )
            payout_count += 1

        total_distributed_usd += share_pool
        results["distributions"].append(
            {
                "rank": rank_name,
                "count": count,
                "share_pool": share_pool,
                "amount_per_user": amount_per_user,
            }
        )

    if total_distributed_usd > 0:
        pool.current_balance = float(
            max(ZERO, to_decimal(pool.current_balance or 0) - to_decimal(total_distributed_usd))
        )

    run.status = "completed"
    run.processed_count = payout_count
    run.total_distributed_usd = round(total_distributed_usd, 4)
    run.executed_at = now
    db.commit()
    return results
