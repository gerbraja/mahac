from fastapi import APIRouter
from firebase_admin import db as firebase_db

from backend.utils.firebase_init import init_firebase_app
from backend.routers.transport_modules import admin, driver_wallet, trips, vehicles
from backend.routers.transport_modules.common import (  # noqa: F401
    CARGO_VEHICLE_TYPES,
    _get_commission_rate,
    logger,
)

# Initialize Firebase Admin if not already initialized (Secret Manager JSON or local file)
init_firebase_app()

router = APIRouter(prefix="/transport", tags=["Transport"])
router.include_router(vehicles.router)
router.include_router(trips.router)
router.include_router(driver_wallet.router)
router.include_router(admin.router)
