"""
User model for authentication
"""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship, validates

from app.models.base import Base, TimestampMixin

# Not for people: system names, and the account that Gene Curator imports belong to
RESERVED_USERNAMES = frozenset({"admin", "root", "administrator", "system", "gene-curator-import"})

# Roles that may review, lowest first: the assignment pool and the reviewer endpoints use this
REVIEWER_ROLES = ("reviewer", "curator", "admin")


class User(Base, TimestampMixin):
    """User model with comprehensive authentication fields"""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "clinical_groups IS NULL OR jsonb_typeof(clinical_groups) = 'array'",
            name="ck_users_clinical_groups",
        ),
    )

    # Primary fields
    id = Column(BigInteger, primary_key=True)
    email = Column(String(255), unique=True, index=True, nullable=False)
    username = Column(String(50), unique=True, index=True, nullable=False)
    hashed_password = Column(String(255), nullable=False)
    full_name = Column(String(255), nullable=True)
    orcid = Column(String(19), nullable=True)
    affiliation = Column(String(300), nullable=True)
    display_consent = Column(Boolean, default=False, server_default="false", nullable=False)
    clinical_groups = Column(JSONB(none_as_null=True), nullable=True)

    # Role and permissions
    role = Column(
        String(20), default="viewer", nullable=False, index=True
    )  # admin, curator, reviewer, viewer
    permissions = Column(JSON, nullable=True)  # Computed from role

    # Account status
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    is_verified = Column(Boolean, default=False, nullable=False)
    is_admin = Column(Boolean, default=False)  # Legacy field, kept for compatibility

    # Login tracking
    last_login = Column(DateTime(timezone=True), nullable=True)
    failed_login_attempts = Column(Integer, default=0, nullable=False)
    locked_until = Column(DateTime(timezone=True), nullable=True)

    # Token fields
    refresh_token = Column(Text, nullable=True)  # SHA-256 of the token, never the token
    password_reset_token = Column(String(255), nullable=True)
    password_reset_expires = Column(DateTime(timezone=True), nullable=True)
    email_verification_token = Column(String(255), nullable=True)

    # Relationships
    # The foreign key is ON DELETE SET NULL: do not load a deleted user's log rows to clear them
    logs = relationship("SystemLog", back_populates="user", passive_deletes=True)

    @validates("email")
    def _lowercase_email(self, _key: str, value: str) -> str:
        """Store new addresses in lower case; older rows are matched case-insensitively."""
        return value.strip().lower() if value else value

    def __repr__(self) -> str:
        return f"<User(username='{self.username}', email='{self.email}', role='{self.role}')>"

    def get_permissions(self) -> list[str]:
        """Get user permissions based on role"""
        role_permissions = {
            "admin": [
                "users:read",
                "users:write",
                "users:delete",
                "genes:read",
                "genes:write",
                "genes:delete",
                "annotations:read",
                "annotations:write",
                "annotations:delete",
                "ingestion:run",
                "cache:manage",
                "logs:read",
                "system:manage",
            ],
            "curator": [
                "genes:read",
                "genes:write",
                "annotations:read",
                "annotations:write",
                "ingestion:run",
            ],
            "reviewer": ["genes:read", "annotations:read", "reviews:write"],
            "viewer": ["genes:read", "annotations:read"],
        }
        return role_permissions.get(self.role, [])
