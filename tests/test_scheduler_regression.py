import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_gateway.services.memory import archive, schedule_status  # noqa: E402


class ArchiveSchedulerDisabledTest(unittest.TestCase):
    def tearDown(self) -> None:
        schedule_status.reset()

    def test_zero_interval_returns_without_running_archive(self) -> None:
        async def fail_sleep(_seconds: float) -> None:
            raise AssertionError("disabled archive scheduler must not sleep")

        async def fail_sync(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("disabled archive scheduler must not run")

        schedule_status.reset()
        with (
            mock.patch.object(
                archive,
                "_tuning",
                return_value=SimpleNamespace(archive_interval_hours=0),
            ),
            mock.patch.object(asyncio, "sleep", side_effect=fail_sleep),
            mock.patch.object(archive, "run_archive_sync", side_effect=fail_sync),
        ):
            asyncio.run(archive.archive_scheduler(lambda: (None, None), fail_sync))
        state = schedule_status.snapshot()["archive"]
        self.assertFalse(state["enabled"])
        self.assertEqual(state["status"], "disabled")


class ProjectionScanSpecTest(unittest.TestCase):
    def test_default_interval_and_pages(self) -> None:
        from agent_gateway.core.tenant import TenantContext
        from agent_gateway.services.scheduler.jobs import job_specs

        specs = {spec.name: spec for spec in job_specs(TenantContext.default_local())}
        projection = specs["projection_scan"]
        self.assertEqual(projection.interval_s, 300.0)
        self.assertEqual(projection.params, {"pages": 15})


if __name__ == "__main__":
    unittest.main()
