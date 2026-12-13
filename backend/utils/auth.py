from typing import Optional
import os
import secrets
import logging
from fastapi import Depends, HTTPException, Header
from jose import jwt, JWTError
from sqlalchemy.orm import Session

from backend.database.connection import get_db
from backend.database.models.user import User
from backend.utils.logging_config import set_sentry_user_context

logger = logging.getLogger(__name__)

_env_secret = os.getenv("SECRET_KEY", "").strip()
if not _env_secret:
    is_prod = bool(os.getenv("K_SERVICE")) or os.getenv("ENVIRONMENT", "").lower() == "production"
    if is_prod and os.getenv("TESTING", "").lower() != "true":
        raise RuntimeError("CRITICAL SECURITY ERROR: SECRET_KEY environment variable must be set in production.")
    _env_secret = secrets.token_urlsafe(48)
    logger.warning("SECRET_KEY environment variable not set; using ephemeral key for local/test session.")

SECRET_KEY = _env_secret
ALGORITHM = os.getenv("ALGORITHM", "HS256")


def _decode_token(token: str) -> Optional[dict]:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"require_exp": True})
    except JWTError:
        return None


def _validate_user_and_token_claims(
    payload: dict,
    user: Optional[User],
    *,
    not_found_status: int = 401,
) -> User:
    if payload.get("type") == "refresh":
        raise HTTPException(status_code=401, detail="Invalid token type")
    if not user:
        raise HTTPException(status_code=not_found_status, detail="User not found")
    if getattr(user, "status", None) == "suspended":
        raise HTTPException(status_code=403, detail="Cuenta suspendida")
    if payload.get("tv") is not None:
        expected_tv = int(getattr(user, "token_version", 1) or 1)
        try:
            token_tv = int(payload["tv"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=401, detail="Invalid token version")
        if token_tv != expected_tv:
            raise HTTPException(
                status_code=401,
                detail="Sesión revocada. Inicia sesión nuevamente.",
            )
    set_sentry_user_context(user)
    return user


def get_current_user(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> User:
    """Extract bearer token, validate expiry/token_version, and return User."""
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing Authorization header")

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=401, detail="Invalid Authorization header")

    token = parts[1]
    payload = _decode_token(token)
    if not payload or "user_id" not in payload or payload.get("type") == "refresh":
        raise HTTPException(status_code=401, detail="Invalid token")

    user = db.query(User).filter(User.id == int(payload["user_id"])).first()
    return _validate_user_and_token_claims(payload, user, not_found_status=401)


def get_current_user_optional(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> Optional[User]:
    """Similar to get_current_user but returns None if no valid token is present."""
    if not authorization:
        return None

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None

    try:
        token = parts[1]
        payload = _decode_token(token)
        if not payload or "user_id" not in payload or payload.get("type") == "refresh":
            return None

        user = db.query(User).filter(User.id == int(payload["user_id"])).first()
        return _validate_user_and_token_claims(payload, user, not_found_status=401)
    except Exception:
        return None

from fastapi.security import OAuth2PasswordBearer

# Note: The tokenUrl should match your login route.
# In routers/auth.py, the login route is usually /auth/login or /api/auth/login
# Here we use relative path or absolute path as needed by Swagger UI.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")

def get_current_user_object(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    """Get current user object from JWT token. Returns User model instance for use in dependencies.
    
    Moved here from routers/auth.py to avoid circular imports.
    """
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"require_exp": True})
        user_id: int = payload.get("user_id")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid authentication credentials")
    
    if payload.get("type") == "refresh":
        raise HTTPException(status_code=401, detail="Invalid authentication credentials")

    user = db.query(User).filter(User.id == user_id).first()
    return _validate_user_and_token_claims(payload, user, not_found_status=404)


def require_admin(current_user: User) -> User:
    """Ensure the authenticated user has admin privileges."""
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return current_user


def require_superadmin(current_user: User) -> User:
    """Ensure the authenticated user is a superadmin."""
    if not getattr(current_user, "is_admin", False) or getattr(current_user, "admin_role", "") != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin privileges required")
    return current_user


def require_owner_or_admin(current_user: User, target_user_id: int) -> User:
    """Ensure the caller owns the target user_id or is an admin."""
    if current_user.id != target_user_id and not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Not authorized")
    return current_user


def verify_country_admin_scope(current_user: User, target_country: Optional[str]) -> None:
    """Restrict country_admin users to targets within their assigned countries."""
    if getattr(current_user, "admin_role", "") == "country_admin":
        admin_countries = {c.strip().lower() for c in (current_user.admin_country or "").split(",") if c.strip()}
        target_norm = (target_country or "").strip().lower()
        if not admin_countries or not target_norm or target_norm not in admin_countries:
            raise HTTPException(status_code=403, detail="No tienes permiso para operar sobre usuarios de otros países")
