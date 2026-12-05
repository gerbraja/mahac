import os
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session
from sqlalchemy import text
from datetime import datetime
from backend.database.connection import get_db
from backend.database.models.user import User
from backend.database.models.transport import Vehicle, VehicleStatus, DriverLegalAudit, DriverCredit, VehicleType
from backend.schemas.transport import VehicleCreate, VehicleResponse, DriverStatusUpdate
from backend.utils.auth import get_current_user_object as get_current_user
from backend.routers.transport_modules.common import logger
from backend.services.exchange_rate_service import ExchangeRateService

router = APIRouter()


@router.get("/emergency-migrate")
def emergency_migrate(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Not authorized")
    results = {}
    migrations = [
        ("rating_avg", "ALTER TABLE users ADD COLUMN IF NOT EXISTS rating_avg FLOAT DEFAULT 5.0;"),
        ("rating_count", "ALTER TABLE users ADD COLUMN IF NOT EXISTS rating_count INTEGER DEFAULT 0;"),
        ("driver_rating", "ALTER TABLE trips ADD COLUMN IF NOT EXISTS driver_rating INTEGER;"),
        ("passenger_rating", "ALTER TABLE trips ADD COLUMN IF NOT EXISTS passenger_rating INTEGER;"),
        ("driver_rating_comment", "ALTER TABLE trips ADD COLUMN IF NOT EXISTS driver_rating_comment VARCHAR(255);"),
        ("passenger_rating_comment", "ALTER TABLE trips ADD COLUMN IF NOT EXISTS passenger_rating_comment VARCHAR(255);"),
        ("payment_method", "ALTER TABLE trips ADD COLUMN IF NOT EXISTS payment_method VARCHAR(50) DEFAULT 'cash';"),
        ("driver_earnings", "ALTER TABLE trips ADD COLUMN IF NOT EXISTS driver_earnings FLOAT;"),
        ("driver_credits_used", "ALTER TABLE driver_credits ADD COLUMN IF NOT EXISTS used_commission_cop FLOAT DEFAULT 0.0;"),
        ("driver_credits_deadline", "ALTER TABLE driver_credits ADD COLUMN IF NOT EXISTS deadline_started_at TIMESTAMP NULL;")
    ]
    for col, query in migrations:
        try:
            db.execute(text(query))
            db.commit()
            results[col] = "migrated"
        except Exception as e:
            db.rollback()
            try:
                clean_q = query.replace("IF NOT EXISTS ", "")
                db.execute(text(clean_q))
                db.commit()
                results[col] = "migrated_fallback"
            except Exception as e2:
                db.rollback()
                results[col] = f"handled: {str(e2)[:60]}"

    return {"status": "finished", "results": results}


@router.post("/vehicle", response_model=VehicleResponse, status_code=status.HTTP_201_CREATED)
def register_vehicle(payload: VehicleCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Register a new vehicle to become a driver """
    existing_vehicle = db.query(Vehicle).filter(Vehicle.user_id == current_user.id).first()
    if existing_vehicle:
        raise HTTPException(status_code=400, detail="User already has a registered vehicle.")
        
    plate_exists = db.query(Vehicle).filter(Vehicle.license_plate == payload.license_plate).first()
    if plate_exists:
        raise HTTPException(status_code=400, detail="License plate already registered.")

    calculated_year = payload.year
    if not calculated_year and payload.model and str(payload.model).isdigit():
        calculated_year = int(payload.model)

    vehicle = Vehicle(
        user_id=current_user.id,
        type=payload.type,
        brand=payload.brand,
        model=payload.model,
        year=calculated_year,
        color=payload.color,
        license_plate=payload.license_plate,
        cargo_capacity_kg=payload.cargo_capacity_kg,
        selfie_url=payload.selfie_url,
        license_url=payload.license_url,
        property_card_url=payload.property_card_url,
        status=VehicleStatus.PENDING # Requires manual admin approval in MVP
    )
    
    db.add(vehicle)
    db.commit()
    db.refresh(vehicle)
    return vehicle


@router.post("/vehicle/accept-terms", status_code=status.HTTP_201_CREATED)
def accept_driver_terms(
    request: Request,
    docs_declared_ok: bool,
    terms_accepted: bool,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Registra la aceptación legal del conductor en la tabla de auditoría.
    Debe llamarse ANTES de registrar el vehículo.
    Guarda: conductor_id, timestamp, ip_address, user_agent, checkboxes marcados.
    """
    if not docs_declared_ok or not terms_accepted:
        raise HTTPException(
            status_code=400,
            detail="El conductor debe aceptar ambas declaraciones obligatorias."
        )

    # Capturar IP real (considera proxies/Cloud Run)
    forwarded_for = request.headers.get("X-Forwarded-For")
    ip_address = forwarded_for.split(",")[0].strip() if forwarded_for else (request.client.host if request.client else "unknown")
    user_agent = request.headers.get("User-Agent", "unknown")

    audit = DriverLegalAudit(
        conductor_id=current_user.id,
        terms_version_accepted="v1.0-2026",
        ip_address=ip_address,
        user_agent=user_agent,
        app_version="web-1.0",
        docs_declared_ok=docs_declared_ok,
        terms_accepted=terms_accepted,
    )
    db.add(audit)
    db.commit()
    db.refresh(audit)
    return {
        "message": "Aceptación registrada exitosamente.",
        "audit_id": audit.id,
        "accepted_at": audit.accepted_at.isoformat(),
        "terms_version": audit.terms_version_accepted,
    }


@router.get("/vehicle/me", response_model=VehicleResponse)
def get_my_vehicle(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Get current user's registered vehicle """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get('id')
    vehicle = db.query(Vehicle).filter(Vehicle.user_id == user_id).first()
    if not vehicle:
        raise HTTPException(status_code=404, detail="Vehicle not found.")
    return vehicle


@router.post("/vehicle/status")
def update_driver_status(payload: DriverStatusUpdate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Update driver online/offline status """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get('id')
    vehicle = db.query(Vehicle).filter(Vehicle.user_id == user_id).first()
    if not vehicle:
        raise HTTPException(status_code=404, detail="Vehicle not found.")
        
    vehicle.is_active = payload.is_online
    db.commit()
    return {"message": "Status updated", "is_online": vehicle.is_active}


@router.get("/weather-multiplier")
def get_weather_multiplier(lat: float, lon: float):
    """
    Checks active precipitation at the given coordinates using Open-Meteo API (or OpenWeatherMap if key is set).
    Returns rain active boolean and multiplier (1.30x if rain/precipitation detected, else 1.0x).
    """
    import urllib.request
    import json

    openweather_key = os.getenv("OPENWEATHER_API_KEY")
    is_raining = False
    details = ""

    if openweather_key:
        try:
            url = f"https://api.openweathermap.org/data/2.5/weather?lat={lat}&lon={lon}&appid={openweather_key}"
            req = urllib.request.Request(url, headers={'User-Agent': 'TEI-Transport/1.0'})
            with urllib.request.urlopen(req, timeout=4) as response:
                data = json.loads(response.read().decode())
                # OpenWeather weather ids 200-531 indicate thunderstorm, drizzle, rain
                weather_ids = [w.get("id", 0) for w in data.get("weather", [])]
                is_raining = any(200 <= wid < 600 for wid in weather_ids) or "rain" in data
                details = data.get("weather", [{}])[0].get("description", "")
        except Exception as e:
            logger.warning(f"Error querying OpenWeatherMap: {e}")

    # Fallback / Direct open high-precision meteorological service if no OpenWeather key or error
    if not openweather_key or not is_raining:
        try:
            url = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current=precipitation,rain,showers,weather_code"
            req = urllib.request.Request(url, headers={'User-Agent': 'TEI-Transport/1.0'})
            with urllib.request.urlopen(req, timeout=4) as response:
                data = json.loads(response.read().decode())
                curr = data.get("current", {})
                precip = float(curr.get("precipitation", 0) or 0)
                rain = float(curr.get("rain", 0) or 0)
                showers = float(curr.get("showers", 0) or 0)
                wcode = int(curr.get("weather_code", 0) or 0)
                # WMO Codes: 51-67 drizzle/rain, 80-82 rain showers, 95-99 thunderstorms
                wmo_rain = (51 <= wcode <= 67) or (80 <= wcode <= 82) or (95 <= wcode <= 99)
                if precip > 0.1 or rain > 0.1 or showers > 0.1 or wmo_rain:
                    is_raining = True
                    details = f"Precipitación activa detectada ({precip}mm)"
                else:
                    details = "Clima despejado / sin lluvia"
        except Exception as e:
            logger.warning(f"Error querying weather fallback: {e}")
            details = "Sin datos meteorológicos"

    multiplier = 1.30 if is_raining else 1.00
    return {
        "is_raining": is_raining,
        "multiplier": multiplier,
        "details": details,
        "lat": lat,
        "lon": lon
    }


@router.get("/passenger-balance")
def get_passenger_balance(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Returns current passenger available bank balance and loyalty bag balance in USD and COP """
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    banco_usd = float(current_user.verified_balance or 0.0)
    banco_cop = round(banco_usd * EXCHANGE_RATE)
    loyalty_usd = float(current_user.purchase_balance or 0.0)
    loyalty_cop = round(loyalty_usd * EXCHANGE_RATE)
    
    return {
        "available_balance_usd": round(banco_usd, 2),
        "available_balance_cop": banco_cop,
        "loyalty_balance_usd": round(loyalty_usd, 2),
        "loyalty_balance_cop": loyalty_cop,
        "detail": {
            "banco_tei": round(banco_usd, 2),
            "bolsa_fidelizacion_tei": round(loyalty_usd, 2),
            "caja_fuerte": round(float(current_user.bank_balance or 0.0), 2)
        },
        "is_kyc_verified": getattr(current_user, 'is_kyc_verified', False) or False,
        "user_id": current_user.id,
        "username": current_user.username,
        "name": current_user.name or current_user.username,
        "is_authenticated": True
    }
