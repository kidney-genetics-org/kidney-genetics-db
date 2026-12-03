"""
Database initialization module for automatic setup on startup.

This module handles all database initialization tasks including:
- Creating missing tables and views
- Setting up default admin user
- Running evidence aggregation
- Clearing corrupted cache
"""

import asyncio
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.security import get_password_hash, verify_password
from app.db.safe_sql import refresh_score_views, safe_identifier
from app.models.cache import CacheEntry
from app.models.user import User
from app.pipeline.aggregate import update_all_curations

logger = get_logger(__name__)


async def initialize_database(db: Session) -> dict:
    """
    Complete database initialization routine.

    This function performs all necessary initialization steps to ensure
    the database is in a working state after a reset or fresh start.

    Args:
        db: Database session

    Returns:
        dict: Status of initialization steps
    """
    status: dict[str, Any] = {
        "views_created": False,
        "admin_created": False,
        "cache_cleared": False,
        "aggregation_completed": False,
        "errors": [],
    }

    try:
        # Step 1: Create missing views
        await logger.info("Checking and creating database views...")
        await create_database_views(db)
        status["views_created"] = True
        await logger.info("Database views created successfully")

        # Step 2: Create default admin user if not exists
        await logger.info("Checking admin user...")
        admin_created = await create_default_admin(db)
        status["admin_created"] = admin_created
        if admin_created:
            await logger.info("Admin user created successfully")
        else:
            await logger.info("Admin user already exists")

        # Step 2b: Seed annotation sources
        await logger.info("Seeding annotation sources...")
        sources_created = await seed_annotation_sources(db)
        status["sources_seeded"] = sources_created
        if sources_created > 0:
            await logger.info(f"Seeded {sources_created} annotation sources")
        else:
            await logger.info("All annotation sources already exist")

        # Step 3: Prune only expired cache entries (preserve valid L2 entries across restarts)
        await logger.info("Pruning expired cache entries...")
        cache_cleared = await prune_expired_cache(db)
        status["cache_cleared"] = cache_cleared
        await logger.info(f"Expired cache pruned: {cache_cleared} entries removed")

        # Step 4: Check if we need to run evidence aggregation
        await logger.info("Checking if evidence aggregation is needed...")
        aggregation_needed = await check_aggregation_needed(db)

        if aggregation_needed:
            await logger.info("Running evidence aggregation...")
            # Run aggregation in executor to avoid blocking
            loop = asyncio.get_event_loop()
            # Curations copy gene_scores, so refresh it first (#366)
            await loop.run_in_executor(None, refresh_score_views, db)
            result = await loop.run_in_executor(None, update_all_curations, db)
            status["aggregation_completed"] = True
            await logger.info(
                f"Evidence aggregation completed: {result.get('curations_created', 0)} curations created"
            )
        else:
            await logger.info("Evidence aggregation not needed")

    except Exception as e:
        await logger.error(f"Error during database initialization: {str(e)}")
        status["errors"].append(str(e))

    return status


async def create_database_views(db: Session) -> None:
    """
    Create all required database views using the proper definitions.

    Args:
        db: Database session
    """
    try:
        from app.db.views import ALL_VIEWS

        # Check which views already exist (both regular views and materialized views)
        result = db.execute(
            text("""
            SELECT table_name FROM information_schema.views
            WHERE table_schema = 'public'
            UNION
            SELECT matviewname FROM pg_matviews
            WHERE schemaname = 'public'
        """)
        )
        existing_views = {row[0] for row in result.fetchall()}

        # Create missing views in dependency order
        created_count = 0
        for view_def in ALL_VIEWS:
            if view_def.name not in existing_views:
                try:
                    # Use CREATE OR REPLACE for safer operation
                    name = safe_identifier(view_def.name)
                    db.execute(text(f"CREATE OR REPLACE VIEW {name} AS {view_def.sqltext}"))
                    db.commit()  # Commit each view independently
                    created_count += 1
                    await logger.info(f"Created view: {view_def.name}")
                except Exception as e:
                    # CRITICAL: Rollback failed transaction to prevent subsequent errors
                    db.rollback()
                    await logger.warning(
                        f"Could not create view {view_def.name}: {str(e)}",
                        view_name=view_def.name,
                        error_type=type(e).__name__,
                    )

        if created_count > 0:
            await logger.info(f"Created {created_count} missing views")
        else:
            await logger.info("All required views already exist")

    except Exception as e:
        # Rollback any pending transaction
        db.rollback()
        await logger.error(
            "Error creating database views",
            error=str(e),
            error_type=type(e).__name__,
        )
        # Don't raise - allow startup to continue


async def create_default_admin(db: Session) -> bool:
    """
    Create default admin user if it doesn't exist.

    Args:
        db: Database session

    Returns:
        bool: True if admin was created, False if already existed
    """
    from app.core.config import settings

    try:
        # Check if admin exists
        admin = db.query(User).filter(User.username == settings.ADMIN_USERNAME).first()

        if not admin:
            # Create admin user using config values
            admin_user = User(
                email=settings.ADMIN_EMAIL,
                username=settings.ADMIN_USERNAME,
                hashed_password=get_password_hash(settings.ADMIN_PASSWORD.get_secret_value()),
                full_name="Administrator",
                role="admin",
                is_active=True,
                is_verified=True,
                is_admin=True,
            )

            db.add(admin_user)
            db.commit()

            await logger.info(
                "Created default admin user",
                username=settings.ADMIN_USERNAME,
                email=settings.ADMIN_EMAIL,
            )
            return True
        else:
            # Admin exists — check if password reset is requested
            updated = False

            if settings.ADMIN_FORCE_PASSWORD_RESET:
                new_password = settings.ADMIN_PASSWORD.get_secret_value()
                if not verify_password(new_password, admin.hashed_password):
                    admin.hashed_password = get_password_hash(new_password)
                    admin.refresh_token = None  # revoke existing sessions (#290)
                    updated = True
                    await logger.warning(
                        "Admin password updated via ADMIN_FORCE_PASSWORD_RESET. "
                        "Set ADMIN_FORCE_PASSWORD_RESET=False after confirming login.",
                        username=admin.username,
                    )

            # Ensure admin flags are correct
            if admin.role != "admin" or not admin.is_active:
                admin.role = "admin"
                admin.is_active = True
                admin.is_verified = True
                admin.is_admin = True
                updated = True
                await logger.info("Updated existing admin user settings")

            if updated:
                db.commit()

            return False

    except Exception as e:
        db.rollback()
        await logger.error(
            "Error creating admin user",
            error=str(e),
            error_type=type(e).__name__,
            username=settings.ADMIN_USERNAME if hasattr(settings, "ADMIN_USERNAME") else "unknown",
        )
        return False


async def seed_annotation_sources(db: Session) -> int:
    """
    Seed annotation_sources table with all known sources.

    Idempotent: creates only sources that don't already exist.
    Called on every startup to ensure fresh deployments have all sources.

    Returns:
        Number of newly created sources.
    """
    from app.models.gene_annotation import AnnotationSource
    from app.pipeline.annotation_pipeline import AnnotationPipeline

    try:
        pipeline = AnnotationPipeline(db)
        created = 0

        for source_name, source_cls in pipeline.sources.items():
            existing = db.query(AnnotationSource).filter_by(source_name=source_name).first()
            if not existing:
                source_record = AnnotationSource(
                    source_name=source_name,
                    display_name=getattr(source_cls, "display_name", source_name),
                    version=getattr(source_cls, "version", "1.0"),
                    is_active=True,
                    config={},
                )
                db.add(source_record)
                created += 1

        if created:
            db.commit()
            await logger.info(
                "Seeded annotation sources",
                created=created,
                total=len(pipeline.sources),
            )

        return created

    except Exception as e:
        db.rollback()
        await logger.error(
            "Error seeding annotation sources",
            error=str(e),
            error_type=type(e).__name__,
        )
        return 0


async def prune_expired_cache(db: Session) -> int:
    """
    Remove only expired L2 cache entries on startup so valid cached entries survive restarts.

    Args:
        db: Database session

    Returns:
        int: Number of expired cache entries removed
    """
    try:
        result = db.execute(
            text("DELETE FROM cache_entries WHERE expires_at IS NOT NULL AND expires_at <= NOW()")
        )
        count = int(result.rowcount or 0)
        db.commit()
        if count > 0:
            await logger.info("Pruned expired cache entries", count=count)
        return count

    except Exception as e:
        db.rollback()
        await logger.error(
            "Error pruning expired cache entries",
            error=str(e),
            error_type=type(e).__name__,
        )
        return 0


async def clear_cache(db: Session) -> int:
    """
    Clear all cache entries to avoid deserialization errors.

    Args:
        db: Database session

    Returns:
        int: Number of cache entries cleared
    """
    try:
        # Count existing cache entries
        count: int = db.query(CacheEntry).count()

        if count > 0:
            # Clear all cache
            db.query(CacheEntry).delete()
            db.commit()
            await logger.info("Cleared cache entries", count=count)
            return count
        return 0

    except Exception as e:
        db.rollback()
        await logger.error(
            "Error clearing cache",
            error=str(e),
            error_type=type(e).__name__,
        )
        return 0


async def check_aggregation_needed(db: Session) -> bool:
    """
    Check if evidence aggregation needs to be run.

    Args:
        db: Database session

    Returns:
        bool: True if aggregation is needed
    """
    try:
        # Check if we have genes but no curations
        genes_count = cast(int, db.execute(text("SELECT COUNT(*) FROM genes")).scalar() or 0)
        curations_count = cast(
            int, db.execute(text("SELECT COUNT(*) FROM gene_curations")).scalar() or 0
        )

        # Need aggregation if we have genes but no curations
        return bool(genes_count > 0 and curations_count == 0)

    except Exception as e:
        db.rollback()
        await logger.error(
            "Error checking aggregation status",
            error=str(e),
            error_type=type(e).__name__,
        )
        return False


async def verify_database_ready(db: Session) -> dict:
    """
    Verify that the database is ready for use.

    Args:
        db: Database session

    Returns:
        dict: Verification status
    """
    status: dict[str, Any] = {
        "ready": True,
        "genes_count": 0,
        "curations_count": 0,
        "admin_exists": False,
        "views_exist": False,
    }

    try:
        # Check genes
        status["genes_count"] = db.execute(text("SELECT COUNT(*) FROM genes")).scalar() or 0

        # Check curations
        status["curations_count"] = (
            db.execute(text("SELECT COUNT(*) FROM gene_curations")).scalar() or 0
        )

        # Check admin
        admin = db.query(User).filter(User.username == "admin").first()
        status["admin_exists"] = admin is not None

        # Check views
        result = db.execute(
            text("""
            SELECT COUNT(*) FROM information_schema.views
            WHERE table_name IN ('gene_scores')
        """)
        )
        status["views_exist"] = result.scalar() > 0

        # Determine if ready
        status["ready"] = status["views_exist"] and status["admin_exists"]

        if not status["ready"]:
            reasons = []
            if not status["views_exist"]:
                reasons.append("Missing database views")
            if not status["admin_exists"]:
                reasons.append("No admin user")
            status["reason"] = ", ".join(reasons)

    except Exception as e:
        db.rollback()
        status["ready"] = False
        status["error"] = str(e)
        status["error_type"] = type(e).__name__
        await logger.error(
            "Error verifying database readiness",
            error=str(e),
            error_type=type(e).__name__,
        )

    return status
