"""System timezone resolution across POSIX and Windows."""

from __future__ import annotations

import unittest
from zoneinfo import ZoneInfoNotFoundError
from datetime import datetime
from unittest import mock

from agent_gateway.core import platform as plat


class PlatformTimezoneTest(unittest.TestCase):
    def test_system_timezone_returns_usable_zone(self) -> None:
        tz, name = plat.system_timezone()
        self.assertTrue(name)
        self.assertIsNotNone(datetime.now(tz).tzinfo)

    def test_windows_does_not_read_etc_files(self) -> None:
        with (
            mock.patch.object(plat, "WINDOWS", True),
            mock.patch(
                "pathlib.Path.read_text", side_effect=AssertionError("POSIX read")
            ),
        ):
            tz, name = plat.system_timezone()
            self.assertTrue(name)
            self.assertIsNotNone(tz)

    def test_invalid_zone_falls_back_to_utc_offset(self) -> None:
        with mock.patch.object(
            plat, "ZoneInfo", side_effect=ZoneInfoNotFoundError("missing")
        ):
            tz, name = plat.system_timezone()
            self.assertIsNotNone(datetime.now(tz).tzinfo)
            self.assertTrue(name.startswith("UTC"))
            self.assertIsNotNone(datetime.now(tz).utcoffset())


if __name__ == "__main__":
    unittest.main()
