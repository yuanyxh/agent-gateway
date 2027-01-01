"""P3 layered rule claims, migration and wiki retrieval modes."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

from agent_gateway.core.memory_domain import (
    Claim,
    ClaimStatus,
    Diagnostics,
    DomainBoundaryError,
    Evidence,
    WikiPage,
    validate_claim,
)
from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
from agent_gateway.services.storage import wiki as wiki_layout
from agent_gateway.services.storage import wiki_tools

TRACE_ID = "rt_20270101_180000_a1b2c3"
DIAG = Diagnostics(
    trace_id=TRACE_ID, request_id="req-p3", reason_code="", negotiation=()
)
SCOPE = "personal:demo"


def _claim(
    claim_id: str,
    text: str = "Synthetic rule statement",
    *,
    authority: str = "page",
    valid_from: str = "",
    valid_until: str = "",
    updated: str = "2026-12-31T00:00:00.000Z",
) -> Claim:
    return Claim(
        id=claim_id,
        claim=text,
        confidence=0.9,
        source="sources/synthetic.md",
        updated=updated,
        status=ClaimStatus.ACTIVE,
        evidence=(
            Evidence(
                id=f"ev-{claim_id}",
                excerpt=text,
                source_ref="sources/synthetic.md",
                status="active",
                diagnostics=DIAG,
            ),
        ),
        diagnostics=DIAG,
        authority=authority,
        valid_from=valid_from,
        valid_until=valid_until,
    )


def _page(
    page_id: str,
    claims: tuple[Claim, ...] | None = None,
    *,
    scope_id: str = SCOPE,
    path: str = "",
) -> WikiPage:
    primary = claims[0] if claims else _claim(f"claim-{page_id}")
    return WikiPage(
        id=page_id,
        path=path or f"sources/{page_id}.md",
        title="Synthetic page",
        scope=ScopeRef(tenant_id="local", scope_id=scope_id),
        owner="owner-demo",
        acl=("local",),
        version=1,
        content_hash="",
        claims=claims or (primary,),
        status="active",
        diagnostics=DIAG,
    )


def _write(root: Path, page: WikiPage) -> Path:
    target = root / "wiki" / page.path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(wiki_layout.render_wiki_page(page), encoding="utf-8")
    return target


def _write_claim(
    root: Path,
    name: str,
    authority: str,
    *,
    valid_from: str = "",
    valid_until: str = "",
    text: str = "Synthetic shared topic",
    scope_id: str = "",
) -> None:
    claim = _claim(
        f"claim-{name}",
        text,
        authority=authority,
        valid_from=valid_from,
        valid_until=valid_until,
    )
    _write(
        root,
        _page(
            f"page-{name}",
            (claim,),
            scope_id=scope_id or tenant_public_scope_id("local"),
            path=f"sources/{name}.md",
        ),
    )


class P3ClaimAuthorityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        wiki_layout.ensure_wiki_dirs(self.root / "wiki")
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_t1_new_fields_roundtrip_primary_and_secondary(self) -> None:
        primary = _claim("claim-p", "Primary rule", authority="project")
        secondary = _claim(
            "claim-s",
            "Secondary rule",
            authority="user",
            valid_from="2026-01-01T00:00:00.000Z",
            valid_until="2027-01-01T00:00:00.000Z",
        )
        path = _write(self.root, _page("page-roundtrip", (primary, secondary)))
        parsed = wiki_layout.parse_wiki_page(path)
        self.assertEqual(parsed.claims[0].authority, "project")
        self.assertEqual(parsed.claims[0].valid_from, "")
        self.assertEqual(parsed.claims[0].valid_until, "")
        self.assertEqual(parsed.claims[1].authority, "user")
        self.assertEqual(parsed.claims[1].valid_from, "2026-01-01T00:00:00.000Z")
        self.assertEqual(parsed.claims[1].valid_until, "2027-01-01T00:00:00.000Z")
        self.assertEqual(
            path.read_text(encoding="utf-8"), wiki_layout.render_wiki_page(parsed)
        )

    def test_t1_legacy_claim_defaults(self) -> None:
        page = _page("page-legacy")
        path = _write(self.root, page)
        payload = json.loads(path.read_text(encoding="utf-8").split("---\n")[1])
        for key in ("authority", "valid_from", "valid_until", "content_hash"):
            payload.pop(key, None)
        payload["claims"] = []
        payload["content_hash"] = wiki_layout._content_hash(payload)
        path.write_text(
            f"---\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n---\n"
            f"{page.claims[0].claim}\n",
            encoding="utf-8",
        )
        parsed = wiki_layout.parse_wiki_page(path)
        self.assertEqual(parsed.claims[0].authority, "page")
        self.assertEqual(parsed.claims[0].valid_from, "")
        self.assertEqual(parsed.claims[0].valid_until, "")
        raw = {
            "id": "claim-validated",
            "claim": "synthetic",
            "confidence": 0.9,
            "source": "sources/synthetic.md",
            "updated": "2026-12-31T00:00:00.000Z",
            "status": "active",
            "evidence": [],
            "diagnostics": {
                "trace_id": TRACE_ID,
                "request_id": "req-p3",
                "reason_code": "",
                "negotiation": [],
            },
        }
        validated = validate_claim(raw)
        self.assertEqual(validated.authority, "page")
        self.assertEqual(validated.valid_from, "")
        self.assertEqual(validated.valid_until, "")

    def test_t1_invalid_authority_rejected(self) -> None:
        with self.assertRaises(DomainBoundaryError) as raised:
            wiki_layout._decode_claim(
                {
                    "id": "claim-bad",
                    "authority": "invalid/level!x" * 4,
                    "diagnostics": {
                        "trace_id": TRACE_ID,
                        "request_id": "req-p3",
                        "reason_code": "",
                        "negotiation": [],
                    },
                }
            )
        self.assertEqual(raised.exception.reason_code, "scope_invalid")
        raw = {
            "id": "claim-bad",
            "claim": "synthetic",
            "confidence": 0.9,
            "source": "sources/synthetic.md",
            "updated": "2026-12-31T00:00:00.000Z",
            "status": "active",
            "evidence": [],
            "authority": "invalid/level!x" * 4,
            "diagnostics": {
                "trace_id": TRACE_ID,
                "request_id": "req-p3",
                "reason_code": "",
                "negotiation": [],
            },
        }
        with self.assertRaises(DomainBoundaryError) as raised2:
            validate_claim(raw)
        self.assertEqual(raised2.exception.reason_code, "invalid_request")

    def test_t2_empty_and_missing_rules(self) -> None:
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki

        rules_root = self.root / "MCP" / "Rules"
        wiki_root = self.root / "wiki"
        result = compile_rules_to_wiki(rules_root, wiki_root, trace_id=TRACE_ID)
        self.assertEqual(result.claims, 0)
        self.assertFalse(result.truncated)
        self.assertFalse((wiki_root / "Rules").exists())

    def test_t2_oversize_rules_rejected(self) -> None:
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki

        rules_root = self.root / "MCP" / "Rules"
        rules_root.mkdir(parents=True, exist_ok=True)
        oversize = rules_root / "norms_global.rules"
        oversize.write_text(
            "### Oversized\n" + ("x" * (5 * 1024 * 1024 + 16)), encoding="utf-8"
        )
        result = compile_rules_to_wiki(
            rules_root, self.root / "wiki", trace_id=TRACE_ID
        )
        self.assertTrue(result.truncated)
        self.assertGreater(result.remaining_bytes, 0)
        self.assertEqual(result.reason_code, "budget_exceeded")
        self.assertFalse((self.root / "wiki" / "Rules" / "norms_global.md").exists())

    def test_t2_rules_compile_cursor_and_idempotent(self) -> None:
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki
        from agent_gateway.services.summarize.summary_rules import (
            _render_rules_file,
            rule_levels,
        )

        rules_root = self.root / "MCP" / "Rules"
        rules_root.mkdir(parents=True, exist_ok=True)
        levels = {level.id for level in rule_levels()}
        for level_id in ("global", "user"):
            if level_id not in levels:
                continue
            entries = [
                {
                    "title": f"Rule {level_id}-{index}",
                    "domain": "synthetic",
                    "norm": f"Synthetic norm {level_id}-{index}",
                    "source": "synthetic-source",
                    "date": "2026-12-30",
                    "keywords": [],
                }
                for index in range(3)
            ]
            (rules_root / f"norms_{level_id}.rules").write_text(
                _render_rules_file(level_id, entries), encoding="utf-8"
            )
        wiki_root = self.root / "wiki"
        cursor = ""
        result = None
        for _ in range(16):
            result = compile_rules_to_wiki(
                rules_root, wiki_root, cursor=cursor, batch_size=2, trace_id=TRACE_ID
            )
            self.assertEqual(result.trace_id, TRACE_ID)
            cursor = result.next_cursor
            if not cursor:
                break
        assert result is not None
        self.assertEqual(cursor, "")
        pages = sorted((wiki_root / "Rules").glob("norms_*.md"))
        self.assertTrue(pages)
        first_hashes = {path.name: path.read_bytes() for path in pages}
        for path in pages:
            parsed = wiki_layout.parse_wiki_page(path)
            expected = path.stem.removeprefix("norms_")
            self.assertEqual(len(parsed.claims), 3)
            for claim in parsed.claims:
                self.assertEqual(claim.authority, expected)
                self.assertEqual(claim.valid_from, "")
                self.assertEqual(claim.valid_until, "")
                self.assertEqual(claim.source, f"wiki/Rules/norms_{expected}.rules")
        again = compile_rules_to_wiki(rules_root, wiki_root, trace_id=TRACE_ID)
        self.assertEqual(again.claims, 6)
        self.assertEqual({path.name: path.read_bytes() for path in pages}, first_hashes)


class P3MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        wiki_layout.ensure_wiki_dirs(self.root / "wiki")
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def _legacy_pages(self, count: int) -> list[Path]:
        paths: list[Path] = []
        for index in range(count):
            page = _page(f"legacy-{index:02d}")
            path = _write(self.root, page)
            payload = json.loads(path.read_text(encoding="utf-8").split("---\n")[1])
            for key in ("authority", "valid_from", "valid_until", "content_hash"):
                payload.pop(key, None)
            payload["content_hash"] = wiki_layout._content_hash(payload)
            path.write_text(
                f"---\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n---\n"
                f"{page.claims[0].claim}\n",
                encoding="utf-8",
            )
            paths.append(path)
        return paths

    def _snapshot(self) -> dict[str, bytes]:
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def test_t3_dry_run_zero_writes_and_cursor(self) -> None:
        import subprocess
        import sys

        self._legacy_pages(35)
        before = self._snapshot()
        cmd = [
            sys.executable,
            str(
                Path(__file__).resolve().parents[1]
                / "scripts"
                / "migrate_claim_authority.py"
            ),
            "--notes-root",
            str(self.root),
            "--wiki-root",
            str(self.root / "wiki"),
            "--dry-run",
            "--limit",
            "16",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(report["pending"], 35)
        self.assertEqual(report["remaining"], 19)
        self.assertEqual(report["next_cursor"], "16")
        self.assertEqual(report["reason_code"], "")
        self.assertEqual(report["backup"], "")
        self.assertEqual(self._snapshot(), before)

    def test_t3_apply_resume_backup_and_idempotent(self) -> None:
        import subprocess
        import sys

        paths = self._legacy_pages(35)
        script = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "migrate_claim_authority.py"
        )
        base = [
            sys.executable,
            str(script),
            "--notes-root",
            str(self.root),
            "--wiki-root",
            str(self.root / "wiki"),
            "--apply",
            "--limit",
            "16",
        ]
        first = subprocess.run(base, capture_output=True, text=True, check=False)
        self.assertEqual(first.returncode, 0, first.stderr)
        report = json.loads(first.stdout.strip().splitlines()[-1])
        self.assertEqual(report["next_cursor"], "16")
        self.assertEqual(report["remaining"], 19)
        backup = Path(report["backup"])
        self.assertTrue(backup.is_dir())
        for rel in ("wiki", ".wiki-cache"):
            self.assertTrue((backup / rel).exists())
        for path in paths[:16]:
            payload = json.loads(path.read_text(encoding="utf-8").split("---\n")[1])
            self.assertEqual(payload["authority"], "page")
            self.assertEqual(payload["valid_from"], "")
            self.assertEqual(payload["valid_until"], "")
        second = subprocess.run(
            base + ["--cursor", report["next_cursor"]],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        report2 = json.loads(second.stdout.strip().splitlines()[-1])
        self.assertEqual(report2["next_cursor"], "32")
        self.assertEqual(report2["remaining"], 3)
        self.assertEqual(report2["backup"], str(backup))
        third = subprocess.run(
            base + ["--cursor", report2["next_cursor"]],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(third.returncode, 0, third.stderr)
        report3 = json.loads(third.stdout.strip().splitlines()[-1])
        self.assertEqual(report3["next_cursor"], "")
        self.assertEqual(report3["remaining"], 0)
        for path in paths:
            payload = json.loads(path.read_text(encoding="utf-8").split("---\n")[1])
            self.assertEqual(payload["authority"], "page")
        fourth = subprocess.run(base, capture_output=True, text=True, check=False)
        self.assertEqual(fourth.returncode, 0, fourth.stderr)
        report4 = json.loads(fourth.stdout.strip().splitlines()[-1])
        self.assertEqual(report4["pending"], 0)
        self.assertEqual(
            [path.resolve() for path in self.root.glob(".bak-p3-claim-authority-*")],
            [Path(backup).resolve()],
        )


class P3SearchModesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        wiki_layout.ensure_wiki_dirs(self.root / "wiki")
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def _write(self, name: str, scope_id: str, text: str = "Synthetic alpha") -> None:
        from agent_gateway.core.principal import ScopeRef

        page = WikiPage(
            id=f"page-{name}",
            path=f"sources/{name}.md",
            title="Synthetic",
            scope=ScopeRef(tenant_id="local", scope_id=scope_id),
            owner="demo",
            acl=(scope_id,),
            version=1,
            content_hash="",
            claims=(
                _claim(f"claim-{name}", text, authority=scope_id.split(":")[0][:16]),
            ),
            status="active",
            diagnostics=DIAG,
        )
        _write(self.root, page)

    def test_t4_three_modes_and_scope_forbidden(self) -> None:
        from agent_gateway.core.memory_domain import AccessPolicy, DomainBoundaryError
        from agent_gateway.core.principal import (
            Principal,
            ScopeFilter,
            ScopeRef,
            personal_scope_id,
            tenant_public_scope_id,
        )
        from agent_gateway.services.storage.wiki_tools import wiki_search

        public = tenant_public_scope_id("local")
        mine = personal_scope_id("local", "demo")
        other = personal_scope_id("local", "other")
        self._write("global", public)
        self._write("mine", mine)
        self._write("other", other)
        global_hits = wiki_search(
            "Synthetic alpha",
            scope=ScopeRef("local", public),
            mode="global",
            trace_id=TRACE_ID,
        )
        self.assertEqual({hit.items[0].id for hit in global_hits}, {"claim-global"})
        principal = Principal.local("local", "demo")
        from agent_gateway.core.scope import bind_principal

        with bind_principal(principal):
            personal_hits = wiki_search(
                "Synthetic alpha",
                scope=ScopeRef("local", mine),
                mode="personal",
                trace_id=TRACE_ID,
            )
        self.assertEqual({hit.items[0].id for hit in personal_hits}, {"claim-mine"})
        access = AccessPolicy(
            principal=principal,
            scope_filter=ScopeFilter(
                tenant_id="local",
                readable_scope_ids=(public, mine),
                active_scope_id=mine,
                mode="authorized",
            ),
            mode="authorized",
            diagnostics=DIAG,
        )
        authorized_hits = wiki_search(
            "Synthetic alpha",
            scope=ScopeRef("local", mine),
            access=access,
            mode="authorized",
            trace_id=TRACE_ID,
        )
        self.assertEqual(
            {hit.items[0].id for hit in authorized_hits}, {"claim-global", "claim-mine"}
        )
        with self.assertRaises(DomainBoundaryError) as raised:
            wiki_search(
                "Synthetic alpha",
                scope=ScopeRef("local", other),
                access=access,
                mode="authorized",
                trace_id=TRACE_ID,
            )
        self.assertEqual(raised.exception.reason_code, "scope_forbidden")

    def test_t4_limit_cap_and_cursor(self) -> None:
        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage.wiki_tools import wiki_search

        scope = ScopeRef("local", tenant_public_scope_id("local"))
        for index in range(25):
            self._write(f"p{index:02d}", scope.scope_id)
        first = wiki_search("Synthetic alpha", scope=scope, limit=30, trace_id=TRACE_ID)
        self.assertEqual(len(first), 20)
        self.assertTrue(first[0].truncated)
        self.assertEqual(first[0].next_cursor, "20")
        second = wiki_search(
            "Synthetic alpha", scope=scope, limit=5, cursor="20", trace_id=TRACE_ID
        )
        self.assertEqual(len(second), 5)
        self.assertFalse(second[0].truncated)

    def test_t4_single_scope_and_port_event(self) -> None:
        from unittest.mock import patch as mock_patch

        from agent_gateway.core.principal import (
            Principal,
            ScopeRef,
            personal_scope_id,
        )
        from agent_gateway.core.scope import bind_principal
        from agent_gateway.services.storage.wiki_tools import wiki_search

        mine = personal_scope_id("local", "demo")
        other = personal_scope_id("local", "other")
        self._write("mine", mine)
        self._write("other", other)
        with (
            bind_principal(Principal.local("local", "demo")),
            mock_patch.object(wiki_tools, "emit_port_event") as emitter,
        ):
            results = wiki_search(
                "Synthetic alpha",
                scope=ScopeRef("local", mine),
                mode="personal",
                trace_id=TRACE_ID,
            )
        self.assertEqual(emitter.call_count, 1)
        self.assertEqual(emitter.call_args.args[0], "storage.port.call")
        self.assertEqual(emitter.call_args.args[1].trace_id, TRACE_ID)
        self.assertEqual([hit.items[0].id for hit in results], ["claim-mine"])


class P3AuthorityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        wiki_layout.ensure_wiki_dirs(self.root / "wiki")
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_t5_authority_order_and_stable_sort(self) -> None:
        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage.claim_authority import authority_order
        from agent_gateway.services.storage.wiki_tools import wiki_search
        from agent_gateway.services.summarize.summary_rules import rule_levels

        levels = rule_levels()
        self.assertEqual(
            [
                authority_order(name, levels)
                for name in (
                    "global",
                    "tenant",
                    "department",
                    "project",
                    "user",
                    "page",
                )
            ],
            [0, 10, 20, 30, 40, 999],
        )
        for name in ("user", "project", "page", "global", "department", "tenant"):
            _write_claim(self.root, name, name, text=f"Synthetic shared topic {name}")
        results = wiki_search(
            "Synthetic shared topic",
            scope=ScopeRef("local", tenant_public_scope_id("local")),
            mode="global",
            limit=20,
            trace_id=TRACE_ID,
        )
        self.assertEqual(
            [hit.items[0].dimensions["authority"] for hit in results],
            ["global", "tenant", "department", "project", "user", "page"],
        )
        self.assertIn(
            "authority:global", [item for item in results[0].diagnostics.negotiation]
        )

    def test_t5_validity_window(self) -> None:
        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage.claim_authority import effective_claims
        from agent_gateway.services.storage.wiki_tools import wiki_search
        from agent_gateway.services.summarize.summary_rules import rule_levels

        _write_claim(
            self.root, "current", "global", valid_from="2026-01-01T00:00:00.000Z"
        )
        _write_claim(
            self.root, "expired", "global", valid_until="2020-01-01T00:00:00.000Z"
        )
        _write_claim(
            self.root, "future", "global", valid_from="2099-01-01T00:00:00.000Z"
        )
        now = datetime(2026, 12, 31, tzinfo=timezone.utc)
        pages = [
            wiki_layout.parse_wiki_page(path)
            for path in sorted((self.root / "wiki" / "sources").glob("*.md"))
        ]
        candidates = [(page, claim) for page in pages for claim in page.claims]
        effective = effective_claims(candidates, now=now, levels=rule_levels())
        self.assertEqual([claim.id for _page, claim in effective], ["claim-current"])
        self.assertEqual(len(candidates), 3)
        results = wiki_search(
            "Synthetic shared topic",
            scope=ScopeRef("local", tenant_public_scope_id("local")),
            mode="global",
            limit=20,
            trace_id=TRACE_ID,
        )
        self.assertEqual([hit.items[0].id for hit in results], ["claim-current"])

    def test_t5_same_order_tiebreak(self) -> None:
        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage.claim_authority import authority_order
        from agent_gateway.services.storage.wiki_tools import wiki_search
        from agent_gateway.services.summarize import summary_rules
        from agent_gateway.services.summarize.summary_rules import RuleLevel

        levels = (
            RuleLevel(id="zeta", label="Zeta", order=25),
            RuleLevel(id="alpha", label="Alpha", order=25),
        )
        _write_claim(self.root, "zeta", "zeta", text="Synthetic shared topic zeta")
        _write_claim(self.root, "alpha", "alpha", text="Synthetic shared topic alpha")
        with patch.object(summary_rules, "rule_levels", return_value=levels):
            self.assertEqual(authority_order("zeta", levels), 25)
            results = wiki_search(
                "Synthetic shared topic",
                scope=ScopeRef("local", tenant_public_scope_id("local")),
                mode="global",
                limit=20,
                trace_id=TRACE_ID,
            )
        self.assertEqual(
            [hit.items[0].dimensions["authority"] for hit in results],
            ["alpha", "zeta"],
        )


class P3ReviewHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        wiki_layout.ensure_wiki_dirs(self.root / "wiki")
        self.patch = patch.object(wiki_layout, "notes_dir", return_value=str(self.root))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def _migration_module(self) -> Any:
        import importlib.util

        script = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "migrate_claim_authority.py"
        )
        spec = importlib.util.spec_from_file_location(
            "p3_migrate_claim_authority", script
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _run_migration(self, *extra: str) -> dict[str, Any]:
        import io
        import contextlib

        module = self._migration_module()
        argv = [
            "migrate_claim_authority.py",
            "--notes-root",
            str(self.root),
            "--wiki-root",
            str(self.root / "wiki"),
            *extra,
        ]
        buffer = io.StringIO()
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(buffer):
            self.assertEqual(module.main(), 0)
        report: dict[str, Any] = json.loads(buffer.getvalue().strip().splitlines()[-1])
        return report

    def _legacy_pages(self, count: int) -> list[Path]:
        paths: list[Path] = []
        for index in range(count):
            page = _page(f"m-{index:02d}")
            path = _write(self.root, page)
            payload = json.loads(path.read_text(encoding="utf-8").split("---\n")[1])
            for key in ("authority", "valid_from", "valid_until", "content_hash"):
                payload.pop(key, None)
            payload["content_hash"] = wiki_layout._content_hash(payload)
            path.write_text(
                f"---\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n---\n"
                f"{page.claims[0].claim}\n",
                encoding="utf-8",
            )
            paths.append(path)
        return paths

    def test_full_cache_recompile_after_migration(self) -> None:
        self._legacy_pages(40)
        report = self._run_migration("--apply", "--limit", "40")
        self.assertEqual(report["remaining"], 0)
        self.assertEqual(report["reason_code"], "")
        cache = self.root / ".wiki-cache" / "claims.jsonl"
        rows = [
            json.loads(line) for line in cache.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(rows), 40)
        for row in rows:
            self.assertEqual(row["authority"], "page")
            self.assertEqual(row["valid_from"], "")
            self.assertEqual(row["valid_until"], "")

    def test_migration_timeout_does_not_skip_pages(self) -> None:
        module = self._migration_module()
        self._legacy_pages(40)
        with patch.object(module.time, "monotonic", side_effect=[0.0] + [100.0] * 100):
            report = self._run_migration("--apply", "--limit", "32")
        self.assertEqual(report["updated"], 0)
        self.assertEqual(report["pending"], 40)
        self.assertEqual(report["remaining"], 40)
        self.assertEqual(report["next_cursor"], "0")
        self.assertEqual(report["reason_code"], "budget_exceeded")

    def test_rules_page_cap_terminates_and_corrupt_file_rejected(self) -> None:
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki

        rules_root = self.root / "MCP" / "Rules"
        rules_root.mkdir(parents=True, exist_ok=True)
        entries = [
            {
                "title": f"Rule {index}",
                "domain": "synthetic",
                "norm": f"Synthetic norm {index}",
                "source": "synthetic",
                "date": "2026-12-30",
                "keywords": [],
            }
            for index in range(70)
        ]
        from agent_gateway.services.summarize.summary_rules import _render_rules_file

        (rules_root / "norms_global.rules").write_text(
            _render_rules_file("global", entries), encoding="utf-8"
        )
        cursor = ""
        for _ in range(40):
            result = compile_rules_to_wiki(
                rules_root,
                self.root / "wiki",
                cursor=cursor,
                batch_size=2,
                trace_id=TRACE_ID,
            )
            cursor = result.next_cursor
            if not cursor:
                break
        self.assertFalse(result.truncated)
        self.assertEqual(result.reason_code, "")
        self.assertEqual(result.next_cursor, "")
        self.assertEqual(result.remaining, 0)
        shards = sorted((self.root / "wiki" / "Rules").glob("norms_global*.md"))
        self.assertEqual(len(shards), 2)
        self.assertEqual(
            sum(len(wiki_layout.parse_wiki_page(path).claims) for path in shards), 70
        )
        (rules_root / "norms_user.rules").write_bytes(
            b"### Corrupt\n- Norm: \xff\xfe bad utf8\n"
        )
        bad = compile_rules_to_wiki(rules_root, self.root / "wiki", trace_id=TRACE_ID)
        self.assertTrue(bad.truncated)
        self.assertEqual(bad.reason_code, "budget_exceeded")
        self.assertGreater(bad.remaining_bytes, 0)

    def test_rules_budget_timeout_and_invalid_cursor(self) -> None:
        from agent_gateway.services.storage import wiki_rules
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki

        rules_root = self.root / "MCP" / "Rules"
        rules_root.mkdir(parents=True, exist_ok=True)
        from agent_gateway.services.summarize.summary_rules import _render_rules_file

        (rules_root / "norms_global.rules").write_text(
            _render_rules_file(
                "global",
                [
                    {
                        "title": f"Rule {index}",
                        "domain": "synthetic",
                        "norm": f"Synthetic norm {index}",
                        "source": "synthetic",
                        "date": "2026-12-30",
                        "keywords": [],
                    }
                    for index in range(10)
                ],
            ),
            encoding="utf-8",
        )
        with patch(
            "agent_gateway.services.storage.wiki_rules.time.monotonic",
            side_effect=[0.0] + [100.0] * 20,
        ):
            with patch.object(wiki_rules, "emit_port_event") as emitter:
                timed = compile_rules_to_wiki(
                    rules_root, self.root / "wiki", trace_id=TRACE_ID
                )
        self.assertEqual(timed.reason_code, "budget_exceeded")
        self.assertTrue(timed.truncated)
        self.assertEqual(timed.next_cursor, "0")
        self.assertTrue(
            any(
                call.args[0] == "storage.port.budget_exceeded"
                for call in emitter.call_args_list
            )
        )
        with self.assertRaises(DomainBoundaryError) as raised:
            compile_rules_to_wiki(
                rules_root, self.root / "wiki", cursor="bad", trace_id=TRACE_ID
            )
        self.assertEqual(raised.exception.reason_code, "invalid_request")

    def test_search_mode_narrowing_and_bound_personal(self) -> None:
        from agent_gateway.core.memory_domain import AccessPolicy
        from agent_gateway.core.principal import (
            Principal,
            ScopeFilter,
            ScopeRef,
            personal_scope_id,
            tenant_public_scope_id,
        )
        from agent_gateway.core.scope import bind_principal
        from agent_gateway.services.storage.wiki_tools import wiki_search

        public = tenant_public_scope_id("local")
        mine = personal_scope_id("local", "demo")
        _write_claim(
            self.root, "global", "global", text="Synthetic shared topic global"
        )
        _write_claim(
            self.root,
            "mine",
            "user",
            text="Synthetic shared topic mine",
            scope_id=mine,
        )
        access = AccessPolicy(
            principal=Principal.local("local", "demo"),
            scope_filter=ScopeFilter(
                tenant_id="local",
                readable_scope_ids=(public, mine),
                active_scope_id=mine,
                mode="authorized",
            ),
            mode="authorized",
            diagnostics=DIAG,
        )
        hits = wiki_search(
            "Synthetic shared topic",
            scope=ScopeRef("local", mine),
            access=access,
            mode="personal",
            trace_id=TRACE_ID,
        )
        self.assertEqual([hit.items[0].id for hit in hits], ["claim-mine"])
        with bind_principal(Principal.local("local", "demo")):
            with self.assertRaises(DomainBoundaryError) as raised:
                wiki_search(
                    "Synthetic shared topic",
                    scope=ScopeRef("local", public),
                    mode="personal",
                    trace_id=TRACE_ID,
                )
        self.assertEqual(raised.exception.reason_code, "scope_forbidden")

    def test_candidate_pool_cursor_and_timeout_signal(self) -> None:
        import time as time_module

        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage.wiki_tools import wiki_search

        scope = ScopeRef("local", tenant_public_scope_id("local"))
        pages = []
        for index in range(510):
            claim = _claim(
                f"claim-pool-{index}",
                "Synthetic shared topic",
                authority="global",
            )
            pages.append(_page(f"pool-{index}", (claim,), scope_id=scope.scope_id))
        seen: list[str] = []
        cursor = ""
        with patch.object(wiki_tools, "_valid_pages", return_value=pages):
            with patch.object(wiki_tools, "emit_port_event") as emitter:
                while True:
                    batch = wiki_search(
                        "Synthetic shared topic",
                        scope=scope,
                        limit=20,
                        cursor=cursor,
                        trace_id=TRACE_ID,
                    )
                    seen.extend(hit.items[0].id for hit in batch)
                    cursor = batch[0].next_cursor
                    if not cursor:
                        break
        self.assertEqual(len(seen), 510)
        self.assertEqual(len(set(seen)), 510)
        self.assertEqual(seen, sorted(f"claim-pool-{index}" for index in range(510)))
        self.assertTrue(
            any(
                call.args[0] == "storage.port.budget_exceeded"
                for call in emitter.call_args_list
            )
        )

        def _slow_pages(*_args: Any, **_kwargs: Any) -> list[WikiPage]:
            time_module.sleep(2.1)
            return []

        with patch.object(
            wiki_tools,
            "_valid_pages",
            side_effect=_slow_pages,
        ):
            with patch.object(wiki_tools, "emit_port_event") as timeout_emitter:
                timed = wiki_search(
                    "Synthetic shared topic", scope=scope, trace_id=TRACE_ID
                )
        self.assertEqual(len(timed), 1)
        self.assertEqual(timed[0].items, ())
        self.assertTrue(timed[0].truncated)
        self.assertEqual(timed[0].diagnostics.reason_code, "budget_exceeded")
        self.assertTrue(
            any(
                call.args[0] == "storage.port.budget_exceeded"
                for call in timeout_emitter.call_args_list
            )
        )

    def test_wiki_lint_authority_conflicts_and_expired(self) -> None:
        from agent_gateway.core.principal import ScopeRef
        from agent_gateway.services.storage.wiki_tools import wiki_lint
        from agent_gateway.services.summarize import summary_rules
        from agent_gateway.services.summarize.summary_rules import RuleLevel

        levels = (
            RuleLevel(id="zeta", label="Zeta", order=25),
            RuleLevel(id="alpha", label="Alpha", order=25),
        )
        _write_claim(self.root, "zeta", "zeta", text="Synthetic shared topic zeta")
        _write_claim(
            self.root,
            "alpha",
            "alpha",
            valid_until="2020-01-01T00:00:00.000Z",
            text="Synthetic shared topic alpha",
        )
        with patch.object(summary_rules, "rule_levels", return_value=levels):
            report = wiki_lint(ScopeRef("local", tenant_public_scope_id("local")))
        self.assertTrue(report.authority_conflicts)
        self.assertEqual(report.expired_claims[0]["claim_id"], "claim-alpha")

    def test_backup_sha256_and_replay_dry_run(self) -> None:
        self._legacy_pages(4)
        preview = self._run_migration("--dry-run", "--limit", "2")
        self.assertEqual(preview["pending"], 4)
        self.assertEqual(preview["remaining"], 2)
        self.assertEqual(preview["next_cursor"], "2")
        self.assertEqual(preview["backup"], "")
        source = self.root / "wiki"
        before = {
            path.relative_to(source): hashlib.sha256(path.read_bytes()).digest()
            for path in source.rglob("*.md")
        }
        applied = self._run_migration("--apply", "--limit", "4")
        backup = Path(applied["backup"])
        for rel in ("wiki", ".wiki-cache"):
            self.assertTrue((backup / rel).is_dir())
        for page_rel, digest in before.items():
            copied = backup / "wiki" / page_rel
            self.assertEqual(hashlib.sha256(copied.read_bytes()).digest(), digest)

    def test_invalid_cursor_rejected_by_search_and_compile(self) -> None:
        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage.wiki_tools import (
            compile_claims,
            wiki_search,
        )

        scope = ScopeRef("local", tenant_public_scope_id("local"))
        with self.assertRaises(DomainBoundaryError) as raised1:
            wiki_search("Synthetic", scope=scope, cursor="oops", trace_id=TRACE_ID)
        self.assertEqual(raised1.exception.reason_code, "invalid_request")
        with self.assertRaises(DomainBoundaryError) as raised2:
            compile_claims(self.root / "wiki", cursor="oops", trace_id=TRACE_ID)
        self.assertEqual(raised2.exception.reason_code, "invalid_request")

    def test_personal_mode_denies_cross_user_and_public(self) -> None:
        from agent_gateway.core.memory_domain import AccessPolicy
        from agent_gateway.core.principal import (
            Principal,
            ScopeFilter,
            ScopeRef,
            personal_scope_id,
            tenant_public_scope_id,
        )
        from agent_gateway.services.storage.wiki_tools import wiki_search

        public = tenant_public_scope_id("local")
        other = personal_scope_id("local", "other")
        _write_claim(
            self.root, "global", "global", text="Synthetic shared topic global"
        )
        _write_claim(
            self.root,
            "other-user",
            "personal",
            text="Synthetic shared topic other",
            scope_id=other,
        )
        for readable, target in ((public, public), (other, other)):
            access = AccessPolicy(
                principal=Principal.local("local", "demo"),
                scope_filter=ScopeFilter(
                    tenant_id="local",
                    readable_scope_ids=(readable,),
                    active_scope_id="",
                    mode="authorized",
                ),
                mode="authorized",
                diagnostics=DIAG,
            )
            with self.assertRaises(DomainBoundaryError) as raised:
                wiki_search(
                    "Synthetic shared topic",
                    scope=ScopeRef("local", target),
                    access=access,
                    mode="personal",
                    trace_id=TRACE_ID,
                )
            self.assertEqual(raised.exception.reason_code, "scope_forbidden")

    def test_global_mode_with_bound_project_scope(self) -> None:
        from agent_gateway.core.principal import (
            Principal,
            ScopeRef,
            tenant_public_scope_id,
        )
        from agent_gateway.core.scope import bind_identity
        from agent_gateway.core.tenant import TenantContext, bind_tenant_context
        from agent_gateway.services.storage.wiki_tools import wiki_search

        public = tenant_public_scope_id("tenant-a")
        principal = Principal(
            tenant_id="tenant-a",
            user_id="alice",
            readable_scope_ids=(public, "project:tenant-a:p1"),
            writable_scope_ids=(public,),
            active_scope_id="project:tenant-a:p1",
            mode="jwt",
        )
        ctx = TenantContext("tenant-a", "alice", str(self.root))
        _write_claim(
            self.root, "tenant-global", "global", text="Synthetic shared topic global"
        )
        path = self.root / "wiki" / "sources" / "tenant-global.md"
        payload = json.loads(path.read_text(encoding="utf-8").split("---\n")[1])
        payload["scope"] = {"tenant_id": "tenant-a", "scope_id": public, "user_id": ""}
        payload.pop("content_hash", None)
        payload["content_hash"] = wiki_layout._content_hash(payload)
        path.write_text(
            f"---\n{json.dumps(payload, ensure_ascii=False, indent=2)}\n---\n"
            "Synthetic shared topic global\n",
            encoding="utf-8",
        )
        with (
            bind_tenant_context(ctx),
            bind_identity(principal, None, None),
            patch.object(wiki_layout, "notes_dir", return_value=str(self.root)),
        ):
            hits = wiki_search(
                "Synthetic shared topic",
                scope=ScopeRef("tenant-a", public),
                mode="global",
                trace_id=TRACE_ID,
            )
        self.assertEqual([hit.items[0].id for hit in hits], ["claim-tenant-global"])

    def test_rule_pages_respect_level_scope(self) -> None:
        from agent_gateway.core.principal import (
            Principal,
            personal_scope_id,
            tenant_public_scope_id,
        )
        from agent_gateway.core.scope import bind_identity
        from agent_gateway.core.tenant import TenantContext, bind_tenant_context
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki
        from agent_gateway.services.summarize.summary_rules import _render_rules_file

        rules_root = self.root / "MCP" / "Rules"
        rules_root.mkdir(parents=True, exist_ok=True)
        entry = {
            "title": "Synthetic rule",
            "domain": "synthetic",
            "norm": "Synthetic norm",
            "source": "synthetic",
            "date": "2026-12-30",
            "keywords": [],
        }
        (rules_root / "norms_global.rules").write_text(
            _render_rules_file("global", [entry]), encoding="utf-8"
        )
        (rules_root / "norms_user.rules").write_text(
            _render_rules_file("user", [entry]), encoding="utf-8"
        )
        principal = Principal(
            tenant_id="tenant-a",
            user_id="alice",
            readable_scope_ids=(
                tenant_public_scope_id("tenant-a"),
                personal_scope_id("tenant-a", "alice"),
                "project:tenant-a:p1",
            ),
            writable_scope_ids=(tenant_public_scope_id("tenant-a"),),
            active_scope_id="project:tenant-a:p1",
            mode="jwt",
        )
        ctx = TenantContext("tenant-a", "alice", str(self.root))
        with (
            bind_tenant_context(ctx),
            bind_identity(principal, None, None),
            patch.object(wiki_layout, "notes_dir", return_value=str(self.root)),
        ):
            result = compile_rules_to_wiki(
                rules_root, self.root / "wiki", trace_id=TRACE_ID
            )
        self.assertEqual(result.reason_code, "")
        global_page = wiki_layout.parse_wiki_page(
            self.root / "wiki" / "Rules" / "norms_global.md"
        )
        user_page = wiki_layout.parse_wiki_page(
            self.root / "wiki" / "Rules" / "norms_user.md"
        )
        self.assertEqual(global_page.scope.scope_id, tenant_public_scope_id("tenant-a"))
        self.assertEqual(
            user_page.scope.scope_id, personal_scope_id("tenant-a", "alice")
        )

    def test_failure_matrix_events_and_migration_cursor(self) -> None:
        from agent_gateway.services.storage import wiki_rules
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki

        empty = compile_rules_to_wiki(
            self.root / "MCP" / "Rules", self.root / "wiki", trace_id=TRACE_ID
        )
        self.assertEqual(empty.reason_code, "invalid_request")
        with patch.object(wiki_rules, "emit_port_event") as emitter:
            compile_rules_to_wiki(
                self.root / "MCP" / "Rules", self.root / "wiki", trace_id=TRACE_ID
            )
        self.assertIn(
            "storage.port.reject",
            [call.args[0] for call in emitter.call_args_list],
        )
        self._legacy_pages(2)
        corrupt = self.root / "wiki" / "sources" / "legacy-01.md"
        corrupt.write_text("---\nnot-json\n---\nbody\n", encoding="utf-8")
        with patch(
            "agent_gateway.services.storage.budgets.emit_port_event"
        ) as emit_mig:
            report = self._run_migration("--apply", "--limit", "2")
        self.assertEqual(report["corrupt"], 1)
        self.assertEqual(report["reason_code"], "invalid_request")
        self.assertIn(
            "storage.port.reject",
            [call.args[0] for call in emit_mig.call_args_list],
        )
        with patch.object(
            sys,
            "argv",
            [
                "migrate_claim_authority.py",
                "--wiki-root",
                str(self.root / "wiki"),
                "--apply",
                "--cursor",
                "bad",
            ],
        ):
            import io
            import contextlib

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = self._migration_module().main()
        self.assertEqual(code, 1)
        bad_report = json.loads(buffer.getvalue().strip().splitlines()[-1])
        self.assertEqual(bad_report["reason_code"], "invalid_request")

    def test_cache_invalidated_on_deleted_or_added_page(self) -> None:
        import os
        import shutil
        import time as time_module

        from agent_gateway.core.principal import tenant_public_scope_id
        from agent_gateway.services.storage.budgets import calibrated_budget
        from agent_gateway.services.storage.wiki_tools import (
            _cached_shortlist,
            compile_claims,
        )

        public = tenant_public_scope_id("local")
        _write_claim(self.root, "keep", "global", scope_id=public)
        _write_claim(self.root, "drop", "global", scope_id=public)
        self.assertEqual(
            compile_claims(self.root / "wiki", trace_id=TRACE_ID).next_cursor, ""
        )
        cache = self.root / ".wiki-cache" / "claims.jsonl"
        stamp = time_module.time() + 10
        for path in self.root.rglob("*.md"):
            os.utime(path, (stamp, stamp))
        os.utime(cache, (stamp + 10, stamp + 10))
        readable = frozenset({public})
        budget = calibrated_budget("DocumentStore", trace_id=TRACE_ID)

        def _shortlist() -> Any:
            return _cached_shortlist(
                self.root,
                self.root / "wiki",
                readable,
                "Synthetic shared topic",
                (),
                datetime.now(timezone.utc),
                TRACE_ID,
                budget,
            )

        self.assertIsNotNone(_shortlist())
        trash = self.root / ".trash" / "drop.md"
        trash.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(self.root / "wiki" / "sources" / "drop.md"), str(trash))
        self.assertIsNone(_shortlist())
        trash.unlink()
        _write_claim(self.root, "added", "global", scope_id=public)
        os.utime(self.root / "wiki" / "sources" / "added.md", (stamp, stamp))
        self.assertIsNone(_shortlist())

    def test_prefilter_keeps_high_authority_rules(self) -> None:
        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage.wiki_tools import wiki_search

        public = tenant_public_scope_id("local")
        pages = [
            _page(
                f"noise-{index}",
                (
                    _claim(
                        f"claim-noise-{index}",
                        "Synthetic shared topic",
                        authority="page",
                    ),
                ),
                scope_id=public,
            )
            for index in range(1100)
        ]
        pages.append(
            _page(
                "rule",
                (_claim("claim-rule", "Synthetic shared topic", authority="global"),),
                scope_id=public,
            )
        )
        with patch.object(wiki_tools, "_valid_pages", return_value=pages):
            hits = wiki_search(
                "Synthetic shared topic",
                scope=ScopeRef("local", public),
                limit=20,
                trace_id=TRACE_ID,
            )
        self.assertIn("claim-rule", [hit.items[0].id for hit in hits])

    def test_rules_source_scope_and_shard_cleanup(self) -> None:
        from agent_gateway.core.tenant import TenantContext, bind_tenant_context
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki
        from agent_gateway.services.summarize import summary_rules
        from agent_gateway.services.summarize.summary_rules import (
            RuleLevel,
            _render_rules_file,
        )

        rules_root = self.root / "MCP" / "Rules"
        rules_root.mkdir(parents=True, exist_ok=True)
        project_scope = "project:tenant-a:p1"
        levels = (
            RuleLevel(
                id="project",
                label="Project",
                scope_type="project",
                order=30,
                source_scope=project_scope,
            ),
        )
        entries = [
            {
                "title": f"Rule {index}",
                "domain": "synthetic",
                "norm": f"Synthetic norm {index}",
                "source": "synthetic",
                "date": "2026-12-30",
                "keywords": [],
            }
            for index in range(70)
        ]
        (rules_root / "norms_project.rules").write_text(
            _render_rules_file("project", entries), encoding="utf-8"
        )
        ctx = TenantContext("tenant-a", "alice", str(self.root))
        with (
            bind_tenant_context(ctx),
            patch.object(summary_rules, "rule_levels", return_value=levels),
            patch.object(wiki_layout, "notes_dir", return_value=str(self.root)),
        ):
            first = compile_rules_to_wiki(
                rules_root, self.root / "wiki", batch_size=128, trace_id=TRACE_ID
            )
            self.assertEqual(first.next_cursor, "")
            self.assertTrue(
                (self.root / "wiki" / "Rules" / "norms_project-1.md").is_file()
            )
            (rules_root / "norms_project.rules").write_text(
                _render_rules_file("project", entries[:2]), encoding="utf-8"
            )
            second = compile_rules_to_wiki(
                rules_root, self.root / "wiki", batch_size=128, trace_id=TRACE_ID
            )
        self.assertEqual(second.reason_code, "")
        self.assertFalse(
            (self.root / "wiki" / "Rules" / "norms_project-1.md").is_file()
        )
        self.assertTrue(
            list((self.root / ".trash" / "rules").rglob("norms_project-1.md"))
        )
        parsed = wiki_layout.parse_wiki_page(
            self.root / "wiki" / "Rules" / "norms_project.md"
        )
        self.assertEqual(parsed.scope.scope_id, project_scope)
        self.assertEqual(len(parsed.claims), 2)

    def test_migration_emit_uses_named_tenant_identity(self) -> None:
        import contextlib
        import io

        from agent_gateway.core.scope import current_principal

        module = self._migration_module()
        self._legacy_pages(1)
        seen: list[tuple[str, str]] = []

        def _capture(kind: str, _budget: Any, _ms: int, reason_code: str = "") -> None:
            principal = current_principal()
            seen.append(
                (
                    principal.tenant_id if principal else "",
                    principal.user_id if principal else "",
                )
            )

        argv = [
            "migrate_claim_authority.py",
            "--notes-root",
            str(self.root),
            "--wiki-root",
            str(self.root / "wiki"),
            "--dry-run",
            "--tenant-id",
            "tenant-a",
            "--user-id",
            "alice",
        ]
        with (
            patch.object(sys, "argv", argv),
            patch.object(module, "emit_port_event", side_effect=_capture),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(module.main(), 0)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {("tenant-a", "alice")})

    def test_authority_tiebreak_log_carries_trace_id(self) -> None:
        from agent_gateway.services.storage import claim_authority
        from agent_gateway.services.summarize.summary_rules import RuleLevel

        levels = (
            RuleLevel(id="zeta", label="Zeta", order=25),
            RuleLevel(id="alpha", label="Alpha", order=25),
        )
        with patch.object(claim_authority.logger, "info") as info:
            conflict = claim_authority.log_authority_tiebreaks(
                levels, trace_id=TRACE_ID
            )
        self.assertTrue(conflict)
        payloads = [json.loads(call.args[0]) for call in info.call_args_list]
        self.assertTrue(
            any(
                row.get("event") == "authority_tiebreak"
                and row.get("trace_id") == TRACE_ID
                and row.get("level_ids") == ["alpha", "zeta"]
                for row in payloads
            )
        )

    def test_cache_preserves_evidence_excerpt_for_bm25(self) -> None:
        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage.wiki_tools import (
            compile_claims,
            wiki_search,
        )

        public = tenant_public_scope_id("local")
        claim = Claim(
            id="claim-excerpt",
            claim="Synthetic generic body",
            confidence=0.9,
            source="sources/synthetic.md",
            updated="2026-12-31T00:00:00.000Z",
            status=ClaimStatus.ACTIVE,
            evidence=(
                Evidence(
                    id="ev-excerpt",
                    excerpt="UniqueNeedleToken",
                    source_ref="sources/synthetic.md",
                    status="active",
                    diagnostics=DIAG,
                ),
            ),
            diagnostics=DIAG,
            authority="page",
        )
        _write(
            self.root,
            _page("excerpt", (claim,), scope_id=public, path="sources/excerpt.md"),
        )
        scope = ScopeRef("local", public)
        uncached = wiki_search("UniqueNeedleToken", scope=scope, trace_id=TRACE_ID)
        self.assertEqual([hit.items[0].id for hit in uncached], ["claim-excerpt"])
        self.assertEqual(
            compile_claims(self.root / "wiki", trace_id=TRACE_ID).next_cursor, ""
        )
        cached = wiki_search("UniqueNeedleToken", scope=scope, trace_id=TRACE_ID)
        self.assertEqual([hit.items[0].id for hit in cached], ["claim-excerpt"])

    def test_rules_cleanup_on_full_delete_and_resumed_shrink(self) -> None:
        from agent_gateway.core.tenant import TenantContext, bind_tenant_context
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki
        from agent_gateway.services.summarize import summary_rules
        from agent_gateway.services.summarize.summary_rules import (
            RuleLevel,
            _render_rules_file,
        )

        rules_root = self.root / "MCP" / "Rules"
        rules_root.mkdir(parents=True, exist_ok=True)
        project_scope = "project:tenant-a:p1"
        levels = (
            RuleLevel(
                id="project",
                label="Project",
                scope_type="project",
                order=30,
                source_scope=project_scope,
            ),
        )
        entries = [
            {
                "title": f"Rule {index}",
                "domain": "synthetic",
                "norm": f"Synthetic norm {index}",
                "source": "synthetic",
                "date": "2026-12-30",
                "keywords": [],
            }
            for index in range(70)
        ]
        (rules_root / "norms_project.rules").write_text(
            _render_rules_file("project", entries), encoding="utf-8"
        )
        ctx = TenantContext("tenant-a", "alice", str(self.root))
        with (
            bind_tenant_context(ctx),
            patch.object(summary_rules, "rule_levels", return_value=levels),
            patch.object(wiki_layout, "notes_dir", return_value=str(self.root)),
        ):
            first = compile_rules_to_wiki(
                rules_root, self.root / "wiki", batch_size=32, trace_id=TRACE_ID
            )
            second = compile_rules_to_wiki(
                rules_root,
                self.root / "wiki",
                cursor=first.next_cursor,
                batch_size=32,
                trace_id=TRACE_ID,
            )
            third = compile_rules_to_wiki(
                rules_root,
                self.root / "wiki",
                cursor=second.next_cursor,
                batch_size=32,
                trace_id=TRACE_ID,
            )
            self.assertEqual(third.next_cursor, "")
            (rules_root / "norms_project.rules").write_text(
                _render_rules_file("project", entries[:40]), encoding="utf-8"
            )
            resumed = compile_rules_to_wiki(
                rules_root,
                self.root / "wiki",
                cursor="32",
                batch_size=128,
                trace_id=TRACE_ID,
            )
            self.assertEqual(resumed.next_cursor, "")
            remaining = [
                claim.claim
                for path in sorted(
                    (self.root / "wiki" / "Rules").glob("norms_project*.md")
                )
                for claim in wiki_layout.parse_wiki_page(path).claims
            ]
            self.assertEqual(len(remaining), 40)
            self.assertFalse(
                any("Rule 64" in item or "Rule 69" in item for item in remaining)
            )
            (rules_root / "norms_project.rules").write_text(
                _render_rules_file("project", []), encoding="utf-8"
            )
            compile_rules_to_wiki(
                rules_root, self.root / "wiki", batch_size=128, trace_id=TRACE_ID
            )
        self.assertFalse(list((self.root / "wiki" / "Rules").glob("norms_project*.md")))
        self.assertTrue(
            list((self.root / ".trash" / "rules").rglob("norms_project*.md"))
        )

    def test_failure_context_fields_for_injected_faults(self) -> None:
        from agent_gateway.core.principal import ScopeRef, tenant_public_scope_id
        from agent_gateway.services.storage.wiki_rules import compile_rules_to_wiki
        from agent_gateway.services.storage.wiki_tools import wiki_search

        public = tenant_public_scope_id("local")
        scope = ScopeRef("local", public)
        required = {
            "event",
            "trace_id",
            "operation",
            "reason_code",
            "where",
            "cause_chain",
            "rules_root",
            "wiki_root",
            "cursor",
            "page_id",
            "environment",
        }
        (self.root / "wiki" / "sources" / "broken.md").write_text(
            "---\nnot-json\n---\nbody\n", encoding="utf-8"
        )
        with patch.object(wiki_tools.logger, "error") as error:
            wiki_search("Synthetic shared topic", scope=scope, trace_id=TRACE_ID)
            for bad_cursor in ("bad",):
                with self.assertRaises(DomainBoundaryError):
                    wiki_search(
                        "Synthetic shared topic",
                        scope=scope,
                        cursor=bad_cursor,
                        trace_id=TRACE_ID,
                    )
                with self.assertRaises(DomainBoundaryError):
                    compile_rules_to_wiki(
                        self.root / "MCP" / "Rules",
                        self.root / "wiki",
                        cursor=bad_cursor,
                        trace_id=TRACE_ID,
                    )
            with self.assertRaises(DomainBoundaryError):
                wiki_search(
                    "Synthetic shared topic",
                    scope=ScopeRef("local", "personal:other"),
                    trace_id=TRACE_ID,
                )
            empty = compile_rules_to_wiki(
                self.root / "MCP" / "Rules",
                self.root / "wiki",
                trace_id=TRACE_ID,
            )
            self.assertEqual(empty.reason_code, "invalid_request")
            with patch.object(
                sys,
                "argv",
                [
                    "migrate_claim_authority.py",
                    "--wiki-root",
                    str(self.root / "wiki"),
                    "--dry-run",
                    "--cursor",
                    "bad",
                    "--trace-id",
                    TRACE_ID,
                ],
            ):
                import contextlib
                import io

                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(self._migration_module().main(), 1)
        payloads = [json.loads(call.args[0]) for call in error.call_args_list]
        contexts = [
            row for row in payloads if row.get("event") == "storage_failure_context"
        ]
        self.assertGreaterEqual(len(contexts), 6)
        for row in contexts:
            self.assertTrue(required.issubset(row), required - set(row))
            self.assertEqual(row["trace_id"], TRACE_ID)
            self.assertTrue(row["reason_code"])
            self.assertTrue(row["operation"])
            self.assertTrue(row["where"])
            self.assertTrue(row["environment"].get("python"))

    def test_custom_level_order_from_config_takes_effect(self) -> None:
        from agent_gateway.core import config
        from agent_gateway.services.storage import claim_authority
        from agent_gateway.services.summarize import summary_rules

        raw = [
            "{'id': 'global', 'label': 'Global', 'scope_type': 'system', 'order': 0}",
            "{'id': 'team', 'label': 'Team', 'scope_type': 'project', 'order': 25}",
        ]
        with patch.object(config, "yaml_value", return_value=raw):
            levels = summary_rules.rule_levels()
        by_id = {level.id: level for level in levels}
        self.assertEqual(by_id["team"].order, 25)
        self.assertEqual(claim_authority.authority_order("team", levels), 25)
        self.assertLess(
            claim_authority.authority_order("global", levels),
            claim_authority.authority_order("team", levels),
        )


if __name__ == "__main__":
    unittest.main()
