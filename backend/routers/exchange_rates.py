from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.database.connection import get_db
from backend.database.models.user import User
from backend.services.exchange_rate_service import (
    ExchangeRateService,
    INTERNAL_RATE_KEY,
    MARKET_TRM_KEY,
)
from backend.utils.auth import get_current_user, require_superadmin

router = APIRouter(prefix="/api/exchange-rates", tags=["Exchange Rates"])


class ExchangeRateUpdate(BaseModel):
    internal_tei_cop: Optional[float] = Field(default=None, gt=0)
    market_trm_cop: Optional[float] = Field(default=None, gt=0)


@router.get("")
def get_exchange_rates(db: Session = Depends(get_db)):
    return ExchangeRateService.get_all_rates(db)


@router.put("")
def update_exchange_rates(
    payload: ExchangeRateUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_superadmin(current_user)

    if payload.internal_tei_cop is None and payload.market_trm_cop is None:
        raise HTTPException(
            status_code=400,
            detail="Debe enviar al menos internal_tei_cop o market_trm_cop",
        )

    try:
        if payload.internal_tei_cop is not None:
            ExchangeRateService.set_rate(
                db,
                INTERNAL_RATE_KEY,
                float(payload.internal_tei_cop),
                source="admin_manual",
                updated_by_user_id=current_user.id,
                commit=False,
            )
        if payload.market_trm_cop is not None:
            ExchangeRateService.set_rate(
                db,
                MARKET_TRM_KEY,
                float(payload.market_trm_cop),
                source="admin_manual",
                updated_by_user_id=current_user.id,
                commit=False,
            )
        db.commit()
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))

    return {
        "status": "success",
        **ExchangeRateService.get_all_rates(db),
    }
