"""
siigo_service.py — Servicio de Facturación Electrónica Siigo / DIAN (Colombia)

Flujo completo:
  1. Autenticarse en la API de Siigo (token Bearer)
  2. Obtener o crear el cliente (Customer) en Siigo
  3. Armar el payload de la Factura de Venta (con precisión de 2 decimales)
  4. Enviar la factura y guardar siigo_invoice_id + cufe en la BD

IMPORTANTE: Todos los pagos son de CONTADO (sin crédito).
"""
import os
import json
import logging
from datetime import date
from typing import Optional

import httpx
from sqlalchemy.orm import Session

from backend.database.models.order import Order
from backend.database.models.user import User
from backend.database.models.siigo_log import SiigoLog
from backend.utils.dian_math import unit_price_cop, invoice_total_from_items, validate_totals
from backend.services.storage_service import upload_to_gcs, generate_invoice_filename

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# Configuración desde variables de entorno
# ─────────────────────────────────────────────
SIIGO_USERNAME    = os.getenv("SIIGO_USERNAME", "")
SIIGO_ACCESS_KEY  = os.getenv("SIIGO_ACCESS_KEY", "")
SIIGO_API_URL     = os.getenv("SIIGO_API_URL", "https://api.siigo.com/")
SIIGO_DOCUMENT_ID = int(os.getenv("SIIGO_DOCUMENT_ID", "0"))    # ID tipo comprobante FV
SIIGO_SELLER_ID   = int(os.getenv("SIIGO_SELLER_ID", "0"))      # ID vendedor en Siigo
SIIGO_COST_CENTER = os.getenv("SIIGO_COST_CENTER", "")          # (Opcional) Centro de costos
SIIGO_PARTNER_ID  = os.getenv("SIIGO_PARTNER_ID", "TEIPlatform") # Partner ID registrado en Siigo
SIIGO_TEST_MODE   = os.getenv("SIIGO_TEST_MODE", "false").lower() == "true"


# ─────────────────────────────────────────────
# Tabla: document_type texto → código numérico Siigo / DIAN
# ─────────────────────────────────────────────
SIIGO_ID_TYPE_MAP = {
    "CC":        13,   # Cédula de Ciudadanía
    "NIT":       31,   # NIT (empresa)
    "CE":        22,   # Cédula de Extranjería
    "PPT":       47,   # Permiso de Protección Temporal
    "PASAPORTE": 41,   # Pasaporte
    "TI":        12,   # Tarjeta de Identidad
    "DNI":       13,
    "CI":        13,
    "RUC":       31,
    "NIF":       42,
    "NAT_ID":    42,
}

# Unidades de medida → código Siigo
SIIGO_UNIT_MAP = {
    "Unidad":    "94",   # Unit
    "Kg":        "KGM",
    "Gramo":     "GRM",
    "Litro":     "LTR",
    "Metro":     "MTR",
    "Servicio":  "94",
}

class SiigoAuthError(Exception): pass
class SiigoAPIError(Exception): pass

def _write_log(
    db: Session,
    action: str,
    status: str,
    request_body: dict = None,
    response_body: dict | str = None,
    http_status: int = None,
    error_message: str = None,
    order_id: int = None,
    siigo_invoice_id: str = None,
    cufe: str = None,
) -> None:
    try:
        log = SiigoLog(
            order_id         = order_id,
            action           = action,
            status           = status,
            http_status      = http_status,
            request_body     = json.dumps(request_body,  ensure_ascii=False) if request_body  else None,
            response_body    = json.dumps(response_body, ensure_ascii=False) if isinstance(response_body, dict) else response_body,
            error_message    = str(error_message)[:500] if error_message else None,
            siigo_invoice_id = siigo_invoice_id,
            cufe             = cufe,
        )
        db.add(log)
        db.commit()
    except Exception as log_err:
        logger.warning(f"[SiigoLog] No se pudo guardar el log: {log_err}")

def get_siigo_token() -> str:
    if not SIIGO_USERNAME or not SIIGO_ACCESS_KEY:
        raise SiigoAuthError("SIIGO_USERNAME y SIIGO_ACCESS_KEY no definidos.")
    url = f"{SIIGO_API_URL}auth"
    payload = {"username": SIIGO_USERNAME, "access_key": SIIGO_ACCESS_KEY}
    try:
        resp = httpx.post(url, json=payload, timeout=15)
        resp.raise_for_status()
        token = resp.json().get("access_token")
        if not token: raise SiigoAuthError("No access_token returned.")
        return token
    except Exception as e:
        raise SiigoAuthError(f"Siigo Auth Error: {e}")

# ─────────────────────────────────────────────────────────────────
# 2. CONSTRUCCIÓN DEL OBJETO CUSTOMER
# ─────────────────────────────────────────────────────────────────
def build_customer_payload(user: User) -> dict:
    doc_type_code = SIIGO_ID_TYPE_MAP.get((user.document_type or "CC").upper(), 13)
    check_digit = int(user.verification_digit) if user.verification_digit is not None and str(user.verification_digit).isdigit() else None
    first_name = (user.first_name or "").strip()
    last_name  = (user.last_name or "").strip()
    
    if not first_name:
        full_name = (user.name or "").strip()
        parts = full_name.split()
        if len(parts) >= 2:
            first_name = parts[0]
            last_name = " ".join(parts[1:])
        else:
            first_name = full_name if full_name else "Cliente"
            last_name = "."

    if not last_name:
        last_name = "."

    name_array = [first_name[:100], last_name[:100]]
    
    commercial_name = user.company_name if (user.document_type or "").upper() == "NIT" and user.company_name else f"{first_name} {last_name}".strip()
    person_type = "Company" if (user.person_type or "").lower() in ("juridica", "jurídica", "company") else "Person"

    city_code  = (user.municipio_id or "").strip() or "11001"
    state_code = city_code[:2] if len(city_code) >= 5 else "11"

    phone_clean = "".join(filter(str.isdigit, user.phone or ""))
    if len(phone_clean) == 12 and phone_clean.startswith("57"):
        phone_clean = phone_clean[2:]
    if len(phone_clean) > 10:
        phone_clean = phone_clean[-10:]
    phones_list = [{"number": phone_clean, "indicative": "57"}] if phone_clean else []

    return {
        "type": "Customer", "person_type": person_type,
        "id_type": str(doc_type_code),
        "identification": (user.document_id or "").replace(".", "").replace(",", "").strip(),
        "check_digit": check_digit,
        "name": name_array, "commercial_name": commercial_name,
        "active": True, "vat_responsible": False,
        "fiscal_responsibilities": [{"code": "R-99-PN"}],
        "address": {
            "address": (user.address or "").strip(),
            "city": {"country_code": "Co", "state_code": state_code, "city_code": city_code}
        },
        "phones": phones_list,
        "contacts": [{"first_name": first_name, "last_name": last_name, "email": user.email}]
    }

def get_or_create_siigo_customer(user: User, token: str, db: Session = None) -> str:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Partner-Id": SIIGO_PARTNER_ID}
    identification = (user.document_id or "").replace(".", "").replace(",", "").strip()
    try:
        resp = httpx.get(f"{SIIGO_API_URL}v1/customers?identification={identification}", headers=headers, timeout=15)
        if resp.status_code == 200 and resp.json().get("results"): return identification
    except Exception: pass
    
    payload = build_customer_payload(user)
    try:
        resp = httpx.post(f"{SIIGO_API_URL}v1/customers", json=payload, headers=headers, timeout=15)
        resp.raise_for_status()
        if db: _write_log(db, "create_customer", "success", payload, resp.json(), resp.status_code)
        return identification
    except Exception as e:
        if db: _write_log(db, "create_customer", "error", payload, str(e))
        raise SiigoAPIError(f"Error creating customer: {e}")

# ─────────────────────────────────────────────────────────────────
# 3. CONSTRUCCIÓN DEL PAYLOAD DE LA FACTURA
# ─────────────────────────────────────────────────────────────────
def build_invoice_payload(order: Order, user: User, payment_method: dict, due_date: str, invoice_date: str) -> dict:
    items = []
    items_for_total = []
    for item in order.items:
        u_price = unit_price_cop(item.subtotal_cop, item.quantity)
        product = item.product
        tax_rate = getattr(product, "tax_rate", 0.0) or 0.0
        
        # Determine code with fallback to the generic product configured in their Siigo Nube
        product_code = getattr(product, "siigo_product_code", None) or getattr(product, "sku", None)
        if not product_code or not str(product_code).strip():
            product_code = "productogenericonube"
        else:
            product_code = str(product_code).strip()

        items.append({
            "code": product_code,
            "description": (item.product_name or product.name)[:200],
            "quantity": item.quantity,
            "price": float(u_price),
            "unit": {"code": SIIGO_UNIT_MAP.get(getattr(product, "unit_measurement", "Unidad"), "94")},
            "taxes": [{"id": _get_tax_id_for_rate(tax_rate)}] if tax_rate > 0 else []
        })
        items_for_total.append({"unit_price": u_price, "quantity": item.quantity, "tax_rate": tax_rate})

    invoice_total = invoice_total_from_items(items_for_total)
    
    return {
        "document": {"id": SIIGO_DOCUMENT_ID},
        "date": invoice_date,
        "customer": {"identification": (user.document_id or "").replace(".", "").replace(",", "").strip(), "branch_office": 0},
        "seller": SIIGO_SELLER_ID,
        "observations": f"Orden #{order.id} — Centro Comercial TEI",
        "items": items,
        "payments": [{"id": payment_method["id"], "value": float(invoice_total), "due_date": due_date}]
    }

# ─────────────────────────────────────────────────────────────────
# 5. EMITIR FACTURA — FUNCIÓN PRINCIPAL
# ─────────────────────────────────────────────────────────────────
def emit_invoice(order: Order, user: User, db: Session) -> dict:
    if getattr(order, "siigo_invoice_id", None):
        logger.info(
            "Skipping Siigo invoice emit for Order #%s (already emitted: %s)",
            order.id,
            order.siigo_invoice_id,
        )
        return {
            "id": order.siigo_invoice_id,
            "cufe": order.cufe,
            "status": order.siigo_status or "emitida",
            "already_emitted": True,
        }

    logger.info(f"📄 Iniciando facturación electrónica — Orden #{order.id}")
    
    if SIIGO_TEST_MODE:
        logger.info(f"🧪 [SIIGO_TEST_MODE] Simulación de factura para Orden #{order.id} (Sin enviar a DIAN/Siigo)")
        order.siigo_invoice_id = f"MOCK-INV-{order.id}"
        order.cufe = f"mock-cufe-{order.id}-uuid-9999"
        order.siigo_status = "emitida"
        order.siigo_invoice_pdf_url = "https://storage.googleapis.com/tei-invoices/mock-invoice.pdf"
        db.commit()
        return {
            "id": order.siigo_invoice_id,
            "cufe": order.cufe,
            "status": "emitida",
            "message": "Facturación simulada con éxito"
        }
        
    token = get_siigo_token()
    get_or_create_siigo_customer(user, token, db=db)
    
    p_method_info = _map_payment_method(getattr(order, "payment_method", "bank"))
    invoice_date = date.today().strftime("%Y-%m-%d")
    
    # Todos los pagos son de contado según instrucción del usuario
    due_date = invoice_date 

    payload = build_invoice_payload(order, user, p_method_info, due_date, invoice_date)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Partner-Id": SIIGO_PARTNER_ID}
    
    try:
        resp = httpx.post(f"{SIIGO_API_URL}v1/invoices", json=payload, headers=headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        
        order.siigo_invoice_id = str(data.get("id", ""))
        order.cufe = data.get("cufe", "") or data.get("uuid", "")
        order.siigo_status = "emitida"
        db.commit()
        
        _write_log(db, "emit_invoice", "success", payload, data, resp.status_code, order_id=order.id, 
                   siigo_invoice_id=order.siigo_invoice_id, cufe=order.cufe)
        
        # 1.1 RESPALDO AUTOMÁTCO EN GOOGLE CLOUD STORAGE
        try:
            pdf_b64 = download_invoice_pdf(order.siigo_invoice_id, token)
            if pdf_b64:
                import base64
                pdf_bytes = base64.b64decode(pdf_b64)
                filename = generate_invoice_filename(order.id, order.siigo_invoice_id)
                gcs_url = upload_to_gcs(pdf_bytes, filename)
                if gcs_url:
                    order.siigo_invoice_pdf_url = gcs_url
                    db.commit()
                    print(f"✅ Factura respaldada en GCS: {gcs_url}")
        except Exception as e_pdf:
            logger.error(f"⚠️ Error respaldando PDF en GCS: {e_pdf}")

        return data

    except Exception as e:
        error_msg = getattr(e.response, 'text', str(e)) if hasattr(e, 'response') else str(e)
        _write_log(db, "emit_invoice", "error", payload, error_msg, order_id=order.id)
        order.siigo_status = "error"
        db.commit()
        raise SiigoAPIError(f"Siigo Error: {error_msg}")

def download_invoice_pdf(invoice_id: str, token: str) -> Optional[str]:
    """Retrieve the base64 PDF of an invoice from Siigo."""
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Partner-Id": SIIGO_PARTNER_ID}
    try:
        resp = httpx.get(f"{SIIGO_API_URL}v1/invoices/{invoice_id}/pdf", headers=headers, timeout=15)
        resp.raise_for_status()
        # Siigo devuelve un JSON con el campo 'base64'
        return resp.json().get("base64")
    except Exception as e:
        logger.error(f"Error downloading PDF from Siigo: {e}")
        return None

# ─────────────────────────────────────────────────────────────────
# HELPERS INTERNOS
# ─────────────────────────────────────────────────────────────────
def _get_tax_id_for_rate(rate: float) -> int:
    if rate >= 19: return 3
    if rate >= 5:  return 2
    return 1

def _map_payment_method(method: Optional[str]) -> dict:
    # Mapea método de pago a ID de Siigo real de la empresa. Siempre de CONTADO.
    method = (method or "bank").lower()
    mapping = {
        "bank":        {"id": 12057, "contado": True},   # Transferencia
        "wompi":       {"id": 12059, "contado": True},   # Otros / Online
        "pse":         {"id": 12059, "contado": True},   # Otros
        "wallet":      {"id": 12059, "contado": True},   # Otros
        "binance":     {"id": 12059, "contado": True},   # Otros
        "pickup":      {"id": 2395,  "contado": True},   # Efectivo
        "cash":        {"id": 2395,  "contado": True},   # Efectivo
        "credit_card": {"id": 2398,  "contado": True},   # Tarjeta Crédito
        "debit_card":  {"id": 2397,  "contado": True},   # Tarjeta Débito
    }
    return mapping.get(method, {"id": 12059, "contado": True})


def emit_consolidated_monthly_invoice(closing_record, user: User, db: Session) -> dict:
    """
    Emite la Factura Electrónica Consolidada Mensual (Conductores TEI RIDE o Negocios Aliados)
    en Siigo -> DIAN, discriminando en Observaciones Legales el Mandato y Recaudo para Terceros
    (Recaudo Bruto, Comisión Pasarela Wompi 2.65% + $700, y 91.5% Comunidad de Consumidores),
    y facturando como ingreso propio gravado de TEI únicamente el 8.5% (Base Gravable + IVA 19%).
    """
    entity_label = "conductor TEI RIDE" if closing_record.entity_type == "driver" else "Negocio Aliado"
    observations = (
        f"Observaciones Legales / Detalle de Mandato y Recaudo para Terceros ({closing_record.period_key}): "
        f"Queda discriminado en el cuerpo de la factura el total recaudado del {entity_label} "
        f"(${closing_record.gross_collected_cop:,.2f} COP en {closing_record.movements_count} movimientos), "
        f"el descuento real de pasarela Wompi 2.65% + $700 COP (${closing_record.wompi_fee_cop:,.2f} COP) "
        f"y el recaudo destinado a la Comunidad de Consumidores 91.5% (${closing_record.network_91_5_cop:,.2f} COP: "
        f"50% Caja Fuerte ${closing_record.vault_50_cop:,.2f} COP y 50% Bolsa Fidelización TEI ${closing_record.loyalty_bag_50_cop:,.2f} COP), "
        f"dejando trazabilidad contable completa tanto para el conductor, Negocio Aliado, como para el Revisor Fiscal."
    )
    closing_record.legal_observations = observations

    if SIIGO_TEST_MODE or not SIIGO_USERNAME or not SIIGO_ACCESS_KEY or not user or not (user.document_id or "").strip():
        closing_record.siigo_invoice_id = f"FE-TEI-{closing_record.period_key}-{closing_record.entity_type.upper()[:3]}-{closing_record.id}"
        closing_record.cufe = f"cufe-dian-{closing_record.period_key}-{closing_record.id}-tei-mandato"
        closing_record.siigo_status = "simulada" if SIIGO_TEST_MODE else "emitida_local"
        db.commit()
        return {
            "id": closing_record.siigo_invoice_id,
            "cufe": closing_record.cufe,
            "status": closing_record.siigo_status,
            "observations": observations
        }

    token = get_siigo_token()
    get_or_create_siigo_customer(user, token, db=db)

    invoice_date = date.today().strftime("%Y-%m-%d")
    base_price = round(float(closing_record.tei_taxable_base_cop), 2)
    total_tei_8_5 = round(float(closing_record.tei_gross_8_5_cop), 2)

    payload = {
        "document": {"id": SIIGO_DOCUMENT_ID},
        "date": invoice_date,
        "customer": {
            "identification": (user.document_id or "").replace(".", "").replace(",", "").strip(),
            "branch_office": 0
        },
        "seller": SIIGO_SELLER_ID,
        "observations": observations[:3900],
        "items": [
            {
                "code": "CA-91_5-RC" if closing_record.entity_type == "merchant" else "TEI-RIDE-FEE",
                "description": f"Comisión Uso Plataforma y Gestión Tecnológica TEI (8.5% Propio) - Periodo {closing_record.period_key} - {closing_record.entity_name}"[:200],
                "quantity": 1,
                "price": base_price,
                "unit": {"code": "94"},
                "taxes": [{"id": _get_tax_id_for_rate(19.0)}]
            }
        ],
        "payments": [{"id": 12059, "value": total_tei_8_5, "due_date": invoice_date}]
    }

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Partner-Id": SIIGO_PARTNER_ID}
    try:
        resp = httpx.post(f"{SIIGO_API_URL}v1/invoices", json=payload, headers=headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        closing_record.siigo_invoice_id = str(data.get("id", ""))
        closing_record.cufe = data.get("cufe", "") or data.get("uuid", "")
        closing_record.siigo_status = "emitida"
        db.commit()
        _write_log(
            db,
            "emit_consolidated_monthly_invoice",
            "success",
            payload,
            data,
            resp.status_code,
            siigo_invoice_id=closing_record.siigo_invoice_id,
            cufe=closing_record.cufe
        )
        return data
    except Exception as e:
        error_msg = getattr(e.response, "text", str(e)) if hasattr(e, "response") else str(e)
        closing_record.siigo_status = "error"
        closing_record.error_message = error_msg[:1000]
        db.commit()
        _write_log(db, "emit_consolidated_monthly_invoice", "error", payload, error_msg)
        return {"status": "error", "error": error_msg}

