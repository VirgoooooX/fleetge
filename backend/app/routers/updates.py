"""Update check router — run manual checks, get cached results."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlmodel import Session

from app.auth.handler import get_current_user
from app.database import get_session
from app.models import AuditLog
from app.schemas import (
    UpdateCheckIgnoreRequest,
    UpdateCheckIgnoreResponse,
    UpdateCheckResult,
    UpdateCheckRunResponse,
)
from app.services.snapshot import IGNORED_UPDATE_STATUS, snapshot_manager

router = APIRouter(
    prefix="/api",
    tags=["update_checks"],
    dependencies=[Depends(get_current_user)],
)


@router.get("/update-checks", response_model=list[UpdateCheckResult])
async def get_update_checks(
    response: Response,
    include_failures: bool = Query(default=False),
):
    """Return cached update check results for all hosts.

    Results are refreshed every 12h by default by the background task,
    or immediately by POST /api/update-checks/run.
    """
    response.headers["X-Update-Check-Running"] = (
        "1" if snapshot_manager.is_update_check_running() else "0"
    )
    return snapshot_manager.get_update_check_results(include_failures=include_failures)


@router.post("/update-checks/run", response_model=UpdateCheckRunResponse)
async def run_manual_update_check(
    request: Request,
    include_failures: bool = Query(default=False),
    session: Session = Depends(get_session),
    username: str = Depends(get_current_user),
):
    """Trigger a fresh update check for all hosts.

    Returns ``started=True`` with fresh results when this call ran the sweep,
    or ``started=False`` with the current cache when a manual sweep is already
    in flight — the second trigger is coalesced rather than queued, so it never
    doubles registry traffic. The frontend should treat ``started=False`` as
    "results are still being computed; showing the last known state".

    This may take a while depending on the number of images.
    """
    started, results = await snapshot_manager.try_refresh_update_checks_now(
        include_failures=include_failures
    )

    log = AuditLog(
        user=username,
        action="update_checks.run",
        result="success",
        detail=(
            "Manual update check ran" if started
            else "Manual update check skipped: another run is in progress"
        ),
        ip_address=request.client.host if request.client else None,
    )
    session.add(log)
    session.commit()

    return UpdateCheckRunResponse(started=started, results=results)


@router.put(
    "/hosts/{host_id}/update-checks/ignore",
    response_model=UpdateCheckIgnoreResponse,
)
async def set_image_update_ignored(
    host_id: str,
    payload: UpdateCheckIgnoreRequest,
    request: Request,
    session: Session = Depends(get_session),
    username: str = Depends(get_current_user),
):
    """Enable or disable background update checks for one image on one host."""
    snap = snapshot_manager.get_snapshot(host_id)
    if snap is None or snap.host_config is None:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' not found")

    changed = snapshot_manager.set_image_update_ignored(
        host_id,
        payload.image,
        payload.ignored,
    )
    if not payload.ignored and changed and any(c.image == payload.image for c in snap.containers):
        snapshot_manager._schedule_update_checks(host_id, snap, {payload.image})

    log = AuditLog(
        user=username,
        action="update_checks.ignore",
        host_id=host_id,
        result="success",
        detail=f"image={payload.image}; ignored={payload.ignored}",
        ip_address=request.client.host if request.client else None,
    )
    session.add(log)
    session.commit()

    return UpdateCheckIgnoreResponse(
        host_id=host_id,
        image=payload.image,
        ignored=payload.ignored,
        status=IGNORED_UPDATE_STATUS if payload.ignored else None,
    )
