"""Dual Pydantic V1 / V2 compatibility helpers for schemas without deprecation warnings."""

from typing import Any, Callable, Dict, Optional

import pydantic
from pydantic import BaseModel, Field

IS_PYDANTIC_V2 = int(pydantic.__version__.split(".", 1)[0]) >= 2

if IS_PYDANTIC_V2:
    from pydantic import ConfigDict, field_validator

    class OrmBaseModel(BaseModel):
        """Base model configured for SQLAlchemy ORM attribute extraction (Pydantic v2)."""

        model_config = ConfigDict(from_attributes=True)

    class PopulateByNameModel(BaseModel):
        """Base model allowing population by Python field name or alias (Pydantic v2)."""

        model_config = ConfigDict(populate_by_name=True)

    def compat_validator(*fields: str, pre: bool = False) -> Callable[[Callable[..., Any]], Any]:
        """Decorator bridging Pydantic v1 @validator(cls, v) onto v2 @field_validator."""
        mode = "before" if pre else "after"

        def _decorator(fn: Callable[..., Any]) -> Any:
            return field_validator(*fields, mode=mode)(classmethod(fn))

        return _decorator

    def list_field(
        *args: Any,
        min_items: Optional[int] = None,
        max_items: Optional[int] = None,
        **kwargs: Any,
    ) -> Any:
        """Create a list Field using v2 min_length/max_length constraints."""
        if min_items is not None:
            kwargs.setdefault("min_length", min_items)
        if max_items is not None:
            kwargs.setdefault("max_length", max_items)
        return Field(*args, **kwargs)

    def pattern_field(*args: Any, pattern: str, **kwargs: Any) -> Any:
        """Create a string Field with regex validation compatible across Pydantic v1 and v2."""
        return Field(*args, pattern=pattern, **kwargs)

    def model_to_dict(model: BaseModel, **kwargs: Any) -> Dict[str, Any]:
        """Serialize a Pydantic model using v2 model_dump()."""
        return model.model_dump(**kwargs)

else:  # pragma: no cover - active on Python 3.10 / Pydantic v1 runtime
    from pydantic import validator

    class OrmBaseModel(BaseModel):
        """Base model configured for SQLAlchemy ORM attribute extraction (Pydantic v1)."""

        class Config:
            orm_mode = True

    class PopulateByNameModel(BaseModel):
        """Base model allowing population by Python field name or alias (Pydantic v1)."""

        class Config:
            allow_population_by_field_name = True

    def compat_validator(*fields: str, pre: bool = False) -> Callable[[Callable[..., Any]], Any]:
        """Decorator delegating directly to Pydantic v1 @validator."""
        return validator(*fields, pre=pre)

    def list_field(
        *args: Any,
        min_items: Optional[int] = None,
        max_items: Optional[int] = None,
        **kwargs: Any,
    ) -> Any:
        """Create a list Field using v1 min_items/max_items constraints."""
        if min_items is not None:
            kwargs.setdefault("min_items", min_items)
        if max_items is not None:
            kwargs.setdefault("max_items", max_items)
        return Field(*args, **kwargs)

    def pattern_field(*args: Any, pattern: str, **kwargs: Any) -> Any:
        """Create a string Field with regex validation compatible across Pydantic v1 and v2."""
        return Field(*args, regex=pattern, **kwargs)

    def model_to_dict(model: BaseModel, **kwargs: Any) -> Dict[str, Any]:
        """Serialize a Pydantic model using v1 dict()."""
        return model.dict(**kwargs)
