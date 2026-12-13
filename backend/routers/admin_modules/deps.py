from datetime import datetime, timedelta
from fastapi import Depends, HTTPException, status
from backend.utils.auth import get_current_user_object
from backend.utils.timezone import bogota_datetime_to_utc_naive, now_bogota
from backend.database.models.user import User
from backend.utils.timezone import utc_now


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
    """Returns naive UTC (start_dt, end_dt) aligned with America/Bogota calendar boundaries."""
    now_co = now_bogota()
    end = utc_now()
    if period == "this_month":
        start = bogota_datetime_to_utc_naive(now_co.year, now_co.month, 1, 0, 0, 0)
    elif period == "last_month":
        first_this_utc = bogota_datetime_to_utc_naive(now_co.year, now_co.month, 1, 0, 0, 0)
        end = first_this_utc
        if now_co.month == 1:
            start = bogota_datetime_to_utc_naive(now_co.year - 1, 12, 1, 0, 0, 0)
        else:
            start = bogota_datetime_to_utc_naive(now_co.year, now_co.month - 1, 1, 0, 0, 0)
    elif period == "this_year":
        start = bogota_datetime_to_utc_naive(now_co.year, 1, 1, 0, 0, 0)
    else:  # default: "30d"
        start = end - timedelta(days=30)
    return start, end
