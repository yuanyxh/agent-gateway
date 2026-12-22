"""MCP handlers must schedule graph refresh before serving a query."""

from __future__ import annotations

import asyncio
import importlib
import os
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, TypeVar
from unittest import mock

import mcp.server

_F = TypeVar("_F", bound=Callable[..., Any])


def _passthrough_decorator(*_args: object, **_kwargs: object) -> Callable[[_F], _F]:
    def wrap(func: _F) -> _F:
        return func

    return wrap


class ProjectRefreshHandlerTest(unittest.TestCase):
    _tmp: ClassVar[tempfile.TemporaryDirectory[str]]
    _env_patch: ClassVar[mock._patch_dict]
    _list_patch: ClassVar[mock._patch[Any]]
    _call_patch: ClassVar[mock._patch[Any]]
    server: ClassVar[ModuleType]

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls._env_patch = mock.patch.dict(
            os.environ,
            {
                "GATEWAY_HOME": str(Path(cls._tmp.name) / "home"),
                "QDRANT_PATH": str(Path(cls._tmp.name) / "qdrant"),
                "MCP_PORT": "19001",
            },
        )
        cls._env_patch.start()
        cls._list_patch = mock.patch.object(
            mcp.server.Server, "list_tools", _passthrough_decorator, create=True
        )
        cls._call_patch = mock.patch.object(
            mcp.server.Server, "call_tool", _passthrough_decorator, create=True
        )
        cls._list_patch.start()
        cls._call_patch.start()
        cls.server = importlib.import_module("agent_gateway.services.mcp.server")

    @classmethod
    def tearDownClass(cls) -> None:
        client = getattr(cls.server, "client", None)
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        cls._call_patch.stop()
        cls._list_patch.stop()
        cls._env_patch.stop()
        cls._tmp.cleanup()

    def test_lookup_schedules_refresh(self) -> None:
        from agent_gateway.services.graph import refresh

        project = Path(self._tmp.name) / "lookup-project"
        project.mkdir()
        with mock.patch.object(refresh, "schedule_project_graph_refresh") as schedule:
            asyncio.run(
                self.server._handle_project_lookup(
                    {"path": str(project), "query": "missing"}
                )
            )
        schedule.assert_called_once_with(str(project))

    def test_impact_schedules_refresh(self) -> None:
        from agent_gateway.services.graph import refresh

        project = Path(self._tmp.name) / "impact-project"
        project.mkdir()
        with mock.patch.object(refresh, "schedule_project_graph_refresh") as schedule:
            asyncio.run(
                self.server._handle_project_impact(
                    {"path": str(project), "target": "missing"}
                )
            )
        schedule.assert_called_once_with(str(project))


if __name__ == "__main__":
    unittest.main()
