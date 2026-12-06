from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime, timedelta
from pydantic import BaseModel
import math
from backend.database.connection import get_db
from backend.database.models.user import User
from backend.database.models.transport import Vehicle, Trip, VehicleStatus, TripStatus, DriverCredit, VehicleType
from backend.schemas.transport import (
    TripCreate,
    TripResponse,
    TripAcceptRequest,
    TripCounterOfferRequest,
    PassengerAcceptOfferRequest,
    PassengerRejectOfferRequest,
)
from backend.utils.auth import get_current_user_object as get_current_user
from backend.utils.concurrency import lock_users_ordered
from backend.routers.transport_modules.common import _get_commission_rate, get_firebase_db, logger
from backend.services.exchange_rate_service import ExchangeRateService
from backend.services.wallet_ledger_service import LedgerLeg, WalletLedgerService
from backend.utils.money import ZERO, to_decimal

router = APIRouter()


@router.post("/trip", response_model=TripResponse, status_code=status.HTTP_201_CREATED)
def request_trip(payload: TripCreate, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Passenger requests a new trip (Auction broadcast) """
    
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get('id')
    user_name = current_user.username if hasattr(current_user, 'username') else current_user.get('username')
    
    unique_user_id = f"TEI-USER-{user_id}"
    
    method = (payload.payment_method or "cash").lower()
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)

    if payload.proposed_price <= 0:
        raise HTTPException(status_code=400, detail="El precio propuesto debe ser mayor a cero.")
    
    # Si paga con Saldo Banco TEI, validar saldo y retener en garantía (Escrow) de verified_balance
    if method == "tei_bank":
        current_user = db.query(User).filter(User.id == user_id).with_for_update().first()
        fare_usd = payload.proposed_price / EXCHANGE_RATE
        banco_usd = float(current_user.verified_balance or 0.0)
        
        if banco_usd < fare_usd:
            banco_cop = round(banco_usd * EXCHANGE_RATE)
            raise HTTPException(
                status_code=400,
                detail=f"Saldo en Banco TEI insuficiente para pagar este viaje digitalmente. "
                       f"Tienes ${banco_cop:,.0f} COP (${banco_usd:.2f} USD) en Banco TEI y el viaje cuesta ${payload.proposed_price:,.0f} COP."
            )
            
        # Retención en garantía (Escrow) del Saldo Banco TEI
        current_user.verified_balance = round(banco_usd - fare_usd, 4)

    # Si paga con Bolsa de Fidelización TEI, validar saldo y retener en garantía (Escrow) de purchase_balance
    elif method == "loyalty_bag":
        current_user = db.query(User).filter(User.id == user_id).with_for_update().first()
        fare_usd = payload.proposed_price / EXCHANGE_RATE
        loyalty_usd = float(current_user.purchase_balance or 0.0)
        
        if loyalty_usd < fare_usd:
            loyalty_cop = round(loyalty_usd * EXCHANGE_RATE)
            raise HTTPException(
                status_code=400,
                detail=f"Saldo en Bolsa de Fidelización TEI insuficiente para pagar este viaje. "
                       f"Tienes ${loyalty_cop:,.0f} COP (${loyalty_usd:.2f} USD) en tu Bolsa de Fidelización y el viaje cuesta ${payload.proposed_price:,.0f} COP."
            )
            
        # Retención en garantía (Escrow) de la Bolsa de Fidelización TEI
        current_user.purchase_balance = round(loyalty_usd - fare_usd, 4)
    
    trip = Trip(
        passenger_id=user_id,
        vehicle_type_requested=payload.vehicle_type_requested,
        origin_lat=payload.origin_lat,
        origin_lon=payload.origin_lon,
        origin_address=payload.origin_address,
        destination_lat=payload.destination_lat,
        destination_lon=payload.destination_lon,
        destination_address=payload.destination_address,
        distance_km=getattr(payload, 'distance_km', 0.0),
        proposed_price=payload.proposed_price,
        payment_method=method,
        status=TripStatus.SEARCHING
    )
    
    db.add(trip)
    db.commit()
    db.refresh(trip)
    
    # Trigger Firebase event to notify drivers nearby
    try:
        ref = get_firebase_db().reference('trips/active')
        
        if trip.payment_method == "tei_bank":
            payment_label = "Digital TEI (Saldo Banco)"
        elif trip.payment_method == "loyalty_bag":
            payment_label = "Digital TEI (Bolsa Fidelización)"
        else:
            payment_label = "Efectivo"

        firebase_payload = {
            "id": trip.id,
            "passenger": f"{user_name} ({unique_user_id})" if user_name else unique_user_id,
            "passenger_id": unique_user_id,
            "passenger_phone": getattr(current_user, 'phone', '') or '',
            "origin": payload.origin_address,
            "destination": payload.destination_address,
            "price": payload.proposed_price,
            "payment_method": trip.payment_method,
            "payment_label": payment_label,
            "status": "searching",
            "distance_km": getattr(payload, 'distance_km', 0.0) or 0,
            "time_mins": 0,
            "lat": payload.origin_lat,
            "lng": payload.origin_lon,
            "dest_lat": payload.destination_lat,
            "dest_lng": payload.destination_lon,
            "vehicle_type": payload.vehicle_type_requested,
            "created_at": datetime.utcnow().isoformat()
        }
        
        ref.child(str(trip.id)).set(firebase_payload)
    except Exception as e:
        logger.error(f"Failed to push trip to Firebase: {e}")
    
    return trip


@router.get("/trip/current")
def get_current_trip(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    Returns the most recent active or recently completed (unrated) trip for the current user.
    Enables re-attachment when switching to WhatsApp or reloading the browser.
    """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get('id')
    
    # 1. Look for active trip as passenger
    trip = db.query(Trip).filter(
        Trip.passenger_id == user_id,
        Trip.status.in_([TripStatus.SEARCHING, TripStatus.ASSIGNED, TripStatus.IN_PROGRESS])
    ).order_by(Trip.created_at.desc()).first()
    
    # 2. Check for recently completed trip (last 30 min) to show rating screen
    recently_completed = False
    if not trip:
        threshold = datetime.utcnow() - timedelta(minutes=30)
        recent_trip = db.query(Trip).filter(
            Trip.passenger_id == user_id,
            Trip.status == TripStatus.COMPLETED,
            Trip.driver_rating.is_(None),
            Trip.completed_at >= threshold
        ).order_by(Trip.completed_at.desc()).first()
        
        if recent_trip:
            trip = recent_trip
            recently_completed = True
            
    if not trip:
        return {"active": False, "trip": None}
        
    driver_user = db.query(User).filter(User.id == trip.driver_id).first() if trip.driver_id else None
    vehicle = db.query(Vehicle).filter(Vehicle.user_id == trip.driver_id).first() if trip.driver_id else None
    
    return {
        "active": True,
        "recently_completed": recently_completed,
        "trip": {
            "id": trip.id,
            "status": trip.status,
            "origin_address": trip.origin_address,
            "origin_lat": trip.origin_lat,
            "origin_lon": trip.origin_lon,
            "destination_address": trip.destination_address,
            "destination_lat": trip.destination_lat,
            "destination_lon": trip.destination_lon,
            "proposed_price": trip.proposed_price,
            "final_price": trip.final_price or trip.proposed_price,
            "payment_method": getattr(trip, 'payment_method', 'cash') or 'cash',
            "driver_earnings": getattr(trip, 'driver_earnings', None),
            "vehicle_type": trip.vehicle_type_requested,
            "driver_id": trip.driver_id,
            "driver_name": (driver_user.name or driver_user.username) if driver_user else "Conductor TEI",
            "driver_phone": driver_user.phone if driver_user else None,
            "vehicle_plate": vehicle.license_plate if vehicle else None,
            "vehicle_model": f"{vehicle.brand or ''} {vehicle.model or ''}".strip() if vehicle else None,
            "vehicle_color": vehicle.color if vehicle else None
        }
    }


@router.post("/trip/accept", response_model=TripResponse)
def accept_trip(payload: TripAcceptRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Driver accepts or counter-offers a trip """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get('id')
    vehicle = db.query(Vehicle).filter(Vehicle.user_id == user_id).first()
    if not vehicle or vehicle.status != VehicleStatus.APPROVED:
        raise HTTPException(status_code=403, detail="Must have an approved vehicle to accept trips.")
        
    trip = db.query(Trip).filter(Trip.id == payload.trip_id).with_for_update().first() # Lock the row
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
        
    if trip.status != TripStatus.SEARCHING:
        raise HTTPException(status_code=400, detail="Trip is no longer available.")
        
    if trip.passenger_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot accept your own trip.")

    if payload.counter_offer is not None:
        raise HTTPException(
            status_code=400,
            detail="Usa /api/transport/trip/counter-offer para enviar una contraoferta al pasajero."
        )

    current_user = db.query(User).filter(User.id == user_id).with_for_update().first()
        
    # Comisión: 10% estándar, 9% para carga intermunicipal (> 35km).
    commission_rate = _get_commission_rate(trip)

    trip.driver_id = current_user.id
    trip.status = TripStatus.ASSIGNED
    trip.final_price = trip.proposed_price
    trip.platform_fee = trip.final_price * commission_rate
    trip.driver_earnings = trip.final_price - trip.platform_fee
    
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    is_digital = (trip.payment_method in ["tei_bank", "loyalty_bag"])

    if is_digital:
        pass
    else:
        # En viaje en EFECTIVO:
        # El conductor recibe el 100% en efectivo de mano del pasajero, por lo que cubre la comisión de plataforma.
        fee_required_cop = trip.platform_fee
        fee_required_usd = fee_required_cop / EXCHANGE_RATE

        # 1. Verificar si el conductor tiene Cupo de Confianza activo
        active_driver_credit = db.query(DriverCredit).filter(
            DriverCredit.driver_id == current_user.id,
            DriverCredit.status == "active"
        ).with_for_update().first()

        # Si el cupo está en mora (Normalización Operativa Día 4+), no puede tomar viajes
        if active_driver_credit and active_driver_credit.deadline_started_at:
            diff_sec = (datetime.utcnow() - active_driver_credit.deadline_started_at).total_seconds()
            days_elapsed_cr = max(1, math.ceil(diff_sec / 86400))
            if days_elapsed_cr >= 4:
                db.rollback()
                raise HTTPException(
                    status_code=403,
                    detail=f"Tu cuenta presenta un cupo operativo en Normalización Operativa (Día {days_elapsed_cr}). Por favor liquida tu cupo pendiente para reactivar el radar."
                )

        if active_driver_credit:
            # Descontar del cupo de respaldo
            active_driver_credit.used_commission_cop = (active_driver_credit.used_commission_cop or 0.0) + fee_required_cop
            remaining_cupo = max(0.0, active_driver_credit.principal_cop - active_driver_credit.used_commission_cop)
            
            # Si el saldo disponible del cupo queda en <= $5.000 COP, arranca el reloj de 3 días
            if remaining_cupo <= 5000.0 and not active_driver_credit.deadline_started_at:
                active_driver_credit.deadline_started_at = datetime.utcnow()

            driver_earnings_cop = trip.final_price - trip.platform_fee
            driver_earnings_usd = driver_earnings_cop / EXCHANGE_RATE
            current_user.total_earnings = (current_user.total_earnings or 0) + driver_earnings_usd
            current_user.monthly_earnings = (current_user.monthly_earnings or 0) + driver_earnings_usd
        else:
            # 2. Si no tiene cupo activo, descuenta de su saldo disponible en Billetera (+ crédito por antigüedad si aplica)
            dias_antiguedad = (datetime.utcnow() - current_user.created_at).days
            limite_credito = 0.0
            if dias_antiguedad >= 30:
                limite_credito = (current_user.total_earnings or 0.0) * 0.70
                
            saldo_total_poder_adquisitivo = (current_user.available_balance or 0.0) + limite_credito
            
            if saldo_total_poder_adquisitivo < fee_required_usd:
                db.rollback()
                raise HTTPException(
                    status_code=402, 
                    detail=f"Saldo insuficiente para comisiones. Comisión requerida: ${fee_required_cop:,.0f} COP. "
                           f"Activa tu Cupo de Respaldo de $38.000 COP o recarga vía Wompi/Banco TEI."
                )
                
            current_user.available_balance = (current_user.available_balance or 0.0) - fee_required_usd
            driver_earnings_cop = trip.final_price - trip.platform_fee
            driver_earnings_usd = driver_earnings_cop / EXCHANGE_RATE
            current_user.total_earnings = (current_user.total_earnings or 0) + driver_earnings_usd
            current_user.monthly_earnings = (current_user.monthly_earnings or 0) + driver_earnings_usd
    
    db.commit()
    db.refresh(trip)
    
    # --- ACTUALIZAR FIREBASE ---
    try:
        vehicle = db.query(Vehicle).filter(Vehicle.user_id == current_user.id).first()
        driver_phone = current_user.phone or getattr(current_user, 'whatsapp', '') or ''
        
        ref = get_firebase_db().reference(f'trips/active/{trip.id}')
        # Update the status so the passenger and other drivers know it's accepted
        ref.update({
            "status": "accepted",
            "driver_id": current_user.id,
            "driver_name": current_user.name or current_user.username or "Conductor TEI",
            "driver_phone": driver_phone,
            "vehicle_plate": vehicle.license_plate if vehicle else "",
            "vehicle_model": f"{vehicle.brand or ''} {vehicle.model or ''}".strip() if vehicle else "",
            "vehicle_color": vehicle.color if vehicle else "",
            "vehicle_type": vehicle.type if vehicle else "carro",
            "final_price": trip.final_price,
            "payment_method": trip.payment_method or "cash",
            "driver_earnings": trip.driver_earnings
        })
        ref.child("offers").delete()
    except Exception as e:
        logger.error(f"Failed to update trip {trip.id} in Firebase: {e}")
        
    return trip


@router.post("/trip/counter-offer")
def make_counter_offer(payload: TripCounterOfferRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Driver submits an auction counter-offer for the passenger to accept or reject """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get('id')
    vehicle = db.query(Vehicle).filter(Vehicle.user_id == user_id).first()
    if not vehicle or vehicle.status != VehicleStatus.APPROVED:
        raise HTTPException(status_code=403, detail="Debes tener un vehículo aprobado para ofertar.")
        
    trip = db.query(Trip).filter(Trip.id == payload.trip_id).first()
    if not trip:
        raise HTTPException(status_code=404, detail="Viaje no encontrado.")
        
    if trip.status != TripStatus.SEARCHING:
        raise HTTPException(status_code=400, detail="El viaje ya no está disponible.")
        
    if trip.passenger_id == current_user.id:
        raise HTTPException(status_code=400, detail="No puedes ofertar en tu propio viaje.")

    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="El valor de la contraoferta debe ser mayor a 0.")

    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    if trip.payment_method in ["tei_bank", "loyalty_bag"] and payload.amount > trip.proposed_price:
        passenger = db.query(User).filter(User.id == trip.passenger_id).first()
        diff_usd = (payload.amount - trip.proposed_price) / EXCHANGE_RATE
        if trip.payment_method == "loyalty_bag":
            if float(passenger.purchase_balance or 0.0) < diff_usd:
                raise HTTPException(
                    status_code=400,
                    detail="El pasajero no cuenta con saldo adicional suficiente en su Bolsa de Fidelización TEI para cubrir esta contraoferta."
                )
        else:
            if float(passenger.verified_balance or 0.0) < diff_usd:
                raise HTTPException(
                    status_code=400,
                    detail="El pasajero no cuenta con saldo adicional suficiente en Banco TEI para cubrir esta contraoferta."
                )

    driver_name = current_user.name or current_user.username or "Conductor TEI"
    driver_phone = current_user.phone or getattr(current_user, 'whatsapp', '') or ''
    rating_val = round(float(getattr(current_user, 'rating_avg', 5.0) or 5.0), 1)

    offer_data = {
        "driver_id": current_user.id,
        "driver_name": driver_name,
        "driver_phone": driver_phone,
        "rating": rating_val,
        "vehicle_type": vehicle.type or "carro",
        "vehicle_brand": vehicle.brand or "",
        "vehicle_model": vehicle.model or "",
        "vehicle_color": vehicle.color or "",
        "vehicle_plate": vehicle.license_plate or "",
        "price": payload.amount,
        "status": "pending",
        "created_at": datetime.utcnow().isoformat()
    }

    try:
        ref = get_firebase_db().reference(f'trips/active/{trip.id}/offers/{current_user.id}')
        ref.set(offer_data)
    except Exception as e:
        logger.error(f"Error guardando contraoferta en Firebase: {e}")
        raise HTTPException(status_code=500, detail="No se pudo publicar la oferta en el radar.")

    return {"message": "Contraoferta enviada al pasajero", "offer": offer_data}


@router.post("/trip/{trip_id}/withdraw-offer")
def withdraw_offer(trip_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Driver withdraws their pending counter-offer """
    try:
        ref = get_firebase_db().reference(f'trips/active/{trip_id}/offers/{current_user.id}')
        ref.delete()
    except Exception as e:
        logger.error(f"Error retirando oferta en Firebase: {e}")
    return {"message": "Contraoferta retirada exitosamente"}


@router.post("/trip/passenger-accept-offer")
def passenger_accept_offer(payload: PassengerAcceptOfferRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Passenger accepts a driver's counter-offer from the auction """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get('id')
    current_user = db.query(User).filter(User.id == user_id).with_for_update().first()
    trip = db.query(Trip).filter(Trip.id == payload.trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Viaje no encontrado.")

    if trip.passenger_id != user_id:
        raise HTTPException(status_code=403, detail="No autorizado para aceptar ofertas en este viaje.")

    if trip.status != TripStatus.SEARCHING:
        raise HTTPException(status_code=400, detail="El viaje ya no está disponible.")

    driver = db.query(User).filter(User.id == payload.driver_id).with_for_update().first()
    if not driver:
        raise HTTPException(status_code=404, detail="Conductor no encontrado.")

    vehicle = db.query(Vehicle).filter(Vehicle.user_id == driver.id).first()
    if not vehicle or vehicle.status != VehicleStatus.APPROVED:
        raise HTTPException(status_code=400, detail="El vehículo del conductor no está aprobado.")

    # Verificar que la oferta existe en Firebase, sigue pendiente y su precio coincide
    offer_data = None
    try:
        offer_ref = get_firebase_db().reference(f'trips/active/{trip.id}/offers/{payload.driver_id}')
        offer_data = offer_ref.get()
    except Exception as fb_err:
        logger.error(f"Error consultando oferta en Firebase: {fb_err}")
        raise HTTPException(status_code=503, detail="No se pudo verificar la oferta en tiempo real.")

    if not isinstance(offer_data, dict) or offer_data.get("status") != "pending":
        raise HTTPException(status_code=400, detail="La oferta del conductor no existe o ya no está vigente.")
    try:
        offer_price = float(offer_data.get("price") or 0.0)
    except (TypeError, ValueError):
        offer_price = 0.0
    if offer_price <= 0 or abs(offer_price - payload.price) > 1.0:
        raise HTTPException(status_code=400, detail="El monto aceptado no coincide con la oferta real del conductor.")

    commission_rate = _get_commission_rate(trip)

    trip.driver_id = driver.id
    trip.status = TripStatus.ASSIGNED
    trip.final_price = offer_price
    trip.platform_fee = trip.final_price * commission_rate
    trip.driver_earnings = trip.final_price - trip.platform_fee

    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    is_digital = (trip.payment_method in ["tei_bank", "loyalty_bag"])

    if is_digital:
        price_diff = offer_price - trip.proposed_price
        if trip.payment_method == "loyalty_bag":
            if price_diff > 0:
                diff_usd = price_diff / EXCHANGE_RATE
                if float(current_user.purchase_balance or 0.0) < diff_usd:
                    db.rollback()
                    raise HTTPException(
                        status_code=400,
                        detail="Saldo insuficiente en Bolsa de Fidelización TEI para cubrir el valor de esta contraoferta."
                    )
                current_user.purchase_balance = round(float(current_user.purchase_balance or 0.0) - diff_usd, 4)
            elif price_diff < 0:
                diff_usd = abs(price_diff) / EXCHANGE_RATE
                current_user.purchase_balance = round(float(current_user.purchase_balance or 0.0) + diff_usd, 4)
        else:
            if price_diff > 0:
                diff_usd = price_diff / EXCHANGE_RATE
                if float(current_user.verified_balance or 0.0) < diff_usd:
                    db.rollback()
                    raise HTTPException(
                        status_code=400,
                        detail="Saldo insuficiente en Banco TEI para cubrir el valor de esta contraoferta."
                    )
                current_user.verified_balance = round(float(current_user.verified_balance or 0.0) - diff_usd, 4)
            elif price_diff < 0:
                diff_usd = abs(price_diff) / EXCHANGE_RATE
                current_user.verified_balance = round(float(current_user.verified_balance or 0.0) + diff_usd, 4)
    else:
        fee_required_cop = trip.platform_fee
        fee_required_usd = fee_required_cop / EXCHANGE_RATE

        # 1. Verificar si el conductor tiene Cupo de Confianza activo
        active_driver_credit = db.query(DriverCredit).filter(
            DriverCredit.driver_id == driver.id,
            DriverCredit.status == "active"
        ).with_for_update().first()

        # Si el cupo está en mora (Normalización Operativa Día 4+), no puede tomar viajes
        if active_driver_credit and active_driver_credit.deadline_started_at:
            diff_sec = (datetime.utcnow() - active_driver_credit.deadline_started_at).total_seconds()
            days_elapsed_cr = max(1, math.ceil(diff_sec / 86400))
            if days_elapsed_cr >= 4:
                db.rollback()
                raise HTTPException(
                    status_code=403,
                    detail=f"El conductor presenta un cupo operativo en Normalización Operativa (Día {days_elapsed_cr}). No puede tomar viajes hasta liquidar."
                )

        if active_driver_credit:
            # Descontar del cupo de respaldo
            active_driver_credit.used_commission_cop = (active_driver_credit.used_commission_cop or 0.0) + fee_required_cop
            remaining_cupo = max(0.0, active_driver_credit.principal_cop - active_driver_credit.used_commission_cop)
            
            # Si el saldo disponible del cupo queda en <= $5.000 COP, arranca el reloj de 3 días
            if remaining_cupo <= 5000.0 and not active_driver_credit.deadline_started_at:
                active_driver_credit.deadline_started_at = datetime.utcnow()

            driver_earnings_cop = trip.final_price - trip.platform_fee
            driver_earnings_usd = driver_earnings_cop / EXCHANGE_RATE
            driver.total_earnings = (driver.total_earnings or 0.0) + driver_earnings_usd
            driver.monthly_earnings = (driver.monthly_earnings or 0.0) + driver_earnings_usd
        else:
            dias_antiguedad = (datetime.utcnow() - driver.created_at).days
            limite_credito = 0.0
            if dias_antiguedad >= 30:
                limite_credito = (driver.total_earnings or 0.0) * 0.70

            saldo_total_poder_adquisitivo = (driver.available_balance or 0.0) + limite_credito

            if saldo_total_poder_adquisitivo < fee_required_usd:
                db.rollback()
                raise HTTPException(
                    status_code=400,
                    detail="El conductor no cuenta con saldo disponible suficiente para la comisión de este viaje en efectivo."
                )

            driver.available_balance = (driver.available_balance or 0.0) - fee_required_usd
            driver_earnings_usd = trip.driver_earnings / EXCHANGE_RATE
            driver.total_earnings = (driver.total_earnings or 0.0) + driver_earnings_usd
            driver.monthly_earnings = (driver.monthly_earnings or 0.0) + driver_earnings_usd

    db.commit()
    db.refresh(trip)

    # Actualizar Firebase
    try:
        driver_phone = driver.phone or getattr(driver, 'whatsapp', '') or ''
        ref = get_firebase_db().reference(f'trips/active/{trip.id}')
        ref.update({
            "status": "accepted",
            "driver_id": driver.id,
            "driver_name": driver.name or driver.username or "Conductor TEI",
            "driver_phone": driver_phone,
            "vehicle_plate": vehicle.license_plate if vehicle else "",
            "vehicle_model": f"{vehicle.brand or ''} {vehicle.model or ''}".strip() if vehicle else "",
            "vehicle_color": vehicle.color if vehicle else "",
            "vehicle_type": vehicle.type if vehicle else "carro",
            "final_price": trip.final_price,
            "payment_method": trip.payment_method or "cash",
            "driver_earnings": trip.driver_earnings
        })
        ref.child("offers").delete()
    except Exception as e:
        logger.error(f"Error actualizando Firebase al aceptar contraoferta: {e}")

    return {
        "message": "Oferta aceptada y viaje iniciado exitosamente",
        "trip_id": trip.id,
        "driver_id": driver.id,
        "final_price": trip.final_price
    }


@router.post("/trip/passenger-reject-offer")
def passenger_reject_offer(payload: PassengerRejectOfferRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Passenger rejects a driver's counter-offer """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get('id')
    trip = db.query(Trip).filter(Trip.id == payload.trip_id).first()
    if not trip or trip.passenger_id != user_id:
        raise HTTPException(status_code=403, detail="No autorizado.")

    try:
        ref = get_firebase_db().reference(f'trips/active/{trip.id}/offers/{payload.driver_id}')
        ref.update({"status": "rejected"})
    except Exception as e:
        logger.error(f"Error rechazando oferta en Firebase: {e}")

    return {"message": "Contraoferta rechazada"}


@router.post("/trip/{trip_id}/start", status_code=status.HTTP_200_OK)
def start_trip(trip_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Driver starts the trip (passenger on board) """
    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
        
    if trip.driver_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized.")
        
    if trip.status != TripStatus.ASSIGNED:
        raise HTTPException(status_code=400, detail="Trip must be assigned to start.")
        
    trip.status = TripStatus.IN_PROGRESS
    db.commit()
    
    # Update Firebase
    try:
        ref = get_firebase_db().reference(f'trips/active/{trip.id}')
        ref.update({"status": "in_progress"})
    except Exception as e:
        logger.error(f"Failed to update Firebase for start: {e}")
        
    return {"message": "Trip started successfully"}


@router.post("/trip/{trip_id}/finish", status_code=status.HTTP_200_OK)
def finish_trip(trip_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Driver finishes the trip and triggers financial settlement + 91.5% MLM distribution (50% Caja Fuerte / 50% Bolsa Fidelizacion TEI) """
    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
        
    if trip.driver_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to finish this trip.")
        
    if trip.status != TripStatus.IN_PROGRESS:
        raise HTTPException(status_code=400, detail="Trip is not in progress.")
        
    commission_rate = _get_commission_rate(trip)
    
    final_price = trip.final_price or trip.proposed_price or 0.0
    platform_fee = final_price * commission_rate
    driver_net_earnings = final_price - platform_fee
    
    trip.final_price = final_price
    trip.platform_fee = platform_fee
    trip.driver_earnings = driver_net_earnings
    trip.status = TripStatus.COMPLETED
    trip.completed_at = datetime.utcnow()

    locked_users = lock_users_ordered(db, [trip.driver_id, trip.passenger_id])
    driver = locked_users.get(trip.driver_id)
    passenger = locked_users.get(trip.passenger_id)
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    
    settlement = {}
    is_digital = (trip.payment_method in ["tei_bank", "loyalty_bag"])

    # Distribuir el 91.5% de la comisión de plataforma en todos los planes de compensación:
    # 50% a Caja Fuerte (bank_balance) y 50% a Bolsa de Fidelización TEI (purchase_balance)
    try:
        from backend.database.models.physical_transaction import PhysicalTransaction
        from backend.mlm.services.physical_commission_service import distribute_physical_commissions
        virtual_tx = PhysicalTransaction(
            user_id=trip.passenger_id,
            merchant_id=None,
            sale_amount=final_price,
            commission_margin=round(commission_rate * 100, 2),
            commission_amount=platform_fee,
            status='completed'
        )
        db.add(virtual_tx)
        db.flush()
        distribute_physical_commissions(db, virtual_tx, driver_id=trip.driver_id)
    except Exception as mlm_err:
        logger.warning(f"[TRANSPORT MLM ERROR] En viaje {trip.id}: {mlm_err}")

    if is_digital and driver:
        # Acreditación de Ganancia Neta a la Billetera del Conductor (tanto Banco TEI como Bolsa Fidelización TEI son efectivo disponible para el taxista/conductor)
        prev_driver_usd = float(to_decimal(driver.available_balance or 0))
        prev_driver_cop = round(prev_driver_usd * EXCHANGE_RATE)

        rate_dec = to_decimal(EXCHANGE_RATE)
        net_usd_dec = to_decimal(to_decimal(driver_net_earnings) / rate_dec)
        fee_usd_dec = (
            to_decimal(to_decimal(platform_fee) / rate_dec)
            if platform_fee > 0
            else ZERO
        )
        escrow_out_dec = to_decimal(net_usd_dec + fee_usd_dec)

        if escrow_out_dec > ZERO:
            legs = []
            if net_usd_dec > ZERO:
                legs.append(
                    LedgerLeg(
                        account_code="user_available",
                        signed_amount=net_usd_dec,
                        user=driver,
                        description=f"Pago neto viaje TEI RIDE #{trip.id}",
                    )
                )
            if fee_usd_dec > ZERO:
                legs.append(
                    LedgerLeg(
                        account_code="system_fees",
                        signed_amount=fee_usd_dec,
                        description=f"Comisión plataforma viaje #{trip.id}",
                    )
                )
            legs.append(
                LedgerLeg(
                    account_code="system_escrow",
                    signed_amount=-escrow_out_dec,
                    description=f"Liquidación custodia viaje #{trip.id}",
                )
            )
            if len(legs) >= 2:
                WalletLedgerService.post_journal(
                    db,
                    event_type="ride_driver_settlement",
                    legs=legs,
                    reference_type="trip",
                    reference_id=str(trip.id),
                    idempotency_key=f"trip_settlement:{trip.id}",
                    description=f"Liquidación digital viaje TEI RIDE #{trip.id}",
                )

        driver.total_earnings = float(to_decimal(driver.total_earnings or 0) + net_usd_dec)
        driver.monthly_earnings = float(to_decimal(driver.monthly_earnings or 0) + net_usd_dec)

        new_driver_usd = driver.available_balance
        new_driver_cop = round(new_driver_usd * EXCHANGE_RATE)
            
        settlement = {
            "trip_id": trip.id,
            "payment_method": trip.payment_method,
            "is_digital": True,
            "total_fare": final_price,
            "platform_fee_percent": int(commission_rate * 100),
            "platform_fee": platform_fee,
            "driver_net_earnings": driver_net_earnings,
            "previous_balance_cop": prev_driver_cop,
            "new_balance_cop": new_driver_cop,
            "passenger_name": (passenger.name or passenger.username) if passenger else "Pasajero TEI",
            "passenger_id": trip.passenger_id,
            "timestamp": int(datetime.utcnow().timestamp()),
            "timestamp_iso": datetime.utcnow().isoformat()
        }
    else:
        # Liquidación para viaje en efectivo
        settlement = {
            "trip_id": trip.id,
            "payment_method": "cash",
            "is_digital": False,
            "total_fare": final_price,
            "platform_fee_percent": int(commission_rate * 100),
            "platform_fee": platform_fee,
            "driver_net_earnings": driver_net_earnings,
            "cash_to_collect": final_price,
            "passenger_name": (passenger.name or passenger.username) if passenger else "Pasajero TEI",
            "passenger_id": trip.passenger_id,
            "timestamp": int(datetime.utcnow().timestamp()),
            "timestamp_iso": datetime.utcnow().isoformat()
        }
    
    db.commit()
    
    # Actualizar Firebase
    try:
        ref = get_firebase_db().reference(f'trips/active/{trip.id}')
        ref.update({
            "status": "completed",
            "settlement": settlement
        })
        
        # Notificación y Banner persistente para el Conductor (mínimo 20 minutos)
        if trip.driver_id:
            driver_settle_ref = get_firebase_db().reference(f'drivers/recent_settlements/{trip.driver_id}')
            driver_settle_ref.set(settlement)
    except Exception as e:
        logger.error(f"Failed to update Firebase on trip finish: {e}")
        
    return {"message": "Trip finished successfully", "settlement": settlement}


@router.post("/trip/{trip_id}/cancel", status_code=status.HTTP_200_OK)
def cancel_trip(trip_id: int, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Passenger or Driver cancels the trip. Refunds escrow to passenger (if tei_bank or loyalty_bag) or commission to driver (if cash). """
    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
        
    if current_user.id not in [trip.passenger_id, trip.driver_id]:
        raise HTTPException(status_code=403, detail="Not authorized.")
        
    if trip.status in [TripStatus.COMPLETED, TripStatus.CANCELLED]:
        raise HTTPException(status_code=400, detail="Trip is already finished or cancelled.")

    if trip.status == TripStatus.IN_PROGRESS and current_user.id == trip.passenger_id:
        raise HTTPException(status_code=400, detail="No puedes cancelar un viaje que ya está en progreso.")
        
    was_assigned = (trip.status == TripStatus.ASSIGNED)
    driver_id = trip.driver_id
    platform_fee_cop = trip.platform_fee
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    
    trip.status = TripStatus.CANCELLED
    
    # 1. Reembolso al Pasajero si pagó con Saldo Banco TEI o Bolsa de Fidelización TEI
    if trip.payment_method == "tei_bank":
        passenger = db.query(User).filter(User.id == trip.passenger_id).with_for_update().first()
        if passenger:
            fare_usd = (trip.final_price or trip.proposed_price or 0.0) / EXCHANGE_RATE
            passenger.verified_balance = round((passenger.verified_balance or 0.0) + fare_usd, 4)
    elif trip.payment_method == "loyalty_bag":
        passenger = db.query(User).filter(User.id == trip.passenger_id).with_for_update().first()
        if passenger:
            fare_usd = (trip.final_price or trip.proposed_price or 0.0) / EXCHANGE_RATE
            passenger.purchase_balance = round((passenger.purchase_balance or 0.0) + fare_usd, 4)
            
    # 2. Reembolso al Conductor si era viaje en efectivo y se le había debitado la comisión
    elif was_assigned and driver_id and platform_fee_cop:
        driver = db.query(User).filter(User.id == driver_id).with_for_update().first()
        if driver:
            active_driver_credit = db.query(DriverCredit).filter(
                DriverCredit.driver_id == driver_id,
                DriverCredit.status == "active"
            ).with_for_update().first()
            if active_driver_credit and (active_driver_credit.used_commission_cop or 0.0) > 0:
                reverted_from_credit = min(float(active_driver_credit.used_commission_cop), float(platform_fee_cop))
                active_driver_credit.used_commission_cop = max(0.0, float(active_driver_credit.used_commission_cop) - reverted_from_credit)
                remaining_wallet_cop = max(0.0, float(platform_fee_cop) - reverted_from_credit)
                if remaining_wallet_cop > 0:
                    driver.available_balance = (driver.available_balance or 0.0) + (remaining_wallet_cop / EXCHANGE_RATE)
            else:
                fee_usd = platform_fee_cop / EXCHANGE_RATE
                driver.available_balance = (driver.available_balance or 0.0) + fee_usd
            driver_earnings_cop = (trip.final_price or 0.0) - platform_fee_cop
            driver_earnings_usd = driver_earnings_cop / EXCHANGE_RATE
            driver.total_earnings = max(0, (driver.total_earnings or 0) - driver_earnings_usd)
            driver.monthly_earnings = max(0, (driver.monthly_earnings or 0) - driver_earnings_usd)
            
    db.commit()
            
    # Update Firebase
    try:
        ref = get_firebase_db().reference(f'trips/active/{trip.id}')
        ref.update({"status": "cancelled"})
    except Exception as e:
        logger.error(f"Failed to update Firebase: {e}")
        
    return {"message": "Trip cancelled and escrow refunded"}


class RateRequest(BaseModel):
    stars: int
    comment: Optional[str] = None


class PassengerRateRequest(BaseModel):
    stars: int
    comment: Optional[str] = None


@router.post("/trip/{trip_id}/rate", status_code=status.HTTP_200_OK)
def rate_trip(trip_id: int, payload: RateRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Passenger rates the driver (1-7 stars) """
    if payload.stars < 1 or payload.stars > 7:
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 7")
        
    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip or trip.passenger_id != current_user.id:
        raise HTTPException(status_code=404, detail="Trip not found.")
        
    if trip.status != TripStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="Only completed trips can be rated.")

    if trip.driver_rating is not None:
        raise HTTPException(status_code=400, detail="Este viaje ya fue calificado.")
        
    trip.driver_rating = payload.stars
    trip.driver_rating_comment = payload.comment

    driver = db.query(User).filter(User.id == trip.driver_id).first()
    if driver:
        current_count = driver.rating_count or 0
        current_avg = driver.rating_avg or 5.0
        
        # Calculate new average
        new_total = (current_avg * current_count) + payload.stars
        new_count = current_count + 1
        driver.rating_avg = round(new_total / new_count, 2)
        driver.rating_count = new_count
        
    db.commit()

    # Update Firebase trip node
    try:
        ref = get_firebase_db().reference(f'trips/active/{trip.id}')
        ref.update({"driver_rated": True, "driver_rating": payload.stars})
    except Exception:
        pass
        
    return {"message": "Calificación enviada exitosamente"}


@router.post("/trip/{trip_id}/rate-passenger", status_code=status.HTTP_200_OK)
def rate_passenger(trip_id: int, payload: PassengerRateRequest, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Driver rates the passenger (1-5 stars) """
    if payload.stars < 1 or payload.stars > 5:
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 5")
        
    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Viaje no encontrado.")
    if trip.driver_id != current_user.id:
        raise HTTPException(status_code=403, detail="No eres el conductor de este viaje.")
        
    if trip.status != TripStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="Solo se pueden calificar viajes completados.")

    if trip.passenger_rating is not None:
        raise HTTPException(status_code=400, detail="Este pasajero ya fue calificado en este viaje.")
        
    trip.passenger_rating = payload.stars
    trip.passenger_rating_comment = payload.comment

    passenger = db.query(User).filter(User.id == trip.passenger_id).first()
    if passenger:
        current_count = passenger.rating_count or 0
        current_avg = passenger.rating_avg or 5.0
        
        new_total = (current_avg * current_count) + payload.stars
        new_count = current_count + 1
        passenger.rating_avg = round(new_total / new_count, 2)
        passenger.rating_count = new_count

    db.commit()

    try:
        ref = get_firebase_db().reference(f'trips/active/{trip.id}')
        ref.update({"passenger_rated": True, "passenger_rating": payload.stars})
    except Exception:
        pass

    return {"message": "Calificación del pasajero registrada exitosamente"}


@router.get("/trips/history")
def get_trip_history(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Returns past completed and cancelled trips with digital receipt details for passenger or driver """
    user_id = current_user.id
    trips = db.query(Trip).filter(
        (Trip.passenger_id == user_id) | (Trip.driver_id == user_id),
        Trip.status.in_([TripStatus.COMPLETED, TripStatus.CANCELLED])
    ).order_by(Trip.created_at.desc()).limit(50).all()
    
    result = []
    for t in trips:
        is_driver = (t.driver_id == user_id)
        v_plate = ""
        v_model = ""
        if t.driver and t.driver.vehicle:
            v = t.driver.vehicle[0] if isinstance(t.driver.vehicle, list) else t.driver.vehicle
            v_plate = v.license_plate or ""
            v_model = f"{v.brand or ''} {v.model or ''} ({v.color or ''})".strip()
            
        final_amt = t.final_price or t.proposed_price or 0.0
        fee_amt = t.platform_fee or 0.0
        net_amt = max(0.0, final_amt - fee_amt) if is_driver else final_amt

        result.append({
            "id": t.id,
            "role": "conductor" if is_driver else "pasajero",
            "status": t.status,
            "vehicle_type": t.vehicle_type_requested,
            "origin_address": t.origin_address or "Origen no especificado",
            "destination_address": t.destination_address or "Destino no especificado",
            "distance_km": round(t.distance_km, 1) if t.distance_km else 0.0,
            "final_price": final_amt,
            "platform_fee": fee_amt,
            "net_earnings": net_amt,
            "created_at": t.created_at.strftime("%Y-%m-%d %H:%M") if t.created_at else "",
            "completed_at": t.completed_at.strftime("%Y-%m-%d %H:%M") if t.completed_at else "",
            "passenger_name": t.passenger.name if t.passenger else "Pasajero TEI",
            "passenger_phone": t.passenger.phone if t.passenger else None,
            "driver_name": t.driver.name if t.driver else "Conductor TEI",
            "driver_phone": t.driver.phone if t.driver else None,
            "vehicle_plate": v_plate,
            "vehicle_model": v_model,
            "driver_rating": getattr(t, 'driver_rating', None),
            "passenger_rating": getattr(t, 'passenger_rating', None),
            "driver_rating_comment": getattr(t, 'driver_rating_comment', None),
            "passenger_rating_comment": getattr(t, 'passenger_rating_comment', None)
        })
        
    return {"trips": result}
