import os
import hmac
from typing import Optional
from fastapi import Depends, HTTPException, Request
from sqlalchemy import func
from sqlalchemy.orm import Session
from backend.utils.auth import get_current_user_optional, require_superadmin
from backend.database.models.user import User
from backend.database.models.withholding import WithholdingTaxConfig, WithholdingRecord


BANK_TRANSFER_MINIMUM_USD = 11.0  # Mínimo para transferir al Banco y retirar a Banco Personal ($49,500 COP)


BANK_WITHDRAWAL_MINIMUM_USD = 11.0  # Mínimo de retiro a Banco Personal ($11 USD / $49,500 COP)


P2P_TRANSFER_MINIMUM_USD = 3.0  # Mínimo para transferir entre usuarios de la plataforma ($3 USD / $13,500 COP)


P2P_DAILY_MAX_USD = 600.0  # Límite máximo diario para transferencias entre usuarios ($600 USD / $2,700,000 COP)


COP_EXCHANGE_RATE = 4500.0


def _apply_withholding(db: Session, user: User, gross_amount: float, release_type: str, today_year: int) -> float:
    """
    Calculate and record withholding taxes (ReteFuente + ReteICA) for Colombian users.
    Returns the net amount after deductions.
    """
    country = (user.country or '').strip()
    city = (user.city or '').strip()
    is_colombia = 'colombia' in country.lower()

    if not is_colombia or gross_amount <= 0:
        return gross_amount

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
        
    retefuente_amount = round(gross_amount * retefuente_pct / 100, 4)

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
                
    reteica_amount = round(gross_amount * reteica_pct / 100, 4)

    total_withheld = round(retefuente_amount + reteica_amount, 4)
    net_amount = round(gross_amount - total_withheld, 4)

    # Save record
    withholding_record = WithholdingRecord(
        user_id=user.id,
        country=country,
        city=city or None,
        fiscal_year=today_year,
        release_type=release_type,
        gross_amount=gross_amount,
        retefuente_pct=retefuente_pct,
        retefuente_amount=retefuente_amount,
        reteica_pct=reteica_pct,
        reteica_amount=reteica_amount,
        total_withheld=total_withheld,
        net_amount=net_amount
    )
    db.add(withholding_record)
    print(f"[WITHHOLDING] User {user.id} ({country}/{city}): gross={gross_amount:.4f} retefuente={retefuente_amount:.4f} ({retefuente_pct}%) reteica={reteica_amount:.4f} ({reteica_pct}%) net={net_amount:.4f}", flush=True)
    return net_amount


def _require_superadmin_debug_key(current_user: User, key: str) -> None:
    require_superadmin(current_user)
    expected_debug_key = os.getenv("ADMIN_DEBUG_SECRET_KEY", "")
    if not expected_debug_key or not key or not hmac.compare_digest(key, expected_debug_key):
        raise HTTPException(status_code=403, detail="Forbidden")


def _calculate_system_usage_fee_usd(amount_usd: float) -> float:
    """
    Calcula la Tarifa por Uso del Sistema escalonada (en USD) según el monto en COP (Tasa 1 USD = 4500 COP):
      - Hasta $200.000 COP (<= $44.44 USD): $0.00 USD (Gratis)
      - Mayor a $200.000 COP hasta $1.200.000 COP: +$0.50 USD ($2.250 COP)
      - Mayor a $1.200.000 COP hasta $2.000.000 COP: +$1.10 USD ($4.950 COP)
      - Mayor a $2.000.000 COP: +$2.20 USD ($9.900 COP)
    """
    amount_cop = round((amount_usd or 0.0) * COP_EXCHANGE_RATE)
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
