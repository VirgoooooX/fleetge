"""Scheduled and disk-threshold automatic Docker system prune."""

import asyncio
import logging
import re
from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.database import engine
from app.models import AuditLog, HostAutoPruneState, Setting
from app.services.agent_client import AgentClient
from app.time_utils import as_utc, utc_now

logger = logging.getLogger(__name__)

AUTO_PRUNE_KEYS = (
    "AUTO_PRUNE_ENABLED",
    "AUTO_PRUNE_INTERVAL_DAYS",
    "AUTO_PRUNE_DISK_THRESHOLD_PERCENT",
    "AUTO_PRUNE_COOLDOWN_HOURS",
)
DEFAULT_AUTO_PRUNE_SETTINGS = {
    "enabled": False,
    "interval_days": 7,
    "disk_threshold_percent": 85,
    "cooldown_hours": 24,
}
CHECK_INTERVAL_SECONDS = 300
PRUNE_TIMEOUT_SECONDS = 600
_RECLAIMED_RE = re.compile(r"Total reclaimed space:\s*([^\r\n]+)", re.IGNORECASE)


def get_engine():
    import app.services.auto_prune as this_module
    return getattr(this_module, "engine", engine)


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(raw: str | None, default: int, *, minimum: int, maximum: int) -> int:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, value))


def get_auto_prune_settings(session: Session | None = None) -> dict:
    def _load(db: Session) -> dict[str, str]:
        rows = db.exec(select(Setting).where(Setting.setting_key.in_(AUTO_PRUNE_KEYS))).all()
        return {row.setting_key: row.setting_value for row in rows}

    raw = _load(session) if session is not None else None
    if raw is None:
        with Session(get_engine()) as db:
            raw = _load(db)

    return {
        "enabled": _parse_bool(raw.get("AUTO_PRUNE_ENABLED"), DEFAULT_AUTO_PRUNE_SETTINGS["enabled"]),
        "interval_days": _parse_int(
            raw.get("AUTO_PRUNE_INTERVAL_DAYS"),
            DEFAULT_AUTO_PRUNE_SETTINGS["interval_days"],
            minimum=0,
            maximum=365,
        ),
        "disk_threshold_percent": _parse_int(
            raw.get("AUTO_PRUNE_DISK_THRESHOLD_PERCENT"),
            DEFAULT_AUTO_PRUNE_SETTINGS["disk_threshold_percent"],
            minimum=0,
            maximum=99,
        ),
        "cooldown_hours": _parse_int(
            raw.get("AUTO_PRUNE_COOLDOWN_HOURS"),
            DEFAULT_AUTO_PRUNE_SETTINGS["cooldown_hours"],
            minimum=1,
            maximum=168,
        ),
    }


def save_auto_prune_settings(
    *,
    enabled: bool,
    interval_days: int,
    disk_threshold_percent: int,
    cooldown_hours: int,
) -> dict:
    if not (0 <= interval_days <= 365):
        raise ValueError("interval_days must be between 0 and 365")
    if disk_threshold_percent != 0 and not (50 <= disk_threshold_percent <= 99):
        raise ValueError("disk_threshold_percent must be 0 or between 50 and 99")
    if not (1 <= cooldown_hours <= 168):
        raise ValueError("cooldown_hours must be between 1 and 168")

    values = {
        "AUTO_PRUNE_ENABLED": "true" if enabled else "false",
        "AUTO_PRUNE_INTERVAL_DAYS": str(interval_days),
        "AUTO_PRUNE_DISK_THRESHOLD_PERCENT": str(disk_threshold_percent),
        "AUTO_PRUNE_COOLDOWN_HOURS": str(cooldown_hours),
    }
    with Session(get_engine()) as session:
        for key, value in values.items():
            row = session.get(Setting, key) or Setting(setting_key=key)
            row.setting_value = value
            session.add(row)
        session.commit()
    return get_auto_prune_settings()


def list_auto_prune_states() -> list[dict]:
    with Session(get_engine()) as session:
        rows = session.exec(select(HostAutoPruneState).order_by(HostAutoPruneState.host_id)).all()
    return [
        {
            "host_id": row.host_id,
            "last_pruned_at": row.last_pruned_at,
            "last_trigger": row.last_trigger,
            "last_status": row.last_status,
            "last_detail": row.last_detail,
        }
        for row in rows
    ]


def _extract_reclaimed_summary(output: str) -> str:
    match = _RECLAIMED_RE.search(output or "")
    return match.group(1).strip() if match else ""


class AutoPruneManager:
    def __init__(self):
        self.started = False
        self._task: asyncio.Task | None = None
        self._wake_event = asyncio.Event()
        self.running_hosts: set[str] = set()

    @staticmethod
    def snapshots():
        from app.services.snapshot import snapshot_manager
        return snapshot_manager

    @staticmethod
    def auto_updates():
        from app.services.auto_update import auto_update_manager
        return auto_update_manager

    async def start(self) -> None:
        if self.started:
            return
        self.started = True
        self._wake_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self.started = False
        self._wake_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def wake(self) -> None:
        if self.started:
            self._wake_event.set()

    async def _loop(self) -> None:
        # Let initial host snapshots populate before first check.
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=30)
            self._wake_event.clear()
        except asyncio.TimeoutError:
            pass

        while self.started:
            try:
                await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Auto-prune sweep failed")
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=CHECK_INTERVAL_SECONDS)
                self._wake_event.clear()
            except asyncio.TimeoutError:
                pass

    def _evaluate_trigger(
        self,
        snap,
        state: HostAutoPruneState | None,
        config: dict,
        now: datetime,
    ) -> tuple[str, str] | None:
        last_at = as_utc(state.last_pruned_at) if state and state.last_pruned_at else None

        threshold = config["disk_threshold_percent"]
        cooldown_hours = config["cooldown_hours"]
        if threshold > 0 and snap.metrics and snap.metrics.diskTotal > 0:
            disk_pct = (snap.metrics.diskUsed / snap.metrics.diskTotal) * 100.0
            if disk_pct >= threshold:
                if last_at is None or (now - last_at) >= timedelta(hours=cooldown_hours):
                    return "threshold", f"磁盘使用率 {disk_pct:.1f}% ≥ {threshold}%"

        interval_days = config["interval_days"]
        if interval_days > 0:
            if last_at is None or (now - last_at) >= timedelta(days=interval_days):
                return "schedule", f"达到定期清理周期（每 {interval_days} 天）"

        return None

    def _host_has_active_update(self, host_id: str) -> bool:
        updates = self.auto_updates()
        if any(h == host_id for h, _ in updates.active):
            return True
        return bool(updates.pending.get(host_id))

    async def sweep_once(self, *, now: datetime | None = None) -> list[str]:
        config = get_auto_prune_settings()
        if not config["enabled"]:
            return []
        if config["interval_days"] <= 0 and config["disk_threshold_percent"] <= 0:
            return []

        current_time = now or utc_now()
        snaps = list(self.snapshots().list_snapshots())
        with Session(get_engine()) as session:
            states = {
                row.host_id: row
                for row in session.exec(select(HostAutoPruneState)).all()
            }

        triggered_hosts: list[str] = []
        for snap in snaps:
            if not self.started and now is None:
                break
            if (
                not snap.host_config
                or not snap.host_config.enabled
                or not snap.host_config.agent_url
                or snap.status != "online"
            ):
                continue
            host_id = snap.host_config.host_id
            if host_id in self.running_hosts or self._host_has_active_update(host_id):
                continue
            decision = self._evaluate_trigger(snap, states.get(host_id), config, current_time)
            if decision is None:
                continue
            trigger, reason = decision
            await self.prune_host(snap, trigger=trigger, reason=reason, now=current_time)
            triggered_hosts.append(host_id)
        return triggered_hosts

    async def prune_host(self, snap, *, trigger: str, reason: str, now: datetime | None = None) -> dict:
        host_id = snap.host_config.host_id
        self.running_hosts.add(host_id)
        conn = AgentClient(snap.host_config)
        queue: asyncio.Queue = asyncio.Queue()
        output_chunks: list[str] = []
        finished_at = now or utc_now()

        async def drain_logs() -> None:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                output_chunks.append(chunk)

        drain_task = asyncio.create_task(drain_logs())
        try:
            async with asyncio.timeout(PRUNE_TIMEOUT_SECONDS):
                result = await conn.prune_system(log_queue=queue)
            await drain_task
        except asyncio.CancelledError:
            drain_task.cancel()
            await asyncio.gather(drain_task, return_exceptions=True)
            raise
        except Exception as exc:
            drain_task.cancel()
            await asyncio.gather(drain_task, return_exceptions=True)
            result = {"success": False, "message": f"Auto prune failed: {exc}"}
        finally:
            await conn.close()
            self.running_hosts.discard(host_id)

        raw_output = "".join(output_chunks)
        reclaimed = _extract_reclaimed_summary(raw_output)
        ok = bool(result.get("success"))
        if ok:
            detail = f"{reason}；清理完成" + (f"（释放 {reclaimed}）" if reclaimed else "")
            status = "success"
        else:
            detail = f"{reason}；{result.get('message') or '清理失败'}"
            status = "error"

        with Session(get_engine()) as session:
            row = session.get(HostAutoPruneState, host_id) or HostAutoPruneState(host_id=host_id)
            row.last_pruned_at = finished_at
            row.last_trigger = trigger
            row.last_status = status
            row.last_detail = detail[:1000]
            row.updated_at = utc_now()
            session.add(row)
            session.add(AuditLog(
                user="system",
                action="docker.auto_prune",
                host_id=host_id,
                result=status,
                detail=detail[:2000],
            ))
            session.commit()

        if ok:
            try:
                await self.snapshots().refresh_host_docker(host_id, trigger_initial_update_check=False)
            except Exception:
                logger.warning("Could not refresh Docker snapshot after auto-prune on %s", host_id)

        return {"host_id": host_id, "status": status, "trigger": trigger, "detail": detail}


auto_prune_manager = AutoPruneManager()
