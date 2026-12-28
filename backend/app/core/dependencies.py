"""
FastAPI dependencies for authentication and authorization
"""

from collections.abc import Callable

from fastapi import Depends, HTTPException, status

from app.api.endpoints.auth import get_current_user
from app.models.user import REVIEWER_ROLES, User

# Role-based dependencies


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    """
    Require admin role for endpoint access.
    """
    if current_user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return current_user


def require_curator(current_user: User = Depends(get_current_user)) -> User:
    """
    Require curator role or higher for endpoint access.
    """
    if current_user.role not in ["admin", "curator"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Curator access required")
    return current_user


def require_reviewer(current_user: User = Depends(get_current_user)) -> User:
    """Require a role that can be assigned reviews: reviewer, curator or admin."""
    if current_user.role not in REVIEWER_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Reviewer access required"
        )
    return current_user


def require_any_role(*roles: str) -> Callable[..., User]:
    """
    Factory function to require any of the specified roles.
    """

    def check_role(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"One of these roles required: {', '.join(roles)}",
            )
        return current_user

    return check_role


# Permission-based dependencies


def require_permission(permission: str) -> Callable[..., User]:
    """
    Factory function to require a specific permission.
    """

    def check_permission(current_user: User = Depends(get_current_user)) -> User:
        user_permissions = current_user.get_permissions()
        if permission not in user_permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=f"Permission required: {permission}"
            )
        return current_user

    return check_permission


# Export commonly used dependencies for convenience
__all__ = [
    "require_admin",
    "require_curator",
    "require_reviewer",
    "require_any_role",
    "require_permission",
    "get_current_user",
]
