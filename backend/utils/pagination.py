from typing import Any, Dict, List, Optional, Tuple
from fastapi import Response

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 200


def resolve_pagination(
    limit: Optional[int],
    offset: int,
    paginated: bool,
    legacy_default_limit: Optional[int] = None,
) -> Tuple[Optional[int], int]:
    """
    Resolve effective (limit, offset) for list endpoints while preserving
    backward compatibility for legacy callers that do not pass `paginated=True`.
    """
    eff_offset = max(0, int(offset or 0))
    clamped_limit: Optional[int] = None
    if limit is not None:
        clamped_limit = min(max(1, int(limit)), MAX_PAGE_LIMIT)

    if paginated:
        eff_limit = clamped_limit if clamped_limit is not None else DEFAULT_PAGE_LIMIT
    else:
        eff_limit = clamped_limit if clamped_limit is not None else legacy_default_limit

    return eff_limit, eff_offset


def apply_pagination_headers(
    response: Optional[Response],
    *,
    total: int,
    limit: Optional[int],
    offset: int,
    count_returned: int,
) -> None:
    """Attach standard pagination metadata headers to HTTP responses."""
    if response is None:
        return
    total_int = max(0, int(total))
    offset_int = max(0, int(offset))
    limit_val = int(limit) if limit is not None else total_int
    has_more = (offset_int + count_returned) < total_int

    response.headers["X-Total-Count"] = str(total_int)
    response.headers["X-Limit"] = str(limit_val)
    response.headers["X-Offset"] = str(offset_int)
    response.headers["X-Has-More"] = "true" if has_more else "false"


def build_paginated_payload(
    items: List[Any],
    *,
    total: int,
    limit: Optional[int],
    offset: int,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build standard JSON pagination envelope."""
    total_int = max(0, int(total))
    offset_int = max(0, int(offset))
    limit_val = int(limit) if limit is not None else len(items)
    payload: Dict[str, Any] = {
        "items": items,
        "total": total_int,
        "limit": limit_val,
        "offset": offset_int,
        "has_more": (offset_int + len(items)) < total_int,
    }
    if extra:
        payload.update(extra)
    return payload
