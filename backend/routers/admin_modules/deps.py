from datetime import datetime, timedelta
from fastapi import Depends, HTTPException, status
from backend.utils.auth import get_current_user_object
from backend.database.models.user import User


def get_current_admin_user(current_user: User = Depends(get_current_user_object)):
    if not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The user doesn't have enough privileges"
        )
    return current_user


def get_superadmin_user(current_user: User = Depends(get_current_admin_user)):
    if getattr(current_user, 'admin_role', 'user') != 'superadmin':
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This action requires Super Admin privileges"
        )
    return current_user


def _get_period_range(period: str):
    """Returns (start_dt, end_dt) for the given period string."""
    
    now = datetime.utcnow()
    if period == "this_month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = now
    elif period == "last_month":
        first_this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = first_this
        start = (first_this - timedelta(days=1)).replace(day=1)
    elif period == "this_year":
        start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        end = now
    else:  # default: "30d"
        end = now
        start = now - timedelta(days=30)
    return start, end
