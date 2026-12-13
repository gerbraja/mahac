from pydantic import BaseModel
from typing import List, Optional

from backend.utils.pydantic_compat import OrmBaseModel


class SubcategoryBase(BaseModel):
    name: str


class SubcategoryCreate(SubcategoryBase):
    pass


class Subcategory(SubcategoryBase, OrmBaseModel):
    id: int


class CategoryBase(BaseModel):
    code: str
    name: str
    description: Optional[str] = None


class CategoryCreate(CategoryBase):
    subcategories: List[SubcategoryCreate] = []


class Category(CategoryBase, OrmBaseModel):
    id: int
    subcategories: List[Subcategory] = []
