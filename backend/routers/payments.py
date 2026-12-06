from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
import os
import logging
from typing import Optional

logger = logging.getLogger(__name__)

from backend.database.connection import get_db
from backend.utils.auth import get_current_user
from backend.database.models.payment_transaction import PaymentTransaction
from backend.database.models.order import Order
from backend.database.models.order_item import OrderItem
from backend.database.models.user import User
from backend.services.exchange_rate_service import ExchangeRateService
from backend.utils.payments import verify_signature, provider_event_id
import requests
import json
from backend.mlm.services.unilevel_service import calculate_unilevel_commissions
from backend.mlm.services.activation_service import process_activation
import hashlib
import hmac

router = APIRouter()


def verify_wompi_signature(payload: dict, secret: str | None) -> bool:
    """Verifica la firma del webhook de Wompi de acuerdo a su documentación oficial.
    Si WOMPI_EVENTS_SECRET no está configurado en el entorno, verifica la autenticidad
    de la transacción consultando directamente la API oficial de Wompi.
    """
    signature_data = payload.get("signature", {})
    checksum = signature_data.get("checksum")
    properties = signature_data.get("properties", [])
    timestamp = payload.get("timestamp")
    
    if not checksum or not properties or timestamp is None:
        return False

    if not secret:
        # Si no hay WOMPI_EVENTS_SECRET configurado, verificar directamente contra la API de Wompi
        tx_data = payload.get("data", {}).get("transaction", {})
        wompi_id = tx_data.get("id")
        expected_status = tx_data.get("status")
        expected_ref = tx_data.get("reference")
        if not wompi_id or not expected_status:
            return False
        pub_key = os.getenv("WOMPI_PUBLIC_KEY", "")
        base_api = "https://sandbox.wompi.co/v1" if pub_key.startswith("pub_test_") else "https://production.wompi.co/v1"
        try:
            resp = requests.get(f"{base_api}/transactions/{wompi_id}", timeout=8)
            if resp.status_code != 200:
                return False
            remote_tx = (resp.json() or {}).get("data", {})
            return (
                str(remote_tx.get("id")) == str(wompi_id)
                and remote_tx.get("status") == expected_status
                and remote_tx.get("reference") == expected_ref
            )
        except Exception as e:
            logger.error(f"Error validating Wompi transaction {wompi_id} against API: {e}")
            return False
        
    # Obtener valores de las propiedades indicadas
    concat_str = ""
    for prop in properties:
        # Rutas anidadas como 'transaction.id'
        parts = prop.split(".")
        val = payload.get("data", {})
        for part in parts:
            if isinstance(val, dict):
                val = val.get(part)
            else:
                val = None
                break
        if val is not None:
            concat_str += str(val)
            
    concat_str += str(timestamp)
    concat_str += secret
    
    computed = hashlib.sha256(concat_str.encode("utf-8")).hexdigest()
    return hmac.compare_digest(checksum, computed)


class CreatePaymentRequest(BaseModel):
    order_id: Optional[int] = None
    amount: Optional[float] = Field(None, gt=0)
    currency: str = "COP"
    provider: str = "wompi"
    idempotency_key: Optional[str] = None
    metadata: Optional[dict] = None


class CreatePaymentResponse(BaseModel):
    payment_id: int
    provider: str
    provider_session: Optional[dict] = None


@router.post("/api/payments/create", response_model=CreatePaymentResponse)
def create_payment(payload: CreatePaymentRequest, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Create a PaymentTransaction record using authoritative server-side order amount."""
    if not payload.order_id:
        raise HTTPException(status_code=400, detail="order_id is required")

    order = db.query(Order).filter(Order.id == payload.order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if not getattr(user, "is_admin", False) and order.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    if order.payment_confirmed_at is not None or (order.status or "").lower() in (
        "paid", "pagado", "en_preparacion", "pendiente_envio", "enviado", "completado"
    ):
        raise HTTPException(status_code=400, detail="Order is already paid")

    authoritative_amount = round(float(order.total_cop or 0.0), 2)
    if authoritative_amount <= 0:
        raise HTTPException(status_code=400, detail="Invalid order amount")

    tx = PaymentTransaction(
        order_id=order.id,
        provider=payload.provider,
        amount=authoritative_amount,
        currency=payload.currency,
        idempotency_key=payload.idempotency_key,
        metadata_json=payload.metadata,
        status="pending",
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)    # --- PROVIDER INTEGRATION ---
    provider_session = None
    if payload.provider and payload.provider.lower() == "wompi":
        # Wompi Web Checkout Redirect Integration
        public_key = os.getenv("WOMPI_PUBLIC_KEY", "pub_test_QzF8s5YjU0H4h7k5mK9o2sP1t8r9sD0x")
        integrity_secret = os.getenv("WOMPI_INTEGRITY_SECRET")
        frontend_url = os.getenv("FRONTEND_URL", "https://tuempresainternacional.com")
        
        currency = payload.currency or "COP"
        amount_in_cents = int(round(authoritative_amount * 100))
        reference = f"TEI-{tx.id}"
        redirect_url = f"{frontend_url}/order-confirmation/{order.id}"
        
        # Calculate integrity signature if secret exists
        signature = None
        if integrity_secret:
            sig_str = f"{reference}{amount_in_cents}{currency}{integrity_secret}"
            signature = hashlib.sha256(sig_str.encode("utf-8")).hexdigest()
            
        # Prefill customer and shipping data from order or user
        customer_data = {}
        shipping_address_data = {}
        if order:
            # Guest checkout
            if order.guest_info:
                import json
                try:
                    guest_data = json.loads(order.guest_info)
                    if isinstance(guest_data, dict):
                        customer_data["email"] = guest_data.get("email")
                        customer_data["full-name"] = guest_data.get("name")
                        customer_data["phone-number"] = guest_data.get("phone")
                except Exception:
                    pass
            
            # Registered user checkout
            if not customer_data.get("email") and order.user_id:
                user_record = db.query(User).filter(User.id == order.user_id).first()
                if user_record:
                    customer_data["email"] = user_record.email
                    customer_data["full-name"] = f"{user_record.first_name or ''} {user_record.last_name or ''}".strip() or user_record.name or user_record.username
                    customer_data["phone-number"] = user_record.phone
                    if user_record.document_id:
                        customer_data["legal-id"] = user_record.document_id
                        customer_data["legal-id-type"] = user_record.document_type or "CC"
            
            # Shipping address prefill
            if order.shipping_type == "delivery" and order.shipping_address:
                shipping_address_data["address-line-1"] = order.shipping_address
                shipping_address_data["country"] = "CO"
                
                # Try to get city/region from user
                if order.user_id:
                    user_record = db.query(User).filter(User.id == order.user_id).first()
                    if user_record:
                        shipping_address_data["city"] = user_record.city or "Bogota"
                        shipping_address_data["region"] = user_record.province or "Cundinamarca"
                        shipping_address_data["phone-number"] = user_record.phone or customer_data.get("phone-number") or "3000000000"
                
                if not shipping_address_data.get("city"):
                    shipping_address_data["city"] = "Bogota"
                if not shipping_address_data.get("region"):
                    shipping_address_data["region"] = "Cundinamarca"
                if not shipping_address_data.get("phone-number"):
                    shipping_address_data["phone-number"] = customer_data.get("phone-number") or "3000000000"
            
        # Construct Checkout Redirect URL
        from urllib.parse import urlencode
        params = {
            "public-key": public_key,
            "currency": currency,
            "amount-in-cents": amount_in_cents,
            "reference": reference,
            "redirect-url": redirect_url
        }
        if signature:
            params["signature:integrity"] = signature
            
        # Append prefilled customer data
        for k, v in customer_data.items():
            if v:
                params[f"customer-data:{k}"] = v
                
        # Append prefilled shipping address data
        if order and order.shipping_type == "delivery":
            for k, v in shipping_address_data.items():
                if v:
                    params[f"shipping-address:{k}"] = v
            params["collect-shipping"] = "true"
            
        checkout_url = f"https://checkout.wompi.co/p/?{urlencode(params)}"
        provider_session = {
            "checkout_url": checkout_url,
            "reference": reference,
            "amount_in_cents": amount_in_cents
        }
        
        # Save reference as provider payment id
        try:
            tx.provider_payment_id = reference
            db.add(tx)
            db.commit()
        except Exception:
            pass
    else:
        # Generic fallback placeholder session
        provider_session = {"checkout_url": f"https://sandbox.example.payments/checkout/{tx.id}", "reference_id": str(tx.id)}

    return CreatePaymentResponse(payment_id=tx.id, provider=tx.provider, provider_session=provider_session)


@router.get("/api/payments/{payment_id}")
def get_payment(payment_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    tx = db.query(PaymentTransaction).filter(PaymentTransaction.id == payment_id).first()
    if not tx:
        raise HTTPException(status_code=404, detail="Payment not found")
    if not getattr(user, "is_admin", False):
        if tx.order_id:
            order = db.query(Order).filter(Order.id == tx.order_id).first()
            if not order or order.user_id != user.id:
                raise HTTPException(status_code=403, detail="Not authorized")
        else:
            meta_uid = (tx.metadata_json or {}).get("user_id") if isinstance(tx.metadata_json, dict) else None
            if meta_uid != user.id:
                raise HTTPException(status_code=403, detail="Not authorized")
    return {
        "id": tx.id,
        "order_id": tx.order_id,
        "provider": tx.provider,
        "provider_payment_id": tx.provider_payment_id,
        "amount": tx.amount,
        "currency": tx.currency,
        "status": tx.status,
        "metadata": tx.metadata_json,
    }


@router.post("/api/payments/webhook")
async def payments_webhook(request: Request, db: Session = Depends(get_db)):
    """Generic webhook receiver for payment providers (Wompi, etc.).
    
    Verifies signature and updates the PaymentTransaction status.
    """
    payload = await request.json()
    
    # 1. Identificar si es un webhook de Wompi
    is_wompi = False
    if isinstance(payload, dict) and "signature" in payload and "checksum" in payload["signature"]:
        is_wompi = True
        
    if is_wompi:
        events_secret = os.getenv("WOMPI_EVENTS_SECRET")
        if not verify_wompi_signature(payload, events_secret):
            raise HTTPException(status_code=400, detail="Invalid Wompi signature")
            
        # Extraer datos de la transacción Wompi
        transaction_data = payload.get("data", {}).get("transaction", {})
        reference = transaction_data.get("reference") # e.g. "TEI-12"
        wompi_id = transaction_data.get("id")
        wompi_status = transaction_data.get("status") # e.g. "APPROVED", "DECLINED", "VOIDED"
        event_id = payload.get("event")
        
        # Buscar la transacción local
        tx = None
        tx_id = None
        if reference and reference.startswith("TEI-"):
            try:
                tx_id = int(reference.replace("TEI-", ""))
                tx = db.query(PaymentTransaction).filter(PaymentTransaction.id == tx_id).with_for_update().first()
            except ValueError:
                pass
                
        if not tx and wompi_id:
            tx = db.query(PaymentTransaction).filter(PaymentTransaction.provider_payment_id == str(wompi_id)).with_for_update().first()
            
        # Si no encontramos la transacción, crear una genérica
        if not tx:
            canonical_status = "failed"
            if wompi_status == "APPROVED":
                canonical_status = "success"
            elif wompi_status == "PENDING":
                canonical_status = "pending"
                
            tx = PaymentTransaction(
                order_id=None,
                provider="wompi",
                amount=float(transaction_data.get("amount_in_cents", 0)) / 100.0,
                currency=transaction_data.get("currency") or "COP",
                status=canonical_status,
                provider_payment_id=str(wompi_id) if wompi_id else None,
                raw_payload=payload,
                processed_event_id=event_id,
            )
            db.add(tx)
            db.commit()
            db.refresh(tx)
            return {"status": "created", "payment_id": tx.id}
            
        # Si el evento ya fue procesado o la transacción ya fue liquidada, retornar temprano
        if (event_id and tx.processed_event_id == event_id) or tx.status == "success":
            return {"status": "ignored", "reason": "event already processed"}

        # Validar que el monto pagado cubra el total real de la orden antes de aprobar
        if wompi_status == "APPROVED" and tx.order_id:
            order_check = db.query(Order).filter(Order.id == tx.order_id).first()
            if order_check:
                paid_cents = int(transaction_data.get("amount_in_cents") or 0)
                expected_cents = int(round(float(order_check.total_cop or 0.0) * 100))
                if expected_cents > 0 and paid_cents < expected_cents - 100:
                    tx.status = "amount_mismatch"
                    tx.provider_payment_id = str(wompi_id) if wompi_id else tx.provider_payment_id
                    tx.processed_event_id = event_id
                    tx.raw_payload = payload
                    db.add(tx)
                    db.commit()
                    logger.error(f"Wompi amount mismatch for Order #{order_check.id}: paid={paid_cents}, expected={expected_cents}")
                    return {"status": "rejected", "reason": "amount_mismatch"}
            
        # Actualizar campos
        tx.provider_payment_id = str(wompi_id) if wompi_id else tx.provider_payment_id
        if wompi_status == "APPROVED":
            tx.status = "success"
        elif wompi_status == "PENDING":
            tx.status = "pending"
        else:
            tx.status = "failed"
            
        tx.processed_event_id = event_id
        tx.raw_payload = payload
        db.add(tx)
        db.commit()
        
        # Si fue aprobada y tiene orden asociada, procesar
        if tx.order_id:
            try:
                if wompi_status == "APPROVED":
                    from backend.mlm.services.payment_service import process_successful_payment
                    process_successful_payment(db, tx.order_id, tx.id)
                elif wompi_status in ("DECLINED", "VOIDED", "ERROR"):
                    order = db.query(Order).filter(Order.id == tx.order_id).with_for_update().first()
                    if order and order.payment_confirmed_at is None:
                        order.status = "failed"
                        db.add(order)
                        db.commit()
            except Exception as e:
                logger.error(f"Error procesando webhook Wompi para orden {tx.order_id}: {e}")
        else:
            # Handle Wallet Recharges
            if wompi_status == "APPROVED" and reference and reference.startswith("TRRECH_"):
                try:
                    user_id_str = reference.split("_")[1]
                    user_id = int(user_id_str)
                    user = db.query(User).filter(User.id == user_id).with_for_update().first()
                    if user:
                        from backend.database.models.transport import DriverCredit
                        from datetime import datetime
                        import math

                        amount_cop = float(tx.amount)
                        active_credit = db.query(DriverCredit).filter(
                            DriverCredit.driver_id == user_id,
                            DriverCredit.status == "active"
                        ).with_for_update().first()

                        if active_credit:
                            now = datetime.utcnow()
                            diff_sec = (now - active_credit.created_at).total_seconds()
                            days_elapsed = max(1, math.ceil(diff_sec / 86400))
                            admin_fee_cop = 450.0
                            overdue_fee_cop = 2000.0 if days_elapsed >= 4 else 0.0
                            total_due_cop = active_credit.principal_cop + admin_fee_cop + overdue_fee_cop

                            active_credit.status = "paid"
                            active_credit.paid_at = now
                            active_credit.days_elapsed = days_elapsed
                            active_credit.admin_fee_cop = admin_fee_cop
                            active_credit.overdue_fee_cop = overdue_fee_cop
                            active_credit.interest_cop = admin_fee_cop + overdue_fee_cop
                            active_credit.total_paid_cop = total_due_cop
                            active_credit.paid_via = "recharge_wompi"
                            db.add(active_credit)

                            exchange_rate = ExchangeRateService.get_internal_rate(db)
                            excedente_cop = max(0.0, amount_cop - total_due_cop)
                            excedente_usd = round(excedente_cop / exchange_rate, 4)
                            user.available_balance = round((user.available_balance or 0.0) + excedente_usd, 4)
                            logger.info(f"Wompi wallet recharge settled credit #{active_credit.id} (${total_due_cop} COP). Added excess ${excedente_usd} USD to available_balance.")
                        else:
                            exchange_rate = ExchangeRateService.get_internal_rate(db)
                            amount_usd = round(amount_cop / exchange_rate, 4)
                            user.available_balance = round((user.available_balance or 0.0) + amount_usd, 4)
                            logger.info(f"Wallet recharge successful for driver {user_id}. Added ${amount_usd} USD to available_balance.")

                        db.add(user)
                        db.commit()
                except Exception as e:
                    logger.error(f"Error processing Wompi wallet recharge {tx.id}: {e}")
                    db.rollback()
                
        return {"status": "ok", "payment_id": tx.id}

    # 2. Flujo genérico para otros proveedores (fallback)
    secret = os.getenv("PAYMENTS_WEBHOOK_SECRET")
    body = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    
    if not verify_signature(body, headers, secret):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")
        
    # Extraer ID del evento
    event_id = provider_event_id(payload)
    
    # Buscar ID de pago del proveedor
    provider_payment_id = None
    if isinstance(payload, dict):
        data = payload.get("data") or payload.get("event") or payload
        if isinstance(data, dict):
            provider_payment_id = data.get("id") or data.get("payment_id") or data.get("reference")
            
    # Buscar transacción local
    tx = None
    if provider_payment_id:
        tx = db.query(PaymentTransaction).filter(PaymentTransaction.provider_payment_id == str(provider_payment_id)).first()
    if not tx and event_id:
        tx = db.query(PaymentTransaction).filter(PaymentTransaction.processed_event_id == event_id).first()
        
    if not tx and isinstance(payload, dict):
        ref = payload.get("reference") or (payload.get("data") or {}).get("reference")
        if ref:
            tx = db.query(PaymentTransaction).filter(PaymentTransaction.metadata_json["reference"].as_string() == str(ref)).first()
            
    # Estado canónico
    canonical_status = None
    if isinstance(payload, dict):
        data = payload.get("data") or {}
        if isinstance(data, dict):
            canonical_status = data.get("status") or (data.get("attributes") or {}).get("status")
        canonical_status = canonical_status or payload.get("status")
        
    if not tx:
        tx = PaymentTransaction(
            order_id=None,
            provider=payload.get("provider") or "unknown",
            amount=0.0,
            currency=payload.get("currency") or "COP",
            status=canonical_status or "unknown",
            provider_payment_id=str(provider_payment_id) if provider_payment_id else None,
            raw_payload=payload,
            processed_event_id=event_id,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return {"status": "created", "payment_id": tx.id}
        
    if event_id and tx.processed_event_id == event_id:
        return {"status": "ignored", "reason": "event already processed"}
        
    if provider_payment_id and not tx.provider_payment_id:
        tx.provider_payment_id = str(provider_payment_id)
    if canonical_status:
        tx.status = canonical_status
    if event_id:
        tx.processed_event_id = event_id
    tx.raw_payload = payload
    
    db.add(tx)
    db.commit()
    
    try:
        if tx.order_id:
            lower_status = (canonical_status or "").lower()
            success_statuses = {"success", "paid", "completed", "approved", "aprobado"}
            
            if lower_status in success_statuses:
                from backend.mlm.services.payment_service import process_successful_payment
                process_successful_payment(db, tx.order_id, tx.id)
            else:
                if lower_status in {"failed", "declined", "cancelled"}:
                    order = db.query(Order).filter(Order.id == tx.order_id).with_for_update().first()
                    if order and order.payment_confirmed_at is None:
                        order.status = "failed"
                        db.add(order)
                        db.commit()
    except Exception:
        pass
        
    return {"status": "ok", "payment_id": tx.id}


@router.get("/api/payments/breb/qr/{order_id}")
async def get_breb_qr(order_id: int, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Genera o recupera un QR Bre-B para un pedido.
    Usa bancolombia_service (demo hasta que lleguen las credenciales).
    """
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if not getattr(user, "is_admin", False) and order.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    from backend.services.bancolombia_service import create_qr_payment
    result = create_qr_payment(order.id, order.total_cop or 0.0)
    return result


@router.post("/api/payments/webhook/breb")
async def breb_webhook(request: Request, db: Session = Depends(get_db)):
    """Webhook dedicado para notificaciones de pago Bre-B de Bancolombia.
    Valida firma HMAC y dispara el flujo de post-pago.
    """
    from backend.services.bancolombia_service import verify_webhook_signature
    from backend.mlm.services.payment_service import process_successful_payment

    body = await request.body()
    sig_header = request.headers.get("x-bancolombia-signature", "")

    if not verify_webhook_signature(body, sig_header):
        raise HTTPException(status_code=400, detail="Firma de webhook inválida")

    payload = await request.json()
    event_type = payload.get("eventType", "").lower()
    reference = payload.get("reference", "")  # formato: TEI-{order_id}

    # Extraer order_id de la referencia
    order_id = None
    if reference.startswith("TEI-"):
        try:
            order_id = int(reference.replace("TEI-", ""))
        except ValueError:
            pass

    if not order_id:
        return {"status": "ignored", "reason": "Referencia no reconocida"}

    # Idempotencia: si ya fue procesado, ignorar
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        return {"status": "ignored", "reason": "Orden no encontrada"}

    if order.payment_confirmed_at is not None:
        return {"status": "ignored", "reason": "Pago ya procesado"}

    # Solo procesar si el evento confirma el pago
    paid_events = {"payment_approved", "transaction_approved", "breb_paid"}
    if event_type in paid_events or payload.get("status", "").lower() == "approved":
        try:
            processed = process_successful_payment(db, order_id)
            if not processed:
                return {"status": "ignored", "reason": "Pago ya procesado"}
            return {"status": "ok", "order_id": order_id}
        except Exception as e:
            logger.error(f"❌ Error procesando pago Bre-B Orden #{order_id}: {e}")
            raise HTTPException(status_code=500, detail="Error procesando pago")

    return {"status": "ignored", "event": event_type}
