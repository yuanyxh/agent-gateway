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


_F = TypeVar("_F", bound=Callable[..., Any])


def _passthrough_decorator(*_args: object, **_kwargs: object) -> Callable[[_F], _F]:
    def wrap(func: _F) -> _F:
        return func

    return wrap


class ProjectRefreshHandlerTest(unittest.TestCase):
    _tmp: ClassVar[tempfile.TemporaryDirectory[str]]
    _env_patch: ClassVar[mock._patch_dict]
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
        cls.server = importlib.import_module("agent_gateway.services.memory.service")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._env_patch.stop()
        cls._tmp.cleanup()

    def _service(self) -> Any:
        from types import SimpleNamespace

        from agent_gateway.core.tenant import TenantContext

        return self.server.MemoryService(
            TenantContext.default_local(), SimpleNamespace()
        )

    def _register(self, project: Path, project_id: str) -> str:
        from agent_gateway.core.project_registry import register_project
        from agent_gateway.core.tenant import TenantContext

        entry = register_project(
            TenantContext.default_local(), project_id, str(project)
        )
        return entry.root

    def test_lookup_schedules_refresh(self) -> None:
        from agent_gateway.services.graph import refresh

        project = Path(self._tmp.name) / "lookup-project"
        project.mkdir()
        root = self._register(project, "lookup-project")
        with mock.patch.object(refresh, "schedule_project_graph_refresh") as schedule:
            asyncio.run(
                self._service().tool_project_lookup(
                    {"path": str(project), "query": "missing"}
                )
            )
        schedule.assert_called_once_with(root)

    def test_impact_schedules_refresh(self) -> None:
        from agent_gateway.services.graph import refresh

        project = Path(self._tmp.name) / "impact-project"
        project.mkdir()
        root = self._register(project, "impact-project")
        with mock.patch.object(refresh, "schedule_project_graph_refresh") as schedule:
            asyncio.run(
                self._service().tool_project_impact(
                    {"path": str(project), "target": "missing"}
                )
            )
        schedule.assert_called_once_with(root)


if __name__ == "__main__":
    unittest.main()
