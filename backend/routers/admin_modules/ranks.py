from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from backend.database.connection import get_db
from backend.database.models.user import User
from backend.database.models.qualified_rank import QualifiedRank, UserQualifiedRank
from backend.database.models.honor_rank import HonorRank, UserHonor
from backend.routers.admin_modules.deps import get_current_admin_user

router = APIRouter()


class QualifiedRankCreate(BaseModel):
    name: str
    matrix_id_required: int
    reward_amount: float
    monthly_limit: Optional[int] = None
    yearly_limit: Optional[int] = None


class QualifiedRankUpdate(BaseModel):
    name: Optional[str] = None
    matrix_id_required: Optional[int] = None
    reward_amount: Optional[float] = None
    monthly_limit: Optional[int] = None
    yearly_limit: Optional[int] = None


@router.get("/qualified-ranks")
def get_qualified_ranks(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    List all qualification ranks with user achievement statistics.
    """
    ranks = db.query(QualifiedRank).order_by(QualifiedRank.matrix_id_required.asc()).all()
    
    result = []
    for rank in ranks:
        # Count users who achieved this rank
        user_count = db.query(UserQualifiedRank).filter(UserQualifiedRank.rank_id == rank.id).count()
        
        result.append({
            "id": rank.id,
            "name": rank.name,
            "matrix_id_required": rank.matrix_id_required,
            "reward_amount": rank.reward_amount,
            "monthly_limit": rank.monthly_limit,
            "yearly_limit": rank.yearly_limit,
            "users_achieved": user_count,
            "created_at": rank.created_at
        })
    
    return result


@router.post("/qualified-ranks")
def create_qualified_rank(
    data: QualifiedRankCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Create a new qualification rank.
    """
    # Check if name already exists
    existing = db.query(QualifiedRank).filter(QualifiedRank.name == data.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="Rank name already exists")
    
    # Check if matrix_id_required already exists
    existing_matrix = db.query(QualifiedRank).filter(QualifiedRank.matrix_id_required == data.matrix_id_required).first()
    if existing_matrix:
        raise HTTPException(status_code=400, detail="Matrix ID already assigned to another rank")
    
    new_rank = QualifiedRank(**data.dict())
    db.add(new_rank)
    db.commit()
    db.refresh(new_rank)
    
    return {"message": "Qualification rank created successfully", "rank": {
        "id": new_rank.id,
        "name": new_rank.name,
        "matrix_id_required": new_rank.matrix_id_required,
        "reward_amount": new_rank.reward_amount
    }}


@router.put("/qualified-ranks/{rank_id}")
def update_qualified_rank(
    rank_id: int,
    data: QualifiedRankUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Update a qualification rank.
    """
    rank = db.query(QualifiedRank).filter(QualifiedRank.id == rank_id).first()
    if not rank:
        raise HTTPException(status_code=404, detail="Rank not found")
    
    if data.name is not None:
        existing = db.query(QualifiedRank).filter(QualifiedRank.name == data.name, QualifiedRank.id != rank_id).first()
        if existing:
            raise HTTPException(status_code=400, detail="Rank name already exists")
        rank.name = data.name
    
    if data.matrix_id_required is not None:
        existing_matrix = db.query(QualifiedRank).filter(QualifiedRank.matrix_id_required == data.matrix_id_required, QualifiedRank.id != rank_id).first()
        if existing_matrix:
            raise HTTPException(status_code=400, detail="Matrix ID already assigned to another rank")
        rank.matrix_id_required = data.matrix_id_required
    
    if data.reward_amount is not None:
        rank.reward_amount = data.reward_amount
    if data.monthly_limit is not None:
        rank.monthly_limit = data.monthly_limit
    if data.yearly_limit is not None:
        rank.yearly_limit = data.yearly_limit
    
    db.commit()
    db.refresh(rank)
    
    return {"message": "Qualification rank updated successfully", "rank": {
        "id": rank.id,
        "name": rank.name,
        "matrix_id_required": rank.matrix_id_required,
        "reward_amount": rank.reward_amount
    }}


@router.delete("/qualified-ranks/{rank_id}")
def delete_qualified_rank(
    rank_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Delete a qualification rank.
    """
    rank = db.query(QualifiedRank).filter(QualifiedRank.id == rank_id).first()
    if not rank:
        raise HTTPException(status_code=404, detail="Rank not found")
    
    db.delete(rank)
    db.commit()
    
    return {"message": "Qualification rank deleted successfully", "rank_id": rank_id}


@router.get("/qualified-ranks/users")
def get_qualified_rank_users(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    List all users and their achieved qualification ranks.
    """
    user_ranks = (
        db.query(UserQualifiedRank, User, QualifiedRank)
        .join(User, UserQualifiedRank.user_id == User.id)
        .join(QualifiedRank, UserQualifiedRank.rank_id == QualifiedRank.id)
        .order_by(UserQualifiedRank.achieved_at.desc())
        .all()
    )
    
    result = []
    for ur, user, rank in user_ranks:
        result.append({
            "user_id": user.id,
            "user_name": user.name,
            "user_email": user.email,
            "rank_name": rank.name,
            "rank_id": rank.id,
            "achieved_at": ur.achieved_at,
            "reward_granted": ur.reward_granted
        })
    
    return result


class HonorRankCreate(BaseModel):
    name: str
    commission_required: float
    reward_description: str
    reward_value_usd: Optional[float] = None


class HonorRankUpdate(BaseModel):
    name: Optional[str] = None
    commission_required: Optional[float] = None
    reward_description: Optional[str] = None
    reward_value_usd: Optional[float] = None


@router.get("/honor-ranks")
def get_honor_ranks(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    List all honor ranks with user achievement statistics.
    """
    ranks = db.query(HonorRank).order_by(HonorRank.commission_required.asc()).all()
    
    result = []
    for rank in ranks:
        # Count users who achieved this rank
        user_count = db.query(UserHonor).filter(UserHonor.rank_id == rank.id).count()
        
        result.append({
            "id": rank.id,
            "name": rank.name,
            "commission_required": rank.commission_required,
            "reward_description": rank.reward_description,
            "reward_value_usd": rank.reward_value_usd,
            "users_achieved": user_count,
            "created_at": rank.created_at
        })
    
    return result


@router.post("/honor-ranks")
def create_honor_rank(
    data: HonorRankCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Create a new honor rank.
    """
    # Check if name already exists
    existing = db.query(HonorRank).filter(HonorRank.name == data.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="Rank name already exists")
    
    new_rank = HonorRank(**data.dict())
    db.add(new_rank)
    db.commit()
    db.refresh(new_rank)
    
    return {"message": "Honor rank created successfully", "rank": {
        "id": new_rank.id,
        "name": new_rank.name,
        "commission_required": new_rank.commission_required,
        "reward_description": new_rank.reward_description
    }}


@router.put("/honor-ranks/{rank_id}")
def update_honor_rank(
    rank_id: int,
    data: HonorRankUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Update a honor rank.
    """
    rank = db.query(HonorRank).filter(HonorRank.id == rank_id).first()
    if not rank:
        raise HTTPException(status_code=404, detail="Rank not found")
    
    if data.name is not None:
        existing = db.query(HonorRank).filter(HonorRank.name == data.name, HonorRank.id != rank_id).first()
        if existing:
            raise HTTPException(status_code=400, detail="Rank name already exists")
        rank.name = data.name
    
    if data.commission_required is not None:
        rank.commission_required = data.commission_required
    if data.reward_description is not None:
        rank.reward_description = data.reward_description
    if data.reward_value_usd is not None:
        rank.reward_value_usd = data.reward_value_usd
    
    db.commit()
    db.refresh(rank)
    
    return {"message": "Honor rank updated successfully", "rank": {
        "id": rank.id,
        "name": rank.name,
        "commission_required": rank.commission_required,
        "reward_description": rank.reward_description
    }}


@router.delete("/honor-ranks/{rank_id}")
def delete_honor_rank(
    rank_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    Delete a honor rank.
    """
    rank = db.query(HonorRank).filter(HonorRank.id == rank_id).first()
    if not rank:
        raise HTTPException(status_code=404, detail="Rank not found")
    
    db.delete(rank)
    db.commit()
    
    return {"message": "Honor rank deleted successfully", "rank_id": rank_id}


@router.get("/honor-ranks/users")
def get_honor_rank_users(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_admin_user)
):
    """
    List all users and their achieved honor ranks.
    """
    user_ranks = (
        db.query(UserHonor, User, HonorRank)
        .join(User, UserHonor.user_id == User.id)
        .join(HonorRank, UserHonor.rank_id == HonorRank.id)
        .order_by(UserHonor.achieved_at.desc())
        .all()
    )
    
    result = []
    for ur, user, rank in user_ranks:
        result.append({
            "user_id": user.id,
            "user_name": user.name,
            "user_email": user.email,
            "rank_name": rank.name,
            "rank_id": rank.id,
            "achieved_at": ur.achieved_at,
            "reward_granted": ur.reward_granted
        })
    
    return result
