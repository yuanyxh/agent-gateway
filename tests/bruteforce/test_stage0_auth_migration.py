"""Stage 0 brute-force checks: JWTs, JWKS, scopes, migration and project config."""

from __future__ import annotations

import base64
import json
import os
import random
import sqlite3
import string
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from agent_gateway.core import auth
from agent_gateway.core.auth import AuthError, JwksCache, authenticate_request
from agent_gateway.core.project_config import load_project_config
from agent_gateway.core.storage import MEMORY_SCHEMA_VERSION
from agent_gateway.core.tenant import TenantContext
from agent_gateway.services.memory import scope_store, store


def _b64(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class Stage0BruteforceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = self.private.public_key().public_numbers()
        self.jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": "rs1",
                    "use": "sig",
                    "alg": "RS256",
                    "n": _b64(numbers.n),
                    "e": _b64(numbers.e),
                }
            ]
        }
        (self.root / "jwks.json").write_text(json.dumps(self.jwks), encoding="utf-8")
        (self.root / "agent-gateway.yaml").write_text(
            "server:\n"
            "  auth:\n"
            "    mode: jwt\n"
            "    jwt:\n"
            "      issuer: https://issuer.test\n"
            "      audience: gateway\n"
            "      jwksFile: jwks.json\n",
            encoding="utf-8",
        )
        from agent_gateway.core import config_loader

        config_loader._cache.clear()
        auth.clear_jwks_caches()
        self.addCleanup(auth.clear_jwks_caches)
        self.context = TenantContext("acme", "alice", str(self.root))

    def _scope(self, token: str) -> dict[str, Any]:
        return {
            "type": "http",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
            "client": ("127.0.0.1", 5000),
            "path": "/",
            "method": "GET",
        }

    def test_malformed_tokens_never_crash(self) -> None:
        rng = random.Random(20261225)
        alphabet = string.printable + "\x00퟿"
        tokens = [
            "",
            ".",
            "..",
            "a.b.c",
            "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ4In0.",
            "a" * 100_000,
        ]
        for _ in range(120):
            parts = []
            for _part in range(3):
                length = rng.randint(0, 40)
                parts.append("".join(rng.choice(alphabet) for _ in range(length)))
            tokens.append(".".join(parts))
        for token in tokens:
            with self.subTest(token=token[:20]):
                with self.assertRaises(AuthError):
                    authenticate_request(self._scope(token), lambda hint: self.context)

    def test_scope_and_claim_injection_rejected(self) -> None:
        now = int(time.time())
        bad_scopes = [
            ["../escape"],
            ["personal:alice\x00"],
            ["x" * 193],
            ["personal alice"],
            "relative/path",
            ["tenant:acme", "personal:other:../x"],
            [],
            123,
            {"scope": "personal:alice"},
        ]
        for scope_value in bad_scopes:
            claims = {
                "iss": "https://issuer.test",
                "aud": "gateway",
                "sub": "alice",
                "tenant_id": "acme",
                "scope_ids": scope_value,
                "exp": now + 60,
            }
            token = jwt.encode(
                claims, self.private, algorithm="RS256", headers={"kid": "rs1"}
            )
            with self.subTest(scope=scope_value):
                with self.assertRaises(AuthError) as caught:
                    authenticate_request(self._scope(token), lambda hint: self.context)
                self.assertEqual(caught.exception.code, "invalid_token")
                self.assertNotIn(token, str(caught.exception))

    def test_malformed_jwks_never_accepts(self) -> None:
        bad_sets = [
            {"keys": []},
            {"keys": [{"kty": "RSA"}]},
            {"keys": "not-a-list"},
            {"nope": 1},
            [],
            "string",
            None,
        ]
        for payload in bad_sets:
            fetcher = lambda _url, p=payload: p  # noqa: E731
            cache = JwksCache(jwks_url="https://issuer.test/jwks", fetcher=fetcher)
            with self.subTest(payload=payload):
                with self.assertRaises(AuthError):
                    cache.get_key("rs1")

    def test_migration_fuzz_rows_and_small_batches(self) -> None:
        db_path = self.root / "memory_graph.sqlite"
        with store.connect(str(db_path)):
            pass
        raw = sqlite3.connect(str(db_path))
        for index in range(40):
            raw.execute(
                "INSERT INTO memory_nodes (node_id, layer, type, status, content_hash, "
                "title, source_file, created_at, updated_at, metadata, owner_scope_id, "
                "visibility_scope_id) VALUES (?, 'hot', 'memory', 'active', ?, 't', "
                "'f', '2026-01-01', '2026-01-01', '{}', '', '')",
                (f"n-{index}-'\"", f"h{index}"),
            )
        raw.execute(
            "INSERT INTO entities (entity_id, name, type, aliases, metadata, created_at, "
            "updated_at, scope_id) VALUES ('e1','E','person','[]','{}','t','t','')"
        )
        raw.commit()
        raw.close()
        with store.connect(str(db_path)) as connection:
            cursor: str | None = None
            updated = 0
            for _ in range(100):
                result = scope_store.migrate_scope_v12(
                    connection, "local", "alice", limit=7, cursor=cursor
                )
                updated += result["updated"]
                self.assertIn("remaining", result)
                if not result["truncated"]:
                    break
                self.assertIsInstance(result["next_cursor"], str)
                cursor = str(result["next_cursor"])
            self.assertEqual(updated, 41)
            self.assertFalse(result["truncated"])
            self.assertEqual(scope_store.scope_backfill_status(connection), {})
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, MEMORY_SCHEMA_VERSION)

    def test_project_config_fuzz_never_raises(self) -> None:
        rng = random.Random(20261226)
        keys = [
            "includes",
            "excludes",
            "languages",
            "graph",
            "version",
            "token",
            "apiKey",
            "nested",
        ]
        for index in range(80):
            state = self.root / ".agent-gateway"
            state.mkdir(exist_ok=True)
            payload: dict[str, Any] = {}
            for key in rng.sample(keys, rng.randint(0, len(keys))):
                choice = rng.randint(0, 3)
                if choice == 0:
                    payload[key] = "".join(
                        rng.choice(string.printable) for _ in range(20)
                    )
                elif choice == 1:
                    payload[key] = [str(rng.randint(0, 10)) for _ in range(3)]
                elif choice == 2:
                    payload[key] = {"secret": "x", "k": {"password": "y"}}
                else:
                    payload[key] = rng.randint(0, 100)
            target = state / "config.json"
            target.write_text(json.dumps(payload), encoding="utf-8")
            os.utime(target, ns=(index, index))
            config = load_project_config(str(self.root))
            self.assertIsInstance(config.graph_includes, tuple)
            self.assertNotIn("token", config.unknown)
            self.assertNotIn("apiKey", config.unknown)


if __name__ == "__main__":
    unittest.main()
