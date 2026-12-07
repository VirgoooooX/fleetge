"""Stack policy persistence and eligibility rules for updates."""

import json
from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.models import AutoUpdateRun, StackAutoUpdate
from app.services.update_check import _normalize_digest
from app.time_utils import as_utc, utc_now

MAX_TRANSIENT_RETRIES = 3
TRANSIENT_BACKOFF_SECONDS = (3600, 21600, 86400)


def _find_policy(session: Session, host_id: str, stack_name: str) -> StackAutoUpdate | None:
    return session.exec(select(StackAutoUpdate).where(
        StackAutoUpdate.host_id == host_id,
        StackAutoUpdate.stack_name == stack_name,
    )).first()


def stack_policy(session: Session, host_id: str, stack_name: str) -> StackAutoUpdate:
    return _find_policy(session, host_id, stack_name) or StackAutoUpdate(host_id=host_id, stack_name=stack_name)


def policy_map(session: Session, host_id: str) -> dict[str, StackAutoUpdate]:
    rows = session.exec(select(StackAutoUpdate).where(StackAutoUpdate.host_id == host_id)).all()
    return {row.stack_name: row for row in rows}


def policy_state(policy: StackAutoUpdate | None, now: datetime | None = None) -> str:
    if not policy or not policy.enabled:
        return "idle"
    if policy.skipped_target_key:
        return "skipped"
    if policy.cooldown_until and as_utc(policy.cooldown_until) > (now or utc_now()):
        return "backoff"
    if policy.consecutive_failures > 0:
        return "backoff"
    return "idle"


def clear_failure_state(policy: StackAutoUpdate) -> None:
    policy.reason = ""
    policy.failed_target_key = ""
    policy.skipped_target_key = ""
    policy.consecutive_failures = 0
    policy.cooldown_until = None
    policy.last_notified_target_key = ""


def stack_summaries(snap, policies: dict[str, StackAutoUpdate]) -> list:
    now = utc_now()
    return [stack.model_copy(update={
        "auto_update_enabled": policies[stack.name].enabled if stack.name in policies else False,
        "auto_update_reason": policies[stack.name].reason if stack.name in policies else "",
        "auto_update_state": policy_state(policies.get(stack.name), now),
    }) for stack in snap.stacks]


def set_policy(session: Session, host_id: str, stack_name: str, enabled: bool) -> StackAutoUpdate:
    row = stack_policy(session, host_id, stack_name)
    row.enabled = enabled
    clear_failure_state(row)
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def _canonical_signature(entries: list[tuple[str, str, str]]) -> str:
    cleaned = sorted({(service, image, _normalize_digest(digest) or digest) for service, image, digest in entries if service and digest})
    if not cleaned:
        return ""
    return json.dumps(cleaned, separators=(",", ":"), ensure_ascii=False)


def target_signature_from_snapshot(snap, stack_name: str) -> str:
    checks = {result.image: result for result in snap.update_check_results}
    entries: list[tuple[str, str, str]] = []
    seen_services: set[str] = set()
    for container in snap.containers:
        if getattr(container, "stack_name", None) != stack_name:
            continue
        state = getattr(container, "state", None) or "running"
        if state != "running":
            continue
        service = getattr(container, "service_name", None)
        if not service or service in seen_services:
            continue
        if (getattr(container, "labels", None) or {}).get("com.docker.compose.oneoff", "False").lower() == "true":
            continue
        image = getattr(container, "image", None)
        if not image:
            continue
        result = checks.get(image)
        if (
            snap.update_results.get(image) != "updatable"
            or not result
            or result.status != "updatable"
            or result.last_failure_status
        ):
            continue
        digest = result.registry_config_digest or result.registry_manifest_digest or ""
        if digest:
            seen_services.add(service)
            entries.append((service, image, digest))
    return _canonical_signature(entries)


def target_signature_from_run(run: AutoUpdateRun) -> str:
    try:
        payload = json.loads(run.targets_json or "{}")
    except (TypeError, ValueError):
        return ""
    services = payload.get("services") if isinstance(payload, dict) else None
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(services, dict):
        return ""
    failed_services = [
        service for service in services
        if isinstance(results, dict) and isinstance(results.get(service), dict)
        and results[service].get("status") in {"failed", "uncertain"}
    ]
    target_services = failed_services or list(services.keys())
    entries: list[tuple[str, str, str]] = []
    for service in target_services:
        target = services.get(service)
        if not isinstance(target, dict):
            continue
        cached = target.get("cached_target")
        if not isinstance(cached, dict):
            continue
        digest = cached.get("registry_config_digest") or cached.get("registry_manifest_digest") or ""
        image = str(target.get("image") or "")
        if digest:
            entries.append((str(service), image, str(digest)))
    return _canonical_signature(entries)


def is_transient_failure(run: AutoUpdateRun) -> bool:
    if run.status == "uncertain":
        return True
    try:
        payload = json.loads(run.targets_json or "{}")
    except (TypeError, ValueError):
        payload = {}
    results = payload.get("results") if isinstance(payload, dict) else None
    if isinstance(results, dict):
        failed_entries = [
            item for item in results.values()
            if isinstance(item, dict) and item.get("status") in {"failed", "uncertain"}
        ]
        if failed_entries:
            return all(
                item.get("status") == "uncertain"
                or item.get("stage") == "pull"
                or str(item.get("detail") or "").startswith("升级失败，阶段：pull")
                for item in failed_entries
            )
    return run.stage == "pull"


def record_run_outcome(session: Session, run: AutoUpdateRun) -> tuple[StackAutoUpdate | None, bool]:
    """Update policy failure/backoff/skip state without disabling enabled.

    Returns (policy, should_notify_failure).
    """
    policy = _find_policy(session, run.host_id, run.stack_name)
    if run.status == "success":
        if policy is not None and (
            policy.reason or policy.failed_target_key or policy.skipped_target_key
            or policy.consecutive_failures or policy.cooldown_until or policy.last_notified_target_key
        ):
            clear_failure_state(policy)
            session.add(policy)
        return policy, False

    if run.source != "auto" or run.status not in {"partial", "failed", "uncertain"}:
        return policy, False

    if policy is None:
        return None, True

    target_key = target_signature_from_run(run)
    if target_key and policy.failed_target_key and target_key != policy.failed_target_key:
        policy.consecutive_failures = 0
        policy.skipped_target_key = ""
        policy.cooldown_until = None

    policy.consecutive_failures += 1
    policy.failed_target_key = target_key
    policy.reason = run.detail

    if is_transient_failure(run):
        if target_key and policy.consecutive_failures >= MAX_TRANSIENT_RETRIES:
            policy.skipped_target_key = target_key
            policy.cooldown_until = None
        else:
            delay = TRANSIENT_BACKOFF_SECONDS[min(policy.consecutive_failures - 1, len(TRANSIENT_BACKOFF_SECONDS) - 1)]
            policy.cooldown_until = utc_now() + timedelta(seconds=delay)
            policy.skipped_target_key = ""
    else:
        if target_key:
            policy.skipped_target_key = target_key
            policy.cooldown_until = None
        else:
            delay = TRANSIENT_BACKOFF_SECONDS[min(policy.consecutive_failures - 1, len(TRANSIENT_BACKOFF_SECONDS) - 1)]
            policy.cooldown_until = utc_now() + timedelta(seconds=delay)

    if target_key:
        should_notify = policy.last_notified_target_key != target_key
        if should_notify:
            policy.last_notified_target_key = target_key
    else:
        should_notify = policy.consecutive_failures == 1

    session.add(policy)
    return policy, should_notify


def prepare_auto_enqueue(session: Session, host_id: str, stack_name: str, target_key: str) -> bool:
    """Return True if this stack can auto-update now; auto-heal when target digest changes."""
    policy = _find_policy(session, host_id, stack_name)
    if policy is None or not policy.enabled:
        return False

    now = utc_now()
    if policy.skipped_target_key:
        if target_key and target_key != policy.skipped_target_key:
            clear_failure_state(policy)
            session.add(policy)
            return True
        return False

    if policy.cooldown_until:
        if target_key and policy.failed_target_key and target_key != policy.failed_target_key:
            clear_failure_state(policy)
            session.add(policy)
            return True
        if as_utc(policy.cooldown_until) > now:
            return False

    return True


def ingress_services(snap, stack_name: str, ingress: dict) -> list[str]:
    """Services of this stack that currently hold the agent's ingress ports."""
    services = []
    for item in ingress.get("services") or []:
        if not isinstance(item, dict) or item.get("stack_name") != stack_name:
            continue
        service = str(item.get("service_name") or "")
        if service and any(
            container.stack_name == stack_name and container.service_name == service
            for container in snap.containers
        ):
            services.append(service)
    return services


def control_stack(snap, stack_name: str, self_info: dict) -> bool:
    if self_info.get("stack_name") == stack_name:
        return True
    for container in snap.containers:
        if container.stack_name != stack_name:
            continue
        repository = container.image.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0]
        if repository in {"fleetge", "fleetge-agent"}:
            return True
    return False


def bulk_skip_reason(stack, is_control_stack: bool) -> str:
    if is_control_stack:
        return "Fleetge／Agent 自身所在的 Stack，请使用单独更新入口。"
    if stack.management_status == "unmanaged":
        return "该 Stack 没有可管理的 Compose 配置。"
    if stack.status != "running":
        return "Stack 当前未运行，未提交更新。"
    return ""


def can_run_stack(snap, stack_name: str) -> bool:
    if not snap or not snap.host_config or not snap.host_config.enabled or not snap.host_config.agent_url or snap.status != "online":
        return False
    stack = next((stack for stack in snap.stacks if stack.name == stack_name), None)
    return bool(stack and stack.status == "running" and stack.management_status != "unmanaged")
