"""
Application startup functions

This module handles dynamic initialization tasks that should run on app startup,
including data source registration and system health checks.
"""

import asyncio
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from sqlalchemy import and_, or_

from app.core.config import settings
from app.core.database import get_db
from app.core.datasource_config import DATA_SOURCE_CONFIG
from app.core.logging import get_logger
from app.models.progress import INTERRUPTED, DataSourceProgress, SourceStatus

logger = get_logger(__name__)


def register_data_sources() -> None:
    """
    Register all configured data sources in the database if they don't exist.

    This ensures that progress tracking records exist for all data sources
    without requiring manual database seeding or migrations.
    """
    logger.sync_info("Registering data sources...")

    db = next(get_db())
    try:
        registered_count = 0
        updated_count = 0

        for source_name, config in DATA_SOURCE_CONFIG.items():
            # Check if progress record exists
            existing = db.query(DataSourceProgress).filter_by(source_name=source_name).first()

            if existing:
                # Update metadata if configuration has changed. Everything else in there is a
                # run's checkpoint (PubTator: last_page, run_started_at, dirty, ...) and must
                # survive the restart, or the interrupted run starts over.
                current_metadata = existing.progress_metadata or {}

                # New configuration metadata
                new_metadata = {
                    "auto_update": config.get("auto_update", False),
                    "priority": config.get("priority", 999),
                    "display_name": config.get("display_name", source_name),
                    "description": config.get("description", ""),
                    "url": config.get("url"),
                    "documentation_url": config.get("documentation_url"),
                }

                # Only update if config portion changed
                config_changed = any(current_metadata.get(k) != v for k, v in new_metadata.items())

                if config_changed:
                    existing.progress_metadata = {**current_metadata, **new_metadata}
                    existing.updated_at = datetime.now(timezone.utc)
                    updated_count += 1
                    logger.sync_debug(
                        f"Updated metadata for {source_name} (preserved checkpoint)",
                        source=source_name,
                        action="metadata_update",
                    )
            else:
                # Create new progress record
                progress_record = DataSourceProgress(
                    source_name=source_name,
                    status=SourceStatus.idle,
                    progress_metadata={
                        "auto_update": config.get("auto_update", False),
                        "priority": config.get("priority", 999),
                        "display_name": config.get("display_name", source_name),
                        "description": config.get("description", ""),
                        "url": config.get("url"),
                        "documentation_url": config.get("documentation_url"),
                    },
                )
                db.add(progress_record)
                registered_count += 1
                logger.sync_debug(
                    f"Registered new data source: {source_name}",
                    source=source_name,
                    action="register_new",
                )

        db.commit()

        if registered_count > 0 or updated_count > 0:
            logger.sync_info(
                "Data source registration complete",
                registered_count=registered_count,
                updated_count=updated_count,
            )
        else:
            logger.sync_info("All data sources already registered and up-to-date")

    except Exception as e:
        logger.sync_error("Failed to register data sources", error=e)
        db.rollback()
        raise
    finally:
        db.close()


def reset_stale_running_status(running_in_worker: Collection[str] = ()) -> None:
    """
    Reset any data sources with 'running' status to 'paused' on startup.

    This handles the case where the server was restarted while a data source
    was actively running. Since tasks don't survive restarts, we need to
    reset the status so users know the task needs to be manually resumed.

    Args:
        running_in_worker: Sources with a live ARQ job, which a web restart does not touch
    """
    logger.sync_info("Checking for stale running statuses...")

    db = next(get_db())
    try:
        # Runs that were active; no task survives a restart
        running_sources = (
            db.query(DataSourceProgress)
            .filter(
                or_(
                    DataSourceProgress.status == SourceStatus.running,
                    and_(
                        DataSourceProgress.status == SourceStatus.paused,
                        DataSourceProgress.completed_at.is_(None),
                    ),
                ),
                DataSourceProgress.source_name.not_in(list(running_in_worker)),
            )
            .all()
        )

        if running_sources:
            for source in running_sources:
                if source.status == SourceStatus.paused:
                    # Paused, but the server stopped before the run did
                    source.completed_at = datetime.now(timezone.utc)
                    continue
                logger.sync_warning(
                    "Found stale running status, resetting to paused",
                    source_name=source.source_name,
                    old_status=str(source.status),
                    current_page=source.current_page,
                    progress_percentage=source.progress_percentage,
                )
                source.status = SourceStatus.paused
                source.current_operation = f"{INTERRUPTED}: server restarted"
                source.updated_at = datetime.now(timezone.utc)
                source.completed_at = source.updated_at  # no task survives a restart (#359)

            db.commit()
            logger.sync_info(
                "Reset stale running statuses",
                count=len(running_sources),
                sources=[s.source_name for s in running_sources],
            )
        else:
            logger.sync_info("No stale running statuses found")

    except Exception as e:
        logger.sync_error("Failed to reset stale running statuses", error=e)
        db.rollback()
        # Don't re-raise - this is a non-critical cleanup task
    finally:
        db.close()


def cleanup_orphaned_sources() -> None:
    """
    Remove progress records for data sources that are no longer configured.

    This helps keep the database clean when data sources are removed from
    the application configuration.
    """
    logger.sync_info("Cleaning up orphaned data source records...")

    db = next(get_db())
    try:
        configured_sources = set(DATA_SOURCE_CONFIG.keys())

        # Find progress records for sources not in current config
        orphaned = (
            db.query(DataSourceProgress)
            .filter(~DataSourceProgress.source_name.in_(configured_sources))
            .all()
        )

        if orphaned:
            orphaned_names = [record.source_name for record in orphaned]
            logger.sync_warning("Found orphaned data source records", orphaned_names=orphaned_names)

            # Don't automatically delete - log for manual review
            logger.sync_warning(
                "Orphaned records found but not automatically removed",
                action_required="Review and manually remove if no longer needed",
            )
        else:
            logger.sync_info("No orphaned data source records found")

    except Exception as e:
        logger.sync_error("Failed to cleanup orphaned sources", error=e)
        raise
    finally:
        db.close()


def validate_dependencies() -> None:
    """
    Validate that all required dependencies and settings are available.

    This helps identify configuration issues early in the startup process.
    """
    logger.sync_info("Validating application dependencies...")

    try:
        from app.core.datasource_config import ANNOTATION_SOURCE_CONFIG, get_source_parameter

        # Validate required API URLs from datasource config
        required_urls = {
            "PubTator API": get_source_parameter("PubTator", "api_url"),
            "PanelApp UK API": get_source_parameter("PanelApp", "uk_api_url"),
            "PanelApp AU API": get_source_parameter("PanelApp", "au_api_url"),
            "HPO API": get_source_parameter("HPO", "api_url"),
        }

        # HGNC is an annotation source, not a data source
        hgnc_config = ANNOTATION_SOURCE_CONFIG.get("hgnc", {})
        if hgnc_config:
            hgnc_url = hgnc_config.get("base_url")
            required_urls["HGNC API"] = hgnc_url

        for source_name, url in required_urls.items():
            if not url or not url.startswith("http"):
                logger.sync_warning(
                    f"Invalid {source_name} URL: {url}", source_name=source_name, url=url
                )

        # Test cache service initialization
        try:
            from app.core.cache_service import get_cache_service

            cache = get_cache_service()
            logger.sync_info("Cache service initialized", enabled=cache.enabled)
        except Exception as e:
            logger.sync_error("Cache service initialization failed", error=e)

        # Test HTTP client initialization
        try:
            from app.core.cached_http_client import get_cached_http_client

            get_cached_http_client()
            logger.sync_info("HTTP client initialized successfully")
        except Exception as e:
            logger.sync_error("HTTP client initialization failed", error=e)

        logger.sync_info("Dependency validation completed")

    except Exception as e:
        logger.sync_error("Dependency validation failed", error=e)
        # Don't re-raise - log the issue but continue startup


def _connect_arq() -> dict[str, str]:
    """
    Check that ARQ mode can work and get the worker's active jobs (source name -> job ID).

    Runs its own event loop in a thread, because the caller is sync code on the app's loop.
    """
    from app.core.arq_client import check_arq_connection

    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, check_arq_connection()).result()


def _follow_arq_jobs(jobs: dict[str, str]) -> None:
    """Pick up worker jobs that outlived the previous web process."""
    from app.core.background_tasks import task_manager

    for source_name, job_id in jobs.items():
        task_manager.follow_arq_job(source_name, job_id)


def run_startup_tasks() -> None:
    """
    Run all startup tasks for the application.

    This is the main entry point called from the FastAPI startup event.

    Raises:
        RuntimeError: If USE_ARQ_WORKER is set but Redis cannot be reached
    """
    logger.sync_info("Running application startup tasks...")

    # Outside the try below: without its queue, ARQ mode must not start half-working
    arq_jobs = _connect_arq() if settings.USE_ARQ_WORKER else {}

    try:
        # Initialize database first (views, admin user, cache cleanup)
        from app.core.database_init import initialize_database

        db = next(get_db())
        try:
            # Check if there's already an event loop running
            try:
                loop = asyncio.get_running_loop()
                # If we're in an async context, can't use run_until_complete
                # Skip database init in async context - it will be handled on startup
                logger.sync_info(
                    "Skipping database init in async context - will be handled by startup event"
                )
            except RuntimeError:
                # No loop running, we can create one
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    init_status = loop.run_until_complete(initialize_database(db))
                    logger.sync_info(
                        "Database initialization completed",
                        views_created=init_status.get("views_created"),
                        admin_created=init_status.get("admin_created"),
                        cache_cleared=init_status.get("cache_cleared"),
                        aggregation_completed=init_status.get("aggregation_completed"),
                    )
                finally:
                    loop.close()
        finally:
            db.close()

        # Validate dependencies
        validate_dependencies()

        # Register data sources
        register_data_sources()

        # Reset any stale 'running' statuses (from interrupted tasks)
        reset_stale_running_status(running_in_worker=arq_jobs)
        _follow_arq_jobs(arq_jobs)

        # Cleanup orphaned records
        cleanup_orphaned_sources()

        from app.services.backup_service import remove_stale_restore_dirs

        remove_stale_restore_dirs()

        logger.sync_info("Application startup tasks completed successfully")

    except Exception as e:
        logger.sync_error("Startup tasks failed", error=str(e), traceback=True)
        import traceback

        traceback.print_exc()  # Print full traceback for debugging
        # Don't re-raise - allow app to start even if startup tasks fail
        # This prevents the app from failing to start due to database issues
