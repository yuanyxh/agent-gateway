"""Public interfaces for the host-bound business modules."""

from __future__ import annotations

import unittest

from agent_gateway.services.summarize import api as summarize_api


class ServiceApiTest(unittest.TestCase):
    def test_summarize_run_is_callable(self) -> None:
        self.assertTrue(callable(summarize_api.run))


if __name__ == "__main__":
    unittest.main()
