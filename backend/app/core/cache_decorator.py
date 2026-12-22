"""
Cache decorator for FastAPI endpoints and functions.
Provides clean @cache syntax similar to fastapi-cache.
"""

import functools
import hashlib
import inspect
import json
from collections.abc import Callable
from typing import Any

from app.core.cache_service import get_cache_service


def cache(
    namespace: str = "default",
    ttl: int | None = None,
    key_builder: Callable[..., str] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    Cache decorator for async functions.

    Args:
        namespace: Cache namespace for organization
        ttl: Time to live in seconds
        key_builder: Optional custom key builder function

    Usage:
        @cache(namespace="annotations", ttl=3600)
        async def get_gene_data(gene_id: int):
            return expensive_operation(gene_id)
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            # Get db session from kwargs if available
            db_session = kwargs.get("db")
            cache_service = get_cache_service(db_session)

            # Build cache key
            if key_builder:
                cache_key = key_builder(func, *args, **kwargs)
            else:
                # Default key builder using function name and args
                sig = inspect.signature(func)
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()

                # Create key from function name and arguments
                key_parts = [func.__name__]
                for name, value in bound.arguments.items():
                    # request/response repr carries a memory address, never a stable key (#336)
                    if name not in ("self", "cls", "db", "request", "response"):
                        # Handle Pydantic BaseModel (v2)
                        if hasattr(value, "model_dump"):
                            value_str = json.dumps(value.model_dump(), sort_keys=True, default=str)
                        # Handle Pydantic BaseModel (v1)
                        elif hasattr(value, "dict"):
                            value_str = json.dumps(value.dict(), sort_keys=True, default=str)
                        # Handle dict/list
                        elif isinstance(value, dict | list):
                            value_str = json.dumps(value, sort_keys=True, default=str)
                        # Fallback to string
                        else:
                            value_str = str(value)
                        key_parts.append(f"{name}:{value_str}")

                raw_key = ":".join(key_parts)
                cache_key = hashlib.sha256(raw_key.encode()).hexdigest()

            # Concurrent calls with the same key share one execution
            return await cache_service.get_or_set(
                cache_key, lambda: func(*args, **kwargs), namespace, ttl
            )

        return wrapper

    return decorator
