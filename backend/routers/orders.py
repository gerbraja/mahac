from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query, Response
from sqlalchemy.orm import Session, selectinload, joinedload
from sqlalchemy import text, func, or_
from typing import List, Optional
from datetime import datetime, timedelta
from backend.database.connection import get_db
from backend.schemas.order import OrderCreate, OrderOut, OrderStatusUpdate
from backend.services.order_service import create_order
from backend.utils.auth import get_current_user, get_current_user_optional, require_superadmin, verify_country_admin_scope
from backend.utils.pagination import (
    apply_pagination_headers,
    build_paginated_payload,
    resolve_pagination,
)
from backend.database.models.order import Order
from backend.database.models.order_item import OrderItem
from backend.database.models.payment_transaction import PaymentTransaction
from backend.database.models.user import User
from backend.services.cloud_tasks_service import (
    enqueue_email_task,
    enqueue_siigo_invoice_task,
    is_cloud_tasks_enabled,
)
from backend.utils.email_service import send_order_invoice_email

router = APIRouter(prefix="/api/orders", tags=["Orders"])


@router.get("/ping-delete")
def ping_delete():
    return {"message": "pong-delete - CODE IS UPDATED"}

consecutive_checkout_errors = 0


def _serialize_order(o: Order) -> dict:
    """Serialize Order ORM instance without Pydantic v1/v2 `from_orm` version differences."""
    user_summary = None
    if o.user is not None:
        user_summary = {
            "id": o.user.id,
            "name": o.user.name,
            "email": o.user.email,
            "phone": o.user.phone,
            "address": o.user.address,
            "city": o.user.city,
            "department": getattr(o.user, "department", None),
            "province": o.user.province,
            "document_id": o.user.document_id,
        }

    return {
        "id": o.id,
        "user_id": o.user_id,
        "user": user_summary,
        "guest_info": o.guest_info,
        "total_usd": float(o.total_usd or 0),
        "total_cop": float(o.total_cop or 0),
        "total_pv": float(o.total_pv or 0),
        "shipping_address": o.shipping_address,
        "status": o.status,
        "payment_method": o.payment_method,
        "shipping_type": o.shipping_type,
        "tracking_number": o.tracking_number,
        "siigo_invoice_pdf_url": o.siigo_invoice_pdf_url,
        "shipping_label_pdf_url": o.shipping_label_pdf_url,
        "created_at": o.created_at,
        "payment_confirmed_at": o.payment_confirmed_at,
        "shipped_at": o.shipped_at,
        "completed_at": o.completed_at,
        "items": [
            {
                "id": item.id,
                "product_id": item.product_id,
                "product_name": item.product_name,
                "quantity": item.quantity,
                "subtotal_usd": float(item.subtotal_usd or 0),
                "subtotal_cop": float(item.subtotal_cop or 0),
                "subtotal_pv": float(item.subtotal_pv or 0),
                "selected_options": item.selected_options,
            }
            for item in (o.items or [])
        ],
    }

@router.post("/", response_model=OrderOut)
def create_order_endpoint(payload: OrderCreate, db: Session = Depends(get_db), current_user=Depends(get_current_user_optional)):
    global consecutive_checkout_errors
    # Guard against Ghost Orders:
    # If frontend sends a token (implying user) but backend can't resolve it (current_user is None),
    # AND no guest_info is provided, we must reject to prevent an orphan order.
    if not current_user and not payload.guest_info:
        raise HTTPException(status_code=401, detail="Sesión inválida o expirada. Por favor inicia sesión nuevamente.")
        
    try:
        order = create_order(db, payload, current_user)
        
        # FIX: Create pending PaymentTransaction for Manual/Bank Transfer orders
        # This ensures they appear in the Admin Panel "Pending Payments" section
        manual_methods = ["Consignación Bancaria", "Transferencia Bancaria", "Bank Transfer", "Manual", "Consignacion", "bank", "binance", "other", "breb", "pickup"]
        if payload.payment_method in manual_methods:
            try:
                # Check if one already exists (unlikely for new order, but safe)
                existing_tx = db.query(PaymentTransaction).filter(PaymentTransaction.order_id == order.id).first()
                if not existing_tx:
                    new_tx = PaymentTransaction(
                        order_id=order.id,
                        provider="manual", # internal provider name for these
                        amount=order.total_usd,
                        currency="USD",
                        status="pending",
                        metadata_json={"method": payload.payment_method, "user_note": "Created automatically by system"}
                    )
                    db.add(new_tx)
                    db.commit()
            except Exception as tx_err:
                print(f"Warning: Could not create PaymentTransaction: {tx_err}")
                db.rollback() # Rollback the TX attempt, but order is already committed in create_order

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        consecutive_checkout_errors += 1
        if consecutive_checkout_errors >= 10:
            from backend.utils.email_service import send_admin_alert_email
            import traceback
            error_trace = traceback.format_exc()
            try:
                send_admin_alert_email(
                    "⚠️ Alerta Crítica: Fallos en el Checkout", 
                    f"El sistema ha registrado 10 intentos de compra fallidos consecutivos.<br><br><b>Último error reportado:</b><br>{str(e)}<br><br><pre>{error_trace}</pre>"
                )
            except:
                pass
            consecutive_checkout_errors = 0
            
        raise HTTPException(status_code=500, detail="Error interno al crear orden")
    
    consecutive_checkout_errors = 0
    return order


@router.get("/my")
def my_orders(
    response: Response,
    status: Optional[str] = None,
    limit: Optional[int] = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    paginated: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    eff_limit, eff_offset = resolve_pagination(limit, offset, paginated)
    base_query = db.query(Order).filter(Order.user_id == current_user.id)
    if status and status != "all":
        base_query = base_query.filter(Order.status == status)

    total = base_query.with_entities(func.count(Order.id)).scalar() or 0
    data_query = (
        base_query.options(selectinload(Order.items), joinedload(Order.user))
        .order_by(Order.created_at.desc(), Order.id.desc())
    )
    if eff_offset > 0:
        data_query = data_query.offset(eff_offset)
    if eff_limit is not None:
        data_query = data_query.limit(eff_limit)

    orders = data_query.all()
    items = [_serialize_order(o) for o in orders]
    apply_pagination_headers(
        response,
        total=total,
        limit=eff_limit,
        offset=eff_offset,
        count_returned=len(items),
    )
    if paginated:
        return build_paginated_payload(
            items,
            total=total,
            limit=eff_limit,
            offset=eff_offset,
        )
    return items


@router.get("/")
def list_orders(
    response: Response,
    country: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    limit: Optional[int] = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    paginated: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Lista todas las órdenes (para el admin) con filtros, búsqueda y paginación en servidor."""
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Solo administradores pueden listar todos los pedidos")

    eff_limit, eff_offset = resolve_pagination(limit, offset, paginated)

    # Enforce Country Admin constraints (supports comma-separated admin_country)
    if current_user and getattr(current_user, "admin_role", None) == "country_admin":
        admin_countries = [
            c.strip() for c in (getattr(current_user, "admin_country", None) or "").split(",") if c.strip()
        ]
        if not admin_countries:
            apply_pagination_headers(
                response,
                total=0,
                limit=eff_limit,
                offset=eff_offset,
                count_returned=0,
            )
            if paginated:
                return build_paginated_payload(
                    [],
                    total=0,
                    limit=eff_limit,
                    offset=eff_offset,
                    extra={"status_counts": {"all": 0}},
                )
            return []
        if not country or country not in admin_countries:
            country = admin_countries[0]

    base_query = db.query(Order)

    if country and country != "Todos":
        base_query = base_query.join(User, Order.user_id == User.id).filter(User.country == country)

    if search and search.strip():
        s = search.strip()
        pattern = f"%{s}%"
        id_candidate = s.lstrip("#")
        search_filters = [
            Order.tracking_number.ilike(pattern),
            Order.guest_info.ilike(pattern),
            Order.items.any(OrderItem.product_name.ilike(pattern)),
            Order.user.has(
                (User.name.ilike(pattern))
                | (User.email.ilike(pattern))
                | (User.username.ilike(pattern))
                | (User.document_id.ilike(pattern))
            ),
        ]
        if id_candidate.isdigit():
            search_filters.append(Order.id == int(id_candidate))
        base_query = base_query.filter(or_(*search_filters))

    status_counts = None
    if paginated:
        sc_rows = (
            base_query.with_entities(Order.status, func.count(Order.id))
            .group_by(Order.status)
            .all()
        )
        status_counts = {st or "reservado": int(cnt) for st, cnt in sc_rows}
        status_counts["all"] = sum(status_counts.values())

    filtered_query = base_query
    if status and status != "all":
        filtered_query = filtered_query.filter(Order.status == status)

    total = filtered_query.with_entities(func.count(Order.id)).scalar() or 0
    data_query = (
        filtered_query.options(selectinload(Order.items), joinedload(Order.user))
        .order_by(Order.created_at.desc(), Order.id.desc())
    )
    if eff_offset > 0:
        data_query = data_query.offset(eff_offset)
    if eff_limit is not None:
        data_query = data_query.limit(eff_limit)

    orders = data_query.all()
    items = [_serialize_order(o) for o in orders]

    apply_pagination_headers(
        response,
        total=total,
        limit=eff_limit,
        offset=eff_offset,
        count_returned=len(items),
    )
    if paginated:
        return build_paginated_payload(
            items,
            total=total,
            limit=eff_limit,
            offset=eff_offset,
            extra={"status_counts": status_counts},
        )
    return items


@router.get("/{order_id}", response_model=OrderOut)
def get_order(order_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    order = db.query(Order).options(selectinload(Order.items)).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.user_id != current_user.id and not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Not authorized")
    return order


@router.delete("/{order_id}")
def delete_order(order_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    
    # Allow user who owns order OR admin
    if order.user_id != current_user.id and not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="No autorizado")
        
    is_admin = bool(getattr(current_user, "is_admin", False))
    if not is_admin and order.status != "reservado":
        raise HTTPException(status_code=400, detail="Solo se pueden eliminar pedidos en estado Reservado")

    # Restore stock
    from backend.database.models.product import Product
    for item in order.items:
        product = db.query(Product).filter(Product.id == item.product_id).first()
        if product:
            product.stock += item.quantity
            
    # Cascade delete reviews, items and payment transactions
    from backend.database.models.product_review import ProductReview
    item_ids = [item.id for item in order.items]
    if item_ids:
        db.query(ProductReview).filter(ProductReview.order_item_id.in_(item_ids)).delete(synchronize_session=False)
    db.query(OrderItem).filter(OrderItem.order_id == order.id).delete()
    db.query(PaymentTransaction).filter(PaymentTransaction.order_id == order.id).delete()
    db.delete(order)

    db.commit()
    return {"success": True, "message": "Pedido eliminado correctamente"}


@router.put("/{order_id}/status")
async def update_order_status(
    order_id: int, 
    payload: OrderStatusUpdate, 
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    # Verificar que el usuario es admin
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Solo administradores pueden actualizar estados de pedidos")
    
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    
    # Validar estados permitidos
    valid_statuses = ["reservado", "pendiente_envio", "enviado", "completado"]
    if payload.status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Estado inválido. Debe ser uno de: {', '.join(valid_statuses)}")
    
    # Validar que el número de guía sea requerido para estado "enviado"
    if payload.status == "enviado" and not payload.tracking_number:
        raise HTTPException(status_code=400, detail="El número de guía es requerido para el estado 'enviado'")
    
    # Actualizar estado
    old_status = order.status
    was_confirmed = order.payment_confirmed_at is not None
    should_distribute_commissions = (
        payload.status in ["pendiente_envio", "enviado", "completado"]
        and old_status == "reservado"
        and not was_confirmed
    )
    order.status = payload.status
    
    # Actualizar número de guía si se proporciona
    if payload.tracking_number:
        order.tracking_number = payload.tracking_number
    
    # Actualizar timestamps según el estado (y sellar payment_confirmed_at para evitar doble pago posterior)
    now = datetime.utcnow()
    if payload.status in ["pendiente_envio", "enviado", "completado"] and not order.payment_confirmed_at:
        order.payment_confirmed_at = now
    if payload.status == "enviado" and not order.shipped_at:
        order.shipped_at = now
    elif payload.status == "completado" and not order.completed_at:
        order.completed_at = now
    
    db.add(order)
    db.commit()
    db.refresh(order)

    use_cloud_tasks = is_cloud_tasks_enabled()

    # Trigger Siigo Invoicing upon dispatch (enviado) or completion (completado)
    if payload.status in ["enviado", "completado"] and not order.siigo_invoice_id and order.user_id:
        dispatched_siigo = False
        if use_cloud_tasks:
            res_siigo = enqueue_siigo_invoice_task(db, order.id)
            dispatched_siigo = not res_siigo.get("fallback_required", False)
        if not dispatched_siigo:
            try:
                from backend.services.siigo_service import emit_invoice as emit_siigo_invoice
                user_record = db.query(User).filter(User.id == order.user_id).first()
                if user_record:
                    emit_siigo_invoice(order, user_record, db)
                    print(f"📄 Siigo Invoicing triggered on status '{payload.status}' for Order #{order.id}")
            except Exception as e_siigo:
                print(f"⚠️ Error triggering Siigo Invoice on status '{payload.status}': {e_siigo}")


    # EMAIL TRIGGER: Send Invoice/Shipping confirmation
    if payload.status == "completado" and order.user_id:
        user = db.query(User).filter(User.id == order.user_id).first()
        if user and user.email:
            # Prepare data for email
            order_data = {
                "id": order.id,
                "total_usd": order.total_usd,
                "shipping_address": order.shipping_address,
                "tracking_number": order.tracking_number,
                "items": [
                    {
                        "product_name": item.product_name,
                        "quantity": item.quantity,
                        "subtotal_usd": item.subtotal_usd
                    } for item in order.items
                ]
            }
            dispatched_email = False
            if use_cloud_tasks:
                res_email = enqueue_email_task(
                    db,
                    email_type="order_invoice",
                    payload={
                        "order_id": order.id,
                        "to_email": user.email,
                        "order_data": order_data,
                    },
                    task_key=f"email:order_invoice:order:{order.id}",
                )
                dispatched_email = not res_email.get("fallback_required", False)
            if not dispatched_email:
                send_order_invoice_email(order_data, user.email) # Sync fallback

    # TRIGGER: Distribute commissions (Centralized Logic, once per order)
    if should_distribute_commissions:
        try:
            is_activation = False
            total_pv = 0
            total_direct_bonus = 0
            
            # Re-read items to be safe
            for item in order.items:
                 # Ensure product is loaded
                 if item.product.is_activation:
                     is_activation = True
                 total_pv += (item.product.pv or 0) * item.quantity
                 total_direct_bonus += (item.product.direct_bonus_pv or 0) * item.quantity

            from backend.mlm.services.payment_service import process_post_payment_commissions
            process_post_payment_commissions(
                db, 
                order.user_id, 
                int(total_pv), 
                is_activation, 
                float(order.total_cop or 0.0),
                float(total_direct_bonus)
            )
            
        except Exception as e:
            print(f"Error distributing commissions for order {order.id}: {e}")
    
    return {"ok": True, "order_id": order.id, "status": order.status, "tracking_number": order.tracking_number}

@router.post("/{order_id}/confirm-payment")
def confirm_order_payment(
    order_id: int, 
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user)
):
    """
    Manually confirm payment for an order (Admin only).
    Triggers the same logic as automatic wallet payment:
    - Calculates Unilevel/Binary commissions
    - Activates user (if applicable)
    - Updates status to 'pendiente_envio' or 'completado'
    """
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=403, detail="Not authorized")

    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if getattr(current_user, "admin_role", "") == "country_admin":
        order_user = db.query(User).filter(User.id == order.user_id).first() if order.user_id else None
        verify_country_admin_scope(current_user, order_user.country if order_user else None)

    if order.payment_confirmed_at is not None:
        raise HTTPException(status_code=409, detail="Order payment already confirmed")
    
    from backend.mlm.services.payment_service import process_successful_payment
    try:
        processed = process_successful_payment(db, order_id)
        if not processed:
            raise HTTPException(status_code=409, detail="Order payment already confirmed")
        
        # Reload order to get new status
        db.refresh(order)
        return {"success": True, "new_status": order.status}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.delete("/cleanup/old")
def cleanup_old_orders(db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Bulk delete orders that are 'reservado' and older than 7 days (Superadmin only).
    Manually handles cleanup of related OrderItems and PaymentTransactions.
    """
    require_superadmin(current_user)

    # 7 days ago
    cutoff_date = datetime.utcnow() - timedelta(days=7)
    
    # 1. Find candidates
    orders_to_delete = db.query(Order).filter(
        Order.status == "reservado",
        Order.created_at < cutoff_date
    ).limit(100).all()
    
    if not orders_to_delete:
         return {"success": True, "deleted_count": 0, "message": "No old orders found"}

    count = 0
    from backend.database.models.product import Product
    
    try:
        for order in orders_to_delete:
            # A. Restore Stock
            for item in order.items:
                product = db.query(Product).filter(Product.id == item.product_id).first()
                if product:
                    product.stock += item.quantity
            
            # B. Delete Order Items manually (to avoid FK error if no cascade)
            db.query(OrderItem).filter(OrderItem.order_id == order.id).delete()
            
            # C. Delete Payment Transactions manually
            db.query(PaymentTransaction).filter(PaymentTransaction.order_id == order.id).delete()
            
            # D. Delete Order
            db.delete(order)

            count += 1
            
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"Error in bulk cleanup: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Error deleting orders: {str(e)}")
    
    return {"success": True, "deleted_count": count}
