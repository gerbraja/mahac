from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from backend.database.connection import get_db
from backend.utils.auth import get_current_user
from backend.database.models.user import User
from backend.database.models.order import Order
from backend.database.models.order_item import OrderItem
from backend.mlm.services.unilevel_service import calculate_unilevel_commissions
from backend.mlm.services.binary_millionaire_service import distribute_millionaire_commissions
from backend.database.models.binary_millionaire import BinaryMillionaireMember
from backend.services.exchange_rate_service import ExchangeRateService
from backend.services.wallet_ledger_service import WalletLedgerService
from backend.utils.concurrency import verify_transaction_pin
from backend.utils.money import ZERO, to_decimal
import uuid
from typing import List, Optional
from pydantic import BaseModel

router = APIRouter(prefix="/api/upgrade", tags=["Upgrade"])

# Configuration for Packages
PACKAGES = {
    1: {"name": "Franquicia Digital 1", "price_cop": 257000, "pv": 1, "has_products": False},
    2: {"name": "Franquicia Digital 2", "price_cop": 490160, "pv": 3, "has_products": True},
    3: {"name": "Franquicia Digital 3", "price_cop": 499700, "pv": 3, "has_products": True}
}

class UpgradeOption(BaseModel):
    target_level: int
    name: str
    current_level: int
    cost_cop: float
    pv_difference: int

class UpgradePurchase(BaseModel):
    target_level: int
    payment_method: str = "wallet"  # 'wallet' or 'external'
    pin: Optional[str] = None

@router.get("/options", response_model=List[UpgradeOption])
def get_upgrade_options(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Get available upgrade options for the current user.
    """
    current_level = current_user.package_level or 1
    
    # If user is somehow at level 0 (pre-affiliate) but active, treat as 1
    if current_user.status == 'active' and current_level == 0:
        current_level = 1
        
    options = []
    
    current_pkg = PACKAGES.get(current_level)
    if not current_pkg:
        # Fallback or error? Let's assume level 1 if unknown
        current_pkg = PACKAGES[1]
    
    # Check higher levels
    for level, pkg in PACKAGES.items():
        if level > current_level:
            cost = pkg["price_cop"] - current_pkg["price_cop"]
            pv_diff = pkg["pv"] - current_pkg["pv"]
            
            # Ensure cost is non-negative
            if cost < 0: cost = 0
            if pv_diff < 0: pv_diff = 0
            
            options.append(UpgradeOption(
                target_level=level,
                name=pkg["name"],
                current_level=current_level,
                cost_cop=cost,
                pv_difference=pv_diff
            ))
            
    return options

@router.post("/purchase")
def purchase_upgrade(
    data: UpgradePurchase,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Purchase a package upgrade.
    """
    if data.payment_method not in ("wallet", "external"):
        raise HTTPException(status_code=400, detail="Método de pago inválido. Usa 'wallet' o 'external'.")

    current_user = db.query(User).filter(User.id == current_user.id).with_for_update().first()
    if not current_user:
        raise HTTPException(status_code=404, detail="User not found")

    current_level = current_user.package_level or 1
    if current_user.status == 'active' and current_level == 0:
        current_level = 1
        
    target_pkg = PACKAGES.get(data.target_level)
    current_pkg = PACKAGES.get(current_level)
    
    if not target_pkg:
        raise HTTPException(status_code=400, detail="Invalid target level")
        
    if data.target_level <= current_level:
        raise HTTPException(status_code=400, detail="Cannot upgrade to same or lower level")
        
    cost_cop = target_pkg["price_cop"] - current_pkg["price_cop"]
    pv_diff = target_pkg["pv"] - current_pkg["pv"]
    exchange_rate = ExchangeRateService.get_internal_rate(db)
    
    # 1. Handle External Payment (Create reserved order WITHOUT upgrading or paying commissions yet)
    if data.payment_method == "external":
        from backend.database.models.product import Product
        new_order = Order(
            user_id=current_user.id,
            total_usd=round(cost_cop / exchange_rate, 2),
            total_cop=cost_cop,
            total_pv=pv_diff,
            status="reservado",
            payment_method="external",
            shipping_type="delivery" if target_pkg["has_products"] else "activation",
            shipping_address=current_user.address or "Address pending"
        )
        db.add(new_order)
        db.flush()

        upgrade_prod = db.query(Product).filter(
            Product.is_upgrade == True,
            Product.package_level == data.target_level,
            Product.active == True,
        ).first()
        if upgrade_prod:
            db.add(OrderItem(
                order_id=new_order.id,
                product_id=upgrade_prod.id,
                product_name=f"Upgrade: {current_pkg['name']} -> {target_pkg['name']}",
                quantity=1,
                subtotal_usd=round(cost_cop / exchange_rate, 2),
                subtotal_cop=cost_cop,
                subtotal_pv=pv_diff,
            ))

        db.commit()
        return {
            "message": "Orden de avance creada en estado reservado. Completa el pago para activar tu nuevo nivel.",
            "order_id": new_order.id,
            "status": "reservado",
            "cost_cop": cost_cop,
        }

    # 2. Handle Wallet Payment
    verify_transaction_pin(db, current_user, data.pin, action_label="el avance de paquete con billetera")
    cost_usd_dec = to_decimal(cost_cop / exchange_rate)
    if to_decimal(current_user.available_balance or 0) < cost_usd_dec:
        raise HTTPException(status_code=400, detail="Insufficient wallet balance")
    if cost_usd_dec > ZERO:
        WalletLedgerService.record_movement(
            db,
            user=current_user,
            account_code="user_available",
            delta=-cost_usd_dec,
            event_type="upgrade_wallet_payment",
            counterparty_account="system_treasury",
            reference_type="upgrade",
            reference_id=f"{current_user.id}:{data.target_level}",
            idempotency_key=f"upgrade_wallet:{current_user.id}:{data.target_level}:{uuid.uuid4().hex}",
            description=f"Avance a {target_pkg['name']}",
            actor_user_id=current_user.id,
        )

    # 3. Create Order for Products
    if target_pkg["has_products"]:
        from backend.database.models.product import Product
        new_order = Order(
            user_id=current_user.id,
            total_usd=round(cost_cop / exchange_rate, 2),
            total_cop=cost_cop,
            total_pv=pv_diff,
            status="pendiente_envio",
            payment_method="wallet",
            shipping_address=current_user.address or "Address pending"
        )
        db.add(new_order)
        db.flush()
        
        upgrade_prod = db.query(Product).filter(
            Product.is_upgrade == True,
            Product.package_level == data.target_level,
            Product.active == True,
        ).first()
        if upgrade_prod:
            db.add(OrderItem(
                order_id=new_order.id,
                product_id=upgrade_prod.id,
                product_name=f"Upgrade: {current_pkg['name']} -> {target_pkg['name']}",
                quantity=1,
                subtotal_usd=round(cost_cop / exchange_rate, 2),
                subtotal_cop=cost_cop,
                subtotal_pv=pv_diff,
            ))
        
    # 3. Use PV difference for commissions
    if pv_diff > 0:
        # Distribute Unilevel
        try:
            calculate_unilevel_commissions(db, current_user.id, pv_diff)
        except Exception as e:
            print(f"Error distributing upgrade unilevel: {e}")
            
        # Distribute Millionaire Commissions (Active Plan)
        try:
            # Find the user's Millionaire Member record
            millionaire_member = db.query(BinaryMillionaireMember).filter(
                BinaryMillionaireMember.user_id == current_user.id
            ).first()
            
            if millionaire_member:
                print(f"Distributing {pv_diff} PV to Millionaire Upline for User {current_user.id}")
                distribute_millionaire_commissions(db, millionaire_member, pv_diff)
            else:
                print(f"User {current_user.id} not found in Binary Millionaire during upgrade.")
                
        except Exception as e:
            print(f"Error distributing upgrade Millionaire commissions: {e}")

    # 4. Update User Level
    current_user.package_level = data.target_level
    
    # Asignación al Club de Fundadores si es nivel >= 2 y no lo era
    if data.target_level >= 2 and not current_user.is_founder:
        from sqlalchemy import func
        founders_count = db.query(func.count(User.id)).filter(User.is_founder == True).scalar() or 0
        if founders_count < 770:
            current_user.is_founder = True
            
    db.commit()
    
    return {
        "message": "Upgrade successful",
        "new_level": data.target_level,
        "cost_paid": cost_cop,
        "pv_generated": pv_diff
    }
