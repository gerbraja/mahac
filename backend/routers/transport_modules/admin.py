from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from typing import Optional
from datetime import datetime
from backend.database.connection import get_db
from backend.database.models.user import User
from backend.database.models.transport import Vehicle, Trip, VehicleStatus, TripStatus, DriverLegalAudit
from backend.schemas.transport import VehicleAuditUpdate
from backend.utils.auth import get_current_user_object as get_current_user, require_admin
from backend.utils.timezone import utc_now

router = APIRouter()


@router.get("/admin/vehicles", status_code=status.HTTP_200_OK)
def get_pending_vehicles(
    status_filter: str = "pending",
    db: Session = Depends(get_db), 
    current_user: User = Depends(get_current_user)
):
    """ Get vehicles for admin KYC approval with complete driver and vehicle data """
    require_admin(current_user)
    query = db.query(Vehicle)
    if status_filter != "all":
        query = query.filter(Vehicle.status == status_filter)
        
    vehicles = query.order_by(Vehicle.created_at.desc()).all()
    
    results = []
    for v in vehicles:
        owner = v.owner
        legal = db.query(DriverLegalAudit).filter(DriverLegalAudit.conductor_id == v.user_id).order_by(DriverLegalAudit.accepted_at.desc()).first()
        
        driver_name = ""
        if owner:
            if owner.first_name or owner.last_name:
                driver_name = f"{owner.first_name or ''} {owner.last_name or ''}".strip()
            if not driver_name:
                driver_name = owner.name or owner.username or f"Usuario #{owner.id}"

        results.append({
            "id": v.id,
            "brand": v.brand,
            "model": v.model,
            "type": v.type,
            "plate": v.license_plate,
            "color": v.color,
            "year": v.year,
            "cargo_capacity_kg": v.cargo_capacity_kg,
            "status": v.status,
            "driver_id": v.user_id,
            "driver_name": driver_name,
            "driver_email": owner.email if owner else "",
            "driver_phone": owner.phone if owner else "",
            "driver_document": (owner.document_id or "") if owner else "",
            "driver_document_type": (owner.document_type or "CC") if owner else "CC",
            "driver_city": (owner.city or "") if owner else "",
            "created_at": v.created_at.isoformat() if v.created_at else None,
            # Documentos subidos por el conductor
            "selfie_url": v.selfie_url,
            "license_url": v.license_url,
            "property_card_url": v.property_card_url,
            # Capturas tomadas por el validador
            "police_record_capture_url": v.police_record_capture_url,
            "procuraduria_capture_url": v.procuraduria_capture_url,
            "runt_capture_url": v.runt_capture_url,
            "verifier_notes": v.verifier_notes,
            "verified_at": v.verified_at.isoformat() if v.verified_at else None,
            # Auditoría legal
            "terms_accepted": legal.terms_accepted if legal else False,
            "docs_declared_ok": legal.docs_declared_ok if legal else False,
            "legal_accepted_at": legal.accepted_at.isoformat() if legal and legal.accepted_at else None
        })
        
    return results


@router.get("/admin/drivers", status_code=status.HTTP_200_OK)
def get_approved_drivers(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Get all approved drivers with full profile and verification audit documents """
    require_admin(current_user)
    vehicles = db.query(Vehicle).filter(Vehicle.status == VehicleStatus.APPROVED).order_by(Vehicle.created_at.desc()).all()
    
    results = []
    for v in vehicles:
        owner = v.owner
        driver_name = ""
        if owner:
            if owner.first_name or owner.last_name:
                driver_name = f"{owner.first_name or ''} {owner.last_name or ''}".strip()
            if not driver_name:
                driver_name = owner.name or owner.username or f"Usuario #{owner.id}"

        results.append({
            "id": v.id,
            "driver_name": driver_name,
            "driver_phone": owner.phone if owner else "",
            "driver_email": owner.email if owner else "",
            "driver_document": (owner.document_id or "") if owner else "",
            "driver_document_type": (owner.document_type or "CC") if owner else "CC",
            "driver_city": (owner.city or "") if owner else "",
            "brand": v.brand,
            "model": v.model,
            "year": v.year,
            "type": v.type,
            "plate": v.license_plate,
            "color": v.color,
            "cargo_capacity_kg": v.cargo_capacity_kg,
            "driver_id": v.user_id,
            "created_at": v.created_at.isoformat() if v.created_at else None,
            # Documentos conductor
            "selfie_url": v.selfie_url,
            "license_url": v.license_url,
            "property_card_url": v.property_card_url,
            # Capturas de auditoría
            "police_record_capture_url": v.police_record_capture_url,
            "procuraduria_capture_url": v.procuraduria_capture_url,
            "runt_capture_url": v.runt_capture_url,
            "verifier_notes": v.verifier_notes,
            "verified_at": v.verified_at.isoformat() if v.verified_at else None
        })
        
    return results


@router.post("/admin/vehicle/{vehicle_id}/approve", status_code=status.HTTP_200_OK)
def approve_vehicle(vehicle_id: int, action: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """ Approve or reject a vehicle """
    require_admin(current_user)
    vehicle = db.query(Vehicle).filter(Vehicle.id == vehicle_id).first()
    if not vehicle:
        raise HTTPException(status_code=404, detail="Vehicle not found")
        
    if action == "approve":
        vehicle.status = VehicleStatus.APPROVED
    elif action == "reject":
        vehicle.status = VehicleStatus.REJECTED
    else:
        raise HTTPException(status_code=400, detail="Invalid action")
        
    vehicle.verified_by_user_id = current_user.id
    vehicle.verified_at = utc_now()
    db.commit()
    return {"message": f"Vehículo {action} con éxito", "status": vehicle.status}


@router.post("/admin/vehicle/{vehicle_id}/verify-audit", status_code=status.HTTP_200_OK)
def save_vehicle_audit(
    vehicle_id: int, 
    payload: VehicleAuditUpdate, 
    db: Session = Depends(get_db), 
    current_user: User = Depends(get_current_user)
):
    """ Guarda las capturas oficiales de validación (Policía, Procuraduría, RUNT) y notas de auditoría """
    require_admin(current_user)
    vehicle = db.query(Vehicle).filter(Vehicle.id == vehicle_id).first()
    if not vehicle:
        raise HTTPException(status_code=404, detail="Vehículo no encontrado")
        
    if payload.police_record_capture_url is not None:
        vehicle.police_record_capture_url = payload.police_record_capture_url
    if payload.procuraduria_capture_url is not None:
        vehicle.procuraduria_capture_url = payload.procuraduria_capture_url
    if payload.runt_capture_url is not None:
        vehicle.runt_capture_url = payload.runt_capture_url
    if payload.verifier_notes is not None:
        vehicle.verifier_notes = payload.verifier_notes

    vehicle.verified_by_user_id = current_user.id
    vehicle.verified_at = utc_now()

    if payload.action == "approve":
        vehicle.status = VehicleStatus.APPROVED
    elif payload.action == "reject":
        vehicle.status = VehicleStatus.REJECTED

    db.commit()
    return {
        "message": "Auditoría de validación guardada exitosamente",
        "status": vehicle.status,
        "verified_at": vehicle.verified_at.isoformat()
    }
