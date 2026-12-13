from datetime import datetime
from sqlalchemy.orm import Session
from sqlalchemy import func
from backend.database.models.order import Order
from backend.database.models.order_item import OrderItem
from backend.database.models.payment_transaction import PaymentTransaction
from backend.database.models.product import Product
from backend.database.models.user import User
from backend.database.models.unilevel import UnilevelMember, UnilevelCommission
from backend.database.models.sponsorship import SponsorshipCommission
from backend.database.models.binary_millionaire import BinaryMillionaireMember
from backend.mlm.services.unilevel_service import calculate_unilevel_commissions
from backend.mlm.services.activation_service import process_activation
from backend.mlm.services.binary_millionaire_service import register_in_millionaire, distribute_millionaire_commissions
from backend.mlm.services.pool_service import accumulate_global_pool
from backend.services.exchange_rate_service import ExchangeRateService
from backend.services.wallet_ledger_service import WalletLedgerService
from backend.utils.money import ZERO, to_decimal
from backend.services.siigo_service import emit_invoice as emit_siigo_invoice
from backend.services.shipping_service import generar_guia_interrapidisimo
from backend.services.notification_service import notify_order_event
from backend.services.cloud_tasks_service import (
    enqueue_order_notification_task,
    enqueue_shipping_label_task,
    enqueue_siigo_invoice_task,
    is_cloud_tasks_enabled,
)
from backend.utils.timezone import utc_now

def process_post_payment_commissions(db: Session, user_id: int, total_pv: int, is_activation: bool, total_cop: float = 0.0, total_direct_bonus_pv: float = 0.0, package_level: int = 0):
    """
    Centralized logic for post-payment actions:
    1. Open Networks (Unilevel & Millionaire Binary):
       - Auto-register if not present (ALL users).
       - Distribute commissions (ALL users with PV).
    2. Restricted Networks (Global Binary & Matrix):
       - Handled via `process_activation` ONLY if `is_activation` is True.
    """
    print(f"--- Processing Commissions for User {user_id} | Activation: {is_activation} | PV: {total_pv} ---")
    
    print(f"--- Processing Commissions for User {user_id} | Activation: {is_activation} | PV: {total_pv} ---")
    
    # --- 1. OPEN NETWORKS & EXTEND VIGENCIA ---
    try:
        from datetime import datetime, timedelta
        
        # Extend active_until (Max 365 days non-cumulative)
        user = db.query(User).filter(User.id == user_id).first()
        if user:
            user.status = 'active'
            user.active_until = utc_now() + timedelta(days=365)
            db.add(user)
            db.flush()

        # Call Activation Service for Registration/Commissions
        if is_activation or total_pv > 0:
             process_activation(
                 db, user_id, float(total_cop), pv=total_pv, is_full_activation=is_activation, package_level=package_level
             )
             
        # Distribute PV-based commissions for ALL orders with PV (Activations and Upgrades)
        if total_pv > 0:
            # 1. Unilevel Commissions
            try:
                from backend.mlm.services.unilevel_service import calculate_unilevel_commissions
                calculate_unilevel_commissions(db, user_id, total_pv, max_levels=7)
                print(f"✓ Distributed Unilevel commissions for {total_pv} PV")
            except Exception as e:
                print(f"⚠️ Error distributing Unilevel commissions: {e}")

            # 2. Binary Millionaire Commissions
            try:
                from backend.mlm.services.binary_millionaire_service import distribute_millionaire_commissions
                millionaire_member = db.query(BinaryMillionaireMember).filter(BinaryMillionaireMember.user_id == user_id).first()
                if millionaire_member:
                    distribute_millionaire_commissions(db, millionaire_member, total_pv)
                    print(f"✓ Distributed Binary Millionaire commissions for {total_pv} PV")
                else:
                    print(f"⚠️ User {user_id} not found in Binary Millionaire, skipping Millionaire commissions.")
            except Exception as e:
                print(f"⚠️ Error distributing Binary Millionaire commissions: {e}")

    except Exception as e:
        print(f"❌ Error in process_activation call or vigencia extension: {e}")

    # --- 2. EXTRA MANUAL STEPS ---
    # Direct Sponsor Bonus (PV) - This was custom in payment_service, keep it here.
    if total_direct_bonus_pv > 0:
            try:
                user = db.query(User).filter(User.id == user_id).first()
                if user and user.referred_by_id:
                    sponsor = db.query(User).filter(User.id == user.referred_by_id).first()
                    if sponsor:
                        amt_dec = to_decimal(total_direct_bonus_pv)
                        amount = float(amt_dec)
                        comm = SponsorshipCommission(
                            sponsor_id=sponsor.id,
                            new_member_id=user.id,
                            package_amount=float(total_cop),
                            commission_amount=amount,
                            status="paid",
                        )
                        db.add(comm)
                        db.flush()
                        if amt_dec > ZERO:
                            WalletLedgerService.record_movement(
                                db,
                                user=sponsor,
                                account_code="user_available",
                                delta=amt_dec,
                                event_type="mlm_sponsorship_bonus",
                                counterparty_account="system_treasury",
                                reference_type="sponsorship_commission",
                                reference_id=str(comm.id),
                                idempotency_key=f"sponsorship_comm:{comm.id}",
                                description=f"Bono patrocinio directo por usuario #{user.id}",
                            )
                        sponsor.total_earnings = float(to_decimal(sponsor.total_earnings or 0) + amt_dec)
                        sponsor.monthly_earnings = float(to_decimal(sponsor.monthly_earnings or 0) + amt_dec)
                        db.add(sponsor)
                        print(f"💰 Direct Bonus: Paid ${amount} to Sponsor {sponsor.id}")
            except Exception as e:
                print(f"❌ Error Direct Bonus: {e}")

    # --- 3. GLOBAL POOL ACCUMULATION (1% of Sales) ---
    try:
        # We need a base amount in USD or equivalent currency.
        # Assuming total_cop is the paid amount.
        # If total_cop is 0 (e.g. pure crypto or legacy), fallback logic needed?
        # For now, we use a standard conversion if COP is provided: 1 USD ~ 3800 COP (Example)
        # Or better, rely on the business rule that 1% of REVENUE goes to pool.
        
        amount_usd = 0.0
        if total_cop > 0:
             exchange_rate = ExchangeRateService.get_internal_rate(db)
             amount_usd = float(total_cop) / exchange_rate
        elif total_pv > 0:
             # Fallback: if no COP price recorded, assume PV has some value?
             # For now, only track real money sales via total_cop
             pass
        
        if amount_usd > 0:
            accumulate_global_pool(db, amount_usd)
            
    except Exception as e:
        print(f"⚠️ Error Accumulating Global Pool: {e}")

    # Commit handled by process_activation callbacks, but Ensure final commit
    db.commit()

    # Commit all side effects
    db.commit()


def process_successful_payment(db: Session, order_id: int, transaction_id: int = None):
    """
    Process a successful payment with final confirmed logic:
    1. Siigo Invoice + GCS Backup (All)
    2. MLM Payout (Activation/PV)
    3. Inter Rapidisimo Guía (Delivery/Activation)
    4. Pickup specific logic (Status en_preparacion, No Guía)
    """
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise ValueError("Order not found")

    if order.payment_confirmed_at is not None or (order.status or "").lower() in (
        "paid", "pagado", "en_preparacion", "pendiente_envio", "enviado", "completado"
    ):
        print(f"ℹ️ Order #{order_id} already processed (status={order.status}). Skipping duplicate execution.")
        return False

    # 0. Identify Order Characteristics
    is_activation = False
    is_pickup = (getattr(order, 'shipping_type', 'delivery') == "pickup")
    total_pv = 0
    total_direct_bonus = 0
    total_cop = order.total_cop or 0.0
    needs_physical_delivery = False
    max_package_level = 0
    is_merchant_billing = False
    merchant_billing_base = 0.0

    items = db.query(OrderItem).filter(OrderItem.order_id == order.id).all()
    for item in items:
        prod = db.query(Product).filter(Product.id == item.product_id).first()
        if prod:
            if prod.sku == 'CA-91_5-RC':
                is_merchant_billing = True
                merchant_billing_base = item.subtotal_cop / 1.19  # Calculate base without IVA
                
            if prod.is_activation or prod.is_upgrade:
                is_activation = True
                needs_physical_delivery = True # Legal compliance in Colombia
            elif prod.sku != 'CA-91_5-RC':
                needs_physical_delivery = True
            
            total_pv += (prod.pv or 0) * item.quantity
            total_direct_bonus += (prod.direct_bonus_pv or 0) * item.quantity
            
            # Update User Package Level
            if prod.package_level and prod.package_level > 0:
                if prod.package_level > max_package_level:
                    max_package_level = prod.package_level
                
                user = db.query(User).filter(User.id == order.user_id).first()
                if user:
                    current_level = user.package_level or 0
                    if prod.package_level > current_level:
                        user.package_level = prod.package_level
                        
                        # Asignación automática al Club de Fundadores (Límite 770)
                        if user.package_level >= 2 and not user.is_founder:
                            founders_count = db.query(func.count(User.id)).filter(User.is_founder == True).scalar() or 0
                            if founders_count < 770:
                                user.is_founder = True
                                
                        db.add(user)

    # 1. Update Order Status
    # All orders start in 'en_preparacion' after payment
    order.status = "en_preparacion"
    order.payment_confirmed_at = utc_now()
    db.add(order)
    db.commit()

    # 2. Invoicing, Notifications & Logistics (Async via Cloud Tasks when enabled, inline fallback otherwise)
    user = db.query(User).filter(User.id == order.user_id).first() if order.user_id else None
    use_cloud_tasks = is_cloud_tasks_enabled()

    if user and not order.siigo_invoice_id:
        dispatched = False
        if use_cloud_tasks:
            res_siigo = enqueue_siigo_invoice_task(db, order.id)
            dispatched = not res_siigo.get("fallback_required", False)
        if not dispatched:
            try:
                emit_siigo_invoice(order, user, db)
                print(f"📄 Siigo Invoicing triggered immediately upon payment confirmation for Order #{order.id}")
            except Exception as e_siigo:
                print(f"⚠️ Error triggering Siigo Invoice on payment confirmation: {e_siigo}")

    # 2b. 📧 Notificación: Pago Confirmado (Email + WhatsApp cuando esté activo)
    if user:
        dispatched_notif = False
        if use_cloud_tasks:
            res_notif = enqueue_order_notification_task(db, order.id, "payment_confirmed")
            dispatched_notif = not res_notif.get("fallback_required", False)
        if not dispatched_notif:
            try:
                notify_order_event("payment_confirmed", order, user, db)
            except Exception as e:
                print(f"⚠️ Error sending payment_confirmed notification: {e}")

    # 3. Logistic Automation (Label Generation + In-Transit notification)
    # Now called for ALL physical/pickup/activation orders for identification
    if needs_physical_delivery:
        dispatched_ship = False
        if use_cloud_tasks:
            res_ship = enqueue_shipping_label_task(db, order.id, notify_in_transit=not is_pickup)
            dispatched_ship = not res_ship.get("fallback_required", False)
        if not dispatched_ship:
            try:
                generar_guia_interrapidisimo(order, db)
            except Exception as e_ship:
                print(f"⚠️ Error triggering Shipping Guide/Label: {e_ship}")

            try:
                if user and getattr(order, 'tracking_number', None) and not is_pickup:
                    notify_order_event("in_transit", order, user, db)
            except Exception as e:
                print(f"⚠️ Error sending in_transit notification: {e}")

    # 4. Update Transaction status
    if transaction_id:
        tx = db.query(PaymentTransaction).filter(PaymentTransaction.id == transaction_id).first()
        if tx:
            tx.status = "success"
            db.add(tx)
    db.commit()

    # 5. Process Commissions (MLM)
    process_post_payment_commissions(db, order.user_id, total_pv, is_activation, total_cop, total_direct_bonus, max_package_level)
    
    # 6. Process Merchant Billing if CA-91_5-RC
    if is_merchant_billing:
        try:
            from backend.mlm.services.physical_commission_service import distribute_physical_commissions_from_billing
            distribute_physical_commissions_from_billing(db, order.user_id, merchant_billing_base)
            order.status = "completado" # Finalizado, sin envío
            db.add(order)
            db.commit()
            print(f"✓ Merchant Billing Processed for Order #{order.id}")
        except Exception as e:
            print(f"⚠️ Error Processing Merchant Billing: {e}")

    return True
