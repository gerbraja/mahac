import os
import hmac
from datetime import datetime
from decimal import Decimal
from typing import Optional
from fastapi import Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session
from backend.utils.auth import get_current_user_optional, require_superadmin
from backend.services.wallet_ledger_service import (
    LedgerLeg,
    WalletLedgerService,
)
from backend.utils.money import ZERO, to_cents, to_decimal
from backend.database.models.user import User
from backend.database.models.withholding import WithholdingTaxConfig, WithholdingRecord
from backend.database.models.qualified_rank import UserQualifiedRank
from backend.database.models.global_pool import GlobalPoolPayout
from backend.database.models.sponsorship import SponsorshipCommission
from backend.database.models.binary import BinaryCommission
from backend.database.models.unilevel import UnilevelCommission
from backend.database.models.binary_global import BinaryGlobalCommission
from backend.database.models.matrix import MatrixCommission
from backend.services.exchange_rate_service import DEFAULT_INTERNAL_TEI_RATE
from backend.utils.timezone import (
    BOGOTA_TZ,
    bogota_datetime_to_utc_naive,
    now_bogota,
    to_bogota,
)


BANK_TRANSFER_MINIMUM_USD = 11.0  # Mínimo para transferir al Banco y retirar a Banco Personal ($49,500 COP)


BANK_WITHDRAWAL_MINIMUM_USD = 11.0  # Mínimo de retiro a Banco Personal ($11 USD / $49,500 COP)


P2P_TRANSFER_MINIMUM_USD = 3.0  # Mínimo para transferir entre usuarios de la plataforma ($3 USD / $13,500 COP)


P2P_DAILY_MAX_USD = 600.0  # Límite máximo diario para transferencias entre usuarios ($600 USD / $2,700,000 COP)


COP_EXCHANGE_RATE = DEFAULT_INTERNAL_TEI_RATE


def _apply_withholding(db: Session, user: User, gross_amount: float, release_type: str, today_year: int) -> float:
    """
    Calculate and record withholding taxes (ReteFuente + ReteICA) for Colombian users
    using exact Decimal arithmetic. Returns the net amount after deductions.
    """
    country = (user.country or '').strip()
    city = (user.city or '').strip()
    is_colombia = 'colombia' in country.lower()
    gross_dec = to_decimal(gross_amount)

    if not is_colombia or gross_dec <= ZERO:
        return float(gross_dec)

    # Try to find the user's approved KYC record with their custom tax profile
    from backend.database.models.compliance_record import ComplianceRecord
    record = db.query(ComplianceRecord).filter(
        ComplianceRecord.user_id == user.id,
        ComplianceRecord.status == 'approved'
    ).first()

    # 1. ReteFuente (national — applies to all Colombia)
    if record:
        retefuente_pct = record.retefuente_rate if record.apply_retefuente else 0.0
    else:
        # Fallback to general database configuration
        retefuente_cfg = db.query(WithholdingTaxConfig).filter(
            WithholdingTaxConfig.country == 'Colombia',
            WithholdingTaxConfig.city == None,
            WithholdingTaxConfig.tax_type == 'retefuente',
            WithholdingTaxConfig.active == True
        ).first()
        retefuente_pct = retefuente_cfg.percentage if retefuente_cfg else 6.0

    retefuente_pct_dec = to_decimal(retefuente_pct)
    retefuente_amount_dec = to_decimal(gross_dec * retefuente_pct_dec / Decimal("100"))

    # 2. ReteICA (municipal — only if city matches a config or is set in approved KYC)
    reteica_pct = 0.0
    if record:
        reteica_pct = record.reteica_rate if record.apply_reteica else 0.0
    else:
        # Fallback to municipal database configuration
        if city:
            reteica_cfg = db.query(WithholdingTaxConfig).filter(
                WithholdingTaxConfig.country == 'Colombia',
                WithholdingTaxConfig.city.ilike(city),
                WithholdingTaxConfig.tax_type == 'reteica',
                WithholdingTaxConfig.active == True
            ).first()
            if reteica_cfg:
                reteica_pct = reteica_cfg.percentage

    reteica_pct_dec = to_decimal(reteica_pct)
    reteica_amount_dec = to_decimal(gross_dec * reteica_pct_dec / Decimal("100"))

    total_withheld_dec = to_decimal(retefuente_amount_dec + reteica_amount_dec)
    net_amount_dec = max(ZERO, to_decimal(gross_dec - total_withheld_dec))

    # Save record
    withholding_record = WithholdingRecord(
        user_id=user.id,
        country=country,
        city=city or None,
        fiscal_year=today_year,
        release_type=release_type,
        gross_amount=float(gross_dec),
        retefuente_pct=float(retefuente_pct_dec),
        retefuente_amount=float(retefuente_amount_dec),
        reteica_pct=float(reteica_pct_dec),
        reteica_amount=float(reteica_amount_dec),
        total_withheld=float(total_withheld_dec),
        net_amount=float(net_amount_dec),
    )
    db.add(withholding_record)
    print(f"[WITHHOLDING] User {user.id} ({country}/{city}): gross={gross_dec:.4f} retefuente={retefuente_amount_dec:.4f} ({retefuente_pct_dec}%) reteica={reteica_amount_dec:.4f} ({reteica_pct_dec}%) net={net_amount_dec:.4f}", flush=True)
    return float(net_amount_dec)


def _require_superadmin_debug_key(current_user: User, key: str) -> None:
    require_superadmin(current_user)
    expected_debug_key = os.getenv("ADMIN_DEBUG_SECRET_KEY", "")
    if not expected_debug_key or not key or not hmac.compare_digest(key, expected_debug_key):
        raise HTTPException(status_code=403, detail="Forbidden")


def _calculate_system_usage_fee_usd(amount_usd: float, exchange_rate: Optional[float] = None) -> float:
    """
    Calcula la Tarifa por Uso del Sistema escalonada (en USD) según el monto en COP:
      - Hasta $200.000 COP: $0.00 USD (Gratis)
      - Mayor a $200.000 COP hasta $1.200.000 COP: +$0.50 USD
      - Mayor a $1.200.000 COP hasta $2.000.000 COP: +$1.10 USD
      - Mayor a $2.000.000 COP: +$2.20 USD
    """
    rate = float(exchange_rate) if exchange_rate and exchange_rate > 0 else COP_EXCHANGE_RATE
    amount_cop = round((amount_usd or 0.0) * rate)
    if amount_cop > 2000000:
        return 2.20
    elif amount_cop > 1200000:
        return 1.10
    elif amount_cop > 200000:
        return 0.50
    return 0.0


def _verify_cron_or_admin(
    request: Request,
    current_user: Optional[User] = Depends(get_current_user_optional),
):
    cron_secret = os.getenv("CRON_SECRET", "")
    req_secret = request.headers.get("x-cron-secret", "")
    is_admin = bool(current_user and getattr(current_user, "is_admin", False))
    has_valid_cron_secret = bool(cron_secret and req_secret and hmac.compare_digest(req_secret, cron_secret))
    if is_admin or has_valid_cron_secret:
        return True
    raise HTTPException(status_code=403, detail="Not authorized to run cron job")


def _find_target_user_by_identifier(db: Session, raw_query: str):
    q = (raw_query or "").strip()
    if not q:
        return None
    if q.startswith("@"):
        q = q[1:].strip()
    target = db.query(User).filter(func.lower(User.username) == q.lower()).first()
    if not target and q.isdigit():
        target = db.query(User).filter(User.id == int(q)).first()
    if not target:
        target = db.query(User).filter(User.document_id == q).first()
    if not target:
        target = db.query(User).filter(func.lower(User.email) == q.lower()).first()
    return target


def compute_pending_releases_for_user(
    db: Session,
    user: User,
    now: Optional[datetime] = None,
) -> dict:
    """
    Pure read-only calculation of pending commission releases into Caja Fuerte (bank_balance).
    Evaluates monthly cutoffs (days 01, 11, 21 at 00:01 America/Bogota) sequentially against
    available_balance and excludes non-fiat crypto_bonus rows from general release totals.
    """
    if now is None:
        ref_now = now_bogota()
    elif now.tzinfo is None:
        ref_now = now.replace(tzinfo=BOGOTA_TZ)
    else:
        ref_now = to_bogota(now)

    year, month, day = ref_now.year, ref_now.month, ref_now.day
    remaining_avail = max(0.0, float(user.available_balance or 0.0))

    pending_matrix = 0.0
    cutoff_matrix_co = datetime(year, month, 11, 0, 1, 0, tzinfo=BOGOTA_TZ)
    cutoff_matrix_utc = bogota_datetime_to_utc_naive(year, month, 11, 0, 1, 0)
    if ref_now >= cutoff_matrix_co:
        matrix_total = (
            db.query(func.sum(MatrixCommission.amount))
            .filter(
                MatrixCommission.user_id == user.id,
                MatrixCommission.created_at <= cutoff_matrix_utc,
            )
            .scalar()
            or 0.0
        )
        raw_matrix = max(0.0, float(matrix_total) - float(user.released_matrix or 0.0))
        pending_matrix = round(min(raw_matrix, remaining_avail), 4)
        remaining_avail = max(0.0, round(remaining_avail - pending_matrix, 4))

    pending_millionaire = 0.0
    cutoff_millionaire_co = datetime(year, month, 21, 0, 1, 0, tzinfo=BOGOTA_TZ)
    cutoff_millionaire_utc = bogota_datetime_to_utc_naive(year, month, 21, 0, 1, 0)
    if ref_now >= cutoff_millionaire_co:
        millionaire_total = (
            db.query(func.sum(BinaryCommission.commission_amount))
            .filter(
                BinaryCommission.user_id == user.id,
                BinaryCommission.type == "millionaire_level_bonus",
                BinaryCommission.created_at <= cutoff_millionaire_utc,
            )
            .scalar()
            or 0.0
        )
        raw_millionaire = max(0.0, float(millionaire_total) - float(user.released_millionaire or 0.0))
        pending_millionaire = round(min(raw_millionaire, remaining_avail), 4)
        remaining_avail = max(0.0, round(remaining_avail - pending_millionaire, 4))

    pending_general = 0.0
    cutoff_general_co = datetime(year, month, 1, 0, 1, 0, tzinfo=BOGOTA_TZ)
    cutoff_general_utc = bogota_datetime_to_utc_naive(year, month, 1, 0, 1, 0)
    if ref_now >= cutoff_general_co:
        bin_gen = (
            db.query(func.sum(BinaryCommission.commission_amount))
            .filter(
                BinaryCommission.user_id == user.id,
                func.coalesce(BinaryCommission.type, "") != "millionaire_level_bonus",
                BinaryCommission.created_at <= cutoff_general_utc,
            )
            .scalar()
            or 0.0
        )
        bin_global = (
            db.query(func.sum(BinaryGlobalCommission.commission_amount))
            .filter(
                BinaryGlobalCommission.user_id == user.id,
                BinaryGlobalCommission.paid_at <= cutoff_general_utc,
            )
            .scalar()
            or 0.0
        )
        uni_gen = (
            db.query(func.sum(UnilevelCommission.commission_amount))
            .filter(
                UnilevelCommission.user_id == user.id,
                func.coalesce(UnilevelCommission.type, "") != "crypto_bonus",
                UnilevelCommission.created_at <= cutoff_general_utc,
            )
            .scalar()
            or 0.0
        )
        spon_gen = (
            db.query(func.sum(SponsorshipCommission.commission_amount))
            .filter(
                SponsorshipCommission.sponsor_id == user.id,
                SponsorshipCommission.created_at <= cutoff_general_utc,
            )
            .scalar()
            or 0.0
        )
        pool_gen = (
            db.query(func.sum(GlobalPoolPayout.amount))
            .filter(
                GlobalPoolPayout.user_id == user.id,
                GlobalPoolPayout.created_at <= cutoff_general_utc,
            )
            .scalar()
            or 0.0
        )
        rank_gen = sum(
            qr.rank.reward_amount
            for qr in db.query(UserQualifiedRank)
            .filter(
                UserQualifiedRank.user_id == user.id,
                UserQualifiedRank.achieved_at <= cutoff_general_utc,
            )
            .all()
            if qr.rank and qr.rank.reward_amount
        )
        total_general = float(bin_gen) + float(bin_global) + float(uni_gen) + float(spon_gen) + float(pool_gen) + float(rank_gen)
        raw_general = max(0.0, total_general - float(user.released_general or 0.0))
        pending_general = round(min(raw_general, remaining_avail), 4)

    total_available_to_release = round(pending_matrix + pending_millionaire + pending_general, 4)
    positive_windows = [
        w
        for w, amt in (
            ("matrix", pending_matrix),
            ("millionaire", pending_millionaire),
            ("general", pending_general),
        )
        if amt > 0
    ]
    if len(positive_windows) == 1:
        active_window = positive_windows[0]
    elif len(positive_windows) > 1:
        active_window = "multi"
    else:
        active_window = "matrix" if day == 11 else "millionaire" if day == 21 else "general" if day == 1 else None

    return {
        "pending_matrix": pending_matrix,
        "pending_millionaire": pending_millionaire,
        "pending_general": pending_general,
        "total_available_to_release": total_available_to_release,
        "active_window": active_window,
        "day": day,
        "now": ref_now,
    }


def execute_user_release_to_vault(
    db: Session,
    user: User,
    now: Optional[datetime] = None,
    auto_transfer_to_bank: bool = False,
) -> dict:
    """
    Atomically move eligible released commissions from available_balance into bank_balance
    (and optionally into verified_balance with withholding taxes) via double-entry ledger.
    Caller must hold FOR UPDATE lock on `user` and manage transaction commit/rollback.
    """
    rel = compute_pending_releases_for_user(db, user, now=now)
    pending_matrix_dec = to_decimal(rel["pending_matrix"])
    pending_millionaire_dec = to_decimal(rel["pending_millionaire"])
    pending_general_dec = to_decimal(rel["pending_general"])
    released_total_dec = to_decimal(pending_matrix_dec + pending_millionaire_dec + pending_general_dec)

    if released_total_dec > ZERO:
        WalletLedgerService.post_journal(
            db,
            event_type="release_to_vault",
            legs=[
                LedgerLeg(
                    account_code="user_available",
                    signed_amount=-released_total_dec,
                    user=user,
                    description="Liberación de Disponible a Caja Fuerte",
                ),
                LedgerLeg(
                    account_code="user_vault",
                    signed_amount=released_total_dec,
                    user=user,
                    description="Ingreso a Caja Fuerte por liberación",
                ),
            ],
            reference_type="user",
            reference_id=str(user.id),
            description="Liberación de comisiones a Caja Fuerte",
            actor_user_id=user.id,
        )
        user.released_matrix = float(to_decimal(user.released_matrix or 0) + pending_matrix_dec)
        user.released_millionaire = float(to_decimal(user.released_millionaire or 0) + pending_millionaire_dec)
        user.released_general = float(to_decimal(user.released_general or 0) + pending_general_dec)

    auto_transferred = False
    net_transferred_dec = ZERO
    vault_dec = to_decimal(user.bank_balance or 0)
    if (
        auto_transfer_to_bank
        and user.is_kyc_verified
        and to_cents(vault_dec) >= to_cents(BANK_TRANSFER_MINIMUM_USD)
    ):
        gross_dec = vault_dec
        net_transferred_dec = to_decimal(
            _apply_withholding(db, user, float(gross_dec), "vault_to_bank", rel["now"].year)
        )
        withheld_dec = to_decimal(gross_dec - net_transferred_dec)
        legs = [
            LedgerLeg(
                account_code="user_vault",
                signed_amount=-gross_dec,
                user=user,
                description="Traslado automático Caja Fuerte -> Banco TEI",
            )
        ]
        if net_transferred_dec > ZERO:
            legs.append(
                LedgerLeg(
                    account_code="user_verified",
                    signed_amount=net_transferred_dec,
                    user=user,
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
        if gross_dec > ZERO:
            WalletLedgerService.post_journal(
                db,
                event_type="vault_to_bank",
                legs=legs,
                reference_type="user",
                reference_id=str(user.id),
                description="Traslado automático Caja Fuerte -> Banco TEI",
                actor_user_id=user.id,
            )
        auto_transferred = True

    return {
        "released_total": float(released_total_dec),
        "breakdown": {
            "matrix": float(pending_matrix_dec),
            "millionaire": float(pending_millionaire_dec),
            "general": float(pending_general_dec),
        },
        "auto_transferred": auto_transferred,
        "net_transferred": float(net_transferred_dec),
    }
