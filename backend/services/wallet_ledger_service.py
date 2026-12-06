from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence
import uuid

from sqlalchemy.orm import Session

from backend.database.models.user import User
from backend.database.models.wallet_ledger import (
    LedgerImmutabilityError,
    WalletLedgerEntry,
)
from backend.utils.concurrency import lock_users_ordered
from backend.utils.money import ZERO, to_decimal

USER_WALLET_ACCOUNTS: Dict[str, str] = {
    "user_available": "available_balance",
    "user_vault": "bank_balance",
    "user_verified": "verified_balance",
    "user_purchase": "purchase_balance",
    "user_crypto": "crypto_balance",
}

SYSTEM_ACCOUNTS = frozenset(
    {
        "system_treasury",
        "system_fees",
        "system_tax_withholding",
        "system_escrow",
        "system_pool_reserve",
    }
)


class LedgerError(ValueError):
    """Base error for invalid double-entry ledger operations."""


class LedgerBalanceError(LedgerError):
    """Raised when a journal's debit/credit legs do not sum to 0.0000."""


class InsufficientFundsError(LedgerError):
    """Raised when a wallet debit would take a user bucket below zero."""


@dataclass(frozen=True)
class LedgerLeg:
    account_code: str
    signed_amount: Any
    user: Optional[User] = None
    description: Optional[str] = None
    allow_negative: bool = False


class WalletLedgerService:
    """
    Centralized transactional double-entry ledger service.
    Guarantees:
      - Exact Decimal arithmetic rounded to 4 decimals (NUMERIC(18, 4)).
      - Every journal sums strictly to 0.0000 across all legs.
      - Overdraft protection before mutating any ORM model.
      - Idempotency key deduplication and immutable append-only records.
    """

    @classmethod
    def post_journal(
        cls,
        db: Session,
        *,
        event_type: str,
        legs: Sequence[LedgerLeg],
        currency: str = "USD",
        reference_type: Optional[str] = None,
        reference_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        description: Optional[str] = None,
        actor_user_id: Optional[int] = None,
    ) -> List[WalletLedgerEntry]:
        if idempotency_key:
            existing = (
                db.query(WalletLedgerEntry)
                .filter(WalletLedgerEntry.idempotency_key == idempotency_key)
                .order_by(WalletLedgerEntry.leg_index.asc())
                .all()
            )
            if existing:
                return existing

        if not legs or len(legs) < 2:
            raise LedgerBalanceError(
                "Todo asiento contable de doble partida requiere al menos 2 líneas."
            )

        parsed_legs: List[tuple[Decimal, LedgerLeg]] = []
        net_sum = ZERO

        for leg in legs:
            q_amt = to_decimal(leg.signed_amount)
            if q_amt == ZERO:
                raise LedgerError(
                    f"La línea de cuenta '{leg.account_code}' no puede tener monto 0.0000."
                )

            if leg.account_code in USER_WALLET_ACCOUNTS:
                if leg.user is None or leg.user.id is None:
                    raise LedgerError(
                        f"La cuenta de usuario '{leg.account_code}' requiere una instancia persistida de User."
                    )
            elif leg.account_code in SYSTEM_ACCOUNTS:
                if leg.user is not None:
                    raise LedgerError(
                        f"La cuenta del sistema '{leg.account_code}' no debe asociarse a un usuario."
                    )
            else:
                raise LedgerError(f"Cuenta contable desconocida: '{leg.account_code}'.")

            net_sum += q_amt
            parsed_legs.append((q_amt, leg))

        if net_sum != ZERO:
            raise LedgerBalanceError(
                f"Asiento desbalanceado para evento '{event_type}': suma neta={net_sum}"
            )

        running_balances: Dict[tuple[int, str], Decimal] = {}
        computed_legs: List[tuple[Decimal, LedgerLeg, Optional[Decimal], Optional[Decimal]]] = []

        # Validate all resulting user balances BEFORE mutating any user column
        for q_amt, leg in parsed_legs:
            if leg.account_code in USER_WALLET_ACCOUNTS:
                assert leg.user is not None
                col_name = USER_WALLET_ACCOUNTS[leg.account_code]
                cache_key = (int(leg.user.id), leg.account_code)
                if cache_key not in running_balances:
                    running_balances[cache_key] = to_decimal(getattr(leg.user, col_name, 0))

                bal_before = running_balances[cache_key]
                bal_after = to_decimal(bal_before + q_amt)
                if bal_after < ZERO and not leg.allow_negative:
                    raise InsufficientFundsError(
                        f"Saldo insuficiente en cuenta '{leg.account_code}' para usuario {leg.user.id}: "
                        f"actual={bal_before}, delta={q_amt}, resultante={bal_after}"
                    )
                running_balances[cache_key] = bal_after
                computed_legs.append((q_amt, leg, bal_before, bal_after))
            else:
                computed_legs.append((q_amt, leg, None, None))

        journal_id = str(uuid.uuid4())
        entries: List[WalletLedgerEntry] = []

        for idx, (q_amt, leg, bal_before, bal_after) in enumerate(computed_legs):
            if leg.account_code in USER_WALLET_ACCOUNTS and leg.user is not None:
                col_name = USER_WALLET_ACCOUNTS[leg.account_code]
                setattr(leg.user, col_name, float(bal_after))

            entries.append(
                WalletLedgerEntry(
                    journal_id=journal_id,
                    leg_index=idx,
                    idempotency_key=idempotency_key,
                    user_id=leg.user.id if leg.user is not None else None,
                    account_code=leg.account_code,
                    entry_type="credit" if q_amt > ZERO else "debit",
                    amount=abs(q_amt),
                    signed_amount=q_amt,
                    currency=(currency or "USD").upper(),
                    balance_before=bal_before,
                    balance_after=bal_after,
                    event_type=event_type,
                    reference_type=reference_type,
                    reference_id=str(reference_id) if reference_id is not None else None,
                    description=leg.description or description,
                    actor_user_id=actor_user_id,
                )
            )

        db.add_all(entries)
        db.flush()
        return entries

    @classmethod
    def record_movement(
        cls,
        db: Session,
        *,
        user: User,
        account_code: str,
        delta: Any,
        event_type: str,
        counterparty_account: str = "system_treasury",
        currency: str = "USD",
        reference_type: Optional[str] = None,
        reference_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        description: Optional[str] = None,
        actor_user_id: Optional[int] = None,
        allow_negative: bool = False,
    ) -> List[WalletLedgerEntry]:
        delta_dec = to_decimal(delta)
        legs = [
            LedgerLeg(
                account_code=account_code,
                signed_amount=delta_dec,
                user=user,
                description=description,
                allow_negative=allow_negative,
            ),
            LedgerLeg(
                account_code=counterparty_account,
                signed_amount=-delta_dec,
                user=None,
                description=description,
            ),
        ]
        return cls.post_journal(
            db,
            event_type=event_type,
            legs=legs,
            currency=currency,
            reference_type=reference_type,
            reference_id=reference_id,
            idempotency_key=idempotency_key,
            description=description,
            actor_user_id=actor_user_id,
        )

    @classmethod
    def post_reversal(
        cls,
        db: Session,
        *,
        journal_id: str,
        reason: str,
        actor_user_id: Optional[int] = None,
        allow_negative: bool = False,
    ) -> List[WalletLedgerEntry]:
        rev_key = f"reversal:{journal_id}"
        existing = (
            db.query(WalletLedgerEntry)
            .filter(WalletLedgerEntry.idempotency_key == rev_key)
            .order_by(WalletLedgerEntry.leg_index.asc())
            .all()
        )
        if existing:
            return existing

        orig_entries = (
            db.query(WalletLedgerEntry)
            .filter(WalletLedgerEntry.journal_id == journal_id)
            .order_by(WalletLedgerEntry.leg_index.asc())
            .all()
        )
        if not orig_entries:
            raise LedgerError(f"Asiento contable no encontrado: {journal_id}")

        user_ids = [e.user_id for e in orig_entries if e.user_id is not None]
        locked_users = lock_users_ordered(db, user_ids)

        legs: List[LedgerLeg] = []
        for entry in orig_entries:
            u = locked_users.get(entry.user_id) if entry.user_id is not None else None
            if entry.user_id is not None and not u:
                raise LedgerError(f"Usuario {entry.user_id} no encontrado para reverso.")
            legs.append(
                LedgerLeg(
                    account_code=entry.account_code,
                    signed_amount=-to_decimal(entry.signed_amount),
                    user=u,
                    description=reason,
                    allow_negative=allow_negative,
                )
            )

        orig_event = orig_entries[0].event_type or "unknown"
        rev_event = f"reversal:{orig_event}"[:60]
        return cls.post_journal(
            db,
            event_type=rev_event,
            legs=legs,
            currency=orig_entries[0].currency or "USD",
            reference_type="ledger_journal",
            reference_id=journal_id,
            idempotency_key=rev_key,
            description=reason,
            actor_user_id=actor_user_id,
        )

    @classmethod
    def verify_journal_integrity(cls, db: Session) -> Dict[str, Any]:
        rows = db.query(
            WalletLedgerEntry.journal_id,
            WalletLedgerEntry.account_code,
            WalletLedgerEntry.signed_amount,
        ).all()

        journal_sums: Dict[str, Decimal] = {}
        account_sums: Dict[str, Decimal] = {}
        global_net = ZERO

        for jid, acct, s_amt in rows:
            dec_amt = to_decimal(s_amt)
            global_net += dec_amt
            journal_sums[jid] = journal_sums.get(jid, ZERO) + dec_amt
            account_sums[acct] = account_sums.get(acct, ZERO) + dec_amt

        unbalanced = [jid for jid, total in journal_sums.items() if total != ZERO]
        return {
            "total_entries": len(rows),
            "total_journals": len(journal_sums),
            "global_net_sum": str(global_net),
            "unbalanced_journals": unbalanced,
            "unbalanced_journals_count": len(unbalanced),
            "is_balanced": (global_net == ZERO and len(unbalanced) == 0),
            "trial_balance_by_account": {
                acct: str(total) for acct, total in sorted(account_sums.items())
            },
        }

    @classmethod
    def reconcile_user_balances(cls, db: Session, user_id: int) -> Optional[Dict[str, Any]]:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return None

        entries = (
            db.query(WalletLedgerEntry)
            .filter(WalletLedgerEntry.user_id == user_id)
            .order_by(WalletLedgerEntry.id.asc())
            .all()
        )

        by_account: Dict[str, List[WalletLedgerEntry]] = {}
        for e in entries:
            by_account.setdefault(e.account_code, []).append(e)

        buckets: Dict[str, Dict[str, Any]] = {}
        all_in_sync = True

        for account_code, col_name in USER_WALLET_ACCOUNTS.items():
            current_bal = to_decimal(getattr(user, col_name, 0))
            acct_entries = by_account.get(account_code, [])
            net_sum = sum((to_decimal(e.signed_amount) for e in acct_entries), ZERO)
            latest_after = (
                to_decimal(acct_entries[-1].balance_after)
                if acct_entries and acct_entries[-1].balance_after is not None
                else None
            )
            in_sync = True if not acct_entries else (latest_after == current_bal)
            if not in_sync:
                all_in_sync = False
            buckets[account_code] = {
                "column": col_name,
                "current_balance": str(current_bal),
                "ledger_entries_count": len(acct_entries),
                "ledger_net_sum": str(net_sum),
                "latest_ledger_balance_after": str(latest_after) if latest_after is not None else None,
                "in_sync_with_latest_entry": in_sync,
            }

        return {
            "user_id": user.id,
            "username": user.username,
            "total_entries": len(entries),
            "all_buckets_in_sync": all_in_sync,
            "buckets": buckets,
        }


__all__ = [
    "InsufficientFundsError",
    "LedgerBalanceError",
    "LedgerError",
    "LedgerImmutabilityError",
    "LedgerLeg",
    "SYSTEM_ACCOUNTS",
    "USER_WALLET_ACCOUNTS",
    "WalletLedgerService",
]
