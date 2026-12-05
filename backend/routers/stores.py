from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional, List
import logging

from backend.database.connection import get_db
from backend.database.models.merchant import Merchant, MerchantStatus
from backend.database.models.merchant_product import MerchantProduct
from backend.database.models.merchant_order import MerchantOrder, MerchantOrderItem, MerchantOrderStatus
from backend.database.models.user import User
from backend.services.exchange_rate_service import ExchangeRateService
from backend.utils.auth import get_current_user
from backend.utils.concurrency import lock_users_ordered, verify_transaction_pin

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/stores", tags=["stores"])

@router.get("/")
def list_virtual_stores(db: Session = Depends(get_db)):
    stores = db.query(Merchant).filter(
        Merchant.is_virtual_store == True,
        Merchant.is_approved_virtual_store == True,
        Merchant.status == MerchantStatus.active
    ).all()
    
    return [
        {
            "id": s.id,
            "name": s.name,
            "store_slug": s.store_slug,
            "logo_url": s.logo_url,
            "banner_url": s.banner_url,
            "store_description": s.store_description,
            "category": s.category
        } for s in stores
    ]

@router.get("/{store_slug}")
def get_store_profile(store_slug: str, db: Session = Depends(get_db)):
    store = db.query(Merchant).filter(
        Merchant.store_slug == store_slug,
        Merchant.is_virtual_store == True,
        Merchant.is_approved_virtual_store == True,
        Merchant.status == MerchantStatus.active
    ).first()
    
    if not store:
        raise HTTPException(status_code=404, detail="Tienda virtual no encontrada.")
        
    return {
        "id": store.id,
        "name": store.name,
        "store_slug": store.store_slug,
        "logo_url": store.logo_url,
        "banner_url": store.banner_url,
        "store_description": store.store_description,
        "payment_instructions": store.payment_instructions
    }

@router.get("/{store_slug}/products")
def get_store_products(store_slug: str, db: Session = Depends(get_db)):
    store = db.query(Merchant).filter(
        Merchant.store_slug == store_slug,
        Merchant.is_virtual_store == True,
        Merchant.is_approved_virtual_store == True,
        Merchant.status == MerchantStatus.active
    ).first()
    
    if not store:
        raise HTTPException(status_code=404, detail="Tienda virtual no encontrada.")
        
    products = db.query(MerchantProduct).filter(
        MerchantProduct.merchant_id == store.id,
        MerchantProduct.active == True
    ).all()
    
    return products

class CheckoutItem(BaseModel):
    product_id: int
    quantity: int = Field(..., gt=0, le=500)
    options: Optional[str] = None

class StoreCheckoutRequest(BaseModel):
    items: List[CheckoutItem] = Field(..., min_items=1, max_items=100)
    payment_mode: str = "direct_cod" # "escrow", "loyalty_bag", or "direct_cod"
    pin: Optional[str] = None

@router.post("/{store_slug}/checkout")
def store_checkout(store_slug: str, data: StoreCheckoutRequest, db: Session = Depends(get_db), current_user = Depends(get_current_user)):
    if data.payment_mode not in ("escrow", "loyalty_bag", "direct_cod"):
        raise HTTPException(status_code=400, detail="Modo de pago inválido.")

    store = db.query(Merchant).filter(
        Merchant.store_slug == store_slug,
        Merchant.is_virtual_store == True,
        Merchant.is_approved_virtual_store == True,
        Merchant.status == MerchantStatus.active
    ).first()
    
    if not store:
        raise HTTPException(status_code=404, detail="Tienda virtual no encontrada.")
        
    if not data.items:
        raise HTTPException(status_code=400, detail="El carrito está vacío.")

    user_ids_to_lock = [current_user.id]
    if data.payment_mode == "direct_cod" and store.user_id:
        user_ids_to_lock.append(store.user_id)

    locked_users = lock_users_ordered(db, user_ids_to_lock)
    buyer = locked_users.get(current_user.id)
    if not buyer:
        raise HTTPException(status_code=401, detail="Usuario no encontrado.")

    if data.payment_mode in ("escrow", "loyalty_bag"):
        verify_transaction_pin(db, buyer, data.pin, action_label="la compra con saldo TEI")

    product_ids = sorted({item.product_id for item in data.items})
    locked_products = (
        db.query(MerchantProduct)
        .filter(
            MerchantProduct.id.in_(product_ids),
            MerchantProduct.merchant_id == store.id,
            MerchantProduct.active == True,
        )
        .order_by(MerchantProduct.id.asc())
        .with_for_update()
        .all()
    )
    products_by_id = {p.id: p for p in locked_products}

    total_amount_cop = 0.0
    order_items = []
    
    for item in data.items:
        product = products_by_id.get(item.product_id)
        if not product:
            raise HTTPException(status_code=404, detail=f"Producto con ID {item.product_id} no encontrado.")
            
        if product.stock < item.quantity:
            raise HTTPException(status_code=400, detail=f"Stock insuficiente para {product.name}.")
            
        product.stock -= item.quantity
        
        item_total = product.price_cop * item.quantity
        total_amount_cop += item_total
        
        order_items.append(MerchantOrderItem(
            product_id=product.id,
            quantity=item.quantity,
            unit_price_cop=product.price_cop,
            options_selected=item.options
        ))
        
    commission_pct = store.commission_margin if store.commission_margin else 10.0
    commission_amount = total_amount_cop * (commission_pct / 100.0)
    shipping_cost = 15000.0
    total_cop = total_amount_cop + shipping_cost
    EXCHANGE_RATE = ExchangeRateService.get_internal_rate(db)
    total_usd = total_cop / EXCHANGE_RATE
    commission_usd = commission_amount / EXCHANGE_RATE

    if total_amount_cop <= 0 or total_usd <= 0:
        raise HTTPException(status_code=400, detail="El monto total de la orden es inválido.")
    
    order = MerchantOrder(
        user_id=buyer.id,
        merchant_id=store.id,
        total_amount_cop=total_amount_cop,
        shipping_cost_cop=shipping_cost,
        commission_amount_cop=commission_amount,
        payment_mode=data.payment_mode
    )

    if data.payment_mode in ["escrow", "loyalty_bag"]:
        # MODO B: Comprador paga el 100% con saldo TEI o Bolsa de Fidelización TEI (Escrow)
        loyalty_bal = float(buyer.purchase_balance or 0.0)
        verified_bal = float(buyer.verified_balance or 0.0)
        avail_bal = float(buyer.available_balance or 0.0)

        if data.payment_mode == "loyalty_bag":
            if loyalty_bal < total_usd:
                raise HTTPException(
                    status_code=402,
                    detail=f"Saldo insuficiente en Bolsa de Fidelización TEI. Requieres ${total_cop:,.0f} COP (${total_usd:.2f} USD) y tienes ${loyalty_bal*EXCHANGE_RATE:,.0f} COP (${loyalty_bal:.2f} USD)."
                )
            buyer.purchase_balance = round(loyalty_bal - total_usd, 4)
        else:
            total_usable = loyalty_bal + verified_bal + avail_bal
            if total_usable < total_usd:
                raise HTTPException(
                    status_code=402, 
                    detail=f"Saldo insuficiente para pago TEI. Requieres ${total_cop:,.0f} COP (aprox ${total_usd:.2f} USD)."
                )
            # Descontar priorizando Bolsa Fidelización -> Banco TEI -> Disponible
            rem = total_usd
            if loyalty_bal >= rem:
                buyer.purchase_balance = round(loyalty_bal - rem, 4)
                rem = 0.0
            else:
                rem = round(rem - loyalty_bal, 4)
                buyer.purchase_balance = 0.0
                if verified_bal >= rem:
                    buyer.verified_balance = round(verified_bal - rem, 4)
                    rem = 0.0
                else:
                    rem = round(rem - verified_bal, 4)
                    buyer.verified_balance = 0.0
                    buyer.available_balance = max(0.0, round(avail_bal - rem, 4))

        order.status = MerchantOrderStatus.escrow_funded
        
        # Log del descuento al comprador
        from backend.database.models.wallet import WalletHistory
        db.add(WalletHistory(
            user_id=buyer.id,
            amount=-total_usd,
            transaction_type="purchase",
            description=f"Compra en Tienda Aliada {store.name} ({'Bolsa Fidelización TEI' if data.payment_mode == 'loyalty_bag' else 'Custodia TEI'})",
            reference_id="virtual_store_order"
        ))
        
    else:
        # MODO A: Contra Entrega (Acuerdo Directo). TEI descuenta comisión al vendedor.
        store_user = locked_users.get(store.user_id) if store.user_id else None
        if not store_user or (store_user.available_balance or 0.0) < commission_usd:
            # Revert stock decrements before suspending merchant store
            db.rollback()
            merchant_row = db.query(Merchant).filter(Merchant.id == store.id).with_for_update().first()
            if merchant_row:
                merchant_row.status = MerchantStatus.inactive
                db.commit()
            raise HTTPException(
                status_code=400,
                detail="El comercio aliado no puede procesar esta orden en este momento (Suspensión de cuenta)."
            )
            
        store_user.available_balance = round((store_user.available_balance or 0.0) - commission_usd, 4)
        order.status = MerchantOrderStatus.direct_cod_created
        order.pending_cash_amount_cop = total_cop
        
        # Log del descuento de comisión al comercio
        from backend.database.models.wallet import WalletHistory
        db.add(WalletHistory(
            user_id=store_user.id,
            amount=-commission_usd,
            transaction_type="commission_fee",
            description=f"Comisión por venta COD en Tienda {store.name}",
            reference_id="virtual_store_commission"
        ))

    db.add(order)
    db.flush()
    
    for oi in order_items:
        oi.order_id = order.id
        db.add(oi)
        
    db.commit()
    db.refresh(order)
    
    msg = "Pedido pagado exitosamente con Bolsa de Fidelización TEI / Custodia TEI." if data.payment_mode in ["escrow", "loyalty_bag"] else "Orden generada. Contacta al vendedor para acordar la garantía de envío."
    return {
        "message": msg,
        "order_id": order.id,
        "total_amount_cop": total_cop
    }