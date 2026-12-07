"""Tests for scheduled and disk-threshold automatic Docker prune."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine, select

from app.models import AuditLog, HostAutoPruneState, HostConfig
from app.services import auto_prune as module
from app.services.snapshot import HostSnapshot


class AutoPruneTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(self.engine)
        self.engine_patch = patch.object(module, "engine", self.engine)
        self.engine_patch.start()

        self.manager = module.AutoPruneManager()
        self.manager.started = True

        self.snap = HostSnapshot()
        self.snap.host_config = HostConfig(host_id="nas", agent_url="http://agent", enabled=True)
        self.snap.status = "online"
        self.snap.metrics = SimpleNamespace(diskUsed=500, diskTotal=1000)

        self.snapshots = SimpleNamespace(
            list_snapshots=MagicMock(return_value=[self.snap]),
            refresh_host_docker=AsyncMock(),
        )
        self.manager.snapshots = lambda: self.snapshots
        self.updates = SimpleNamespace(active=set(), pending={})
        self.manager.auto_updates = lambda: self.updates

        async def fake_prune(log_queue=None):
            if log_queue is not None:
                await log_queue.put("Deleted build cache objects\nTotal reclaimed space: 1.42GB\n")
                await log_queue.put(None)
            return {"success": True, "message": "Docker system prune completed successfully"}

        self.conn = SimpleNamespace(prune_system=AsyncMock(side_effect=fake_prune), close=AsyncMock())
        self.agent_patch = patch.object(module, "AgentClient", return_value=self.conn)
        self.agent_patch.start()

    async def asyncTearDown(self):
        self.agent_patch.stop()
        self.engine_patch.stop()
        self.engine.dispose()

    def test_settings_defaults_and_validation(self):
        defaults = module.get_auto_prune_settings()
        self.assertEqual(defaults, {
            "enabled": False,
            "interval_days": 7,
            "disk_threshold_percent": 85,
            "cooldown_hours": 24,
        })

        with self.assertRaises(ValueError):
            module.save_auto_prune_settings(enabled=True, interval_days=7, disk_threshold_percent=30, cooldown_hours=24)
        with self.assertRaises(ValueError):
            module.save_auto_prune_settings(enabled=True, interval_days=-1, disk_threshold_percent=85, cooldown_hours=24)
        with self.assertRaises(ValueError):
            module.save_auto_prune_settings(enabled=True, interval_days=7, disk_threshold_percent=85, cooldown_hours=0)

        saved = module.save_auto_prune_settings(enabled=True, interval_days=14, disk_threshold_percent=0, cooldown_hours=12)
        self.assertEqual(saved, {
            "enabled": True,
            "interval_days": 14,
            "disk_threshold_percent": 0,
            "cooldown_hours": 12,
        })

    async def test_disabled_does_nothing(self):
        triggered = await self.manager.sweep_once()
        self.assertEqual(triggered, [])
        self.conn.prune_system.assert_not_awaited()

    async def test_scheduled_prune_runs_and_respects_interval(self):
        module.save_auto_prune_settings(enabled=True, interval_days=7, disk_threshold_percent=0, cooldown_hours=24)
        t0 = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

        triggered = await self.manager.sweep_once(now=t0)
        self.assertEqual(triggered, ["nas"])
        self.conn.prune_system.assert_awaited_once()
        self.snapshots.refresh_host_docker.assert_awaited_once_with("nas", trigger_initial_update_check=False)

        with Session(self.engine) as session:
            state = session.get(HostAutoPruneState, "nas")
            self.assertIsNotNone(state)
            self.assertEqual(state.last_trigger, "schedule")
            self.assertEqual(state.last_status, "success")
            self.assertIn("1.42GB", state.last_detail)
            audit = session.exec(select(AuditLog).where(AuditLog.action == "docker.auto_prune")).first()
            self.assertIsNotNone(audit)
            self.assertEqual(audit.result, "success")

        # 3 days later: should not re-trigger
        self.assertEqual(await self.manager.sweep_once(now=t0 + timedelta(days=3)), [])
        # 7 days later: triggers again
        self.assertEqual(await self.manager.sweep_once(now=t0 + timedelta(days=7)), ["nas"])
        self.assertEqual(self.conn.prune_system.await_count, 2)

    async def test_disk_threshold_triggers_and_respects_cooldown(self):
        module.save_auto_prune_settings(enabled=True, interval_days=0, disk_threshold_percent=85, cooldown_hours=24)
        t0 = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

        # Below threshold (50%) -> skipped
        self.assertEqual(await self.manager.sweep_once(now=t0), [])

        # Above threshold (90%) -> triggered
        self.snap.metrics.diskUsed = 900
        self.assertEqual(await self.manager.sweep_once(now=t0), ["nas"])
        with Session(self.engine) as session:
            state = session.get(HostAutoPruneState, "nas")
            self.assertEqual(state.last_trigger, "threshold")
            self.assertIn("90.0%", state.last_detail)

        # Still 90% after 12h -> suppressed by 24h cooldown
        self.assertEqual(await self.manager.sweep_once(now=t0 + timedelta(hours=12)), [])
        # Still 90% after 24h -> triggers again
        self.assertEqual(await self.manager.sweep_once(now=t0 + timedelta(hours=24)), ["nas"])

    async def test_skips_host_with_active_update_or_offline(self):
        module.save_auto_prune_settings(enabled=True, interval_days=7, disk_threshold_percent=85, cooldown_hours=24)
        t0 = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

        self.updates.active.add(("nas", "app"))
        self.assertEqual(await self.manager.sweep_once(now=t0), [])
        self.updates.active.clear()

        self.snap.status = "offline"
        self.assertEqual(await self.manager.sweep_once(now=t0), [])
        self.conn.prune_system.assert_not_awaited()
