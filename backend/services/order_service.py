from datetime import datetime, timedelta
import json
from sqlalchemy.orm import Session
from backend.database.models.product import Product
from backend.database.models.pickup_point import PickupPoint
from backend.database.models.order import Order
from backend.database.models.order_item import OrderItem
from backend.schemas.order import OrderCreate
from backend.services.exchange_rate_service import ExchangeRateService
from backend.services.shipping_service import calcular_flete_interrapidisimo
from backend.utils.timezone import utc_now

MINIMUM_PURCHASE_COP = 37700.0

def expire_old_reserved_orders(db: Session, max_hours: int = 24):
    """Auto-expire reserved orders older than max_hours and restore stock."""
    try:
        cutoff = utc_now() - timedelta(hours=max_hours)
        old_orders = db.query(Order).filter(
            Order.status == "reservado",
            Order.created_at <= cutoff
        ).all()
        for ord_obj in old_orders:
            ord_obj.status = "expirado"
            for item in ord_obj.items:
                prod = db.query(Product).filter(Product.id == item.product_id).first()
                if prod:
                    prod.stock += item.quantity
                    if item.selected_options and prod.variant_stock:
                        try:
                            sel_opt = json.loads(item.selected_options)
                            var_stock = json.loads(prod.variant_stock)
                            if sel_opt:
                                k = list(sel_opt.keys())[0]
                                val = sel_opt[k]
                                if val in var_stock:
                                    var_stock[val] = var_stock.get(val, 0) + item.quantity
                                    prod.variant_stock = json.dumps(var_stock)
                        except Exception:
                            pass
                    db.add(prod)
            db.add(ord_obj)
        if old_orders:
            db.commit()
    except Exception as e:
        print(f"Error in expire_old_reserved_orders: {e}")


def create_order(db: Session, payload: OrderCreate, current_user):
    """Minimal create order implementation. Returns the created Order instance."""
    # Clean up expired reserved orders
    expire_old_reserved_orders(db)

    total_usd = 0.0
    total_cop = 0.0
    total_pv = 0.0
    order_items = []
    productos_flete = []
    exchange_rate = ExchangeRateService.get_internal_rate(db)

    if not payload.items:
        raise ValueError("La orden debe contener al menos un producto.")

    for item in payload.items:
        if item.quantity <= 0:
            raise ValueError("La cantidad debe ser mayor a cero.")

        product = (
            db.query(Product)
            .filter(Product.id == item.product_id, Product.active == True)
            .with_for_update()
            .first()
        )
        if not product:
            raise ValueError(f"Product {item.product_id} not found")
            
        # Variant explicit stock check
        if getattr(item, 'selected_options', None) and product.variant_stock:
            try:
                sel_opt = json.loads(item.selected_options)
                var_stock = json.loads(product.variant_stock)
                if sel_opt:
                    key = list(sel_opt.keys())[0]
                    chosen_variant = sel_opt[key]
                    if chosen_variant in var_stock:
                        if var_stock[chosen_variant] < item.quantity:
                            raise ValueError(f"Stock insuficiente para {product.name} (Talla: {chosen_variant})")
            except Exception:
                pass
                
        if product.stock < item.quantity:
            raise ValueError(f"Insufficient stock for {product.name}")

        subtotal_usd = item.quantity * product.price_usd
        # Assuming price_local is COP
        subtotal_cop = item.quantity * (product.price_local or 0.0)
        
        # --- Discount Logic for Package Upgrades ---
        # If user is active and has Franquicia 1, and is buying an activation package level >= 2
        discount_applied_cop = 0.0
        if current_user and getattr(current_user, 'status', '') == 'active':
            user_level = getattr(current_user, 'package_level', 0)
            if user_level == 1 and product.is_activation and getattr(product, 'package_level', 0) >= 2:
                # Subtract cost of Franquicia 1: $287,000 COP
                # In backend/upgrade.py, Franquicia 1 is priced at 257000? Let's use user requirement $287,000 for display or rely on 257000 if that was real.
                # Actually, the user requirement mentions 287000 in prompt. Let's use 287000.
                discount_amount_cop = 287000.0
                if subtotal_cop >= discount_amount_cop:
                    subtotal_cop -= discount_amount_cop
                    discount_applied_cop = discount_amount_cop
                else:
                    discount_applied_cop = subtotal_cop
                    subtotal_cop = 0.0

        # Fallback: If product has no USD price, convert from COP
        if subtotal_usd <= 0 and subtotal_cop > 0:
             subtotal_usd = subtotal_cop / exchange_rate
        elif discount_applied_cop > 0:
             # proportionally reduce USD price
             # calculate original COP
             original_cop = subtotal_cop + discount_applied_cop
             if original_cop > 0:
                 discount_ratio = discount_applied_cop / original_cop
                 subtotal_usd -= (subtotal_usd * discount_ratio)

        subtotal_pv = item.quantity * product.pv

        total_usd += subtotal_usd
        total_cop += subtotal_cop
        total_pv += subtotal_pv

        order_items.append({
            "product": product,
            "quantity": item.quantity,
            "subtotal_usd": subtotal_usd,
            "subtotal_cop": subtotal_cop,
            "subtotal_pv": subtotal_pv,
            "selected_options": getattr(item, 'selected_options', None)
        })
        base_flete_precio = (product.price_local if product.price_local else (product.price_usd * exchange_rate)) * item.quantity
        productos_flete.append({
            "peso_g": (product.weight_grams or 500) * item.quantity,
            "precio": base_flete_precio,
            "shipping_class": product.shipping_class or "normal"
        })

    # Validate minimum purchase ($37,700 COP)
    is_activation_order = any(it["product"].is_activation for it in order_items)
    if not is_activation_order and total_cop < MINIMUM_PURCHASE_COP:
        raise ValueError("El monto mínimo de compra en la plataforma es de $37.700 COP.")

    # Determine user_id (registered) or None (guest)
    user_id = current_user.id if current_user else None
    
    # Handle Guest Info serialization
    guest_info_json = None
    if payload.guest_info:
        guest_info_json = json.dumps(payload.guest_info.dict())

    # Determine Shipping Address
    shipping_addr = getattr(payload, "shipping_address", None)
    if not shipping_addr and current_user:
        addr_parts = [
            getattr(current_user, "address", None),
            getattr(current_user, "city", None),
            getattr(current_user, "province", None),
        ]
        shipping_addr = ", ".join(p for p in addr_parts if p) or None
    
    # Auto-detect shipping_type if not provided
    s_type = getattr(payload, "shipping_type", "delivery")
    if any(it["product"].is_activation for it in order_items):
        s_type = "activation"

    # Recalculate shipping server-side (never trust client shipping_cost_base / shipping_tax_amount)
    is_office_pickup = False
    if s_type == "pickup" and payload.pickup_point_id:
        point = db.query(PickupPoint).filter(PickupPoint.id == payload.pickup_point_id).first()
        if point and "oficina" in (point.name or "").lower():
            is_office_pickup = True

    if is_office_pickup:
        server_shipping_base = 0.0
        server_shipping_tax = 0.0
    else:
        divipola = (
            getattr(payload, "divipola_destino", None)
            or (getattr(current_user, "municipio_id", None) if current_user else None)
            or ""
        )
        ship_res = calcular_flete_interrapidisimo(
            divipola_destino=divipola,
            productos=productos_flete,
            metodo_entrega="pickup" if s_type == "pickup" else "delivery",
        )
        server_shipping_base = float(ship_res.get("base_iva") or 0.0)
        server_shipping_tax = float(ship_res.get("iva_flete") or 0.0)

    order = Order(
        user_id=user_id,
        guest_info=guest_info_json,
        total_usd=round(total_usd,2),
        total_cop=round(total_cop + server_shipping_base + server_shipping_tax, 2),
        total_pv=round(total_pv,2),
        shipping_address=shipping_addr,
        shipping_type=s_type,
        payment_method=payload.payment_method,
        shipping_cost_base=server_shipping_base,
        shipping_tax_amount=server_shipping_tax,
        pickup_point_id=payload.pickup_point_id,
        status="reservado"
    )
    db.add(order)
    db.commit()
    db.refresh(order)

    for it in order_items:
        oi = OrderItem(
            order_id=order.id,
            product_id=it["product"].id,
            product_name=it["product"].name,
            quantity=it["quantity"],
            subtotal_usd=it["subtotal_usd"],
            subtotal_cop=it["subtotal_cop"],
            subtotal_pv=it["subtotal_pv"],
            selected_options=it.get("selected_options")
        )
        db.add(oi)
        it["product"].stock -= it["quantity"]
        
        # Deduct from variant_stock if applicable
        if it.get("selected_options") and it["product"].variant_stock:
            try:
                sel_opt = json.loads(it["selected_options"])
                var_stock = json.loads(it["product"].variant_stock)
                if sel_opt:
                    key = list(sel_opt.keys())[0]
                    chosen_variant = sel_opt[key]
                    if chosen_variant in var_stock:
                        var_stock[chosen_variant] = max(0, var_stock[chosen_variant] - it["quantity"])
                        it["product"].variant_stock = json.dumps(var_stock)
            except Exception:
                pass
                
        db.add(it["product"])

    db.commit()
    db.refresh(order)
    return order
