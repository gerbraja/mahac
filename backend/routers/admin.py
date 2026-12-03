from fastapi import APIRouter

from backend.routers.admin_modules import maintenance, payments, ranks, reports, users
from backend.routers.admin_modules.deps import (  # noqa: F401
    _get_period_range,
    get_current_admin_user,
    get_superadmin_user,
)
from backend.routers.admin_modules.payments import (  # noqa: F401
    approve_payment,
    reject_payment,
)
from backend.routers.admin_modules.users import (  # noqa: F401
    impersonate_user,
    reset_user_password,
    reset_user_transaction_pin,
)

router = APIRouter(prefix="/api/admin", tags=["Admin"])
router.include_router(users.router)
router.include_router(payments.router)
router.include_router(ranks.router)
router.include_router(reports.router)
router.include_router(maintenance.router)
