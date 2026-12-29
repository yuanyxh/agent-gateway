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

    def test_include_callers_on_direct_and_pipeline_paths(self) -> None:
        from agent_gateway.services.graph import refresh

        project = Path(self._tmp.name) / "callers-project"
        project.mkdir()
        root = Path(self._register(project, "callers-project"))
        from agent_gateway.core import project_paths
        from agent_gateway.core.tenant import TenantContext

        db_path = project_paths.graph_db_path(str(root), TenantContext.default_local())
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db_path.write_text("")
        service = self._service()
        fake_pipeline = type(
            "_FakePipeline",
            (),
            {
                "__init__": lambda self, **_kw: None,
                "run": lambda self, *_a: {
                    "status": "ok",
                    "results": [
                        {
                            "name": "scan",
                            "kind": "function",
                            "file": "a.py",
                            "locator": {"file": "a.py", "line": 10, "end_line": 20},
                            "caller_count": 1,
                            "top_callers": [{"file": "b.py"}],
                            "resolver": "treesitter",
                        }
                    ],
                    "errors": [],
                    "trace_id": "gl_test",
                },
            },
        )
        with (
            mock.patch.object(refresh, "schedule_project_graph_refresh"),
            mock.patch.object(self.server, "Pipeline", fake_pipeline),
        ):
            with_callers = asyncio.run(
                service.tool_project_lookup(
                    {"path": str(project), "query": "scan", "include_callers": True}
                )
            )
            without_callers = asyncio.run(
                service.tool_project_lookup({"path": str(project), "query": "scan"})
            )
        self.assertEqual(with_callers["results"][0]["topCallers"], [{"file": "b.py"}])
        self.assertNotIn("topCallers", without_callers["results"][0])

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
