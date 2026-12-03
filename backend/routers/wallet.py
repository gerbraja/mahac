from fastapi import APIRouter

from backend.routers.wallet_modules import balances, cron_admin, transfers_pos
from backend.routers.wallet_modules.common import (  # noqa: F401
    BANK_TRANSFER_MINIMUM_USD,
    BANK_WITHDRAWAL_MINIMUM_USD,
    COP_EXCHANGE_RATE,
    P2P_DAILY_MAX_USD,
    P2P_TRANSFER_MINIMUM_USD,
    _apply_withholding,
    _require_superadmin_debug_key,
    _verify_cron_or_admin,
)

router = APIRouter(prefix="/wallet", tags=["Wallet"])
router.include_router(balances.router)
router.include_router(transfers_pos.router)
router.include_router(cron_admin.router)
