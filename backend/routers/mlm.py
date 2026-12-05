from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from backend.database.connection import get_db
from backend.database.models.user import User
from backend.utils.auth import get_current_user, require_superadmin

router = APIRouter(prefix="/mlm", tags=["Plan Multinivel"])


@router.get("/")
async def mlm_status():
    return {"status": "activo", "message": "Sistema multinivel operativo"}

@router.post("/closing")
def run_monthly_closing(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Run the monthly closing process manually (Superadmin only)."""
    from backend.mlm.services.closing_service import (
        ClosingAlreadyExecutedError,
        process_monthly_closing,
    )
    require_superadmin(current_user)
    try:
        results = process_monthly_closing(db)
        return {"message": "Monthly closing completed", "processed_count": len(results), "details": results}
    except ClosingAlreadyExecutedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
