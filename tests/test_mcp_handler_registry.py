import os
import tempfile

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio
import inspect
import json
import unittest
from unittest import mock

from mcp.types import TextContent

from agent_gateway.services.mcp import server


class HandlerRegistryTest(unittest.TestCase):
    def test_every_handler_is_async_with_one_arguments_param(self) -> None:
        """装饰器挂到辅助函数上会让 HANDLERS 指向错误的可调用对象。"""
        self.assertTrue(server.HANDLERS)
        for name, handler in server.HANDLERS.items():
            with self.subTest(tool=name):
                self.assertTrue(
                    inspect.iscoroutinefunction(handler),
                    f"{name} 注册的不是 async handler",
                )
                params = list(inspect.signature(handler).parameters.values())
                self.assertEqual([p.name for p in params], ["arguments"])


class ProjectLookupHandlerTest(unittest.TestCase):
    def test_no_match_carries_diagnostics_through_pipeline(self) -> None:
        pipeline = mock.Mock()
        pipeline.run.return_value = {
            "status": "no_match",
            "results": [],
            "errors": [],
            "trace_id": "t1",
        }
        diagnostic = {
            "status": "no_match",
            "searched": ["symbols", "files"],
            "coverage": {"files": 1},
        }
        handler = server.HANDLERS["project_lookup"]
        with (
            mock.patch.object(server, "_schedule_project_refresh", mock.AsyncMock()),
            mock.patch.object(server, "Pipeline", return_value=pipeline),
            mock.patch.object(server, "tool_project_lookup", return_value=diagnostic),
            mock.patch.object(os.path, "isdir", return_value=True),
            mock.patch.object(os.path, "isfile", return_value=True),
        ):

            async def invoke() -> list[TextContent]:
                return await handler({"path": "/p", "query": "x"})

            result = asyncio.run(invoke())

        data = json.loads(result[0].text)
        self.assertEqual(data["status"], "no_match")
        self.assertEqual(data["searched"], ["symbols", "files"])
        self.assertEqual(data["coverage"], {"files": 1})


if __name__ == "__main__":
    unittest.main()
