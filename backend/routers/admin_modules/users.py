from typing import Optional
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session
from sqlalchemy import func
from pydantic import BaseModel
from backend.database.connection import get_db
from backend.utils.auth import verify_country_admin_scope
from backend.utils.pagination import (
    apply_pagination_headers,
    build_paginated_payload,
    resolve_pagination,
)
from backend.database.models.user import User
from backend.database.models.order import Order
from backend.database.models.order_item import OrderItem
from backend.database.models.product import Product
from backend.database.models.supplier import Supplier
from backend.database.models.payment_transaction import PaymentTransaction
from backend.routers.admin_modules.deps import get_current_admin_user, get_superadmin_user
from backend.utils.timezone import utc_now

router = APIRouter()


@router.get("/dashboard-stats")
def get_dashboard_stats(
    country: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Returns all KPIs needed for the Admin Dashboard in a single DB call,
    properly filtered by country.

    - total_users        : all users in the country (or all countries)
    - active_users       : users with status='active'
    - total_products     : products whose available_countries includes the country
    - pending_payments   : payment transactions with status='pending'
    - pending_shipments  : orders with status in (en_preparacion, pendiente_envio)
    - recent_orders      : last 5 pending orders (id, user_id, status, created_at, items_count)
    """

    # country_admin: always lock to their country
    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if not country or country not in admin_countries:
            country = admin_countries[0] if admin_countries else None

    apply_country = country and country != 'Todos'

    # ── 1. Users ─────────────────────────────────────────────────────────
    users_q = db.query(User)
    if apply_country:
        users_q = users_q.filter(User.country.ilike(f"%{country}%"))

    total_users  = users_q.count()
    active_users = users_q.filter(User.status == 'active').count()

    # ── 2. Products ──────────────────────────────────────────────────────
    from backend.database.models.product import Product
    products_q = db.query(Product).filter(Product.active == True)
    if apply_country:
        products_q = products_q.filter(
            Product.available_countries.ilike(f'%"{country}"%')
        )
    total_products = products_q.count()

    # ── 3. Pending Payments ──────────────────────────────────────────────
    from backend.database.models.order import Order as OrderModel
    payments_q = (
        db.query(PaymentTransaction)
        .join(OrderModel, PaymentTransaction.order_id == OrderModel.id)
        .filter(PaymentTransaction.status == "pending")
    )
    if apply_country:
        payments_q = payments_q.join(User, OrderModel.user_id == User.id).filter(
            User.country.ilike(f"%{country}%")
        )
    pending_payments = payments_q.count()

    # ── 4. Pending Shipments ─────────────────────────────────────────────
    shipment_statuses = ['en_preparacion', 'pendiente_envio']
    orders_q = db.query(OrderModel).filter(OrderModel.status.in_(shipment_statuses))
    if apply_country:
        orders_q = orders_q.join(User, OrderModel.user_id == User.id).filter(
            User.country.ilike(f"%{country}%")
        )
    pending_shipments = orders_q.count()

    # ── 5. Recent Pending Orders (for the action table) ──────────────────
    recent_q = (
        db.query(OrderModel)
        .filter(OrderModel.status.in_(shipment_statuses))
        .order_by(OrderModel.payment_confirmed_at.desc().nullslast())
    )
    if apply_country:
        # Already filtered above — re-apply on the fresh query
        recent_q = recent_q.join(User, OrderModel.user_id == User.id).filter(
            User.country.ilike(f"%{country}%")
        )
    recent_orders_raw = recent_q.limit(10).all()

    recent_orders = []
    for o in recent_orders_raw:
        customer = "—"
        if o.user:
            customer = (o.user.name or "").strip() or o.user.email or "—"
        elif o.guest_info:
            import json as _json
            try:
                g = _json.loads(o.guest_info)
                customer = g.get('name', 'Invitado')
            except Exception:
                pass

        recent_orders.append({
            "id": o.id,
            "user_id": o.user_id,
            "customer_name": customer,
            "status": o.status,
            "total_pv": o.total_pv,
            "items_count": len(o.items),
            "created_at": o.created_at,
            "payment_confirmed_at": o.payment_confirmed_at,
        })

    return {
        "total_users":       total_users,
        "active_users":      active_users,
        "total_products":    total_products,
        "pending_payments":  pending_payments,
        "pending_shipments": pending_shipments,
        "recent_orders":     recent_orders,
        # Meta
        "filtered_by": country if apply_country else "Todos",
    }


@router.get("/supplier-orders")
def get_supplier_orders(
    country: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Get all product orders that haven't been sent to the manufacturer/supplier yet.
    Groups by supplier and aggregates quantities.
    Always returns all suppliers even if they have 0 pending items.
    """
    print("[SUPPLIER_ORDERS] Endpoint called by user:", current_user.email, flush=True)
    
    # 1. Fetch all suppliers to ensure they are always displayed
    all_suppliers = db.query(Supplier).order_by(Supplier.name).all()
    
    suppliers_data = {}
    for sup in all_suppliers:
        suppliers_data[sup.id] = {
            "supplier_id": sup.id,
            "supplier_name": sup.name,
            "items": {}
        }
        
    # Agregamos la entrada para "Sin Proveedor Asignado"
    suppliers_data[0] = {
        "supplier_id": 0,
        "supplier_name": "Sin Proveedor Asignado",
        "items": {}
    }

    try:
        if getattr(current_user, 'admin_role', '') == 'country_admin':
            admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
            if not country or country not in admin_countries:
                country = admin_countries[0] if admin_countries else None

        # Find all paid orders
        query = db.query(Order).filter(Order.status.in_(["pagado", "paid", "shipped", "delivered", "en_preparacion"]))
        
        # Filtro Global por País
        if country and country != 'Todos':
            query = query.join(User, Order.user_id == User.id).filter(User.country.ilike(f"%{country}%"))
            
        paid_orders = query.all()
        paid_order_ids = [o.id for o in paid_orders]
        
        print(f"[SUPPLIER_ORDERS] Found {len(paid_order_ids)} paid orders", flush=True)
        
        pending_items = []
        if paid_order_ids:
            # Get all items for these orders that are NOT yet ordered from supplier
            print("[SUPPLIER_ORDERS] Querying pending order items...", flush=True)
            from sqlalchemy.orm import joinedload
            pending_items = (
                db.query(OrderItem)
                .options(joinedload(OrderItem.product).joinedload(Product.supplier))
                .filter(
                    OrderItem.order_id.in_(paid_order_ids),
                    OrderItem.is_ordered_from_supplier == False
                )
                .all()
            )
            print(f"[SUPPLIER_ORDERS] Found {len(pending_items)} pending order items", flush=True)
            
        # Aggregate by supplier and then by product
        for item in pending_items:
            product = item.product
            supplier = product.supplier if product else None
            
            sup_id = supplier.id if supplier else 0
            
            # Ensure supplier exists in dictionary (in case a product has a deleted supplier)
            if sup_id not in suppliers_data:
                suppliers_data[sup_id] = {
                    "supplier_id": sup_id,
                    "supplier_name": supplier.name if supplier else "Sin Proveedor Asignado",
                    "items": {}
                }
                
            prod_id = product.id
            options_key = item.selected_options or ""
            group_key = f"{prod_id}_{options_key}"
            
            if group_key not in suppliers_data[sup_id]["items"]:
                suppliers_data[sup_id]["items"][group_key] = {
                    "product_id": product.id,
                    "product_name": product.name,
                    "selected_options": item.selected_options,
                    "sku": product.sku,
                    "image_url": product.image_url,
                    "total_quantity": 0,
                    "order_item_ids": [] # Keep track to archive them later
                }
                
            suppliers_data[sup_id]["items"][group_key]["total_quantity"] += item.quantity
            suppliers_data[sup_id]["items"][group_key]["order_item_ids"].append(item.id)
            
    except Exception as e:
        print(f"[SUPPLIER_ORDERS] ERROR: {e}", flush=True)
        raise e
        
    # Convert to array for frontend
    result = []
    for sup_id, s_data in suppliers_data.items():
        products_list = list(s_data["items"].values())
        # Always include the supplier, even if products_list is empty
        # Omit "Sin Proveedor Asignado" ONLY IF it's empty
        if sup_id == 0 and not products_list:
            continue
            
        result.append({
            "supplier_id": s_data["supplier_id"],
            "supplier_name": s_data["supplier_name"],
            "products": products_list
        })
            
    return result


class ArchiveSupplierOrdersRequest(BaseModel):
    order_item_ids: list[int]


@router.post("/supplier-orders/archive")
def archive_supplier_orders(
    data: ArchiveSupplierOrdersRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Mark specific order items as ordered from the manufacturer (archived from this view).
    """
    if not data.order_item_ids:
        return {"message": "No items provided"}
        
    db.query(OrderItem).filter(
        OrderItem.id.in_(data.order_item_ids)
    ).update(
        {"is_ordered_from_supplier": True},
        synchronize_session=False
    )
    db.commit()
    
    return {"message": f"{len(data.order_item_ids)} items marked as ordered from supplier"}


@router.post("/users/{user_id}/impersonate")
def impersonate_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_superadmin_user)
):
    """
    Admin: Generate a login token for a specific user to impersonate them.
    """
    print(f"[IMPERSONATE] Request received for user_id: {user_id}", flush=True)
    print(f"[IMPERSONATE] Current admin user: {current_user.username}", flush=True)
    
    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        print(f"[IMPERSONATE] ERROR: User {user_id} not found", flush=True)
        raise HTTPException(status_code=404, detail="User not found")
    
    print(f"[IMPERSONATE] Target user found: {target_user.username}", flush=True)
    
    from backend.utils.auth import SECRET_KEY, ALGORITHM
    from jose import jwt
    
    # Generate short-lived impersonation access token bound to target token_version
    token = jwt.encode({
        "user_id": target_user.id,
        "is_admin": target_user.is_admin,
        "impersonated_by": current_user.id,
        "tv": int(getattr(target_user, "token_version", 1) or 1),
        "type": "access",
        "exp": utc_now() + timedelta(minutes=30),
    }, SECRET_KEY, algorithm=ALGORITHM)
    
    print(f"[IMPERSONATE] Token generated successfully", flush=True)
    
    return {
        "access_token": token, 
        "token_type": "bearer",
        "message": f"Impersonating user {target_user.username}"
    }


class UserUpdateData(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    document_id: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    province: Optional[str] = None
    postal_code: Optional[str] = None
    status: Optional[str] = None
    package_level: Optional[int] = None
    admin_role: Optional[str] = None
    admin_country: Optional[str] = None
    
    # Facturación Electrónica DIAN
    document_type: Optional[str] = None
    company_name: Optional[str] = None
    tax_regime: Optional[str] = None
    
    # Comercios Aliados
    commission_margin: Optional[float] = None
    merchant_tax_pct: Optional[float] = None
    merchant_withholding_pct: Optional[float] = None


@router.get("/users")
def get_users(
    response: Response,
    search: Optional[str] = None,
    country: Optional[str] = None,
    role: Optional[str] = None,
    status: Optional[str] = None,
    limit: Optional[int] = Query(default=None, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    paginated: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    List users with server-side search, filtering, and pagination.
    """
    eff_limit, eff_offset = resolve_pagination(limit, offset, paginated)
    query = db.query(User)

    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if not admin_countries:
            apply_pagination_headers(
                response,
                total=0,
                limit=eff_limit,
                offset=eff_offset,
                count_returned=0,
            )
            if paginated:
                return build_paginated_payload([], total=0, limit=eff_limit, offset=eff_offset)
            return []
        if not country or country not in admin_countries:
            country = admin_countries[0]

    if role:
        query = query.filter(User.admin_role == role)

    if status and status != 'all':
        query = query.filter(User.status == status)

    if search and search.strip():
        search_pattern = f"%{search.strip()}%"
        query = query.filter(
            (User.name.ilike(search_pattern)) |
            (User.email.ilike(search_pattern)) |
            (User.username.ilike(search_pattern)) |
            (User.document_id.ilike(search_pattern))
        )

    if country and country != 'Todos':
        query = query.filter(User.country.ilike(f"%{country}%"))

    total = query.with_entities(func.count(User.id)).scalar() or 0
    data_query = query.order_by(User.created_at.desc(), User.id.desc())
    if eff_offset > 0:
        data_query = data_query.offset(eff_offset)
    if eff_limit is not None:
        data_query = data_query.limit(eff_limit)

    users = data_query.all()

    items = [{
        "id": u.id,
        "name": u.name,
        "email": u.email,
        "username": u.username,
        "status": u.status,
        "document_id": u.document_id,
        "phone": u.phone,
        "address": u.address,
        "city": u.city,
        "province": u.province,
        "postal_code": u.postal_code,
        "country": u.country,
        "created_at": u.created_at,
        "is_admin": u.is_admin,
        "is_kyc_verified": u.is_kyc_verified,
        "package_level": u.package_level,
        "admin_role": getattr(u, 'admin_role', None),
        "commission_margin": getattr(u, 'commission_margin', 20.0),
        "merchant_tax_pct": getattr(u, 'merchant_tax_pct', 0.0),
        "merchant_withholding_pct": getattr(u, 'merchant_withholding_pct', 0.0)
    } for u in users]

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


@router.put("/users/{user_id}")
def update_user(
    user_id: int, 
    data: UserUpdateData, 
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Update user information (for admin corrections).
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if user.country not in admin_countries:
            raise HTTPException(status_code=403, detail="No tienes permiso para editar usuarios de otros países")
    
    # Check if a structural/role field is being changed
    role_fields_present = (data.status is not None) or (data.package_level is not None)
    if role_fields_present and getattr(current_user, 'admin_role', '') != 'superadmin':
        raise HTTPException(status_code=403, detail="Solo los Super Admins pueden modificar el status o nivel de paquete.")
    
    # Update only provided fields
    if data.name is not None:
        user.name = data.name
    if data.email is not None:
        # Check if email is already taken by another user
        existing = db.query(User).filter(User.email == data.email, User.id != user_id).first()
        if existing:
            raise HTTPException(status_code=400, detail="Email already in use")
        user.email = data.email
    if data.document_id is not None:
        user.document_id = data.document_id
    if data.phone is not None:
        user.phone = data.phone
    if data.address is not None:
        user.address = data.address
    if data.city is not None:
        user.city = data.city
    if data.province is not None:
        user.province = data.province
    if data.postal_code is not None:
        user.postal_code = data.postal_code
    if data.status is not None:
        user.status = data.status
    if data.package_level is not None:
        user.package_level = data.package_level
        
    # Facturación Electrónica DIAN
    if data.document_type is not None:
        user.document_type = data.document_type
    if data.company_name is not None:
        user.company_name = data.company_name
    if data.tax_regime is not None:
        user.tax_regime = data.tax_regime
        
    if data.commission_margin is not None:
        user.commission_margin = data.commission_margin
    if data.merchant_tax_pct is not None:
        user.merchant_tax_pct = data.merchant_tax_pct
    if data.merchant_withholding_pct is not None:
        user.merchant_withholding_pct = data.merchant_withholding_pct
        
    # Admin role fields — only super admins can modify these
    if data.admin_role is not None:
        if getattr(current_user, 'admin_role', '') != 'superadmin':
            raise HTTPException(status_code=403, detail="Solo los Super Admins pueden cambiar roles de administrador.")
        allowed_roles = ['user', 'superadmin', 'country_admin']
        if data.admin_role not in allowed_roles:
            raise HTTPException(status_code=400, detail=f"admin_role inválido. Debe ser uno de: {allowed_roles}")
        user.admin_role = data.admin_role
        # If demoted to plain user, clear is_admin flag
        if data.admin_role == 'user':
            user.is_admin = False
        else:
            user.is_admin = True
    if data.admin_country is not None:
        if getattr(current_user, 'admin_role', '') != 'superadmin':
            raise HTTPException(status_code=403, detail="Solo los Super Admins pueden asignar el país de administración.")
        user.admin_country = data.admin_country if data.admin_country else None

    db.commit()
    db.refresh(user)
    
    return {
        "message": "User updated successfully",
        "user": {
            "id": user.id,
            "name": user.name,
            "email": user.email,
            "document_id": user.document_id
        }
    }


@router.delete("/users/{user_id}")
def delete_user(
    user_id: int, 
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Delete a user (for admin cleanup of test accounts).
    PROTECTED: Cannot delete users with 'active' status.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # PROTECTION: Do not allow deletion of active users
    if user.status == 'active':
        raise HTTPException(
            status_code=403, 
            detail="No se puede eliminar un usuario activo. Los usuarios activos están protegidos contra eliminación."
        )
    
    # PROTECTION: Do not allow deletion of admin users
    if user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="No se puede eliminar un usuario administrador."
        )
    
    # Only allow deletion of pre-affiliate or inactive users
    if user.status not in ['pre-affiliate', 'inactive']:
        raise HTTPException(
            status_code=403,
            detail=f"No se puede eliminar usuarios con status '{user.status}'. Solo se pueden eliminar usuarios pre-afiliados o inactivos."
        )
    
    # Delete user
    db.delete(user)
    db.commit()
    
    return {"message": "User deleted successfully", "user_id": user_id}


@router.get("/users/stats/countries")
def get_users_by_country(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_superadmin_user)
):
    """
    Get total users count grouped by country.
    Useful for determining when to open physical offices (threshold: 500 users).
    """
    try:
        results = db.query(
            User.country, 
            func.count(User.id).label('count')
        ).filter(
            User.country.isnot(None),
            User.country != ''
        ).group_by(User.country).order_by(func.count(User.id).desc()).all()
        
        stats = []
        for country, count in results:
            stats.append({
                "country": country,
                "count": count,
                "percentage": 0, # Calculated in frontend if needed
                "status": "Ready for Legalization" if count >= 500 else "Growing"
            })
            
        return stats
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/users/{user_id}/reset-password")
def reset_user_password(
    user_id: int,
    data: dict, # Expects {"new_password": "..."}
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Admin: Reset a user's password manually.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if getattr(user, "is_admin", False) and getattr(current_user, "admin_role", "") != "superadmin":
        raise HTTPException(status_code=403, detail="Solo un superadmin puede restablecer la contraseña de un administrador.")
    verify_country_admin_scope(current_user, user.country)
    new_password = data.get("new_password")
    if not isinstance(new_password, str) or len(new_password) < 6 or len(new_password) > 72:
        raise HTTPException(status_code=400, detail="Password must be between 6 and 72 characters")
        
    try:
        from backend.routers.auth import pwd_context
        # Use simple bcrypt context directly to ensure compatibility
        # Uses shared pwd_context from auth
        # Truncate password to 72 bytes for bcrypt compatibility (same as registration/login)
        password_to_hash = new_password[:72]
        hashed_password = pwd_context.hash(new_password)
        
        from backend.services.session_service import revoke_all_user_sessions
        user.password = hashed_password
        revoke_all_user_sessions(db, user)
        db.commit()
        
        return {"message": f"Password for user {user.username} has been reset successfully."}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error resetting password: {str(e)}")


@router.put("/users/{user_id}/reset-transaction-pin")
def reset_user_transaction_pin(
    user_id: int,
    data: dict, # Expects {"new_pin": "123456"}
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Admin: Reset a user's transaction PIN manually.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    if getattr(user, "is_admin", False) and getattr(current_user, "admin_role", "") != "superadmin":
        raise HTTPException(status_code=403, detail="Solo un superadmin puede restablecer el PIN de un administrador.")
    verify_country_admin_scope(current_user, user.country)
    new_pin = data.get("new_pin")
    if not new_pin:
        raise HTTPException(status_code=400, detail="new_pin is required")
    
    # Validate PIN format (6 digits)
    if not new_pin.isdigit() or len(new_pin) != 6:
        raise HTTPException(status_code=400, detail="Transaction PIN must be exactly 6 digits")
        
    try:
        from backend.routers.auth import pwd_context
        # Uses shared pwd_context from auth
        hashed_pin = pwd_context.hash(new_pin)
        
        user.transaction_pin = hashed_pin
        db.commit()
        
        return {"message": f"Transaction PIN for user {user.username} has been reset successfully.", "new_pin": new_pin}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error resetting transaction PIN: {str(e)}")


@router.put("/users/{user_id}/kyc")
def toggle_user_kyc(
    user_id: int,
    data: dict, # {"is_verified": true}
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Toggle KYC verification status for a user.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    new_status = data.get("is_verified")
    if new_status is None:
         raise HTTPException(status_code=400, detail="is_verified field required")
         
    user.is_kyc_verified = bool(new_status)
    db.commit()
    
    return {
        "message": f"User KYC status updated to {user.is_kyc_verified}",
        "user_id": user.id,
        "is_verified": user.is_kyc_verified
    }
