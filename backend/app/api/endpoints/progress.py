"""
API endpoints for data source progress monitoring
OPTIMIZED: Uses event-driven pub/sub pattern instead of database polling
"""

import asyncio
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_db, release_connection
from app.api.endpoints.auth import get_current_user
from app.core.database import SessionLocal
from app.core.datasource_config import (
    DATA_SOURCE_CONFIG,
    INTERNAL_PROCESS_CONFIG,
    get_auto_update_sources,
    get_internal_process_config,
)
from app.core.dependencies import require_admin
from app.core.events import EventTypes, event_bus
from app.core.exceptions import DataSourceError, ResourceConflictError
from app.core.logging import get_logger
from app.core.responses import ResponseBuilder
from app.models.progress import DataSourceProgress, SourceStatus
from app.models.user import User

logger = get_logger(__name__)

router = APIRouter()


# Store active WebSocket connections with event-driven updates
class ConnectionManager:
    def __init__(self) -> None:
        self.active_connections: list[WebSocket] = []
        # Subscribe to progress events on initialization
        self._setup_event_subscriptions()

    def _setup_event_subscriptions(self) -> None:
        """Setup subscriptions to event bus"""
        event_bus.subscribe(EventTypes.PROGRESS_UPDATE, self._handle_progress_update)
        event_bus.subscribe(EventTypes.TASK_STARTED, self._handle_task_started)
        event_bus.subscribe(EventTypes.TASK_COMPLETED, self._handle_task_completed)
        event_bus.subscribe(EventTypes.TASK_FAILED, self._handle_task_failed)

    async def _handle_progress_update(self, data: dict[str, Any]) -> None:
        """Handle progress updates from event bus - NO MORE POLLING!"""
        # Wrap single update in array for frontend compatibility
        data_array = [data] if isinstance(data, dict) else data
        await self.broadcast({"type": "progress_update", "data": data_array})

    async def _handle_task_started(self, data: dict[str, Any]) -> None:
        """Handle task started events"""
        await self.broadcast({"type": "task_started", "data": data})

    async def _handle_task_completed(self, data: dict[str, Any]) -> None:
        """Handle task completed events"""
        await self.broadcast({"type": "task_completed", "data": data})

    async def _handle_task_failed(self, data: dict[str, Any]) -> None:
        """Handle task failed events"""
        await self.broadcast({"type": "task_failed", "data": data})

    async def connect(self, websocket: WebSocket) -> None:
        self.active_connections.append(websocket)
        await logger.info("WebSocket connected", total_connections=len(self.active_connections))

    def disconnect(self, websocket: WebSocket) -> None:
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        logger.sync_info("WebSocket disconnected", total_connections=len(self.active_connections))

    async def broadcast(self, message: dict[str, Any]) -> None:
        """Broadcast message concurrently to all connected clients with per-socket timeout."""
        if not self.active_connections:
            return  # No connections to broadcast to

        conns = list(self.active_connections)
        open_conns: list[WebSocket] = []
        disconnected: list[WebSocket] = []

        for conn in conns:
            if conn.client_state.value == 1:  # 1 = CONNECTED state
                open_conns.append(conn)
            else:
                disconnected.append(conn)

        if open_conns:
            results = await asyncio.gather(
                *(asyncio.wait_for(c.send_json(message), timeout=5.0) for c in open_conns),
                return_exceptions=True,
            )
            for conn, result in zip(open_conns, results, strict=True):
                if isinstance(result, BaseException):
                    if isinstance(result, asyncio.TimeoutError):
                        await logger.warning(
                            "WebSocket send timed out during broadcast",
                            message_type=message.get("type"),
                        )
                    elif isinstance(result, WebSocketDisconnect):
                        await logger.warning(
                            "Client disconnected during broadcast",
                            total_connections=max(0, len(self.active_connections) - 1),
                        )
                    elif isinstance(result, RuntimeError) and (
                        "websocket.send" in str(result).lower()
                        or "websocket.close" in str(result).lower()
                    ):
                        await logger.warning(
                            "Attempted to send to closed websocket",
                            message_type=message.get("type"),
                        )
                    else:
                        await logger.error(
                            "Unexpected error sending to websocket",
                            error=(
                                result if isinstance(result, Exception) else Exception(str(result))
                            ),
                            error_type=type(result).__name__,
                        )
                    disconnected.append(conn)

        # Clean up disconnected or timed-out connections
        for conn in disconnected:
            if conn in self.active_connections:
                self.active_connections.remove(conn)

        if disconnected:
            await logger.info(
                "Cleaned up disconnected websockets",
                cleaned=len(disconnected),
                remaining=len(self.active_connections),
            )


manager = ConnectionManager()


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """
    WebSocket endpoint for real-time progress updates (admin only)

    The client authenticates with a first message ``{"type": "auth", "token": ...}``,
    keeping the token out of the URL (request logs record query params). Updates are
    then pushed through event bus subscriptions; the socket holds no DB connection.
    """
    await websocket.accept()
    try:
        message = await asyncio.wait_for(websocket.receive_json(), timeout=10.0)
        token = message.get("token") if isinstance(message, dict) else None
        with SessionLocal() as db:
            require_admin(await get_current_user(token if isinstance(token, str) else "", db))
            initial_status = {
                "type": "initial_status",
                "data": await run_in_threadpool(_formatted_status, db),
            }
    except WebSocketDisconnect:
        return
    except (asyncio.TimeoutError, ValueError, KeyError, HTTPException):
        await websocket.close(code=4401, reason="Admin authentication required")
        return

    await manager.connect(websocket)
    try:
        await websocket.send_json(initial_status)

        # NO MORE POLLING! Just keep connection alive
        # Updates will be pushed through event bus subscriptions
        while True:
            # Wait for client messages (ping/pong or commands)
            try:
                # Use receive_text with a timeout for keepalive
                await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=30.0,  # 30 second timeout for keepalive
                )
            except asyncio.TimeoutError:
                # Send a ping to keep connection alive
                await websocket.send_json({"type": "ping"})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        await logger.error("WebSocket error", error=e)
    finally:
        manager.disconnect(websocket)


def _formatted_status(db: Session) -> list[dict[str, Any]]:
    """All configured source statuses with category and display metadata."""
    all_progress = db.query(DataSourceProgress).order_by(DataSourceProgress.source_name).all()

    automated_sources = get_auto_update_sources()
    all_configured_sources = list(DATA_SOURCE_CONFIG.keys())
    internal_processes = list(INTERNAL_PROCESS_CONFIG.keys())

    formatted_data = []
    for p in all_progress:
        # Skip obsolete entries
        if p.source_name not in all_configured_sources and p.source_name not in internal_processes:
            continue

        status_dict = p.to_dict()

        # Add same category and metadata as REST API
        if p.source_name in automated_sources:
            status_dict["category"] = "data_source"
        elif p.source_name in all_configured_sources:
            status_dict["category"] = "hybrid_source"
        elif p.source_name in internal_processes:
            status_dict["category"] = "internal_process"
            # Add proper display metadata for internal processes
            process_config = get_internal_process_config(p.source_name)
            if process_config:
                status_dict["display_name"] = process_config["display_name"]
                status_dict["description"] = process_config["description"]
                status_dict["icon"] = process_config["icon"]
        else:
            status_dict["category"] = "other"
        formatted_data.append(status_dict)
    release_connection(db)
    return formatted_data


def _find_progress(db: Session, source_name: str) -> DataSourceProgress:
    """Progress row of a source. Blocking; the row stays readable without a connection."""
    progress = db.query(DataSourceProgress).filter_by(source_name=source_name).first()
    release_connection(db)
    if not progress:
        raise DataSourceError(source_name, "status_check", "Source not found")
    return progress


@router.get("/status")
def get_all_status(db: Session = Depends(get_db)) -> dict[str, Any]:
    """
    Get current status of all data sources

    Returns:
        List of status dictionaries for all data sources
    """
    result = _formatted_status(db)

    # Count only actual data sources (not internal processes)
    data_source_count = len(
        [r for r in result if r["category"] in ["data_source", "hybrid_source"]]
    )

    return ResponseBuilder.build_success_response(
        data=result,
        meta={
            "total_sources": data_source_count,  # Only count actual data sources
            "total_entries": len(result),  # Total entries including internal processes
        },
    )


@router.get("/status/{source_name}")
def get_source_status(source_name: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """
    Get status of a specific data source

    Args:
        source_name: Name of the data source

    Returns:
        Status dictionary for the specified source
    """
    progress = _find_progress(db, source_name)

    return ResponseBuilder.build_success_response(
        data=progress.to_dict(), meta={"source_name": source_name}
    )


@router.post("/trigger/{source_name}", dependencies=[Depends(require_admin)])
async def trigger_update(
    source_name: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Trigger an update for a specific data source

    Args:
        source_name: Name of the data source to update

    Returns:
        Status message
    """
    await logger.info(
        "Admin action: Source triggered",
        user_id=current_user.id,
        username=current_user.username,
        source_name=source_name,
    )
    await logger.info("API trigger endpoint called", source_name=source_name)

    from app.core.background_tasks import task_manager

    await logger.debug("Imported task_manager", task_manager=str(task_manager))

    progress = await run_in_threadpool(_find_progress, db, source_name)

    if progress.status == SourceStatus.running:
        await logger.warning("Source already running", source_name=source_name)
        return ResponseBuilder.build_success_response(
            data={"status": "already_running", "message": f"{source_name} is already running"}
        )

    # Trigger the update in background
    await logger.info(
        "About to call task_manager.run_source",
        source_name=source_name,
        task_manager_type=str(type(task_manager)),
    )

    try:
        await task_manager.run_source(source_name)
    except Exception as e:
        await logger.error("Exception starting source update", error=e, source_name=source_name)
        raise

    await logger.info("Returning success response", source_name=source_name)
    return ResponseBuilder.build_success_response(
        data={"status": "triggered", "message": f"Update triggered for {source_name}"},
        meta={"source_name": source_name},
    )


@router.post("/pause/{source_name}", dependencies=[Depends(require_admin)])
async def pause_source(
    source_name: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Pause a running data source update

    Args:
        source_name: Name of the data source to pause

    Returns:
        Status message
    """
    await logger.info(
        "Admin action: Source paused",
        user_id=current_user.id,
        username=current_user.username,
        source_name=source_name,
    )

    def pause() -> dict[str, Any] | None:
        """The paused progress, or None if the source is not running."""
        progress = _find_progress(db, source_name)
        if progress.status != SourceStatus.running:
            return None
        progress.status = SourceStatus.paused
        progress.current_operation = "Paused by user"
        db.commit()
        paused = progress.to_dict()
        release_connection(db)
        return paused

    paused = await run_in_threadpool(pause)
    if paused is None:
        return ResponseBuilder.build_success_response(
            data={"status": "not_running", "message": f"{source_name} is not running"}
        )

    # Broadcast update - now in async context so this works
    await manager.broadcast({"type": "status_change", "source": source_name, "data": paused})

    return ResponseBuilder.build_success_response(
        data={"status": "paused", "message": f"{source_name} has been paused"}
    )


@router.post("/resume/{source_name}", dependencies=[Depends(require_admin)])
async def resume_source(
    source_name: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> dict[str, Any]:
    """
    Resume a paused data source update

    Args:
        source_name: Name of the data source to resume

    Returns:
        Status message
    """
    await logger.info(
        "Admin action: Source resumed",
        user_id=current_user.id,
        username=current_user.username,
        source_name=source_name,
    )

    from app.core.background_tasks import task_manager

    progress = await run_in_threadpool(_find_progress, db, source_name)

    if progress.status != SourceStatus.paused:
        return ResponseBuilder.build_success_response(
            data={"status": "not_paused", "message": f"{source_name} is not paused"}
        )

    if source_name == "annotation_pipeline":
        from app.pipeline.annotation_pipeline import pipeline_run_active

        def run_active() -> bool:
            active = pipeline_run_active(db)
            release_connection(db)
            return active

        if await run_in_threadpool(run_active):
            # Sources started before the pause are still finishing (#359)
            raise ResourceConflictError(
                "annotation_pipeline", "is still finishing sources started before the pause"
            )

    # Resume the update (run_source spawns its own tracked task or ARQ job)
    # in the mode its checkpoint was written in: a full run must not continue as a smart one
    mode = (progress.progress_metadata or {}).get("mode") or "smart"
    await task_manager.run_source(source_name, resume=True, mode=mode)

    return ResponseBuilder.build_success_response(
        data={"status": "resumed", "message": f"{source_name} has been resumed"}
    )


@router.get("/dashboard")
def get_dashboard_data(db: Session = Depends(get_db)) -> dict[str, Any]:
    """
    Get dashboard data with summary statistics

    Returns:
        Dashboard data including overall statistics and source statuses
    """
    all_progress = db.query(DataSourceProgress).all()
    release_connection(db)

    # Calculate overall statistics
    total_sources = len(all_progress)
    running_sources = sum(1 for p in all_progress if p.status == SourceStatus.running)
    completed_sources = sum(1 for p in all_progress if p.status == SourceStatus.completed)
    failed_sources = sum(1 for p in all_progress if p.status == SourceStatus.failed)

    total_items_processed = sum(p.items_processed for p in all_progress)
    total_items_added = sum(p.items_added for p in all_progress)
    total_items_updated = sum(p.items_updated for p in all_progress)
    total_items_failed = sum(p.items_failed for p in all_progress)

    dashboard_data = {
        "summary": {
            "total_sources": total_sources,
            "running": running_sources,
            "completed": completed_sources,
            "failed": failed_sources,
            "total_items_processed": total_items_processed,
            "total_items_added": total_items_added,
            "total_items_updated": total_items_updated,
            "total_items_failed": total_items_failed,
        },
        "sources": [p.to_dict() for p in all_progress],
    }

    return ResponseBuilder.build_success_response(
        data=dashboard_data, meta={"last_update": datetime.utcnow().isoformat()}
    )
