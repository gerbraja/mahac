from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.database.connection import get_db
from backend.database.models.user import User
from backend.database.models.wallet_ledger import WalletLedgerEntry
from backend.services.wallet_ledger_service import (
    LedgerError,
    WalletLedgerService,
)
from backend.utils.auth import get_current_user, require_superadmin
from backend.utils.money import to_decimal
from backend.utils.pagination import apply_pagination_headers

router = APIRouter(prefix="/api/ledger", tags=["Immutable Ledger"])


class LedgerReversalRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=300)
    allow_negative: bool = False


def _serialize_entry(entry: WalletLedgerEntry) -> dict:
    return {
        "id": entry.id,
        "journal_id": entry.journal_id,
        "leg_index": entry.leg_index,
        "idempotency_key": entry.idempotency_key,
        "user_id": entry.user_id,
        "account_code": entry.account_code,
        "entry_type": entry.entry_type,
        "amount": str(to_decimal(entry.amount)),
        "signed_amount": str(to_decimal(entry.signed_amount)),
        "currency": entry.currency,
        "balance_before": str(to_decimal(entry.balance_before))
        if entry.balance_before is not None
        else None,
        "balance_after": str(to_decimal(entry.balance_after))
        if entry.balance_after is not None
        else None,
        "event_type": entry.event_type,
        "reference_type": entry.reference_type,
        "reference_id": entry.reference_id,
        "description": entry.description,
        "actor_user_id": entry.actor_user_id,
        "created_at": entry.created_at.isoformat() if entry.created_at else None,
    }


@router.get("/my-entries")
def get_my_ledger_entries(
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    account_code: Optional[str] = None,
    event_type: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = db.query(WalletLedgerEntry).filter(
        WalletLedgerEntry.user_id == current_user.id
    )
    if account_code:
        query = query.filter(WalletLedgerEntry.account_code == account_code.strip())
    if event_type:
        query = query.filter(WalletLedgerEntry.event_type == event_type.strip())

    total = query.with_entities(func.count(WalletLedgerEntry.id)).scalar() or 0
    entries = (
        query.order_by(WalletLedgerEntry.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    apply_pagination_headers(
        response,
        total=total,
        limit=limit,
        offset=offset,
        count_returned=len(entries),
    )
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": (offset + len(entries)) < total,
        "entries": [_serialize_entry(e) for e in entries],
    }


@router.get("/admin/audit")
def audit_global_ledger(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_superadmin(current_user)
    return WalletLedgerService.verify_journal_integrity(db)


@router.get("/admin/reconcile/{user_id}")
def reconcile_user_ledger(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_superadmin(current_user)
    report = WalletLedgerService.reconcile_user_balances(db, user_id)
    if report is None:
        raise HTTPException(status_code=404, detail="Usuario no encontrado.")
    return report


@router.post("/admin/reverse/{journal_id}")
def reverse_ledger_journal(
    journal_id: str,
    payload: LedgerReversalRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_superadmin(current_user)
    try:
        entries = WalletLedgerService.post_reversal(
            db,
            journal_id=journal_id,
            reason=payload.reason.strip(),
            actor_user_id=current_user.id,
            allow_negative=payload.allow_negative,
        )
        db.commit()
    except LedgerError as exc:
        db.rollback()
        status_code = 404 if "no encontrado" in str(exc).lower() else 400
        raise HTTPException(status_code=status_code, detail=str(exc))

    return {
        "reversed_journal_id": journal_id,
        "reversal_journal_id": entries[0].journal_id,
        "legs": [_serialize_entry(e) for e in entries],
    }
