from typing import List
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from backend.database.connection import get_db
from backend.database.models.user import User
from backend.database.models.matrix import MatrixMember
from backend.mlm.services.matrix_service import MatrixService
from backend.mlm.schemas.plan import MatrixPlan
from backend.mlm.services.binary_millionaire_service import distribute_millionaire_commissions
from backend.database.models.binary_millionaire import BinaryMillionaireMember
from backend.routers.admin_modules.deps import get_current_admin_user

router = APIRouter()


@router.post("/migrate-matrix-registrations")
def migrate_matrix_registrations(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    TEMPORARY endpoint to register existing active users in Forced Matrix CONSUMIDOR (ID 27).
    Run this ONCE after deploying the matrix registration fix.
    """
    try:
        from backend.mlm.services.matrix_service import MatrixService
        from backend.mlm.schemas.plan import MatrixPlan
        from backend.database.models.matrix import MatrixMember
        import yaml
        import os
        
        CONSUMIDOR_MATRIX_ID = 27
        
        # Load Matrix Plan
        matrix_plan_path = os.path.join(os.path.dirname(__file__), "..", "mlm", "plans", "matriz_forzada", "plan_template.yml")
        
        if not os.path.exists(matrix_plan_path):
            raise HTTPException(status_code=500, detail=f"Matrix plan file not found at {matrix_plan_path}")
        
        with open(matrix_plan_path, 'r') as f:
            plan_data = yaml.safe_load(f)
            matrix_plan = MatrixPlan(**plan_data)
            matrix_service = MatrixService(matrix_plan)
        
        # Get all active users
        active_users = db.query(User).filter(User.status == 'active').order_by(User.id.asc()).all()
        
        registered_count = 0
        skipped_count = 0
        results = []
        
        for user in active_users:
            # Check if user is already in Matrix 27
            existing = db.query(MatrixMember).filter(
                MatrixMember.user_id == user.id,
                MatrixMember.matrix_id == CONSUMIDOR_MATRIX_ID
            ).first()
            
            if existing:
                skipped_count += 1
                results.append({
                    "user_id": user.id,
                    "username": user.username,
                    "action": "skipped",
                    "reason": "already registered"
                })
                continue
            
            try:
                # Register user in Matrix 27
                matrix_service.buy_matrix(db, user.id, matrix_id=CONSUMIDOR_MATRIX_ID)
                registered_count += 1
                results.append({
                    "user_id": user.id,
                    "username": user.username,
                    "action": "registered",
                    "matrix_id": CONSUMIDOR_MATRIX_ID
                })
            except Exception as e:
                results.append({
                    "user_id": user.id,
                    "username": user.username,
                    "action": "error",
                    "error": str(e)
                })
        
        return {
            "message": "Matrix migration completed",
            "total_active_users": len(active_users),
            "newly_registered": registered_count,
            "already_registered": skipped_count,
            "details": results
        }
        
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Migration error: {str(e)}")


class PVFixRequest(BaseModel):
    user_ids: List[int]
    pv_amount: int = 3


@router.post("/fix-millionaire-pv")
def fix_millionaire_pv_manually(
    data: PVFixRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Manually trigger commission distribution for specific users to fix missing PV.
    """
    results = []
    for user_id in data.user_ids:
        member = db.query(BinaryMillionaireMember).filter(BinaryMillionaireMember.user_id == user_id).first()
        if member and member.is_active:
            try:
                # Distribute commissions retroactively
                distribute_millionaire_commissions(db, member, data.pv_amount)
                results.append({"user_id": user_id, "username": member.user.username if member.user else "Unknown", "status": "processed"})
            except Exception as e:
                 results.append({"user_id": user_id, "status": "error", "error": str(e)})
        else:
             results.append({"user_id": user_id, "status": "skipped", "reason": "not found or not active"})
    
    return {"results": results}


@router.post("/fix-matrix-positioning")
def fix_matrix_positioning(
    key: str,
    db: Session = Depends(get_db)
):
    """
    Manual fix for matrix 27 positioning issues:
    1. Remove duplicate TeiAdmin (root duplicate)
    2. Register Gerbraja (User 5)
    """
    if key != "secure_fix_2025":
        raise HTTPException(status_code=403, detail="Forbidden")
        
    try:
        results = []
        
        # 1. Remove Duplicate TeiAdmin (User 2) with upline_id=NULL
        # Verify valid one exists first (upline_id=1)
        valid_tei = db.query(MatrixMember).filter(
            MatrixMember.user_id == 2, 
            MatrixMember.matrix_id == 27,
            MatrixMember.upline_id == 1
        ).first()
        
        if valid_tei:
            # Safe to delete the orphan duplicate
            duplicate = db.query(MatrixMember).filter(
                MatrixMember.user_id == 2, 
                MatrixMember.matrix_id == 27,
                MatrixMember.upline_id == None
            ).first()
            
            if duplicate:
                db.delete(duplicate)
                results.append("Deleted duplicate TeiAdmin (User 2, upline=None)")
            else:
                results.append("No duplicate TeiAdmin found")
        else:
            results.append("Warning: Valid TeiAdmin (upline=1) not found, skipping delete to prevent total loss")
            
        # 2. Register Gerbraja (User 5)
        gerbraja_member = db.query(MatrixMember).filter(
            MatrixMember.user_id == 5,
            MatrixMember.matrix_id == 27
        ).first()
        
        if not gerbraja_member:
            # Init Matrix Service (requires plan but we cheat for simple buy)
            # We assume plan is loaded or we mock it enough for buy_matrix to work
            # buy_matrix only needs self.plan for _find_level/limits
            # We must load a basic plan object
            import yaml
            import os
            plan_path = os.path.join(os.path.dirname(__file__), "..", "mlm", "plans", "matriz_forzada", "plan_template.yml")
            if os.path.exists(plan_path):
                with open(plan_path, 'r') as f:
                    plan_data = yaml.safe_load(f)
                    matrix_plan = MatrixPlan(**plan_data)
                    service = MatrixService(matrix_plan)
                    
                    # BUY MATRIX 27
                    res = service.buy_matrix(db, user_id=5, matrix_id=27)
                    if res.get("ok"):
                        results.append("Registered Gerbraja (User 5) in Matrix 27")
                    else:
                        results.append(f"Failed to register Gerbraja: {res.get('message')}")
            else:
                results.append("Plan file not found, cannot init service")
        else:
            results.append("Gerbraja (User 5) already in Matrix 27")
            
        db.commit()
        return {"status": "success", "results": results}
        
    except Exception as e:
        db.rollback()
        return {"error": str(e)}


@router.post("/schema-update-emergency")
def schema_update_emergency(
    key: str,
    db: Session = Depends(get_db)
):
    """
    Emergency endpoint to update DB schema when migrations cannot be run via proxy.
    """
    if key != "TEI_SECURE_UPDATE_2025":
        raise HTTPException(status_code=403, detail="Invalid key")
        
    results = []
    from sqlalchemy import text
    
    # 1. Add Columns to USERS
    columns_to_add = [
        ("is_kyc_verified", "BOOLEAN DEFAULT FALSE"),
        ("bank_balance", "FLOAT DEFAULT 0.0"),
        ("released_matrix", "FLOAT DEFAULT 0.0"),
        ("released_millionaire", "FLOAT DEFAULT 0.0"),
        ("released_general", "FLOAT DEFAULT 0.0"),
        ("package_level", "INTEGER DEFAULT 0")
    ]
    
    for col, type_def in columns_to_add:
        try:
            db.execute(text(f"ALTER TABLE users ADD COLUMN {col} {type_def}"))
            results.append(f"Added column {col}")
        except Exception as e:
            results.append(f"Column {col} might exist: {str(e)}")
            db.rollback()
            
    # 1b. Update package_level for active users
    try:
        db.execute(text("UPDATE users SET package_level = 1 WHERE status = 'active' AND package_level = 0"))
        results.append("Updated package_level for active users")
    except Exception as e:
        results.append(f"Error updating package_level: {str(e)}")
        db.rollback()

    # 2. Create Withdrawal Table
    try:
        from backend.database.models.withdrawal import WithdrawalRequest
        from backend.database.connection import engine
        WithdrawalRequest.__table__.create(bind=engine)
        results.append("Created withdrawal_requests table")
    except Exception as e:
        results.append(f"Table withdrawal_requests might exist: {str(e)}")

    db.commit()
    return {"status": "completed", "log": results}


@router.post("/schema-update-orders-2026")
def schema_update_orders_2026(
    key: str,
    db: Session = Depends(get_db)
):
    """
    Emergency endpoint to update DB schema for Orders and related tables.
    Adds missing columns added recently.
    """
    if key != "TEI_ORDERS_FIX_2026":
        raise HTTPException(status_code=403, detail="Invalid key")
    
    from sqlalchemy import text
    results = []
    
    # 1. Add Columns to ORDERS
    orders_cols = [
        ("shipping_type", "VARCHAR(50) DEFAULT 'delivery'"),
        ("tracking_number", "VARCHAR(100)"),
        ("payment_confirmed_at", "TIMESTAMP WITH TIME ZONE"),
        ("shipped_at", "TIMESTAMP WITH TIME ZONE"),
        ("completed_at", "TIMESTAMP WITH TIME ZONE"),
        ("shipping_cost_base", "FLOAT DEFAULT 0.0"),
        ("shipping_tax_amount", "FLOAT DEFAULT 0.0"),
        ("batch_id", "INTEGER"),
        ("pickup_point_id", "INTEGER"),
        ("siigo_invoice_id", "VARCHAR(100)"),
        ("cufe", "VARCHAR(255)"),
        ("siigo_status", "VARCHAR(50)"),
        ("siigo_invoice_pdf_url", "VARCHAR(512)"),
        ("shipping_label_pdf_url", "VARCHAR(512)")
    ]
    
    for col, type_def in orders_cols:
        try:
            db.execute(text("ALTER TABLE orders ADD COLUMN " + col + " " + type_def))
            results.append("Added column orders." + col)
        except Exception as e:
            results.append("Column orders." + col + " might exist or error: " + str(e))
            db.rollback()

    # 2. Add Columns to ORDER_ITEMS
    try:
        db.execute(text("ALTER TABLE order_items ADD COLUMN is_ordered_from_supplier BOOLEAN DEFAULT FALSE"))
        results.append("Added column order_items.is_ordered_from_supplier")
    except Exception as e:
        results.append("Column order_items.is_ordered_from_supplier might exist: " + str(e))
        db.rollback()

    # 3. Create shipment_batches table if missing
    try:
        from backend.database.models.shipment_batch import ShipmentBatch
        from backend.database.connection import engine
        ShipmentBatch.__table__.create(bind=engine)
        results.append("Ensured shipment_batches table exists")
    except Exception as e:
        results.append("ShipmentBatch check/creation: " + str(e))

    db.commit()
    return {"status": "completed", "log": results}
