from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from backend.database.connection import get_db
from backend.database.models.user import User
from backend.mlm.services.closing_service import ClosingAlreadyExecutedError
from backend.mlm.services.pool_service import distribute_monthly_pools, MASTER_POOL_NAME
from backend.utils.auth import get_current_user, require_admin, require_superadmin

router = APIRouter(
    prefix="/admin/pools",
    tags=["admin-pools"],
    responses={404: {"description": "Not found"}},
)

@router.post("/distribute-monthly")
def trigger_monthly_distribution(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Manually trigger the monthly distribution of Global Pools (Superadmin only).
    """
    require_superadmin(current_user)
    
    try:
        distribute_monthly_pools(db)
        return {"status": "success", "message": "Monthly distribution process completed."}
    except ClosingAlreadyExecutedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/status")
def get_pool_status(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_admin(current_user)
    from backend.database.models.global_pool import GlobalPool
    pool = db.query(GlobalPool).filter_by(name=MASTER_POOL_NAME).first()
    if not pool:
        return {"name": MASTER_POOL_NAME, "balance": 0.0, "accumulated": 0.0}
    return {
        "name": pool.name,
        "balance": pool.current_balance,
        "total_accumulated": pool.total_accumulated,
        "last_updated": pool.last_updated
    }
