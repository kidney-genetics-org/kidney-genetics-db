"""
Configuration settings for the application
"""

from typing import Any, Literal

from pydantic import PositiveInt, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        secrets_dir="/run/secrets",
    )

    # Application
    APP_NAME: str = "Kidney Genetics API"
    APP_VERSION: str = "0.36.7"
    DEBUG: bool = False
    SITE_URL: str = "https://kidney-genetics.org"

    # Logging
    LOG_LEVEL: str = "INFO"

    # Database — REQUIRED, no default (must be set via .env or env var)
    DATABASE_URL: SecretStr
    DATABASE_ECHO: bool = False

    # Security - JWT — REQUIRED, no default
    JWT_SECRET_KEY: SecretStr
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Security - Passwords
    PASSWORD_MIN_LENGTH: int = 8
    BCRYPT_ROUNDS: int = 12

    # Security - Account
    MAX_LOGIN_ATTEMPTS: int = 5
    ACCOUNT_LOCKOUT_MINUTES: int = 15

    # Default Admin (for initial setup only) — REQUIRED, no default
    ADMIN_USERNAME: str = "admin"
    ADMIN_EMAIL: str = "admin@kidney-genetics.local"
    ADMIN_PASSWORD: SecretStr
    ADMIN_FORCE_PASSWORD_RESET: bool = False  # Set True to update admin password on next restart

    # Email (SMTP) for password-reset links; no SMTP_HOST means reset by email is off
    SMTP_HOST: str | None = None
    SMTP_PORT: int = 587
    SMTP_SECURITY: Literal["starttls", "ssl", "none"] = "starttls"
    SMTP_USER: str | None = None
    SMTP_PASSWORD: SecretStr | None = None
    SMTP_FROM: str = "Kidney-Genetics <noreply@kidney-genetics.org>"

    # CORS
    BACKEND_CORS_ORIGINS: list[str] = [
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:8000",
    ]

    # Cache System Configuration
    CACHE_ENABLED: bool = True
    CACHE_DEFAULT_TTL: int = 3600  # 1 hour default TTL
    CACHE_MAX_MEMORY_SIZE: int = 1000  # Maximum entries in memory cache
    CACHE_MAX_MEMORY_MB: int = 256  # Maximum estimated size of the memory cache
    CACHE_CLEANUP_INTERVAL: int = 3600  # Cleanup expired entries every hour
    CACHE_REDIS_URL: str | None = None  # Optional Redis URL for future use

    # HTTP Cache settings
    HTTP_CACHE_ENABLED: bool = True
    HTTP_CACHE_DIR: str = ".cache/http"
    HTTP_CACHE_MAX_SIZE_MB: int = 500  # Maximum cache size in MB
    HTTP_CACHE_TTL_DEFAULT: int = 3600  # Default HTTP cache TTL

    # Background Tasks
    AUTO_UPDATE_ENABLED: bool = True

    # Redis & ARQ Task Queue
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_RATE_LIMIT_DB: int = 1  # Separate DB from ARQ (DB 0)
    # Shared secret of the MCP server (header X-KGDB-Service-Token); its reads get their own limit
    MCP_SERVICE_TOKEN: SecretStr | None = None
    ARQ_QUEUE_NAME: str = "kidney_genetics_tasks"
    ARQ_MAX_JOBS: int = 3  # Max concurrent jobs per worker
    ARQ_JOB_TIMEOUT: PositiveInt = 21600  # Max seconds per job; annotation runs need the 6 h
    USE_ARQ_WORKER: bool = False  # Feature flag: True = use ARQ, False = use in-process tasks

    # STRING-DB Configuration
    STRING_VERSION: str = "12.0"
    STRING_MIN_SCORE: int = 400
    # Unused: all kidney partners are stored. Kept so existing .env files still load (extra=forbid)
    STRING_MAX_INTERACTIONS_STORED: int = 30
    STRING_DATA_DIR: str = "./data/string/v12.0"
    STRING_CACHE_TTL_DAYS: int = 30

    # Gene Normalization
    # Unused, accepted for existing .env files
    HGNC_BATCH_SIZE: int = 50
    HGNC_RETRY_ATTEMPTS: int = 3
    HGNC_CACHE_ENABLED: bool = True

    # Configuration System
    CONFIG_DIR: str = "./config"  # Directory for YAML configuration files
    ENVIRONMENT: str = "dev"  # Environment: dev, staging, prod

    # API Keys (optional)
    OPENAI_API_KEY: SecretStr | None = None
    NCBI_API_KEY: SecretStr | None = None  # NCBI eUtils: 10 instead of 3 requests per second

    # Zenodo DOI Integration
    ZENODO_API_TOKEN: SecretStr | None = None  # Personal access token from zenodo.org
    ZENODO_SANDBOX: bool = True  # True = sandbox.zenodo.org, False = zenodo.org
    ZENODO_COMMUNITY: str | None = None  # Optional community identifier

    # Gene Curator Federation & Comment Bridge (all optional; degrades gracefully when unset)
    GENE_CURATOR_BASE_URL: str | None = None  # Backend-to-backend API base URL
    GENE_CURATOR_PUBLIC_URL: str | None = None  # Browser-facing URL (defaults to BASE_URL)
    GENE_CURATOR_SCOPE_ID: str | None = None  # kidney-genetics scope UUID in Gene Curator
    GENE_CURATOR_SERVICE_TOKEN: SecretStr | None = None  # Optional PAT (comments & provisioning)
    GENE_CURATOR_ADMIN_EMAIL: str | None = None  # Optional admin login for session-gated scopes
    GENE_CURATOR_ADMIN_PASSWORD: SecretStr | None = None
    GENE_CURATOR_OAUTH_CLIENT_ID: str | None = None  # OAuth 2.1 + PKCE client id for SSO
    GENE_CURATOR_OAUTH_CLIENT_SECRET: SecretStr | None = None
    GENE_CURATOR_OAUTH_REDIRECT_URI: str | None = (
        None  # Defaults to {SITE_URL}/api/auth/oauth/gene-curator/callback
    )
    GENE_CURATOR_OAUTH_SCOPES: str = "openid profile email"

    # Data release exports (JSON snapshots); must be on persistent storage
    EXPORT_DIR: str = "exports"

    # Backup Configuration
    BACKUP_DIR: str = "backups"  # Directory for backup files
    BACKUP_RETENTION_DAYS: int = 7  # How long to keep backups
    BACKUP_COMPRESSION_LEVEL: int = 6  # 0-9 for gzip compression
    BACKUP_PARALLEL_JOBS: int = 2  # Unused, accepted for existing .env files
    BACKUP_MAX_SIZE_GB: int = 100  # Alert if backup exceeds this size

    # Unused except POSTGRES_PASSWORD: backups connect to the database in DATABASE_URL
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "kidney_user"
    POSTGRES_PASSWORD: SecretStr
    POSTGRES_DB: str = "kidney_genetics"

    @property
    def secure_cookies(self) -> bool:
        """Whether cookies need HTTPS: everywhere but in development and tests."""
        return self.ENVIRONMENT not in ("dev", "development", "test")

    @model_validator(mode="before")
    @classmethod
    def skip_datasource_overrides(cls, data: dict[str, Any]) -> dict[str, Any]:
        # KG_* lines in .env belong to datasource_config.py; other unknown names stay errors
        return {k: v for k, v in data.items() if not k.lower().startswith("kg_")}

    @field_validator("DATABASE_URL")
    @classmethod
    def pin_database_driver(cls, v: SecretStr) -> SecretStr:
        # SQLAlchemy 2.1 maps bare postgresql:// to psycopg 3; the app runs on psycopg2
        url = v.get_secret_value()
        if url.startswith("postgresql://"):
            return SecretStr("postgresql+psycopg2://" + url.removeprefix("postgresql://"))
        return v

    @field_validator("JWT_SECRET_KEY")
    @classmethod
    def validate_jwt_secret(cls, v: SecretStr) -> SecretStr:
        secret = v.get_secret_value()
        if len(secret) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters")
        placeholders = {"change_this_to_a_secure_secret_key", "changeme", "secret"}
        if secret.lower() in placeholders:
            raise ValueError("JWT_SECRET_KEY must not be a placeholder value")
        return v


# Create settings instance
settings = Settings()
