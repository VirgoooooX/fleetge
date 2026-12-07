"""Host management API router — list, create, update, delete, test connections, and manage stack icons."""

import os
import re
import json
import logging
import time
import base64
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select, delete

from app.auth.handler import require_admin
from app.database import get_session, engine
from app.models import (
    AutoUpdateRun, HostAutoPruneState, HostBillingAlertState, HostConfig, HostSubscription,
    HostTrafficBucket, HostTrafficCursor, HostTrafficDaily, ImageUpdateCache, StackAutoUpdate,
)
from app.time_utils import utc_now
from app.schemas import (
    HostConfigResponse,
    HostCreateRequest,
    HostUpdateRequest,
    ConnectionTestResponse,
    StackIconEntry,
    StackIconsUpdateRequest,
    AppProfilesUpdateRequest,
)
from app.services.audit_service import write_audit_log as _write_audit_log
from app.services.crypto import encrypt_string
from app.services.host_writer import sync_hosts_to_yaml
from app.services.icon_service import (
    ALLOWED_ICON_EXTENSIONS,
    MAX_ICON_BYTES,
    get_stack_icons_dir,
    list_available_icon_files,
    sanitize_svg_bytes,
)
from app.services.network_utils import resolve_request_source_ip, validate_outbound_http_url
from app.services.snapshot import snapshot_manager
from app.config import get_settings
from app.services.agent_client import AgentClient

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/admin",
    tags=["host-management"],
    dependencies=[Depends(require_admin)],
)

# Resolve Stack Icons Directory
_HOST_CONFIG_PATH = Path(get_settings().HOST_CONFIG_PATH).expanduser()
if not _HOST_CONFIG_PATH.is_absolute():
    _HOST_CONFIG_PATH = Path.cwd() / _HOST_CONFIG_PATH
_STACK_ICONS_DIR = _HOST_CONFIG_PATH.parent / "stack_icons"
_STACK_ICONS_DIR.mkdir(parents=True, exist_ok=True)


async def _test_connection_logic(cfg: HostConfig, agent_token_plain: str | None = None) -> ConnectionTestResponse:
    start_time = time.monotonic()
    
    try:
        if not cfg.agent_url:
            duration = int((time.monotonic() - start_time) * 1000)
            return ConnectionTestResponse(success=False, response_time_ms=duration, message="Agent URL is not configured")

        if agent_token_plain is not None:
            temp_cfg = HostConfig(
                host_id=cfg.host_id,
                agent_url=cfg.agent_url,
                agent_token_encrypted=encrypt_string(agent_token_plain) if agent_token_plain else None
            )
            client = AgentClient(temp_cfg)
        else:
            client = AgentClient(cfg)
            
        try:
            success = await client.ping()
            if not success:
                await client.info()
                success = True
        except Exception as e:
            logger.warning("Agent connection test failed for %s: %s", cfg.host_id, e)
            duration = int((time.monotonic() - start_time) * 1000)
            return ConnectionTestResponse(
                success=False,
                response_time_ms=duration,
                message=f"Agent connection failed ({type(e).__name__})"
            )
        finally:
            await client.close()
            
        duration = int((time.monotonic() - start_time) * 1000)
        if success:
            return ConnectionTestResponse(success=True, response_time_ms=duration, message="Agent connection successful")
        else:
            return ConnectionTestResponse(success=False, response_time_ms=duration, message="Agent ping failed")
    except Exception as e:
        logger.warning("Unexpected connection test error for %s: %s", cfg.host_id, e)
        duration = int((time.monotonic() - start_time) * 1000)
        return ConnectionTestResponse(success=False, response_time_ms=duration, message=f"Unexpected error ({type(e).__name__})")


def _to_response_model(h: HostConfig) -> HostConfigResponse:
    stack_icons_parsed = None
    if h.stack_icons:
        try:
            stack_icons_parsed = json.loads(h.stack_icons)
        except Exception:
            pass
            
    app_profiles_parsed = None
    if h.app_profiles:
        try:
            app_profiles_parsed = json.loads(h.app_profiles)
        except Exception:
            pass
            
    return HostConfigResponse(
        host_id=h.host_id,
        display_name=h.display_name,
        enabled=h.enabled,
        sort_order=h.sort_order,
        traffic_billing_day=h.traffic_billing_day,
        logo=h.logo,
        agent_url=h.agent_url,
        has_agent_token=bool(h.agent_token_encrypted),
        agent_instance_id=h.agent_instance_id,
        location_latitude=h.location_latitude,
        location_longitude=h.location_longitude,
        location_city=h.location_city,
        location_region=h.location_region,
        location_country=h.location_country,
        location_country_code=h.location_country_code,
        location_source=h.location_source,
        location_confirmed=h.location_confirmed,
        location_confidence=h.location_confidence,
        public_ip_effective=h.public_ip_effective,
        public_ip_source=h.public_ip_source,
        public_ip_override=h.public_ip_override,
        network_identity_checked_at=h.network_identity_checked_at,
        stack_icons=stack_icons_parsed,
        app_profiles=app_profiles_parsed,
    )


@router.get("/hosts", response_model=list[HostConfigResponse])
async def list_hosts(session: Session = Depends(get_session)):
    """List all Host configurations, with secrets masked."""
    hosts = session.exec(select(HostConfig)).all()
    # Sort by sort_order, then ID
    sorted_hosts = sorted(hosts, key=lambda h: (h.sort_order, h.id or 0))
    return [_to_response_model(h) for h in sorted_hosts]


@router.post("/hosts", response_model=HostConfigResponse)
async def create_host(
    req: HostCreateRequest,
    request: Request,
    session: Session = Depends(get_session),
    username: str = Depends(require_admin),
):
    """Create a new Host configuration, write to hosts.yaml and update poller."""
    ip = resolve_request_source_ip(request)

    # Validate host_id pattern
    if not re.match(r"^[a-z0-9][a-z0-9-]*$", req.host_id):
        _write_audit_log(session, username, "host.create", req.host_id, "error", "Invalid host_id pattern", ip)
        raise HTTPException(
            status_code=400,
            detail="host_id must start with lowercase letter/number and contain only lowercase letters, numbers, and hyphens"
        )

    # Check for duplicates
    existing = session.exec(select(HostConfig).where(HostConfig.host_id == req.host_id)).first()
    if existing:
        _write_audit_log(session, username, "host.create", req.host_id, "error", "Duplicate host_id", ip)
        raise HTTPException(status_code=400, detail=f"Host ID '{req.host_id}' already exists")

    # Validate URL structures
    if req.agent_url:
        try:
            validate_outbound_http_url(req.agent_url, allow_private=True)
        except ValueError as exc:
            _write_audit_log(session, username, "host.create", req.host_id, "error", "Invalid URL for agent_url", ip)
            raise HTTPException(status_code=400, detail=f"Invalid agent_url: {exc}")

    # Encrypt credentials
    agent_token_encrypted = None
    if req.agent_token:
        if req.agent_token != "[ENCRYPTED]":
            agent_token_encrypted = encrypt_string(req.agent_token)

    # Create model
    host = HostConfig(
        host_id=req.host_id,
        display_name=req.display_name,
        enabled=req.enabled,
        sort_order=req.sort_order,
        traffic_billing_day=req.traffic_billing_day,
        logo=(req.logo or "").strip() or None,
        agent_url=req.agent_url,
        agent_token_encrypted=agent_token_encrypted,
    )

    session.add(host)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        if session.exec(select(HostConfig.id).where(HostConfig.host_id == req.host_id)).first() is None:
            raise
        _write_audit_log(session, username, "host.create", req.host_id, "error", "Duplicate host_id", ip)
        raise HTTPException(status_code=400, detail=f"Host ID '{req.host_id}' already exists") from exc
    session.refresh(host)

    # Sync back to hosts.yaml and update runtime
    await sync_hosts_to_yaml()
    await snapshot_manager.refresh_hosts()

    _write_audit_log(session, username, "host.create", req.host_id, "success", f"host_id={req.host_id}", ip)
    return _to_response_model(host)


@router.put("/hosts/{host_id}", response_model=HostConfigResponse)
async def update_host(
    host_id: str,
    req: HostUpdateRequest,
    request: Request,
    session: Session = Depends(get_session),
    username: str = Depends(require_admin),
):
    """Update a Host configuration, write to hosts.yaml and update poller."""
    ip = resolve_request_source_ip(request)

    # Fetch existing
    existing = session.exec(select(HostConfig).where(HostConfig.host_id == host_id)).first()
    if not existing:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' not found")

    # Validate URLs
    if req.agent_url:
        try:
            validate_outbound_http_url(req.agent_url, allow_private=True)
        except ValueError as exc:
            _write_audit_log(session, username, "host.update", host_id, "error", "Invalid URL for agent_url", ip)
            raise HTTPException(status_code=400, detail=f"Invalid agent_url: {exc}")

    # Keep track of fields updated
    fields_updated = []
    
    if existing.display_name != req.display_name:
        existing.display_name = req.display_name
        fields_updated.append("display_name")
        
    if existing.enabled != req.enabled:
        existing.enabled = req.enabled
        fields_updated.append("enabled")
        
    if existing.sort_order != req.sort_order:
        existing.sort_order = req.sort_order
        fields_updated.append("sort_order")

    if req.traffic_billing_day is not None and existing.traffic_billing_day != req.traffic_billing_day:
        existing.traffic_billing_day = req.traffic_billing_day
        fields_updated.append("traffic_billing_day")

    if req.logo is not None:
        normalized_logo = req.logo.strip() or None
        if existing.logo != normalized_logo:
            existing.logo = normalized_logo
            fields_updated.append("logo")
        
    if existing.agent_url != req.agent_url:
        existing.agent_url = req.agent_url
        fields_updated.append("agent_url")

    # Update passwords/tokens safely
    # agent token
    if req.agent_token is None:
        pass
    elif req.agent_token == "":
        existing.agent_token_encrypted = None
        fields_updated.append("agent_token (cleared)")
    else:
        existing.agent_token_encrypted = encrypt_string(req.agent_token)
        fields_updated.append("agent_token (updated)")

    if fields_updated:
        session.commit()
        session.refresh(existing)
        await sync_hosts_to_yaml()
        await snapshot_manager.refresh_hosts()
        _write_audit_log(session, username, "host.update", host_id, "success", f"fields updated: {', '.join(fields_updated)}", ip)
    else:
        _write_audit_log(session, username, "host.update", host_id, "success", "no changes detected", ip)

    return _to_response_model(existing)


@router.delete("/hosts/{host_id}")
async def delete_host(
    host_id: str,
    request: Request,
    session: Session = Depends(get_session),
    username: str = Depends(require_admin),
):
    """Delete a Host configuration, purge its caches, write to hosts.yaml and update runtime."""
    ip = resolve_request_source_ip(request)

    host = session.exec(select(HostConfig).where(HostConfig.host_id == host_id)).first()
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' not found")

    for model in (ImageUpdateCache, HostAutoPruneState, HostBillingAlertState, HostSubscription,
                  HostTrafficBucket, HostTrafficCursor, HostTrafficDaily, StackAutoUpdate):
        session.exec(delete(model).where(model.host_id == host_id))
    for run in session.exec(select(AutoUpdateRun).where(
        AutoUpdateRun.host_id == host_id, AutoUpdateRun.status == "queued",
    )).all():
        run.status = "skipped"
        run.stage = "skipped"
        run.detail = "Host was deleted before starting this update run."
        run.finished_at = utc_now()
    
    session.delete(host)
    session.commit()

    # Sync to hosts.yaml and rebuild poller state
    await sync_hosts_to_yaml()
    await snapshot_manager.refresh_hosts()

    _write_audit_log(session, username, "host.delete", host_id, "success", f"host_id={host_id}", ip)
    return {"success": True, "message": f"Host '{host_id}' deleted successfully"}


@router.post("/hosts/{host_id}/test-connection", response_model=ConnectionTestResponse)
async def test_existing_host_connection(
    host_id: str,
    request: Request,
    session: Session = Depends(get_session),
    username: str = Depends(require_admin),
):
    """Test connection for an existing host configuration in database."""
    ip = resolve_request_source_ip(request)

    host = session.exec(select(HostConfig).where(HostConfig.host_id == host_id)).first()
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' not found")

    res = await _test_connection_logic(host)
    _write_audit_log(session, username, "host.test_connection", host_id, "success" if res.success else "error", res.message, ip)
    return res


@router.post("/hosts/test-connection", response_model=ConnectionTestResponse)
async def test_new_host_connection(
    req: HostCreateRequest,
    request: Request,
    username: str = Depends(require_admin),
):
    """Test connection with unsaved parameters before creating a host."""
    if req.agent_url:
        try:
            validate_outbound_http_url(req.agent_url, allow_private=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid agent_url: {exc}")
    # Construct a temp HostConfig block
    temp_cfg = HostConfig(
        host_id=req.host_id,
        agent_url=req.agent_url,
    )

    res = await _test_connection_logic(
        temp_cfg,
        agent_token_plain=req.agent_token,
    )
    return res


# ── Stack Icons Management Endpoints ────────────────────────────────────

@router.get("/hosts/{host_id}/stack-icons")
async def get_stack_icons(
    host_id: str,
    session: Session = Depends(get_session),
):
    """Get stack icons mapping for a host and list available local files."""
    host = session.exec(select(HostConfig).where(HostConfig.host_id == host_id)).first()
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' not found")

    # Parse JSON
    icons_list = []
    if host.stack_icons:
        try:
            data = json.loads(host.stack_icons)
            if isinstance(data, dict):
                for k, v in data.items():
                    icons_list.append(StackIconEntry(stack_pattern=k, icon_value=v))
        except Exception:
            pass

    # Read available local files in stack_icons folder
    available_files = list_available_icon_files()

    return {
        "icons": icons_list,
        "available_files": available_files,
    }


@router.put("/hosts/{host_id}/stack-icons")
async def update_stack_icons(
    host_id: str,
    req: StackIconsUpdateRequest,
    request: Request,
    session: Session = Depends(get_session),
    username: str = Depends(require_admin),
):
    """Update stack icons mapping JSON block for a host, write to hosts.yaml and update runtime."""
    ip = resolve_request_source_ip(request)

    host = session.exec(select(HostConfig).where(HostConfig.host_id == host_id)).first()
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' not found")

    # Convert mapping back to dict
    icons_dict = {}
    for entry in req.icons:
        if entry.stack_pattern.strip() and entry.icon_value.strip():
            icons_dict[entry.stack_pattern.strip()] = entry.icon_value.strip()

    # Save to db
    host.stack_icons = json.dumps(icons_dict, ensure_ascii=False) if icons_dict else None
    session.add(host)
    session.commit()

    # Sync
    await sync_hosts_to_yaml()
    await snapshot_manager.refresh_hosts()

    _write_audit_log(
        session, username, "host.stack_icons.update", host_id, "success",
        f"updated {len(icons_dict)} stack icons", ip
    )
    return {"success": True, "message": f"Updated stack icons mapping for host '{host_id}'"}


@router.post("/hosts/{host_id}/stack-icons/upload")
async def upload_stack_icon_file(
    host_id: str,
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
    username: str = Depends(require_admin),
):
    """Upload a local image file for stack icons (Max size: 2MB)."""
    host = session.exec(select(HostConfig).where(HostConfig.host_id == host_id)).first()
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' not found")

    original_name = (file.filename or "").strip()
    if not original_name:
        raise HTTPException(status_code=400, detail="Uploaded file must have a filename")

    # 1. Extension check
    ext = os.path.splitext(original_name)[1].lower()
    if ext not in ALLOWED_ICON_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Invalid file format. Only PNG, JPG, JPEG, SVG, WEBP, and GIF are allowed"
        )

    # 2. Bounded read (at most MAX_ICON_BYTES + 1)
    chunks = bytearray()
    while True:
        chunk = await file.read(64 * 1024)
        if not chunk:
            break
        chunks.extend(chunk)
        if len(chunks) > MAX_ICON_BYTES:
            raise HTTPException(status_code=400, detail="File too large (maximum size is 2MB)")
    contents = bytes(chunks)

    # 3. Sanitize SVG uploads to prevent stored XSS
    if ext == ".svg":
        try:
            contents = sanitize_svg_bytes(contents)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid SVG file: {exc}")

    # 4. Sanitize filename (strip any traversal)
    base_name = os.path.basename(original_name)
    sanitized_name = re.sub(r"[^\w\-_.]", "_", base_name).lstrip(".")
    if not sanitized_name or sanitized_name == ext:
        sanitized_name = f"uploaded_icon_{int(time.time())}{ext}"

    # Write file atomically to target folder
    icons_dir = get_stack_icons_dir()
    target_path = (icons_dir / sanitized_name).resolve()
    if icons_dir.resolve() not in target_path.parents:
        raise HTTPException(status_code=400, detail="Invalid filename")
    tmp_path = target_path.with_name(f".{sanitized_name}.{int(time.time() * 1000)}.tmp")
    try:
        with open(tmp_path, "wb") as f:
            f.write(contents)
        os.replace(tmp_path, target_path)
        logger.info("Saved stack icon file: %s", target_path)
    except Exception as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        logger.error("Failed to save stack icon file %s: %s", target_path, exc)
        raise HTTPException(status_code=500, detail="Failed to save uploaded icon file")

    return {"filename": sanitized_name}


@router.get("/hosts/{host_id}/app-profiles")
async def get_app_profiles(
    host_id: str,
    session: Session = Depends(get_session),
):
    """Get app profiles for a host, with fallback compatibility to stack_icons."""
    host = session.exec(select(HostConfig).where(HostConfig.host_id == host_id)).first()
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' not found")

    profiles_list = []
    if host.app_profiles:
        try:
            data = json.loads(host.app_profiles)
            if isinstance(data, list):
                profiles_list = data
        except Exception:
            pass
    elif host.stack_icons:
        # Fallback migration representation in UI: convert dict to profiles list
        try:
            data = json.loads(host.stack_icons)
            if isinstance(data, dict):
                for k, v in data.items():
                    profiles_list.append({
                        "stack_pattern": k,
                        "icon_value": v,
                        "title": None,
                        "app_url": None,
                        "group": None
                    })
        except Exception:
            pass

    # Read available local files in stack_icons folder
    available_files = list_available_icon_files()

    return {
        "profiles": profiles_list,
        "available_files": available_files,
    }


@router.put("/hosts/{host_id}/app-profiles")
async def update_app_profiles(
    host_id: str,
    req: AppProfilesUpdateRequest,
    request: Request,
    session: Session = Depends(get_session),
    username: str = Depends(require_admin),
):
    """Update app profiles list for a host, write to hosts.yaml and update runtime."""
    ip = resolve_request_source_ip(request)

    host = session.exec(select(HostConfig).where(HostConfig.host_id == host_id)).first()
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' not found")

    cleaned_profiles = []
    for entry in req.profiles:
        if entry.stack_pattern.strip():
            cleaned_profiles.append({
                "stack_pattern": entry.stack_pattern.strip(),
                "title": entry.title.strip() if (entry.title and entry.title.strip()) else None,
                "app_url": entry.app_url.strip() if (entry.app_url and entry.app_url.strip()) else None,
                "group": entry.group.strip() if (entry.group and entry.group.strip()) else None,
                "icon_value": entry.icon_value.strip() if (entry.icon_value and entry.icon_value.strip()) else None,
            })

    # Save to DB
    host.app_profiles = json.dumps(cleaned_profiles, ensure_ascii=False) if cleaned_profiles else None
    session.add(host)
    session.commit()

    # Sync configuration and snapshots
    await sync_hosts_to_yaml()
    await snapshot_manager.refresh_hosts()

    _write_audit_log(
        session, username, "host.app_profiles.update", host_id, "success",
        f"updated {len(cleaned_profiles)} app profiles", ip
    )
    return {"success": True, "message": f"Updated app profiles for host '{host_id}'"}
