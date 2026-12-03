"""Isolated regression tests for the daily deduction batch (no AstrBot service required)."""

import asyncio
import copy
from datetime import datetime
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


DAY = "2026-12-03"
NEXT_DAY = "2026-12-04"


class MemoryPreferences:
    def __init__(self):
        self.values = {}
        self.cache = {}
        self.db_helper = self
        self.fail_get = None
        self.fail_put = None

    def get(self, key, default=None, **kwargs):
        if key == self.fail_get:
            raise OSError("simulated SharedPreferences read failure")
        return copy.deepcopy(self.values.get(key, default))

    def put(self, key, value, **kwargs):
        if (key, value) == self.fail_put:
            raise OSError("simulated SharedPreferences write failure")
        self.values[key] = copy.deepcopy(value)
        self.cache[key] = copy.deepcopy(value)

    async def get_preference(self, scope, scope_id, key):
        assert (scope, scope_id) == ("unknown", "unknown")
        value = self.get(key)
        return SimpleNamespace(value={"val": value}) if key in self.values else None

    async def put_async(self, scope, scope_id, key, value):
        assert (scope, scope_id) == ("unknown", "unknown")
        # AstrBot v4.30 updates the cache before it tries to commit.
        self.cache[key] = copy.deepcopy(value)
        self.put(key, value)


class DailyDeductionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sp = MemoryPreferences()
        self.now = datetime(2026, 12, 3, 0, 5)
        package = ModuleType("_afdian_daily_test")
        package.__path__ = [str(Path(__file__).resolve().parents[1])]
        services = ModuleType("_afdian_daily_test.services")
        services.Services = SimpleNamespace
        astrbot = ModuleType("astrbot")
        astrbot.__path__ = []
        core = ModuleType("astrbot.core")
        core.sp = self.sp
        with patch.dict(sys.modules, {
            package.__name__: package,
            services.__name__: services,
            astrbot.__name__: astrbot,
            core.__name__: core,
        }):
            self.cron = importlib.import_module(f"{package.__name__}.cron_tasks")
            self.storage = importlib.import_module(f"{package.__name__}.storage")

        clock = patch.object(self.cron, "datetime", wraps=datetime)
        clock.start().now.side_effect = lambda: self.now
        self.addCleanup(clock.stop)

    def runner(self):
        return self.cron.CronTasks(SimpleNamespace(
            storage=self.storage.StorageManager(), sp=self.sp, wire=None,
        ))

    def seed(self, key, days, *, level="1", l2=0):
        self.sp.put(key, {"active_level": level, "l1_days": days, "l2_days": l2})

    async def test_partial_failure_resumes_after_reload_without_double_deduction(self):
        self.seed("a", 5)
        self.seed("b", 5)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a", "b"])
        self.sp.fail_get = "b"
        with self.assertRaises(OSError):
            await self.runner()._run_daily(DAY)
        self.assertEqual(self.sp.get("a")["l1_days"], 4)
        self.assertIsNone(self.sp.get(self.storage.SP_DAILY_LOCK))
        self.sp.fail_get = None

        # A new signup was not in the original midnight snapshot.
        self.seed("new", 7)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a", "b", "new"])
        restarted = self.runner()
        await restarted._run_daily()
        await restarted._run_daily(DAY)
        self.assertEqual([self.sp.get(k)["l1_days"] for k in ("a", "b", "new")], [4, 4, 7])
        self.assertEqual(self.sp.get(self.storage.SP_DAILY_LOCK), DAY)
        self.assertIsNone(self.sp.get(self.storage.SP_DAILY_PENDING))

    async def test_retry_after_balance_write_failure_uses_committed_value(self):
        self.seed("a", 5)
        self.seed("b", 5)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a", "b"])
        original = self.sp.put_async

        async def fail_b_once(scope, scope_id, key, value):
            if key == "b":
                self.sp.cache[key] = copy.deepcopy(value)
                raise OSError("database write failed after updating the cache")
            await original(scope, scope_id, key, value)

        with patch.object(self.sp, "put_async", fail_b_once):
            with self.assertRaises(OSError):
                await self.runner()._run_daily(DAY)

        self.assertEqual((self.sp.get("a")["l1_days"], self.sp.get("b")["l1_days"]), (4, 5))
        self.assertEqual(self.sp.cache["b"]["l1_days"], 4)
        self.assertIsNotNone(self.sp.get(self.storage.SP_DAILY_PENDING))
        self.assertIsNone(self.sp.get(self.storage.SP_DAILY_LOCK))
        await self.runner()._run_daily()
        self.assertEqual((self.sp.get("a")["l1_days"], self.sp.get("b")["l1_days"]), (4, 4))
        self.assertIsNone(self.sp.get(self.storage.SP_DAILY_PENDING))

    async def test_failed_completion_write_retries_without_deducting_twice(self):
        self.seed("a", 5)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a"])
        self.sp.fail_put = (self.storage.SP_DAILY_LOCK, DAY)
        with self.assertRaises(OSError):
            await self.runner()._run_daily(DAY)
        self.assertEqual(self.sp.cache[self.storage.SP_DAILY_LOCK], DAY)
        self.assertIsNone(self.sp.get(self.storage.SP_DAILY_LOCK))
        self.sp.fail_put = None
        await self.runner()._run_daily()
        self.assertEqual(self.sp.get("a")["l1_days"], 4)
        self.assertEqual(self.sp.get(self.storage.SP_DAILY_LOCK), DAY)

    async def test_resuming_pending_day_does_not_swallow_next_day(self):
        self.seed("a", 5)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a"])
        self.sp.fail_get = "a"
        with self.assertRaises(OSError):
            await self.runner()._run_daily(DAY)
        self.sp.fail_get = None
        await self.runner()._run_daily(NEXT_DAY)
        self.assertEqual(self.sp.get("a")["l1_days"], 3)
        self.assertEqual(self.sp.get(self.storage.SP_DAILY_LOCK), NEXT_DAY)

    async def test_cron_startup_after_midnight_processes_both_days(self):
        self.seed("a", 5)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a"])
        self.sp.put(self.storage.SP_DAILY_PENDING, {"day": DAY, "keys": ["a"]})
        self.now = datetime(2026, 12, 4, 0, 5)

        async def stop_at_sleep(seconds):
            self.assertEqual(seconds, 86100)
            raise asyncio.CancelledError

        with patch.object(self.cron.asyncio, "sleep", stop_at_sleep):
            await self.runner().cron_daily()
            await self.runner().cron_daily()
        self.assertEqual(self.sp.get("a")["l1_days"], 3)
        self.assertEqual(self.sp.get(self.storage.SP_DAILY_LOCK), NEXT_DAY)

    async def test_failed_handoff_can_resume_after_another_restart(self):
        self.seed("a", 5)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a"])
        yesterday = {"day": DAY, "keys": ["a"]}
        self.sp.put(self.storage.SP_DAILY_PENDING, yesterday)
        self.now = datetime(2026, 12, 4, 0, 5)
        self.sp.fail_put = (self.storage.SP_DAILY_PENDING, {"day": NEXT_DAY, "keys": ["a"]})

        with self.assertRaises(OSError):
            await self.runner()._run_daily()
        self.assertEqual(self.sp.get("a")["l1_days"], 4)
        self.assertEqual(self.sp.get(self.storage.SP_DAILY_LOCK), DAY)
        self.assertEqual(self.sp.get(self.storage.SP_DAILY_PENDING), yesterday)

        self.sp.fail_put = None
        await self.runner()._run_daily()
        self.assertEqual(self.sp.get("a")["l1_days"], 3)
        self.assertEqual(self.sp.get(self.storage.SP_DAILY_LOCK), NEXT_DAY)
        self.assertIsNone(self.sp.get(self.storage.SP_DAILY_PENDING))

    async def test_startup_without_pending_does_not_charge(self):
        self.seed("a", 5)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a"])
        self.sp.put(self.storage.SP_DAILY_LOCK, DAY)
        self.now = datetime(2026, 12, 4, 0, 5)
        await self.runner()._run_daily()
        self.assertEqual(self.sp.get("a")["l1_days"], 5)
        self.assertEqual(self.sp.get(self.storage.SP_DAILY_LOCK), DAY)

    async def test_downgrade_cleanup_resumes_and_keeps_binding(self):
        self.seed("a", 1)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a"])
        self.sp.fail_put = (self.storage.SP_ACTIVE_UMOS, [])
        with self.assertRaises(OSError):
            await self.runner()._run_daily(DAY)
        self.assertEqual(self.sp.get("a")["active_level"], "0")
        self.sp.fail_put = None
        await self.runner()._run_daily()
        self.assertEqual(self.sp.get("a")["remaining_days"], 0)
        self.assertEqual(self.sp.get(self.storage.SP_ACTIVE_UMOS), [])

    async def test_legacy_completion_and_startup_do_not_start_unscheduled_charge(self):
        self.seed("a", 5)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a"])
        self.sp.put(self.storage.SP_DAILY_LOCK, DAY)
        runner = self.runner()
        await runner._run_daily()
        await runner._run_daily(DAY)
        self.assertEqual(self.sp.get("a")["l1_days"], 5)
        await runner._run_daily(NEXT_DAY)
        self.assertEqual(self.sp.get("a")["l1_days"], 4)

    async def test_level_two_switch_and_concurrent_same_day_calls(self):
        self.seed("a", 5, level="2", l2=1)
        self.sp.put(self.storage.SP_ACTIVE_UMOS, ["a"])
        runner = self.runner()
        await asyncio.gather(runner._run_daily(DAY), runner._run_daily(DAY))
        record = self.sp.get("a")
        self.assertEqual((record["active_level"], record["l2_days"], record["l1_days"]), ("1", 0, 5))

    async def test_cron_retries_transient_error(self):
        runner = self.runner()
        calls = []

        async def run(day):
            calls.append(day)
            if len(calls) == 1:
                raise OSError("transient")

        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                raise asyncio.CancelledError

        runner._run_daily = run
        with patch.object(self.cron.asyncio, "sleep", sleep):
            await runner.cron_daily()
        self.assertEqual(calls, [None, None])
        self.assertEqual(waits[0], self.cron.DAILY_RETRY_INTERVAL)


if __name__ == "__main__":
    unittest.main()
