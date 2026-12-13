"""Single source of truth for USD <-> COP exchange rates across TEI."""

import os
from datetime import datetime
from typing import Any, Dict, Optional
from sqlalchemy.orm import Session

from backend.database.models.exchange_rate import ExchangeRateConfig
from backend.utils.timezone import utc_now

INTERNAL_RATE_KEY = "internal_tei_cop"
MARKET_TRM_KEY = "market_trm_cop"

DEFAULT_INTERNAL_TEI_RATE = float(os.getenv("TEI_INTERNAL_EXCHANGE_RATE", "4500.0"))
DEFAULT_MARKET_TRM_RATE = float(os.getenv("TEI_DEFAULT_MARKET_TRM", "4500.0"))


class ExchangeRateService:
    """Centralized service managing internal TEI exchange rate and external market TRM."""

    @staticmethod
    def get_rate(db: Optional[Session], rate_key: str, default: float) -> float:
        if db is None:
            return float(default)
        try:
            row = (
                db.query(ExchangeRateConfig)
                .filter(ExchangeRateConfig.rate_key == rate_key)
                .first()
            )
            if row is not None:
                val = getattr(row, "rate_value", None)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) > 0:
                    return float(val)
        except Exception:
            pass
        return float(default)

    @staticmethod
    def get_internal_rate(db: Optional[Session] = None) -> float:
        return ExchangeRateService.get_rate(db, INTERNAL_RATE_KEY, DEFAULT_INTERNAL_TEI_RATE)

    @staticmethod
    def get_market_trm(db: Optional[Session] = None) -> float:
        return ExchangeRateService.get_rate(db, MARKET_TRM_KEY, DEFAULT_MARKET_TRM_RATE)

    @staticmethod
    def set_rate(
        db: Session,
        rate_key: str,
        rate_value: float,
        source: str = "manual",
        updated_by_user_id: Optional[int] = None,
        commit: bool = True,
    ) -> ExchangeRateConfig:
        val = float(rate_value)
        if val <= 0:
            raise ValueError("La tasa de cambio debe ser mayor a 0")

        now = utc_now()
        row = (
            db.query(ExchangeRateConfig)
            .filter(ExchangeRateConfig.rate_key == rate_key)
            .first()
        )
        if row is None:
            row = ExchangeRateConfig(
                rate_key=rate_key,
                rate_value=val,
                source=source,
                updated_by_user_id=updated_by_user_id,
                updated_at=now,
            )
            db.add(row)
        else:
            row.rate_value = val
            row.source = source
            if updated_by_user_id is not None:
                row.updated_by_user_id = updated_by_user_id
            row.updated_at = now

        db.flush()
        if commit:
            db.commit()
            db.refresh(row)
        return row

    @staticmethod
    def cop_to_usd(amount_cop: float, db: Optional[Session] = None, decimals: int = 4) -> float:
        rate = ExchangeRateService.get_internal_rate(db)
        if rate <= 0:
            rate = DEFAULT_INTERNAL_TEI_RATE
        return round(float(amount_cop or 0.0) / rate, decimals)

    @staticmethod
    def usd_to_cop(amount_usd: float, db: Optional[Session] = None) -> float:
        rate = ExchangeRateService.get_internal_rate(db)
        return float(amount_usd or 0.0) * rate

    @staticmethod
    def get_all_rates(db: Session) -> Dict[str, Any]:
        rows = db.query(ExchangeRateConfig).all()
        by_key = {r.rate_key: r for r in rows}

        def _meta(key: str, default: float) -> Dict[str, Any]:
            r = by_key.get(key)
            if r is None:
                return {
                    "rate_key": key,
                    "rate_value": float(default),
                    "source": "default",
                    "updated_by_user_id": None,
                    "updated_at": None,
                }
            return {
                "rate_key": r.rate_key,
                "rate_value": float(r.rate_value),
                "source": r.source,
                "updated_by_user_id": r.updated_by_user_id,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }

        internal_meta = _meta(INTERNAL_RATE_KEY, DEFAULT_INTERNAL_TEI_RATE)
        market_meta = _meta(MARKET_TRM_KEY, DEFAULT_MARKET_TRM_RATE)

        return {
            "internal_tei_cop": internal_meta["rate_value"],
            "market_trm_cop": market_meta["rate_value"],
            "details": [internal_meta, market_meta],
        }
