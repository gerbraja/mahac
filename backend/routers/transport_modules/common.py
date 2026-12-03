import logging
from backend.database.models.transport import Trip, VehicleType

logger = logging.getLogger("backend.routers.transport")


CARGO_VEHICLE_TYPES = {
    VehicleType.CAMION, VehicleType.MOTO_CARGA, VehicleType.CARGA_LIVIANA,
    VehicleType.FURGON, VehicleType.CAMION_PESADO, 'camion', 'moto_carga',
    'carga_liviana', 'furgon', 'camion_pesado'
}


def _get_commission_rate(trip: Trip) -> float:
    """Devuelve la tasa de comisión: 9% para carga intermunicipal (>35 km) y 10% estándar."""
    is_cargo = trip.vehicle_type_requested in CARGO_VEHICLE_TYPES
    dist_km = trip.distance_km or 0.0
    if is_cargo and dist_km > 35.0:
        return 0.09
    return 0.10


def get_firebase_db():
    """Resolve firebase_db through the transport facade so unit patches remain effective."""
    from backend.routers import transport as transport_facade
    return transport_facade.firebase_db
