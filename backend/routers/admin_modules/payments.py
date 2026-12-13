from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Body
from sqlalchemy.orm import Session
from sqlalchemy import func
from pydantic import BaseModel
from backend.database.connection import get_db
from backend.utils.auth import verify_country_admin_scope
from backend.database.models.user import User
from backend.database.models.payment_transaction import PaymentTransaction
from backend.database.models.order import Order
from backend.database.models.sponsorship import SponsorshipCommission
from backend.database.models.withdrawal import WithdrawalRequest
from backend.database.models.compliance_record import ComplianceRecord
from backend.mlm.services.closing_service import (
    ClosingAlreadyExecutedError,
    process_monthly_closing,
)
from backend.mlm.services.pool_service import distribute_monthly_pools
from backend.mlm.services.payment_service import process_successful_payment
from backend.routers.admin_modules.deps import get_current_admin_user, get_superadmin_user
from backend.services.wallet_ledger_service import WalletLedgerService
from backend.utils.money import ZERO, to_decimal
from backend.utils.timezone import utc_now

router = APIRouter()


@router.post("/trigger-monthly-closing")
def trigger_monthly_closing(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_superadmin_user)
):
    """
    Manually trigger the Monthly Closing process.
    - Calculates Unilevel Matching Bonus (50%)
    - Calculates Crypto Loyalty Bonus (10%)
    """
    try:
        results = process_monthly_closing(db)
        return {"message": "Monthly closing completed successfully", "details": results}
    except ClosingAlreadyExecutedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/trigger-global-pool")
def trigger_global_pool(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_superadmin_user)
):
    """
    Manually trigger the Global Pool Distribution.
    - Calculates 10% of Global PV
    - Distributes 7% to each Diamond Rank
    """
    try:
        distribute_monthly_pools(db)
        return {"message": "Global Pool distributed successfully (Check logs for details)"}
    except ClosingAlreadyExecutedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/pending-payments")
def get_pending_payments(
    country: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    List all pending payment transactions with user details.
    """
    query = (
        db.query(PaymentTransaction, User)
        .join(Order, PaymentTransaction.order_id == Order.id)
        .join(User, Order.user_id == User.id)
        .filter(PaymentTransaction.status == "pending")
    )

    if getattr(current_user, 'admin_role', '') == 'country_admin':
        admin_countries = [c.strip() for c in (current_user.admin_country or "").split(',') if c.strip()]
        if not country or country not in admin_countries:
            country = admin_countries[0] if admin_countries else None

    if country and country != 'Todos':
        query = query.filter(User.country.ilike(f"%{country}%"))

    results = query.all()
    
    payments = []
    for tx, user in results:
        payments.append({
            "id": tx.id,
            "amount": tx.amount,
            "currency": tx.currency,
            "provider": tx.provider,
            "created_at": tx.created_at,
            "reference": tx.provider_payment_id or str(tx.id),
            "user": {
                "id": user.id,
                "name": user.name,
                "email": user.email,
                "document_id": user.document_id,
                "registration_complete": bool(user.document_id)
            }
        })
    return payments


@router.post("/approve-payment/{payment_id}")
def approve_payment(
    payment_id: int, 
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Manually approve a pending payment.
    Requires user to have completed registration (document_id).
    """
    tx = db.query(PaymentTransaction).filter(PaymentTransaction.id == payment_id).with_for_update().first()
    if not tx:
        raise HTTPException(status_code=404, detail="Payment not found")
    
    if tx.status != "pending":
        raise HTTPException(status_code=400, detail="Payment is not pending")
        
    order = db.query(Order).filter(Order.id == tx.order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Associated order not found")
        
    user = db.query(User).filter(User.id == order.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    verify_country_admin_scope(current_user, user.country)

    # Check registration completion
    if not user.document_id:
        raise HTTPException(
            status_code=400, 
            detail="User must complete registration (document ID required) before payment approval."
        )
        
    try:
        processed = process_successful_payment(db, tx.order_id, tx.id)
        if not processed:
            raise HTTPException(status_code=409, detail="Esta orden ya fue confirmada previamente.")
        return {"message": "Payment approved successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/reject-payment/{payment_id}")
def reject_payment(
    payment_id: int, 
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Manually reject/delete a pending payment.
    This also deletes the associated order and restores stock.
    """
    tx = db.query(PaymentTransaction).filter(PaymentTransaction.id == payment_id).with_for_update().first()
    if not tx:
        raise HTTPException(status_code=404, detail="Payment not found")
        
    order = db.query(Order).filter(Order.id == tx.order_id).first()
    
    try:
        if getattr(current_user, "admin_role", "") == "country_admin":
            if not order or not order.user_id:
                raise HTTPException(status_code=403, detail="No autorizado para rechazar pagos sin usuario de su país asignado.")
            order_user = db.query(User).filter(User.id == order.user_id).first()
            verify_country_admin_scope(current_user, order_user.country if order_user else None)

        # If there's an order, restore stock and delete items
        if order:
            from backend.database.models.product import Product
            from backend.database.models.order_item import OrderItem
            
            # Restore stock
            for item in order.items:
                product = db.query(Product).filter(Product.id == item.product_id).first()
                if product:
                    product.stock += item.quantity
                    
            # Delete order items
            db.query(OrderItem).filter(OrderItem.order_id == order.id).delete()
            
        # Delete transaction
        db.delete(tx)
        
        # Delete order
        if order:
            db.delete(order)
            
        db.commit()
        return {"message": "Pago y pedido eliminados exitosamente"}
        
    except Exception as e:
        db.rollback()
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=f"Error al eliminar pago: {str(e)}")


@router.get("/sponsorship-commissions")
def get_sponsorship_commissions(
    status: str = None,
    country: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Get all sponsorship commissions (direct referral bonuses of $9.7 USD).
    
    Optional query param:
    - status: Filter by status ('pending', 'paid', 'cancelled')
    """
    query = db.query(
        SponsorshipCommission,
        User.name.label('sponsor_name'),
        User.email.label('sponsor_email')
    ).join(
        User, User.id == SponsorshipCommission.sponsor_id
    )
    
    if status:
        query = query.filter(SponsorshipCommission.status == status)
        
    if country and country != 'Todos':
        query = query.filter(User.country == country)
    
    commissions = query.order_by(SponsorshipCommission.created_at.desc()).all()
    
    result = []
    for comm, sponsor_name, sponsor_email in commissions:
        # Get new member info
        new_member = db.query(User).filter(User.id == comm.new_member_id).first()
        
        result.append({
            "id": comm.id,
            "sponsor_id": comm.sponsor_id,
            "sponsor_name": sponsor_name,
            "sponsor_email": sponsor_email,
            "new_member_id": comm.new_member_id,
            "new_member_name": new_member.name if new_member else "Unknown",
            "new_member_email": new_member.email if new_member else "Unknown",
            "package_amount": comm.package_amount,
            "commission_amount": comm.commission_amount,
            "status": comm.status,
            "created_at": comm.created_at,
            "paid_at": comm.paid_at
        })
    
    return result


@router.put("/sponsorship-commissions/{commission_id}/status")
def update_sponsorship_commission_status(
    commission_id: int,
    status: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Update the status of a sponsorship commission.
    Valid statuses: 'pending', 'paid', 'cancelled'
    """
    if status not in ['pending', 'paid', 'cancelled']:
        raise HTTPException(status_code=400, detail="Invalid status. Must be 'pending', 'paid', or 'cancelled'")
    
    commission = db.query(SponsorshipCommission).filter(SponsorshipCommission.id == commission_id).first()
    if not commission:
        raise HTTPException(status_code=404, detail="Commission not found")
    
    commission.status = status
    if status == 'paid':
        from datetime import datetime
        commission.paid_at = utc_now()
    
    db.commit()
    
    return {
        "message": "Commission status updated successfully",
        "commission_id": commission_id,
        "new_status": status
    }


class ManualActivationData(BaseModel):
    user_identifier: str
    package_id: int


@router.post("/activate-user")
def activate_user_manually(
    data: ManualActivationData,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Manually activate a user by creating an admin order and triggering payment logic.
    This ensures package_level, PV, commissions, and shipping are all handled correctly.
    """
    try:
        from backend.database.models.product import Product
        from backend.database.models.order import Order
        from backend.database.models.order_item import OrderItem
        from backend.mlm.services.payment_service import process_successful_payment
        
        # Validate user exists
        uid = str(data.user_identifier).strip()
        if uid.isdigit():
            user = db.query(User).filter(User.id == int(uid)).first()
        else:
            # If not a digit, search by username
            user = db.query(User).filter(User.username.ilike(uid)).first()
            
        if not user:
            raise HTTPException(status_code=404, detail=f"Usuario '{uid}' no encontrado")
            
        # Get product
        product = db.query(Product).filter(Product.id == data.package_id).first()
        if not product:
            raise HTTPException(status_code=404, detail="Package product not found")
            
        # Check if user is already fully activated and buying an activation product (not an upgrade)
        if user.status == 'active' and product.is_activation and not product.is_upgrade:
             return {
                "message": "User was already activated. Consider using an upgrade package instead.",
                "already_activated": True
             }

        # Create Order as 'reservado' so process_successful_payment activates and confirms atomically
        new_order = Order(
            user_id=user.id,
            total_usd=product.price_usd,
            total_cop=product.price_local,
            total_pv=product.pv,
            status="reservado",
            shipping_type="delivery", # Default to delivery so it goes to shipments list
            shipping_address=user.address,
        )
        db.add(new_order)
        db.commit()
        db.refresh(new_order)
        
        # Create Order Item
        new_item = OrderItem(
            order_id=new_order.id,
            product_id=product.id,
            product_name=product.name,
            quantity=1,
            subtotal_usd=product.price_usd,
            subtotal_cop=product.price_local,
            subtotal_pv=product.pv
        )
        db.add(new_item)
        db.commit()
        
        # Process the "successful payment" to trigger all side effects
        process_successful_payment(db, new_order.id, transaction_id=None)
        
        return {
            "message": f"Usuario {user.name} activado con éxito. Orden de envío generada.",
            "user_id": user.id,
            "user_name": user.name,
            "order_id": new_order.id,
            "package_name": product.name,
            "package_level": product.package_level,
            "pv_added": product.pv
        }
        
    except ValueError as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error activating user: {str(e)}")


class ManualBonusData(BaseModel):
    sponsor_id: int
    new_member_id: int
    amount: float
    description: str = "Corrección manual de bono faltante"


@router.post("/manual-bonus")
def apply_manual_bonus(
    data: ManualBonusData,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Apply a manual bonus to a sponsor, limited to once per month per sponsor to avoid duplicates.
    """
    from datetime import datetime, date
    import calendar
    
    try:
        if data.amount <= 0:
            raise HTTPException(status_code=400, detail="El monto debe ser mayor a cero.")
            
        sponsor = db.query(User).filter(User.id == data.sponsor_id).first()
        if not sponsor:
            raise HTTPException(status_code=404, detail="Patrocinador no encontrado.")
            
        new_member = db.query(User).filter(User.id == data.new_member_id).first()
        if not new_member:
            raise HTTPException(status_code=404, detail="Usuario referido no encontrado.")
            
        # Check if already applied this month for this sponsor
        today = date.today()
        first_day = today.replace(day=1)
        last_day = today.replace(day=calendar.monthrange(today.year, today.month)[1])
        
        existing_correction = db.query(SponsorshipCommission).filter(
            SponsorshipCommission.sponsor_id == data.sponsor_id,
            SponsorshipCommission.status == "manual_correction",
            SponsorshipCommission.created_at >= first_day,
            SponsorshipCommission.created_at <= datetime(last_day.year, last_day.month, last_day.day, 23, 59, 59)
        ).first()
        
        if existing_correction:
            raise HTTPException(
                status_code=400, 
                detail="⚠️ Ya se aplicó una corrección manual a este patrocinador durante este mes. Por seguridad, el sistema bloquea múltiples pagos manuales."
            )
            
        # Apply the bonus
        bonus_dec = to_decimal(data.amount)
        if bonus_dec <= ZERO:
            raise HTTPException(status_code=400, detail="El monto del bono debe ser mayor a cero.")

        sponsor = db.query(User).filter(User.id == data.sponsor_id).with_for_update().first()
        if not sponsor:
            raise HTTPException(status_code=404, detail="Patrocinador no encontrado.")

        comm = SponsorshipCommission(
            sponsor_id=sponsor.id,
            new_member_id=new_member.id,
            package_amount=0.0,  # Not an actual package sale
            commission_amount=float(bonus_dec),
            status="manual_correction",
            paid_at=utc_now(),
        )
        db.add(comm)
        db.flush()

        WalletLedgerService.record_movement(
            db,
            user=sponsor,
            account_code="user_available",
            delta=bonus_dec,
            event_type="admin_manual_bonus",
            counterparty_account="system_treasury",
            reference_type="sponsorship_commission",
            reference_id=str(comm.id),
            idempotency_key=f"admin_manual_bonus:{comm.id}",
            description=f"Bono manual patrocinio #{comm.id}",
            actor_user_id=current_user.id,
        )
        sponsor.total_earnings = float(to_decimal(sponsor.total_earnings or 0) + bonus_dec)
        sponsor.monthly_earnings = float(to_decimal(sponsor.monthly_earnings or 0) + bonus_dec)

        db.commit()
        
        return {
            "success": True,
            "message": f"Se ha abonado exitosamente ${data.amount} USD al usuario {sponsor.name}.",
            "new_balance": sponsor.available_balance
        }
        
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error aplicando bono manual: {str(e)}")


@router.get("/withdrawals")
def get_withdrawal_requests(
    status: Optional[str] = None,
    country: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    List withdrawal requests. Optional filter by status.
    Includes banking details, tax withholdings, and net payout.
    """
    query = db.query(
        WithdrawalRequest,
        User.name.label('user_name'),
        User.email.label('user_email'),
        User.document_id.label('user_doc'),
        User.bank_balance.label('user_bank_balance'),
        User.is_kyc_verified.label('user_kyc'),
        ComplianceRecord
    ).join(User, User.id == WithdrawalRequest.user_id)\
     .outerjoin(ComplianceRecord, ComplianceRecord.user_id == User.id)
    
    if status:
        query = query.filter(WithdrawalRequest.status == status)
        
    if country and country != 'Todos':
        query = query.filter(User.country == country)
        
    requests = query.order_by(WithdrawalRequest.created_at.desc()).all()
    
    output = []
    for r in requests:
        req = r.WithdrawalRequest
        kyc = r.ComplianceRecord
        
        # Determine tax rates
        retefuente_rate = 0.0
        reteica_rate = 0.0
        tax_regime = "Régimen Ordinario"
        beneficiary_name = r.user_name
        beneficiary_doc = r.user_doc or "N/A"
        bank_name = "N/A"
        bank_ach_code = "N/A"
        bank_account_type = "Ahorros"
        bank_account_number = "N/A"
        
        if kyc:
            beneficiary_name = kyc.input_full_name_cedula or r.user_name
            beneficiary_doc = kyc.rut_nit or kyc.input_document_id_rut or r.user_doc or "N/A"
            bank_name = kyc.bank_name or kyc.input_bank_name or "N/A"
            bank_ach_code = kyc.bank_ach_code or kyc.input_bank_ach_code or "N/A"
            bank_account_type = kyc.bank_account_type or kyc.input_bank_account_type or "Ahorros"
            bank_account_number = kyc.bank_account_number or kyc.input_bank_account_number or "N/A"
            tax_regime = kyc.tax_regime or "Régimen Ordinario"
            
            # Check RST exemption
            is_rst = "simple" in tax_regime.lower() or "rst" in tax_regime.lower() or "47" in tax_regime.lower()
            if not is_rst:
                if kyc.apply_retefuente:
                    retefuente_rate = kyc.retefuente_rate if kyc.retefuente_rate is not None else 6.0
                if kyc.apply_reteica:
                    reteica_rate = kyc.reteica_rate if kyc.reteica_rate is not None else 0.0
        
        gross_amount = float(req.amount or 0.0)
        retefuente_val = round(gross_amount * (retefuente_rate / 100.0), 2)
        reteica_val = round(gross_amount * (reteica_rate / 100.0), 2)
        total_withholding = round(retefuente_val + reteica_val, 2)
        net_amount = round(max(0.0, gross_amount - total_withholding), 2)

        output.append({
            "id": req.id,
            "amount": gross_amount,
            "gross_amount": gross_amount,
            "retefuente_rate": retefuente_rate,
            "retefuente_val": retefuente_val,
            "reteica_rate": reteica_rate,
            "reteica_val": reteica_val,
            "total_withholding": total_withholding,
            "net_amount": net_amount,
            "status": req.status,
            "source_type": req.source_type,
            "payment_info": req.payment_info,
            "created_at": req.created_at,
            "processed_at": req.processed_at,
            "rejection_reason": req.rejection_reason,
            "user_id": req.user_id,
            "user_name": r.user_name,
            "user_email": r.user_email,
            "user_doc": r.user_doc,
            "user_bank_balance": r.user_bank_balance,
            "user_kyc": r.user_kyc,
            "beneficiary_name": beneficiary_name,
            "beneficiary_doc": beneficiary_doc,
            "bank_name": bank_name,
            "bank_ach_code": bank_ach_code,
            "bank_account_type": bank_account_type,
            "bank_account_number": bank_account_number,
            "tax_regime": tax_regime
        })

    return output


@router.post("/withdrawals/batch-approve")
def batch_approve_withdrawals(
    request_ids: list[int] = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Approve multiple withdrawal requests at once (Mark as PAID).
    """
    if not request_ids:
        raise HTTPException(status_code=400, detail="No withdrawal IDs provided")
    
    updated_count = 0
    now = utc_now()
    for req_id in request_ids:
        req = db.query(WithdrawalRequest).filter(WithdrawalRequest.id == req_id, WithdrawalRequest.status == 'pending').first()
        if req:
            req.status = 'paid'
            req.processed_at = now
            updated_count += 1
            
    db.commit()
    return {"message": f"Se han aprobado y marcado como pagados {updated_count} retiros exitosamente."}


@router.post("/withdrawals/{request_id}/approve")
def approve_withdrawal(
    request_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Approve a withdrawal request (Mark as PAID).
    The funds were already deducted from bank_balance at request time.
    """
    req = db.query(WithdrawalRequest).filter(WithdrawalRequest.id == request_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")
        
    if req.status != 'pending':
        raise HTTPException(status_code=400, detail="Request is not pending")
        
    try:
        req.status = 'paid'
        req.processed_at = utc_now()
        db.commit()
        return {"message": "Withdrawal marked as PAID."}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/withdrawals/{request_id}/reject")
def reject_withdrawal(
    request_id: int,
    reason: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Reject a withdrawal request and refund the exact debited verified_balance once.
    """
    req = (
        db.query(WithdrawalRequest)
        .filter(WithdrawalRequest.id == request_id)
        .with_for_update()
        .first()
    )
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")

    if req.status != 'pending':
        raise HTTPException(status_code=400, detail="Request is not pending")

    try:
        user = db.query(User).filter(User.id == req.user_id).with_for_update().first()
        refund_dec = to_decimal(req.amount)
        if user and refund_dec > ZERO:
            WalletLedgerService.record_movement(
                db,
                user=user,
                account_code="user_verified",
                delta=refund_dec,
                event_type="withdrawal_refund",
                counterparty_account="system_treasury",
                reference_type="withdrawal_request",
                reference_id=str(req.id),
                idempotency_key=f"withdrawal_refund:{req.id}",
                description=f"Reembolso retiro rechazado #{req.id}: {reason}",
                actor_user_id=current_user.id,
            )

        req.status = 'rejected'
        req.admin_notes = reason
        req.processed_at = utc_now()

        db.commit()
        return {"message": "Withdrawal rejected and funds refunded."}
        
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))
