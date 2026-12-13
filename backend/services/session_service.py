import hashlib
import os
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

from fastapi import HTTPException, Request, Response
from jose import jwt
from sqlalchemy.orm import Session

from backend.database.models.refresh_token import RefreshToken
from backend.database.models.user import User
from backend.utils.timezone import utc_now

REFRESH_COOKIE_NAME = "tei_refresh_token"
REFRESH_COOKIE_PATH = "/auth"


def get_access_token_expire_minutes() -> int:
    try:
        return max(1, int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30")))
    except ValueError:
        return 30


def get_refresh_token_expire_days() -> int:
    try:
        return max(1, int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "14")))
    except ValueError:
        return 14


def resolve_cookie_policy(request: Optional[Request] = None) -> Tuple[bool, str]:
    """Determine Secure and SameSite cookie attributes for local HTTP vs HTTPS Cloud Run."""
    forwarded_proto = ""
    is_https = False
    if request is not None:
        forwarded_proto = (
            (request.headers.get("x-forwarded-proto") or "")
            .split(",")[0]
            .strip()
            .lower()
        )
        is_https = request.url.scheme == "https" or forwarded_proto == "https"

    is_prod = bool(os.getenv("K_SERVICE")) or os.getenv("ENVIRONMENT", "").lower() == "production"
    env_secure = os.getenv("COOKIE_SECURE")
    if env_secure is not None:
        secure = env_secure.strip().lower() == "true"
    else:
        secure = is_https or is_prod

    env_samesite = os.getenv("COOKIE_SAMESITE")
    if env_samesite is not None:
        samesite = env_samesite.strip().lower()
    else:
        samesite = "none" if secure else "lax"

    if not secure and samesite == "none":
        samesite = "lax"

    return secure, samesite


def hash_refresh_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _extract_client_ip(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    forwarded = request.headers.get("x-forwarded-for") or ""
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return str(request.client.host)[:64]
    return None


def _extract_user_agent(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    ua = request.headers.get("user-agent")
    return ua[:300] if ua else None


def create_access_token(
    user: User,
    *,
    expires_minutes: Optional[int] = None,
    extra_claims: Optional[Dict[str, Any]] = None,
) -> str:
    from backend.utils.auth import ALGORITHM, SECRET_KEY

    exp_mins = (
        expires_minutes
        if expires_minutes is not None
        else get_access_token_expire_minutes()
    )
    payload: Dict[str, Any] = {
        "user_id": int(user.id),
        "is_admin": bool(getattr(user, "is_admin", False)),
        "admin_role": getattr(user, "admin_role", None),
        "admin_country": getattr(user, "admin_country", None),
        "tv": int(getattr(user, "token_version", 1) or 1),
        "type": "access",
        "exp": utc_now() + timedelta(minutes=exp_mins),
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def set_refresh_cookie(
    response: Response,
    raw_token: str,
    request: Optional[Request] = None,
) -> None:
    secure, samesite = resolve_cookie_policy(request)
    max_age = get_refresh_token_expire_days() * 86400
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        secure=secure,
        samesite=samesite,
        path=REFRESH_COOKIE_PATH,
        max_age=max_age,
    )


def clear_refresh_cookie(
    response: Response,
    request: Optional[Request] = None,
) -> None:
    secure, samesite = resolve_cookie_policy(request)
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path=REFRESH_COOKIE_PATH,
        secure=secure,
        samesite=samesite,
        httponly=True,
    )


def issue_session(
    db: Session,
    user: User,
    response: Response,
    request: Optional[Request] = None,
    *,
    family_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a short-lived access token plus a rotating HttpOnly refresh cookie."""
    exp_mins = get_access_token_expire_minutes()
    refresh_days = get_refresh_token_expire_days()
    access_token = create_access_token(user, expires_minutes=exp_mins)

    raw_refresh = secrets.token_urlsafe(48)
    refresh_hash = hash_refresh_token(raw_refresh)
    fam_id = family_id or secrets.token_hex(16)
    now = utc_now()

    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=refresh_hash,
            family_id=fam_id,
            expires_at=now + timedelta(days=refresh_days),
            user_agent=_extract_user_agent(request),
            ip_address=_extract_client_ip(request),
            created_at=now,
        )
    )
    db.commit()
    set_refresh_cookie(response, raw_refresh, request)

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": exp_mins * 60,
    }


def _revoke_family(db: Session, family_id: str, now: datetime) -> None:
    db.query(RefreshToken).filter(
        RefreshToken.family_id == family_id,
        RefreshToken.revoked_at.is_(None),
    ).update({RefreshToken.revoked_at: now}, synchronize_session=False)


def rotate_refresh_session(
    db: Session,
    raw_token: Optional[str],
    response: Response,
    request: Optional[Request] = None,
) -> Dict[str, Any]:
    """Validate and rotate an HttpOnly refresh token, revoking the token family on reuse."""
    if not raw_token or not raw_token.strip():
        clear_refresh_cookie(response, request)
        raise HTTPException(
            status_code=401,
            detail="Sesión expirada o inexistente. Inicia sesión nuevamente.",
        )

    token_hash = hash_refresh_token(raw_token.strip())
    record = (
        db.query(RefreshToken)
        .filter(RefreshToken.token_hash == token_hash)
        .with_for_update()
        .first()
    )
    if not record:
        clear_refresh_cookie(response, request)
        raise HTTPException(
            status_code=401,
            detail="Refresh token inválido. Inicia sesión nuevamente.",
        )

    now = utc_now()
    if record.revoked_at is not None:
        # Reuse detected: invalidate entire session family immediately
        _revoke_family(db, record.family_id, now)
        db.commit()
        clear_refresh_cookie(response, request)
        raise HTTPException(
            status_code=401,
            detail="Sesión revocada por actividad sospechosa. Inicia sesión nuevamente.",
        )

    if record.expires_at <= now:
        record.revoked_at = now
        db.commit()
        clear_refresh_cookie(response, request)
        raise HTTPException(
            status_code=401,
            detail="Sesión expirada. Inicia sesión nuevamente.",
        )

    user = db.query(User).filter(User.id == record.user_id).first()
    if not user:
        _revoke_family(db, record.family_id, now)
        db.commit()
        clear_refresh_cookie(response, request)
        raise HTTPException(status_code=401, detail="Usuario no encontrado.")

    if getattr(user, "status", None) == "suspended":
        _revoke_family(db, record.family_id, now)
        db.commit()
        clear_refresh_cookie(response, request)
        raise HTTPException(
            status_code=403,
            detail="Tu cuenta está suspendida. Contacta soporte.",
        )

    new_raw = secrets.token_urlsafe(48)
    new_hash = hash_refresh_token(new_raw)
    refresh_days = get_refresh_token_expire_days()
    exp_mins = get_access_token_expire_minutes()

    record.revoked_at = now
    record.replaced_by_hash = new_hash
    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=new_hash,
            family_id=record.family_id,
            expires_at=now + timedelta(days=refresh_days),
            user_agent=_extract_user_agent(request),
            ip_address=_extract_client_ip(request),
            created_at=now,
        )
    )
    db.commit()

    set_refresh_cookie(response, new_raw, request)
    access_token = create_access_token(user, expires_minutes=exp_mins)
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": exp_mins * 60,
    }


def revoke_refresh_token(
    db: Session,
    raw_token: Optional[str],
    response: Response,
    request: Optional[Request] = None,
) -> bool:
    revoked = False
    if raw_token and raw_token.strip():
        token_hash = hash_refresh_token(raw_token.strip())
        record = (
            db.query(RefreshToken)
            .filter(
                RefreshToken.token_hash == token_hash,
                RefreshToken.revoked_at.is_(None),
            )
            .first()
        )
        if record:
            record.revoked_at = utc_now()
            db.commit()
            revoked = True
    clear_refresh_cookie(response, request)
    return revoked


def revoke_all_user_sessions(db: Session, user: User) -> int:
    """Increment user.token_version and revoke all active refresh tokens in DB."""
    now = utc_now()
    user.token_version = int(getattr(user, "token_version", 1) or 1) + 1
    db.add(user)
    count = (
        db.query(RefreshToken)
        .filter(
            RefreshToken.user_id == user.id,
            RefreshToken.revoked_at.is_(None),
        )
        .update({RefreshToken.revoked_at: now}, synchronize_session=False)
    )
    db.flush()
    return int(count or 0)
