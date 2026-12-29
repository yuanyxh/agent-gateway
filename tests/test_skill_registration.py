import os
import tempfile

os.environ.setdefault("QDRANT_PATH", tempfile.mkdtemp(prefix="agent-gateway-test-"))

import asyncio
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent

from agent_gateway.core import config_loader
from agent_gateway.services.mcp import server_skills

SKILLS = {
    "alpha": {"name": "alpha", "description": "A", "content": "alpha body"},
    "beta": {"name": "beta", "description": "B", "content": "beta body"},
}


def _call(mcp: MCPServer[Any], name: str) -> CallToolResult:
    result = asyncio.run(mcp.call_tool(name, {}))
    assert isinstance(result, CallToolResult)
    return result


def _text(result: CallToolResult) -> str:
    block = result.content[0]
    assert isinstance(block, TextContent)
    return block.text


class ScopedSkillDiscoveryTest(unittest.TestCase):
    def test_local_env_uses_base_notes_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_dir = root / "notes" / "MCP" / "Skills" / "demo"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\nname: demo\ndescription: Demo skill\n---\ndemo body\n",
                encoding="utf-8",
            )
            scoped_dir = (
                root
                / "notes"
                / "scopes"
                / "personal:alice"
                / "MCP"
                / "Skills"
                / "ghost"
            )
            scoped_dir.mkdir(parents=True)
            (scoped_dir / "SKILL.md").write_text(
                "---\nname: ghost\ndescription: Scoped skill\n---\nghost body\n",
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {"GATEWAY_HOME": str(root), "GATEWAY_USER_ID": "alice"},
                clear=False,
            ):
                for key in ("NOTES_DIR", "GATEWAY_TENANT_ID", "GATEWAY_TENANT_ROOT"):
                    os.environ.pop(key, None)
                config_loader.reset_cache()
                self.addCleanup(config_loader.reset_cache)
                self.assertEqual(server_skills.skills_dir(), str(skill_dir.parent))
                skills = server_skills.scan_skills()
                self.assertIn("demo", skills)
                self.assertNotIn("ghost", skills)
                self.assertEqual(server_skills.find_skill_dir("demo"), str(skill_dir))

    def test_named_tenant_bound_scope_uses_scoped_skills(self) -> None:
        from agent_gateway.core.principal import Principal, ScopeFilter, ScopeRef
        from agent_gateway.core.scope import bind_identity
        from agent_gateway.core.tenant import TenantContext, bind_tenant_context

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "agent-gateway.yaml").write_text(
                f'notes:\n  dir: "{root}/notes"\n', encoding="utf-8"
            )
            scope = "personal:acme:alice"
            skill_dir = root / "notes" / "scopes" / scope / "MCP" / "Skills" / "demo"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\nname: demo\ndescription: Demo skill\n---\ndemo body\n",
                encoding="utf-8",
            )
            ctx = TenantContext("acme", "alice", str(root))
            principal = Principal(
                tenant_id="acme",
                user_id="alice",
                readable_scope_ids=(scope,),
                active_scope_id=scope,
                mode="jwt",
            )
            ref = ScopeRef("acme", scope, "alice")
            filt = ScopeFilter("acme", (scope,), scope)
            config_loader.reset_cache()
            self.addCleanup(config_loader.reset_cache)
            with bind_tenant_context(ctx), bind_identity(principal, ref, filt):
                self.assertEqual(server_skills.skills_dir(), str(skill_dir.parent))
                self.assertIn("demo", server_skills.scan_skills())
                self.assertEqual(server_skills.find_skill_dir("demo"), str(skill_dir))


class SkillRegistrationTest(unittest.TestCase):
    def _registered(self) -> MCPServer[Any]:
        mcp = MCPServer("probe")
        with patch.object(server_skills, "scan_skills", return_value=SKILLS):
            server_skills.register_skill_tools(mcp)
        return mcp

    def test_each_skill_returns_its_own_body(self) -> None:
        mcp = self._registered()
        with patch.object(server_skills, "scan_skills", return_value=SKILLS):
            alpha = _call(mcp, "alpha")
            beta = _call(mcp, "beta")
        self.assertEqual(_text(alpha), "alpha body")
        self.assertEqual(_text(beta), "beta body")

    def test_skill_result_has_no_structured_content(self) -> None:
        mcp = self._registered()
        with patch.object(server_skills, "scan_skills", return_value=SKILLS):
            alpha = _call(mcp, "alpha")
        self.assertIsNone(alpha.structured_content)

    def test_skill_body_is_read_per_call(self) -> None:
        mcp = self._registered()
        changed = {"alpha": {**SKILLS["alpha"], "content": "alpha updated"}}
        with patch.object(server_skills, "scan_skills", return_value=changed):
            alpha = _call(mcp, "alpha")
        self.assertEqual(_text(alpha), "alpha updated")


if __name__ == "__main__":
    unittest.main()
