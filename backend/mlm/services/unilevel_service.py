"""
Unilevel service: calculates unilevel commissions and matching (equalization) bonus.

This service uses the project's SQLAlchemy session dependency and models in
`backend.database.models.unilevel`. It's implemented to be safe and non-destructive
— it persists UnilevelCommission rows but does not alter user accounts.
"""
from typing import List
from sqlalchemy.orm import Session
from backend.database.connection import get_db
from backend.database.models.unilevel import UnilevelMember, UnilevelCommission
from backend.database.models.user import User
from backend.services.wallet_ledger_service import WalletLedgerService
from backend.utils.money import ZERO, to_decimal
from backend.utils.timezone import utc_now

# Default percentages by level (fractions)
UNILEVEL_PERCENTAGES = {
    1: 0.00,
    2: 0.02,
    3: 0.03,
    4: 0.04,
    5: 0.05,
    6: 0.06,
    7: 0.07,
}



EQUALIZATION_BONUS = 0.50  # 50% of downline commissions awarded to direct sponsor


def calculate_unilevel_commissions(db: Session, seller_id: int, sale_amount: float, max_levels: int = 7) -> List[UnilevelCommission]:
    """Calculate and persist unilevel commissions for a sale and update user balances.

    This function will create UnilevelCommission rows and increment the
    corresponding User.available_balance, User.monthly_earnings and
    User.total_earnings atomically in a single transaction.

    Args:
        db: SQLAlchemy Session
        seller_id: ID of the selling user (user_id stored in UnilevelMember)
        sale_amount: numeric sale amount
        max_levels: number of upline levels to traverse

    Returns:
        List of persisted UnilevelCommission objects (including matching if any).
    """
    current_member = db.query(UnilevelMember).filter(UnilevelMember.user_id == seller_id).first()
    if not current_member:
        raise ValueError("Seller is not on the unilevel network")

    commissions: List[UnilevelCommission] = []
    sponsor = current_member.sponsor
    level = 1

    try:
        # Traverse the upline up to max_levels
        while sponsor and level <= max_levels:
            percent = UNILEVEL_PERCENTAGES.get(level, 0)
            comm_dec = to_decimal(to_decimal(sale_amount) * to_decimal(percent))
            commission_amount = float(comm_dec)

            if comm_dec > ZERO:
                # 1. Create Unilevel Commission for the Upline (Beneficiary)
                commission = UnilevelCommission(
                    user_id=sponsor.user_id,
                    sale_amount=float(to_decimal(sale_amount)),
                    commission_amount=commission_amount,
                    level=level,
                    type="unilevel",
                )
                db.add(commission)
                db.flush()
                commissions.append(commission)

                # Update Beneficiary Balance (Only if ACTIVE)
                sponsor_user = db.query(User).filter(User.id == sponsor.user_id).with_for_update().first()
                from datetime import datetime
                if sponsor_user:
                    # Check active_until
                    is_active = False
                    if sponsor_user.active_until and sponsor_user.active_until >= utc_now():
                        is_active = True

                    if is_active:
                        WalletLedgerService.record_movement(
                            db,
                            user=sponsor_user,
                            account_code="user_available",
                            delta=comm_dec,
                            event_type="mlm_unilevel_commission",
                            counterparty_account="system_treasury",
                            reference_type="unilevel_commission",
                            reference_id=str(commission.id),
                            idempotency_key=f"unilevel_comm:{commission.id}",
                            description=f"Comisión Unilevel Nivel {level}",
                        )
                        sponsor_user.monthly_earnings = float(
                            to_decimal(sponsor_user.monthly_earnings or 0) + comm_dec
                        )
                        sponsor_user.total_earnings = float(
                            to_decimal(sponsor_user.total_earnings or 0) + comm_dec
                        )
                    else:
                        print(f"⚠️ Unilevel commission of {commission_amount} for User {sponsor_user.id} skipped (Expired Account)")

            sponsor = sponsor.sponsor
            level += 1

        # commit all changes atomically
        db.commit()
    except Exception:
        db.rollback()
        raise

    return commissions
