from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Request, Response, status
from ..services.session_service import (
    REFRESH_COOKIE_NAME,
    clear_refresh_cookie,
    hash_refresh_token,
    issue_session,
    revoke_all_user_sessions,
    revoke_refresh_token,
    rotate_refresh_session,
)
from sqlalchemy import func
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional
from argon2 import PasswordHasher
from jose import jwt
import hashlib
import logging
import os
import secrets
from datetime import datetime, timedelta

from ..database.connection import get_db
from ..database.models.user import User as UserModel
from ..database.models.binary_global import BinaryGlobalMember
from ..services.cloud_tasks_service import enqueue_email_task, is_cloud_tasks_enabled
from ..utils.websocket_manager import manager
from ..database.models.honor_rank import HonorRank, UserHonor
from ..utils.email_service import send_welcome_email
from ..utils.logging_config import mask_email
from ..utils.pydantic_compat import compat_validator, pattern_field
from ..utils.rate_limit import limiter
from passlib.context import CryptContext
from ..utils.email_service import send_password_reset_email
from backend.utils.timezone import utc_now

logger = logging.getLogger(__name__)

# Password handling
pwd_context = CryptContext(schemes=["argon2", "bcrypt"], deprecated="auto")


def verify_user_password(plain_password: str, stored_hash: str) -> bool:
    """Verify password with Argon2 (exact length) or legacy bcrypt (72 UTF-8 byte cap)."""
    if not plain_password or not stored_hash:
        return False
    if stored_hash.startswith(("$2a$", "$2b$", "$2y$")):
        candidate = plain_password.encode("utf-8")[:72].decode("utf-8", errors="ignore")
    else:
        candidate = plain_password
    return bool(pwd_context.verify(candidate, stored_hash))


def validate_new_password(password: str, field_label: str = "La contraseña") -> None:
    if not password or len(password) < 6:
        raise HTTPException(
            status_code=400,
            detail=f"{field_label} debe tener al menos 6 caracteres.",
        )
    if len(password) > 72 or len(password.encode("utf-8")) > 72:
        raise HTTPException(
            status_code=400,
            detail=f"{field_label} es demasiado larga. Máximo 72 caracteres.",
        )

# Request Models
class LoginData(BaseModel):
    username: Optional[str] = None
    email: Optional[str] = None
    password: str

class RegisterData(BaseModel):
    # Nombre separado para Siigo (evita errores con nombres largos)
    first_name: str = Field(..., max_length=18)
    last_name: str = Field(..., max_length=18)
    name: Optional[str] = None  # Campo heredado (se auto-construye si no se envía)
    email: str = pattern_field(..., pattern=r"^[\w\.-]+@[\w\.-]+\.\w+$")
    username: str = pattern_field(..., max_length=14, pattern=r"^[a-zA-Z0-9_]+$")
    password: str
    confirm_password: str
    referral_code: str
    gender: str
    document_id: str
    document_type: Optional[str] = None       # CC, NIT, CE, PPT, Pasaporte, DNI...
    verification_digit: Optional[str] = None  # DV calculado por el frontend (DIAN, solo Colombia)
    person_type: Optional[str] = "Natural"    # 'Natural' o 'Juridica' (Siigo/DIAN)
    birth_date: str
    phone: str
    address: str
    city: str
    province: str
    postal_code: str
    municipio_id: Optional[str] = None  # Código DIVIPOLA/DANE 5 dígitos (DIAN obligatorio)
    country: str

    @compat_validator('first_name', 'last_name', 'phone', 'address', 'document_id', pre=True)
    def no_html(cls, v):
        if v and ('<' in v or '>' in v):
            raise ValueError('Caracteres no permitidos detectados.')
        return v

router = APIRouter(prefix="/auth", tags=["Auth"])

# ... (omitted code) ...

@router.post("/register")
@limiter.limit("5/minute")
def register(request: Request, response: Response, data: RegisterData, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Register a user with all information at once."""
    try:
        # Validations
        if data.password != data.confirm_password:
            raise HTTPException(status_code=400, detail="Las contraseñas no coinciden")
        validate_new_password(data.password, "La contraseña")
        if data.gender not in ["M", "F"]:
            raise HTTPException(status_code=400, detail="El género debe ser M o F")

        # Check email uniqueness
        existing_email = db.query(UserModel).filter(UserModel.email == data.email).first()
        if existing_email:
            raise HTTPException(status_code=400, detail="El correo ya está registrado")

        # Check username uniqueness
        if " " in data.username:
            raise HTTPException(status_code=400, detail="El nombre de usuario no puede contener espacios")
            
        existing_username = db.query(UserModel).filter(UserModel.username == data.username).first()
        if existing_username:
            raise HTTPException(status_code=400, detail="Este nombre de usuario ya está en uso")

        # Mandatory Referral Check
        if not data.referral_code:
            raise HTTPException(status_code=400, detail="El código de referido es OBLIGATORIO")

        # Verify referrer exists
        ref_trimmed = data.referral_code.strip()
        referer = db.query(UserModel).filter(
            (func.lower(func.trim(UserModel.username)) == func.lower(ref_trimmed)) |
            (func.lower(func.trim(UserModel.referral_code)) == func.lower(ref_trimmed))
        ).first()

        if not referer:
            raise HTTPException(status_code=400, detail="El código de referido no existe. Verifica con tu patrocinador.")

        # Daily Referral Limit Check (Max 20 per day)
        today_start = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
        daily_referrals = db.query(UserModel).filter(
            UserModel.referred_by_id == referer.id,
            UserModel.created_at >= today_start
        ).count()

        if daily_referrals >= 20:
            logger.warning(
                "Daily referral limit reached",
                extra={"referer_id": referer.id, "daily_referrals": daily_referrals},
            )
            raise HTTPException(
                status_code=400, 
                detail="Este patrocinador ha alcanzado su límite diario de registros (20). Por favor intenta de nuevo mañana o contacta soporte."
            )

        # Hash password (using Argon2 for unlimited length support)
        try:
            hashed_password = pwd_context.hash(data.password)
        except Exception as hash_error:
            logger.exception("Password hashing error during registration: %s", type(hash_error).__name__)
            raise HTTPException(
                status_code=400, 
                detail="Error al procesar la contraseña. Intente con otra o contacte soporte."
            )

        # Build full name from separated fields (Siigo compatibility)
        full_name = f"{data.first_name.strip()} {data.last_name.strip()}".strip()

        # Create user record with all information
        new_user = UserModel(
            name=full_name,
            first_name=data.first_name.strip(),
            last_name=data.last_name.strip(),
            email=data.email,
            username=data.username,
            password=hashed_password,
            referral_code=data.username,  # Set referral code to username
            status="pre-affiliate",  # Initially pre-affiliate until payment
            # Personal information
            document_id=data.document_id,
            document_type=data.document_type,
            verification_digit=data.verification_digit,
            person_type=data.person_type or "Natural",
            gender=data.gender,
            birth_date=datetime.strptime(data.birth_date, "%Y-%m-%d").date(),
            phone=data.phone,
            # Address information
            address=data.address,
            city=data.city,
            province=data.province,
            postal_code=data.postal_code,
            municipio_id=data.municipio_id,
            country=data.country,
            active_until=utc_now() + timedelta(days=365)
        )
        
        if referer:
            new_user.referred_by_id = referer.id
            new_user.referred_by = referer.name
        
        db.add(new_user)
        db.commit()
        db.refresh(new_user)
        
        
        # AUTO-REGISTER IN NETWORKS
        # 1. Binary Global (Pre-affiliate)
        try:
            from ..mlm.services.binary_service import register_in_binary_global
            register_in_binary_global(db, new_user.id)
            logger.info("User registered in Binary Global (pre-affiliate)", extra={"user_id": new_user.id})
        except Exception:
            logger.exception("Error registering user in Binary Global", extra={"user_id": new_user.id})
            # db.rollback() # Don't rollback user creation if network fails, just log it. Fix later.

        # 2. Unilevel Network (Universal Access)
        try:
            from ..database.models.unilevel import UnilevelMember
            # Find sponsor's unilevel node
            uni_sponsor = None
            if referer:
                uni_sponsor = db.query(UnilevelMember).filter(UnilevelMember.user_id == referer.id).first()
            
            new_uni = UnilevelMember(
                user_id=new_user.id,
                sponsor_id=uni_sponsor.id if uni_sponsor else None,
                level=(uni_sponsor.level + 1) if uni_sponsor else 1
            )
            db.add(new_uni)
            # db.commit() # Commit handled at end or implicitly? flushing is safer
            db.flush()
            logger.info("User registered in Unilevel Network", extra={"user_id": new_user.id})
        except Exception:
            logger.exception("Error registering user in Unilevel Network", extra={"user_id": new_user.id})

        # 3. Millionaire Binary (Universal Access)
        try:
            from ..mlm.services.binary_millionaire_service import register_in_millionaire
            # This service handles sponsor lookup and placement logic internally
            register_in_millionaire(db, new_user.id)
            logger.info("User registered in Millionaire Binary", extra={"user_id": new_user.id})
        except Exception:
            logger.exception("Error registering user in Millionaire Binary", extra={"user_id": new_user.id})

        # Commit all network registrations
        db.commit()
        
        # Send WebSocket notification for marketing bubbles
        try:
            import asyncio
            from ..utils.marketing import format_display_name, COUNTRY_FLAGS
            
            # Prepare notification data
            full_name = new_user.name if new_user.name else "Usuario TEI"
            country = new_user.country if new_user.country else "Global"
            
            notification_data = {
                "type": "new_pre_affiliate",
                "data": {
                    "name": format_display_name(full_name),
                    "country": country,
                    "flag_emoji": COUNTRY_FLAGS.get(country, "🌍"),
                    "timestamp": new_user.created_at.isoformat() if new_user.created_at else utc_now().isoformat()
                }
            }
            
            # Broadcast to connected clients (fire and forget)
            asyncio.create_task(manager.broadcast(notification_data))
        except Exception as e:
            logger.warning("Error sending WebSocket registration notification: %s", e)
        
        # Send Welcome Email (Cloud Tasks when enabled, BackgroundTasks fallback otherwise)
        referral_link_url = f"https://tuempresainternacional.com/usuario/{new_user.username}"
        welcome_dispatched = False
        if is_cloud_tasks_enabled():
            res_welcome = enqueue_email_task(
                db,
                email_type="welcome",
                payload={
                    "to_email": new_user.email,
                    "username": new_user.username,
                    "full_name": new_user.name,
                    "referral_link": referral_link_url,
                },
                task_key=f"email:welcome:user:{new_user.id}",
            )
            welcome_dispatched = not res_welcome.get("fallback_required", False)
        if not welcome_dispatched:
            background_tasks.add_task(
                send_welcome_email,
                to_email=new_user.email,
                username=new_user.username,
                full_name=new_user.name,
                referral_link=referral_link_url
            )

        # Issue short-lived access token + HttpOnly rotating refresh cookie
        session_data = issue_session(db, new_user, response, request)

        return {
            "message": "¡Registro exitoso!",
            "id": new_user.id,
            "access_token": session_data["access_token"],
            "token_type": session_data["token_type"],
            "expires_in": session_data["expires_in"],
            "username": new_user.username,
            "referral_link": f"/usuario/{new_user.username}"
        }
    
    except HTTPException:
        # Re-raise HTTP exceptions as-is
        raise
    except Exception:
        # Log the error and rollback
        db.rollback()
        logger.exception("Unhandled error in /auth/register")
        raise HTTPException(
            status_code=500, 
            detail="Error al registrar. Por favor intenta de nuevo. Si el problema persiste, contacta soporte."
        )


@router.get("/verify-referral/{username}")
def verify_referral_code(username: str, db: Session = Depends(get_db)):
    """Verify if a username/referral code is valid and return the referrer's info."""
    username_trimmed = username.strip()
    user = db.query(UserModel).filter(
        (func.lower(func.trim(UserModel.username)) == func.lower(username_trimmed)) |
        (func.lower(func.trim(UserModel.referral_code)) == func.lower(username_trimmed))
    ).first()
    
    if user:
        return {
            "valid": True,
            "referrer_name": user.name,
            "referrer_id": user.id,
            "referrer_username": user.username
        }
    return {"valid": False}


from ..utils.auth import get_current_user_object, oauth2_scheme, SECRET_KEY, ALGORITHM


@router.get("/me")
def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    """Get current user data from JWT token."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"require_exp": True})
        role = payload.get("role")
        
        if role == "merchant":
            from ..database.models.merchant import Merchant
            merchant_id = payload.get("merchant_id")
            merchant = db.query(Merchant).filter(Merchant.id == merchant_id).first()
            if not merchant:
                raise HTTPException(status_code=401, detail="Merchant not found")
            # Create a dict with enough fields for the frontend auth context
            return {
                "id": merchant.id,
                "email": merchant.email,
                "name": merchant.name,
                "username": merchant.name,
                "is_admin": False,
                "admin_role": "merchant",
                "status": merchant.status
            }
            
        if payload.get("type") == "refresh":
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")

        user_id: int = payload.get("user_id")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid authentication credentials")
    except jwt.JWTError:
        raise HTTPException(status_code=401, detail="Invalid authentication credentials")
    
    user = db.query(UserModel).filter(UserModel.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if getattr(user, "status", None) == "suspended":
        raise HTTPException(status_code=403, detail="Cuenta suspendida")
    if payload.get("tv") is not None:
        if int(payload["tv"]) != int(getattr(user, "token_version", 1) or 1):
            raise HTTPException(status_code=401, detail="Sesión revocada. Inicia sesión nuevamente.")
    
    # Normalize gender for frontend: DB stores 'M'/'F' but frontend expects 'male'/'female'/'other'
    def _gender_for_client(g):
        if not g:
            return None
        g_lower = str(g).lower()
        if g_lower in ("m", "male"):
            return "male"
        if g_lower in ("f", "female"):
            return "female"
        return "other"

    # Check if user has an active merchant account
    from backend.database.models.merchant import Merchant
    merchant = db.query(Merchant).filter(Merchant.user_id == user.id, Merchant.status == 'active').first()
    is_merchant = merchant is not None

    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "username": user.username,
        "referral_code": user.referral_code or user.username,
        "referral_link": f"/usuario/{user.username}",
        "status": user.status,
        "document_id": user.document_id,
        "is_admin": user.is_admin,
        "admin_role": getattr(user, 'admin_role', None),
        "admin_country": getattr(user, 'admin_country', None),
        "is_merchant": is_merchant,
        # Personal Info (normalize gender for UI)
        "gender": _gender_for_client(user.gender),
        "birth_date": user.birth_date,
        "phone_number": user.phone,
        "country": user.country,
        # Address Info
        "full_address": user.address,
        "city": user.city,
        "province": user.province,
        "postal_code": user.postal_code,
        "created_at": user.created_at,
        "crypto_wallet_address": user.crypto_wallet,
        "package_level": user.package_level,
        # Wallet info (used by dashboard)
        "has_transaction_pin": bool(getattr(user, 'transaction_pin', None)),
        "bank_balance": getattr(user, 'bank_balance', 0.0) or 0.0,
        "available_balance": getattr(user, 'available_balance', 0.0) or 0.0,
        "verified_balance": getattr(user, 'verified_balance', 0.0) or 0.0,
        "rank": _get_user_honor_rank(db, user.id)
    }

def _get_user_honor_rank(db: Session, user_id: int) -> str:
    """Helper to get user's highest honor rank name."""
    highest_rank = db.query(HonorRank).join(UserHonor).filter(
        UserHonor.user_id == user_id
    ).order_by(HonorRank.commission_required.desc()).first()
    
    return highest_rank.name if highest_rank else "Sin Rango"


class UpdateProfileData(BaseModel):
    name: Optional[str] = None
    phone_number: Optional[str] = None
    gender: Optional[str] = None
    full_address: Optional[str] = None
    city: Optional[str] = None
    province: Optional[str] = None
    country: Optional[str] = None
    crypto_wallet: Optional[str] = None # New Wallet Field


@router.put("/profile")
def update_profile(data: UpdateProfileData, current_user: UserModel = Depends(get_current_user_object), db: Session = Depends(get_db)):
    """Update user profile information."""
    
    if data.name:
        current_user.name = data.name
    if data.phone_number:
        current_user.phone = data.phone_number
    if data.crypto_wallet is not None: # Allow empty string to clear it
        current_user.crypto_wallet = data.crypto_wallet
    if data.gender:
        # Accept frontend values 'male'/'female'/'other' and normalize to DB format 'M'/'F' or store as-is for other
        g = data.gender.lower()
        if g in ("male", "m"):
            current_user.gender = "M"
        elif g in ("female", "f"):
            current_user.gender = "F"
        else:
            current_user.gender = data.gender
    if data.full_address:
        current_user.address = data.full_address
    if data.city:
        current_user.city = data.city
    if data.province:
        current_user.province = data.province
    if data.country:
        current_user.country = data.country
        
    try:
        db.commit()
        db.refresh(current_user)
        return {"message": "Profile updated successfully"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error updating profile: {str(e)}")


@router.post("/login")
@limiter.limit("10/minute")
def login(request: Request, response: Response, data: LoginData, db: Session = Depends(get_db)):
    try:
        # Find by username if provided, otherwise by email
        user = None
        if data.username:
            user = db.query(UserModel).filter(UserModel.username == data.username).first()
        elif data.email:
            user = db.query(UserModel).filter(UserModel.email == data.email).first()

        if not user:
            raise HTTPException(status_code=401, detail="Invalid credentials")

        stored_hash = getattr(user, 'password', '') or ''
        
        try:
            valid = verify_user_password(data.password or '', stored_hash)
            if not valid:
                raise HTTPException(status_code=401, detail="Invalid credentials")
        except HTTPException:
            raise
        except Exception:
            # Any verification error
            raise HTTPException(status_code=401, detail="Invalid credentials")

        try:
            if pwd_context.needs_update(stored_hash):
                user.password = pwd_context.hash(data.password)
                db.add(user)
                db.commit()
        except Exception:
            db.rollback()
        
        
        if getattr(user, "status", None) == "suspended":
            raise HTTPException(
                status_code=403,
                detail="Tu cuenta está suspendida. Contacta soporte.",
            )

        return issue_session(db, user, response, request)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Unhandled error in /auth/login: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Internal server error")


# NOTE: The second @router.get("/me") that was here has been REMOVED.
# FastAPI was silently ignoring it because the first definition (above) takes
# precedence. All its fields have been merged into the first endpoint.
# See the get_current_user function above for the combined implementation.


# ==================== SECURITY ENDPOINTS ====================

class ChangePasswordData(BaseModel):
    current_password: str
    new_password: str


class SetTransactionPinData(BaseModel):
    current_password: str
    transaction_pin: str


class LogoutData(BaseModel):
    all_devices: bool = False


@router.post("/refresh")
@limiter.limit("30/minute")
def refresh_session(request: Request, response: Response, db: Session = Depends(get_db)):
    """Rotate HttpOnly refresh cookie and return a fresh short-lived access token."""
    raw_token = request.cookies.get(REFRESH_COOKIE_NAME)
    return rotate_refresh_session(db, raw_token, response, request)


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    data: Optional[LogoutData] = None,
    db: Session = Depends(get_db),
):
    """Revoke current refresh cookie or revoke all active sessions across devices."""
    all_devices = bool(data and data.all_devices)
    raw_token = request.cookies.get(REFRESH_COOKIE_NAME)

    if all_devices:
        target_user = None
        auth_header = request.headers.get("authorization") or ""
        if auth_header.lower().startswith("bearer "):
            from ..utils.auth import _decode_token
            payload = _decode_token(auth_header.split(None, 1)[1].strip())
            if payload and payload.get("user_id") is not None and payload.get("type") != "refresh":
                target_user = db.query(UserModel).filter(UserModel.id == int(payload["user_id"])).first()

        if target_user is None and raw_token and raw_token.strip():
            from ..database.models.refresh_token import RefreshToken
            token_row = (
                db.query(RefreshToken)
                .filter(
                    RefreshToken.token_hash == hash_refresh_token(raw_token.strip()),
                    RefreshToken.revoked_at.is_(None),
                )
                .first()
            )
            if token_row:
                target_user = db.query(UserModel).filter(UserModel.id == token_row.user_id).first()

        if target_user is not None:
            revoke_all_user_sessions(db, target_user)
            db.commit()

        clear_refresh_cookie(response, request)
        return {"message": "Sesión cerrada en todos los dispositivos.", "all_devices": True}

    revoke_refresh_token(db, raw_token, response, request)
    return {"message": "Sesión cerrada exitosamente.", "all_devices": False}


@router.put("/change-password")
def change_password(request: Request, response: Response, data: ChangePasswordData, current_user: UserModel = Depends(get_current_user_object), db: Session = Depends(get_db)):
    """Change user's access password."""
    
    # Verify current password
    if not verify_user_password(data.current_password or "", current_user.password):
        raise HTTPException(
            status_code=401,
            detail="Contraseña actual incorrecta"
        )

    validate_new_password(data.new_password, "La nueva contraseña")
    
    # Hash new password
    try:
        hashed = pwd_context.hash(data.new_password)
    except Exception as hash_error:
        logger.exception("Password hashing error during change-password: %s", type(hash_error).__name__)
        raise HTTPException(
            status_code=400,
            detail="Error al procesar la nueva contraseña. Por favor intenta con una contraseña diferente."
        )
    
    # Update password, revoke all existing sessions, and issue fresh rotated session
    current_user.password = hashed

    try:
        revoke_all_user_sessions(db, current_user)
        session_data = issue_session(db, current_user, response, request)
        db.refresh(current_user)
        return {
            "message": "Contraseña actualizada exitosamente",
            **session_data,
        }
    except Exception as e:
        db.rollback()
        logger.exception("Error updating password: %s", type(e).__name__)
        raise HTTPException(
            status_code=500,
            detail=f"Error al actualizar la contraseña: {str(e)}"
        )


@router.put("/set-transaction-pin")
def set_transaction_pin(data: SetTransactionPinData, current_user: UserModel = Depends(get_current_user_object), db: Session = Depends(get_db)):
    """Set or update user's transaction PIN."""
    
    # Verify current password
    if not verify_user_password(data.current_password or "", current_user.password):
        raise HTTPException(
            status_code=401,
            detail="Contraseña actual incorrecta. Debes ingresar la contraseña con la que inicias sesión en la plataforma."
        )
    
    # Validate PIN format
    import re
    pin = data.transaction_pin
    if not pin or len(pin) < 8 or len(pin) > 12:
        raise HTTPException(status_code=400, detail=f"La clave de transacción debe tener entre 8 y 12 caracteres (actualmente tiene {len(pin) if pin else 0}).")
    if not re.search(r'[A-ZÁÉÍÓÚÑ]', pin):
        raise HTTPException(status_code=400, detail="Falta una letra mayúscula (A-Z) en la clave de transacción.")
    if not re.search(r'[0-9]', pin):
        raise HTTPException(status_code=400, detail="Falta un número (0-9) en la clave de transacción.")
    if not re.search(r'[^a-zA-Z0-9áéíóúÁÉÍÓÚñÑüÜ\s]', pin):
        raise HTTPException(status_code=400, detail="Falta un símbolo especial (*, #, $, %, &, /, @, !, ?, ., etc.) en la clave de transacción.")
    
    # Hash transaction PIN
    try:
        hashed_pin = pwd_context.hash(data.transaction_pin)
    except Exception as hash_error:
        logger.exception("PIN hashing error: %s", type(hash_error).__name__)
        raise HTTPException(
            status_code=400,
            detail="Error al procesar la clave de transacción. Por favor intenta de nuevo."
        )
    
    # Update transaction PIN
    current_user.transaction_pin = hashed_pin
    
    try:
        db.commit()
        db.refresh(current_user)
        return {"message": "Clave de transacción configurada exitosamente"}
    except Exception as e:
        db.rollback()
        logger.exception("Error setting transaction PIN: %s", type(e).__name__)
        raise HTTPException(
            status_code=500,
            detail="Error al configurar la clave de transacción. Por favor intenta de nuevo."
        )


# ==================== PASSWORD RECOVERY ====================
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://tuempresainternacional.com")


class ForgotPasswordData(BaseModel):
    email: str


class ResetPasswordData(BaseModel):
    token: str
    new_password: str


@router.post("/forgot-password")
@limiter.limit("5/minute")
def forgot_password(request: Request, data: ForgotPasswordData, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """
    Request a password reset. Always returns success to avoid revealing
    whether an email is registered (security best practice).
    """
    try:
        email_to_search = data.email.strip().lower()
        masked = mask_email(email_to_search)
        logger.info("Password reset request received", extra={"email_masked": masked})
        user = db.query(UserModel).filter(func.lower(func.trim(UserModel.email)) == email_to_search).first()

        if user:
            # Generate secure token and set expiration (1 hour)
            token = secrets.token_urlsafe(48)
            user.reset_token = token
            user.reset_token_expires = utc_now() + timedelta(hours=1)

            db.commit()

            reset_link = f"{FRONTEND_URL}/reset-password?token={token}"
            reset_dispatched = False
            if is_cloud_tasks_enabled():
                token_tag = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
                res_reset = enqueue_email_task(
                    db,
                    email_type="password_reset",
                    payload={"user_id": user.id},
                    task_key=f"email:password_reset:user:{user.id}:{token_tag}",
                )
                reset_dispatched = not res_reset.get("fallback_required", False)
            if not reset_dispatched:
                background_tasks.add_task(send_password_reset_email, to_email=user.email, reset_link=reset_link)
            logger.info("Password reset email queued", extra={"user_id": user.id, "email_masked": masked})

    except Exception as e:
        logger.exception("Error processing /auth/forgot-password: %s", type(e).__name__)
        # Still return success to not leak info

    # Always return the same message
    return {"message": "Si el correo existe en nuestro sistema, recibirás un enlace de recuperación en breve."}


@router.post("/reset-password")
@limiter.limit("5/minute")
def reset_password(request: Request, data: ResetPasswordData, db: Session = Depends(get_db)):
    """Reset password using a valid, non-expired token."""
    if not data.token or not data.token.strip():
        raise HTTPException(status_code=400, detail="Token inválido o expirado.")

    # Find user by token
    user = db.query(UserModel).filter(UserModel.reset_token == data.token.strip()).first()

    if not user:
        raise HTTPException(status_code=400, detail="Token inválido o expirado.")

    if not user.reset_token_expires or user.reset_token_expires < utc_now():
        user.reset_token = None
        user.reset_token_expires = None
        db.commit()
        raise HTTPException(status_code=400, detail="El enlace de recuperación ha expirado. Por favor solicita uno nuevo.")

    validate_new_password(data.new_password, "La nueva contraseña")
        
    try:
        # Hash new password and revoke all active sessions immediately
        user.password = pwd_context.hash(data.new_password)
        user.reset_token = None
        user.reset_token_expires = None
        revoke_all_user_sessions(db, user)
        db.commit()
        return {"message": "Contraseña actualizada exitosamente."}
    except Exception as e:
        db.rollback()
        logger.exception("Error resetting password: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Error al restablecer la contraseña.")

# NOTE: The second @router.get("/me") that was here has been REMOVED.
# FastAPI was silently ignoring it because the first definition (above) takes
# precedence. All its fields have been merged into the first endpoint.
# See the get_current_user function above for the combined implementation.




from ..database.models.merchant import Merchant

class MagicTokenData(BaseModel):
    token: str

@router.post("/magic-merchant")
@limiter.limit("10/minute")
def magic_merchant_login(request: Request, data: MagicTokenData, db: Session = Depends(get_db)):
    """
    Login endpoint for allied merchants using their magic link token.
    """
    merchant = db.query(Merchant).filter(Merchant.magic_token == data.token).first()
    
    if not merchant:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token inválido o expirado"
        )
        
    if merchant.status != 'active':
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Este comercio está inactivo"
        )
        
    # Generate access token specific for merchant (valid for 7 days)
    token = jwt.encode({
        "merchant_id": merchant.id,
        "role": "merchant",
        "exp": utc_now() + timedelta(days=7)
    }, SECRET_KEY, algorithm=ALGORITHM)
    
    return {
        "access_token": token,
        "token_type": "bearer",
        "merchant_id": merchant.id,
        "name": merchant.name,
        "role": "merchant"
    }

@router.get("/firebase-token")
def get_firebase_token(
    current_user: UserModel = Depends(get_current_user_object),
    db: Session = Depends(get_db),
):
    """Generate a Firebase Custom Token with role/ownership claims for RTDB security rules."""
    from firebase_admin import auth as firebase_auth
    from backend.utils.firebase_init import init_firebase_app
    from backend.database.models.transport import Vehicle, VehicleStatus

    init_firebase_app()

    approved_vehicle = (
        db.query(Vehicle.id)
        .filter(
            Vehicle.user_id == current_user.id,
            Vehicle.status.in_([VehicleStatus.APPROVED.value, "approved"]),
        )
        .first()
    )
    claims = {
        "user_id": int(current_user.id),
        "is_driver": bool(approved_vehicle is not None),
        "is_admin": bool(getattr(current_user, "is_admin", False)),
    }

    try:
        custom_token = firebase_auth.create_custom_token(str(current_user.id), claims)
        return {
            "token": custom_token.decode('utf-8') if isinstance(custom_token, bytes) else custom_token,
            "claims": claims,
        }
    except Exception as e:
        logger.exception("Error creating Firebase token: %s", type(e).__name__)
        raise HTTPException(status_code=500, detail="Error generating secure token")
