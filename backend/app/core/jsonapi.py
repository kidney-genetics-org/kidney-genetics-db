"""
JSON:API compliant pagination, filtering, and sorting for FastAPI + SQLAlchemy.
Optimized for PostgreSQL with proper ORM integration.
Following KISS, DRY, and modularization principles.
"""

from collections.abc import Callable
from typing import Any

from fastapi import Query

from app.core.exceptions import ValidationError

# Far past any real result set; without a cap the OFFSET overflows bigint and Postgres errors
MAX_PAGE_NUMBER = 1_000_000


# JSON:API Pagination Dependencies
def get_jsonapi_params(
    page_number: int = Query(1, alias="page[number]", ge=1, description="Page number"),
    page_size: int = Query(20, alias="page[size]", ge=1, le=100, description="Items per page"),
) -> dict:
    """Get JSON:API pagination parameters."""
    if page_number > MAX_PAGE_NUMBER:
        raise ValidationError(field="page[number]", reason=f"Must be at most {MAX_PAGE_NUMBER}")
    return {
        "page_number": page_number,
        "page_size": page_size,
    }


# Query parameter dependencies for common filters
def get_search_filter(
    search: str | None = Query(None, alias="filter[search]", description="Search term"),
) -> str | None:
    """Get search filter from query params."""
    return search


def get_range_filters(
    field_name: str,
    min_alias: str | None = None,
    max_alias: str | None = None,
    min_ge: float | None = None,
    max_le: float | None = None,
) -> Callable:
    """Factory for range filter dependencies."""
    min_alias = min_alias or f"filter[min_{field_name}]"
    max_alias = max_alias or f"filter[max_{field_name}]"

    def dependency(
        min_value: float | None = Query(None, alias=min_alias, ge=min_ge),
        max_value: float | None = Query(None, alias=max_alias, le=max_le),
    ) -> tuple[float | None, float | None]:
        return min_value, max_value

    return dependency


def get_sort_param(
    default: str | None = None,
) -> Callable:
    """Factory for sort parameter dependency."""

    def dependency(
        sort: str | None = Query(default, description="Sort fields (e.g., -score,name)"),
    ) -> str | None:
        return sort

    return dependency


# Decorator for JSON:API endpoints
def jsonapi_endpoint(
    resource_type: str,
    model: type,
    searchable_fields: list[str] | None = None,
) -> Callable:
    """
    Decorator to mark an endpoint as JSON:API compliant.
    Provides metadata for automatic documentation and validation.
    """

    def decorator(func: Callable) -> Callable:
        func.__jsonapi_metadata__ = {  # type: ignore[attr-defined]
            "resource_type": resource_type,
            "model": model,
            "searchable_fields": searchable_fields or [],
        }
        return func

    return decorator


# Helper to build JSON:API response
def build_jsonapi_response(
    data: list[dict[str, Any]],
    total: int,
    page_number: int,
    page_size: int,
    base_url: str = "/api/resource",
) -> dict[str, Any]:
    """Build a JSON:API compliant response."""
    page_count = (total + page_size - 1) // page_size if total else 0

    # Build links
    links: dict[str, str | None] = {
        "self": f"{base_url}?page[number]={page_number}&page[size]={page_size}",
        "first": f"{base_url}?page[number]=1&page[size]={page_size}",
        "last": f"{base_url}?page[number]={page_count if page_count > 0 else 1}&page[size]={page_size}",
    }

    # Add prev/next links
    if page_number > 1:
        links["prev"] = f"{base_url}?page[number]={page_number - 1}&page[size]={page_size}"
    else:
        links["prev"] = None

    if page_number < page_count:
        links["next"] = f"{base_url}?page[number]={page_number + 1}&page[size]={page_size}"
    else:
        links["next"] = None

    return {
        "data": data,
        "meta": {
            "total": total,
            "page": page_number,
            "per_page": page_size,
            "page_count": page_count,
        },
        "links": links,
    }
