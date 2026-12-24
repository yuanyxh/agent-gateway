import os
import tempfile

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio
import inspect
import json
import unittest
from typing import Any


from agent_gateway.services.edge.routes import EdgeToolDispatcher


class _FakeWorkerClient:
    async def tool(
        self, name: str, arguments: dict[str, Any], context: Any, **kwargs: Any
    ) -> dict[str, Any]:
        return {"name": name, "arguments": arguments}


class HandlerRegistryTest(unittest.TestCase):
    def test_every_handler_is_async_with_one_arguments_param(self) -> None:
        dispatcher = EdgeToolDispatcher(_FakeWorkerClient())
        handlers = dispatcher.handlers()
        self.assertTrue(handlers)
        for name, handler in handlers.items():
            with self.subTest(tool=name):
                self.assertTrue(
                    inspect.iscoroutinefunction(handler),
                    f"{name} 注册的不是 async handler",
                )
                params = list(inspect.signature(handler).parameters.values())
                self.assertEqual([p.name for p in params], ["arguments"])


class ProjectLookupHandlerTest(unittest.TestCase):
    def test_memory_tools_forward_arguments_over_worker_client(self) -> None:
        from agent_gateway.core.tenant import TenantContext, bind_tenant_context

        dispatcher = EdgeToolDispatcher(_FakeWorkerClient())
        with bind_tenant_context(TenantContext.default_local()):
            result = asyncio.run(
                dispatcher.dispatch("project_lookup", {"path": "/p", "query": "x"})
            )
        data = json.loads(result[0].text)
        self.assertEqual(data["name"], "project_lookup")
        self.assertEqual(data["arguments"]["path"], "/p")


if __name__ == "__main__":
    unittest.main()
