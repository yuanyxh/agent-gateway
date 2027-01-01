"""P3 VM isolated E2E driver."""

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path("/tmp/p3-e2e")
NOTES = ROOT / "notes"
WIKI = NOTES / "wiki"
GATEWAY = ROOT / "gateway"
TID = "rt_20270101_190000_a1b2c3"
CONFIG = ROOT / "config" / "agent-gateway.yaml"
CONFIG.parent.mkdir(parents=True, exist_ok=True)
CONFIG.write_text(
    "memory:\n"
    "  scopes:\n"
    "    - id: global\n"
    "      label: Global\n"
    "      scope_type: system\n"
    "      order: 0\n"
    "    - id: team\n"
    "      label: Team\n"
    "      scope_type: project\n"
    "      order: 25\n"
    "    - id: backend\n"
    "      label: Backend\n"
    "      scope_type: project\n"
    "      order: 30\n"
    "    - id: macos_tool\n"
    "      label: macOS Tool\n"
    "      scope_type: project\n"
    "      order: 40\n"
    "    - id: mobile\n"
    "      label: Mobile\n"
    "      scope_type: project\n"
    "      order: 50\n"
    "    - id: project\n"
    "      label: Project\n"
    "      scope_type: project\n"
    "      order: 60\n"
    "    - id: user\n"
    "      label: User\n"
    "      scope_type: personal\n"
    "      order: 70\n"
    "    - id: web_frontend\n"
    "      label: Web Frontend\n"
    "      scope_type: project\n"
    "      order: 80\n",
    encoding="utf-8",
)
os.environ["GATEWAY_CONFIG"] = str(CONFIG)

sys.path.insert(0, str(GATEWAY / "src"))
logging.basicConfig(
    filename=str(ROOT / "e2e.log"),
    level=logging.INFO,
    format='{"ts":"%(asctime)s","logger":"%(name)s","level":"%(levelname)s","msg":"%(message)s"}',
)

from agent_gateway.core.conventions import ERROR_BUDGET_EXCEEDED  # noqa: E402
from agent_gateway.core.memory_domain import (  # noqa: E402
    AccessPolicy,
    Claim,
    ClaimStatus,
    Diagnostics,
    Evidence,
    WikiPage,
)
from agent_gateway.core.principal import (  # noqa: E402
    Principal,
    ScopeFilter,
    ScopeRef,
    personal_scope_id,
    tenant_public_scope_id,
)
from agent_gateway.services.storage import (  # noqa: E402
    claim_authority,
    wiki as wiki_layout,
    wiki_rules,
    wiki_tools,
)
from agent_gateway.services.summarize import summary_rules  # noqa: E402

DIAG = Diagnostics(TID, "req-p3-e2e", "", ())
PUBLIC = tenant_public_scope_id("local")
PYTHON = "/Users/lume/.config/utility/mcp-venv/bin/python3"
REPORT: dict[str, object] = {}


def _diag() -> Diagnostics:
    return DIAG


def _claim(claim_id: str, text: str, authority: str = "page", **kw: object) -> Claim:
    return Claim(
        id=claim_id,
        claim=text,
        confidence=0.9,
        source="sources/synthetic.md",
        updated="2026-12-31T00:00:00.000Z",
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
        valid_from=str(kw.get("valid_from", "")),
        valid_until=str(kw.get("valid_until", "")),
    )


def _page(page_id: str, claims: tuple[Claim, ...], scope_id: str = PUBLIC) -> WikiPage:
    return WikiPage(
        id=page_id,
        path=f"sources/{page_id}.md",
        title="Synthetic E2E",
        scope=ScopeRef("local", scope_id),
        owner="e2e",
        acl=(scope_id,),
        version=1,
        content_hash="",
        claims=claims,
        status="active",
        diagnostics=DIAG,
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fail(message: str) -> None:
    raise AssertionError(message)


def main() -> int:
    with patch.object(wiki_layout, "notes_dir", return_value=str(NOTES)):
        before_pages = len(list(WIKI.rglob("*.md")))
        before_cache = len((NOTES / ".wiki-cache/claims.jsonl").read_text(encoding="utf-8").splitlines())
        before_hits = [
            hit.items[0].id
            for hit in wiki_tools.wiki_search(
                "记忆", scope=ScopeRef("local", PUBLIC), trace_id=TID
            )
        ]
        REPORT["baseline"] = {
            "pages": before_pages,
            "cache_lines": before_cache,
            "hits": before_hits,
        }
        if before_pages != 796 or before_cache != 7128:
            _fail("baseline mismatch")

        rules = wiki_rules.compile_rules_to_wiki(
            NOTES / "MCP" / "Rules", WIKI, trace_id=TID
        )
        if rules.reason_code or rules.claims <= 0:
            _fail(f"rules compile failed: {rules.reason_code}")
        rule_pages = sorted((WIKI / "Rules").glob("*.md"))
        rule_claims = sum(
            len(wiki_layout.parse_wiki_page(path).claims) for path in rule_pages
        )
        REPORT["rules"] = {
            "pages": len(rule_pages),
            "claims": rule_claims,
            "reason_code": rules.reason_code,
        }

        cursor = ""
        while True:
            compiled = wiki_tools.compile_claims(WIKI, cursor=cursor, trace_id=TID)
            cursor = compiled.next_cursor
            if not cursor:
                break

        pre_migration_hits = [
            hit.items[0].id
            for hit in wiki_tools.wiki_search(
                "记忆", scope=ScopeRef("local", PUBLIC), trace_id=TID
            )
        ]
        backups_before = set(NOTES.glob(".bak-p3-claim-authority-*"))
        before_hashes = {
            path.relative_to(NOTES).as_posix(): _sha256(path)
            for path in (
                *(item for item in WIKI.rglob("*") if item.is_file()),
                NOTES / ".wiki-cache/claims.jsonl",
            )
        }
        migration_batches = 0
        migration_updated = 0
        migration_corrupt = 0
        cursor = ""
        while True:
            env = dict(os.environ)
            env["PYTHONPATH"] = str(GATEWAY / "src")
            proc = subprocess.run(
                [
                    PYTHON,
                    str(GATEWAY / "scripts/migrate_claim_authority.py"),
                    "--notes-root",
                    str(NOTES),
                    "--wiki-root",
                    str(WIKI),
                    "--apply",
                    "--cursor",
                    cursor,
                    "--limit",
                    "128",
                    "--trace-id",
                    TID,
                ],
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
            if proc.returncode != 0:
                _fail(f"migration failed: {proc.stdout} {proc.stderr}")
            row = json.loads(proc.stdout.strip().splitlines()[-1])
            migration_batches += 1
            migration_updated += row["updated"]
            migration_corrupt += row["corrupt"]
            print(f"migration batch={migration_batches} updated={row['updated']} cursor={row['next_cursor']}", flush=True)
            if row["reason_code"]:
                _fail(f"migration reason_code: {row['reason_code']}")
            cursor = row["next_cursor"]
            if not cursor:
                break
        backups = sorted(set(NOTES.glob(".bak-p3-claim-authority-*")) - backups_before)
        if len(backups) != 1 or migration_corrupt:
            _fail("backup or corrupt mismatch")
        backup = backups[0]
        verified = 0
        for rel, digest in before_hashes.items():
            copied = backup / rel
            if not copied.is_file() or _sha256(copied) != digest:
                _fail(f"backup hash mismatch: {rel}")
            verified += 1
        REPORT["migration"] = {
            "batches": migration_batches,
            "updated": migration_updated,
            "corrupt": migration_corrupt,
            "backup_files_verified": verified,
        }

        with patch.object(wiki_layout, "notes_dir", return_value=str(NOTES)):
            after_hits = [
                hit.items[0].id
                for hit in wiki_tools.wiki_search(
                    "记忆", scope=ScopeRef("local", PUBLIC), trace_id=TID
                )
            ]
        REPORT["after_migration_hits"] = after_hits

        modes_root = ROOT / "modes"
        modes_wiki = modes_root / "wiki"
        modes_wiki.mkdir(parents=True, exist_ok=True)
        with patch.object(wiki_layout, "notes_dir", return_value=str(modes_root)):
            for name, authority, scope_id, valid_until in (
                ("global", "global", PUBLIC, ""),
                ("user", "user", PUBLIC, ""),
                ("personal", "page", personal_scope_id("local", "alice"), ""),
                ("expired", "global", PUBLIC, "2020-01-01T00:00:00.000Z"),
            ):
                (modes_wiki / f"sources/{name}.md").parent.mkdir(parents=True, exist_ok=True)
                (modes_wiki / f"sources/{name}.md").write_text(
                    wiki_layout.render_wiki_page(
                        _page(
                            name,
                            (
                                _claim(
                                    f"claim-{name}",
                                    "Synthetic mode authority",
                                    authority,
                                    valid_until=valid_until,
                                ),
                            ),
                            scope_id,
                        )
                    ),
                    encoding="utf-8",
                )
            principal = Principal(
                tenant_id="local",
                user_id="alice",
                readable_scope_ids=(PUBLIC, personal_scope_id("local", "alice")),
                active_scope_id=personal_scope_id("local", "alice"),
                mode="jwt",
            )
            mine = personal_scope_id("local", "alice")
            mode_hits = {}
            for mode in ("personal", "authorized", "global"):
                target = PUBLIC if mode == "global" else mine
                access = AccessPolicy(
                    principal=principal,
                    scope_filter=ScopeFilter(
                        tenant_id="local",
                        readable_scope_ids=(PUBLIC, mine),
                        active_scope_id=target,
                        mode=mode,
                    ),
                    mode=mode,
                    diagnostics=DIAG,
                )
                hits = wiki_tools.wiki_search(
                    "Synthetic mode authority",
                    scope=ScopeRef("local", target),
                    access=access,
                    mode=mode,
                    trace_id=TID,
                )
                mode_hits[mode] = [hit.items[0].id for hit in hits]
            if mode_hits["personal"] != ["claim-personal"]:
                _fail(f"personal mode mismatch: {mode_hits}")
            if mode_hits["authorized"] != ["claim-global", "claim-user", "claim-personal"]:
                _fail(f"authorized mode mismatch: {mode_hits}")
            if mode_hits["global"] != ["claim-global", "claim-user"]:
                _fail(f"global mode mismatch: {mode_hits}")
            REPORT["modes"] = mode_hits

        faults_root = ROOT / "faults"
        faults_wiki = faults_root / "wiki"
        faults_wiki.mkdir(parents=True, exist_ok=True)
        faults_rules = faults_root / "MCP" / "Rules"
        faults_rules.mkdir(parents=True, exist_ok=True)
        fault_codes: dict[str, str] = {}
        with patch.object(wiki_layout, "notes_dir", return_value=str(faults_root)):
            (faults_wiki / "sources").mkdir(exist_ok=True)
            (faults_wiki / "sources/broken.md").write_text(
                "---\nnot-json\n---\nbody\n", encoding="utf-8"
            )
            with patch.object(
                wiki_tools, "emit_port_event", wraps=wiki_tools.emit_port_event
            ) as emitter:
                wiki_tools.wiki_search(
                    "Synthetic", scope=ScopeRef("local", PUBLIC), trace_id=TID
                )
            reject_reasons = [
                call.kwargs.get("reason_code")
                for call in emitter.call_args_list
                if call.args[0] == "storage.port.reject"
            ]
            fault_codes["corrupt_page"] = reject_reasons[-1] if reject_reasons else ""
            empty = wiki_rules.compile_rules_to_wiki(
                faults_rules, faults_wiki, trace_id=TID
            )
            fault_codes["empty_rules"] = empty.reason_code
            (faults_rules / "norms_global.md").write_text("x" * (5 * 1024 * 1024 + 1), encoding="utf-8")
            oversize = wiki_rules.compile_rules_to_wiki(
                faults_rules, faults_wiki, trace_id=TID
            )
            fault_codes["oversize_rules"] = oversize.reason_code
            try:
                wiki_tools.wiki_search(
                    "Synthetic",
                    scope=ScopeRef("local", personal_scope_id("local", "bob")),
                    mode="personal",
                    trace_id=TID,
                )
            except Exception as exc:
                fault_codes["scope_forbidden"] = getattr(exc, "reason_code", "")
            try:
                wiki_tools.wiki_search(
                    "Synthetic", scope=ScopeRef("local", PUBLIC), cursor="bad", trace_id=TID
                )
            except Exception as exc:
                fault_codes["invalid_cursor"] = getattr(exc, "reason_code", "")
            def _slow_pages(*_args: object, **_kwargs: object) -> list[WikiPage]:
                time.sleep(2.1)
                return []

            with patch.object(wiki_tools, "_valid_pages", side_effect=_slow_pages):
                timed = wiki_tools.wiki_search(
                    "Synthetic", scope=ScopeRef("local", PUBLIC), trace_id=TID
                )
            fault_codes["budget_exceeded"] = timed[0].diagnostics.reason_code
            expected = {
                "corrupt_page": "invalid_request",
                "empty_rules": "invalid_request",
                "oversize_rules": ERROR_BUDGET_EXCEEDED,
                "scope_forbidden": "scope_forbidden",
                "invalid_cursor": "invalid_request",
                "budget_exceeded": ERROR_BUDGET_EXCEEDED,
            }
            if fault_codes != expected:
                _fail(f"fault matrix mismatch: {fault_codes}")
        REPORT["faults"] = fault_codes

        ten_root = ROOT / "notes-10x"
        ten_wiki = ten_root / "wiki"
        ten_cache = ten_root / ".wiki-cache"
        shutil.copytree(WIKI, ten_wiki, dirs_exist_ok=True)
        ten_cache.mkdir(parents=True, exist_ok=True)
        rows = (NOTES / ".wiki-cache/claims.jsonl").read_text(encoding="utf-8").splitlines()
        expanded = []
        for copy_idx in range(10):
            for line in rows:
                row = json.loads(line)
                row["id"] = f"{row['id']}-x{copy_idx}"
                row["tenant_id"] = "local"
                row["scope_id"] = PUBLIC
                row["claim"] = f"{row['claim']} Synthetic shared topic"
                expanded.append(json.dumps(row, ensure_ascii=False, sort_keys=True))
        (ten_cache / "claims.jsonl").write_text("\n".join(expanded) + "\n", encoding="utf-8")
        stamp = time.time() + 10
        for path in ten_wiki.rglob("*.md"):
            os.utime(path, (stamp, stamp))
        os.utime(ten_cache / "claims.jsonl", (stamp + 10, stamp + 10))
        with patch.object(wiki_layout, "notes_dir", return_value=str(ten_root)):
            elapsed = []
            for _ in range(5):
                start = time.perf_counter()
                hits = wiki_tools.wiki_search(
                    "Synthetic shared topic",
                    scope=ScopeRef("local", PUBLIC),
                    limit=20,
                    trace_id=TID,
                )
                elapsed.append((time.perf_counter() - start) * 1000)
                if len(hits) != 20 or not hits[0].truncated or hits[0].next_cursor != "20":
                    _fail("10x search cursor mismatch")
            p95 = sorted(elapsed)[4]
            if p95 >= 2000:
                _fail(f"10x P95 too slow: {p95}")
        REPORT["tenfold"] = {
            "claims": len(expanded),
            "elapsed_ms": [round(value, 1) for value in elapsed],
            "p95_ms": round(p95, 1),
        }

        resume_root = ROOT / "notes-resume"
        shutil.copytree(WIKI, resume_root / "wiki")
        with patch.object(wiki_layout, "notes_dir", return_value=str(resume_root)):
            cursor = ""
            batches = 0
            while True:
                result = wiki_tools.compile_claims(
                    resume_root / "wiki", cursor=cursor, batch_size=32, trace_id=TID
                )
                batches += 1
                cursor = result.next_cursor
                if not cursor:
                    break
            resume_lines = len(
                (resume_root / ".wiki-cache/claims.jsonl").read_text(encoding="utf-8").splitlines()
            )
        REPORT["resume_compile"] = {"batches": batches, "pages": result.pages, "claims": resume_lines}

        levels_root = ROOT / "notes-levels"
        levels_wiki = levels_root / "wiki" / "sources"
        levels_wiki.mkdir(parents=True, exist_ok=True)
        levels = summary_rules.rule_levels()
        team_level = next((item for item in levels if item.id == "team"), None)
        if team_level is None or team_level.order != 25:
            _fail(f"custom level order=25 not active: {levels}")
        for name, authority in (("g", "global"), ("t", "team"), ("u", "user")):
            page = _page(
                name, (_claim(f"claim-lvl-{name}", "Synthetic level ordering", authority),)
            )
            (levels_wiki / f"{name}.md").write_text(
                wiki_layout.render_wiki_page(page), encoding="utf-8"
            )
        with patch.object(wiki_layout, "notes_dir", return_value=str(levels_root)):
            level_hits = [
                hit.items[0].id
                for hit in wiki_tools.wiki_search(
                    "Synthetic level ordering",
                    scope=ScopeRef("local", PUBLIC),
                    trace_id=TID,
                )
            ]
        if level_hits != ["claim-lvl-g", "claim-lvl-t", "claim-lvl-u"]:
            _fail(f"custom level ordering mismatch: {level_hits}")
        REPORT["custom_level"] = {"order": team_level.order, "ordering": level_hits}

        restored_trash = ROOT / "trash-pre-restore"
        restored_trash.mkdir(exist_ok=True)
        shutil.move(str(WIKI), str(restored_trash / "wiki"))
        shutil.move(str(NOTES / ".wiki-cache"), str(restored_trash / ".wiki-cache"))
        shutil.copytree(backup / "wiki", WIKI)
        shutil.copytree(backup / ".wiki-cache", NOTES / ".wiki-cache")
        with patch.object(wiki_layout, "notes_dir", return_value=str(NOTES)):
            restored_hits = [
                hit.items[0].id
                for hit in wiki_tools.wiki_search(
                    "记忆", scope=ScopeRef("local", PUBLIC), trace_id=TID
                )
            ]
        if restored_hits != pre_migration_hits:
            _fail(f"rollback mismatch: {restored_hits} != {pre_migration_hits}")
        REPORT["rollback"] = {"hits": restored_hits, "matches_pre_migration": True}

        log_text = (ROOT / "e2e.log").read_text(encoding="utf-8")
        decoder = json.JSONDecoder()
        context_rows = []
        for line in log_text.splitlines():
            pos = line.find('"event": "storage_failure_context"')
            if pos >= 0:
                start = line.rfind("{", 0, pos)
                context_rows.append(decoder.raw_decode(line[start:])[0])
        required = {"trace_id", "operation", "reason_code", "where", "cause_chain", "rules_root", "wiki_root", "cursor", "page_id", "environment"}
        if not context_rows or any(
            row["trace_id"] != TID or not required.issubset(row) for row in context_rows
        ):
            _fail("failure context trace or fields missing")
        REPORT["failure_context"] = {
            "events": len(context_rows),
            "trace_id": TID,
            "all_fields": True,
        }
        REPORT["trace_id"] = TID
        print(json.dumps(REPORT, ensure_ascii=False, sort_keys=True))
        print("P3_RULES_E2E_OK")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
