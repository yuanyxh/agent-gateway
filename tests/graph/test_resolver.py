"""Resolver layer ordering and unresolved handling."""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest

from agent_gateway.services.graph import resolver
from agent_gateway.services.graph.analysis import ProjectIndex
from agent_gateway.services.graph.model import FileAnalysis
from agent_gateway.services.graph.parsers import EXTENSIONS, PARSERS


def _index(
    root: str, files: dict[str, bytes]
) -> tuple[ProjectIndex, dict[str, FileAnalysis]]:
    index = ProjectIndex(root)
    analyses: dict[str, FileAnalysis] = {}
    for rel_path, source in files.items():
        lang = EXTENSIONS[os.path.splitext(rel_path)[1].lower()]
        analysis = PARSERS[lang](source, rel_path)
        index.apply(analysis, hashlib.sha1(source).hexdigest())
        analyses[rel_path] = analysis
    return index, analyses


class ResolverLayerTest(unittest.TestCase):
    def test_resolves_each_layer_and_reports_ambiguity(self) -> None:
        files = {
            "pkg/a.py": b"""from pkg.b import Shared

def helper():
    return helper()

def use_all():
    Shared()
    LocalSibling()
    UniqueThing()
    Dup()
""",
            "pkg/b.py": b"""class Shared:
    pass
""",
            "pkg/local.py": b"""def LocalSibling():
    pass
""",
            "other/c.py": b"""class UniqueThing:
    pass

class Dup:
    pass
""",
            "lib/d.py": b"""class Dup:
    pass
""",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, unresolved = resolver.resolve_file(analyses["pkg/a.py"], index)

        by_name: dict[str, list[resolver.EdgeDict]] = {}
        for edge in edges:
            by_name.setdefault(edge["raw_name"], []).append(edge)
        self.assertEqual(by_name["helper"][0]["resolver"], "local")
        self.assertEqual(by_name["Shared"][0]["resolver"], "import_scoped")
        self.assertEqual(by_name["Shared"][0]["to_path"], "pkg/b.py")
        self.assertEqual(by_name["LocalSibling"][0]["resolver"], "module_scoped")
        self.assertEqual(by_name["UniqueThing"][0]["resolver"], "global_unique")
        import_edges = [edge for edge in edges if edge["kind"] == "import"]
        self.assertEqual(import_edges[0]["to_path"], "pkg/b.py")

        self.assertNotIn("Dup", by_name)
        reasons = {(item["raw_name"], item["reason"]) for item in unresolved}
        self.assertIn(("Dup", "ambiguous"), reasons)

    def test_missing_binding_is_unresolved(self) -> None:
        files = {"pkg/a.py": b"def f():\n    return MissingName()\n"}
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, unresolved = resolver.resolve_file(analyses["pkg/a.py"], index)
        self.assertEqual(edges, [])
        self.assertEqual(unresolved[0]["reason"], "no_binding")

    def test_member_call_does_not_bind_same_file_function(self) -> None:
        files = {
            "src/a.swift": b"""func run() {}
func spawn() {
    let p = Process()
    p.run()
}
""",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, unresolved = resolver.resolve_file(analyses["src/a.swift"], index)
        self.assertNotIn("run", {edge["raw_name"] for edge in edges})
        self.assertIn(
            ("run", "external"), {(u["raw_name"], u["reason"]) for u in unresolved}
        )

    def test_swift_self_call_binds_method(self) -> None:
        files = {
            "src/a.swift": b"""class Worker {
    func run() {
        self.helper()
    }
    func helper() {}
}
""",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, _unresolved = resolver.resolve_file(analyses["src/a.swift"], index)
        helper_edges = [edge for edge in edges if edge["raw_name"] == "helper"]
        self.assertEqual(len(helper_edges), 1)
        self.assertEqual(helper_edges[0]["resolver"], "local")

    def test_super_resolves_base_in_base_module(self) -> None:
        files = {
            "pkg/a.py": b"""class A:
    def run(self):
        pass

class C(B):
    def go(self):
        super().run()
""",
            "pkg/b.py": b"""class A:
    def run(self):
        pass

class B(A):
    pass
""",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, _unresolved = resolver.resolve_file(analyses["pkg/a.py"], index)
        run_edges = [edge for edge in edges if edge["from_name"] == "go"]
        self.assertEqual(len(run_edges), 1)
        self.assertEqual(run_edges[0]["to_path"], "pkg/b.py")
        self.assertEqual(run_edges[0]["to_start_line"], 2)

    def test_python_super_and_constructor_calls_bind_method(self) -> None:
        files = {
            "pkg/a.py": b"""class Base:
    def run(self):
        pass

class Child(Base):
    def run(self):
        super().run()

def caller():
    Child().run()
""",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, unresolved = resolver.resolve_file(analyses["pkg/a.py"], index)
        run_edges = [edge for edge in edges if edge["raw_name"] == "run"]
        self.assertEqual(len(run_edges), 2)
        super_edges = [edge for edge in run_edges if edge["from_name"] == "run"]
        self.assertEqual(len(super_edges), 1)
        self.assertEqual(super_edges[0]["to_start_line"], 2)
        self.assertNotIn("run", {item["raw_name"] for item in unresolved})

    def test_import_scope_with_multiple_files_is_ambiguous(self) -> None:
        files = {
            "pkg/a.py": b"from pkg import one, two\n\ndef f():\n    Shared()\n",
            "pkg/one.py": b"class Shared:\n    pass\n",
            "pkg/two.py": b"class Shared:\n    pass\n",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, unresolved = resolver.resolve_file(analyses["pkg/a.py"], index)
        self.assertNotIn("Shared", {edge["raw_name"] for edge in edges})
        self.assertIn(
            ("Shared", "ambiguous"), {(u["raw_name"], u["reason"]) for u in unresolved}
        )


class ReExportTest(unittest.TestCase):
    def test_module_receiver_follows_re_export(self) -> None:
        files = {
            "pkg/core.py": b"def run():\n    pass\n",
            "pkg/facade.py": b"from pkg.core import run\n",
            "pkg/use.py": b"from pkg import facade\n\ndef go():\n    facade.run()\n",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, _ = resolver.resolve_file(analyses["pkg/use.py"], index)
        run_edges = [edge for edge in edges if edge["raw_name"] == "run"]
        self.assertEqual(run_edges[0]["resolver"], "re_export")
        self.assertEqual(run_edges[0]["to_path"], "pkg/core.py")

    def test_module_receiver_finds_direct_definition(self) -> None:
        files = {
            "pkg/core.py": b"def run():\n    pass\n",
            "pkg/use.py": b"from pkg import core\n\ndef go():\n    core.run()\n",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, _ = resolver.resolve_file(analyses["pkg/use.py"], index)
        run_edges = [edge for edge in edges if edge["raw_name"] == "run"]
        self.assertEqual(run_edges[0]["resolver"], "import_scoped")
        self.assertEqual(run_edges[0]["to_path"], "pkg/core.py")


class ProtocolConformanceTest(unittest.TestCase):
    def test_protocol_base_becomes_implements(self) -> None:
        files = {
            "src/p.swift": b"protocol P {}\n",
            "src/a.swift": b"class Foo: P {}\n",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, _ = resolver.resolve_file(analyses["src/a.swift"], index)
        extends = [edge for edge in edges if edge["raw_name"] == "P"]
        self.assertEqual(extends[0]["kind"], "implements")
        self.assertEqual(extends[0]["resolver"], "module_scoped")


if __name__ == "__main__":
    unittest.main()


class PackageImportTest(unittest.TestCase):
    def test_java_import_maps_to_project_file(self) -> None:
        files = {
            "src/main/java/com/example/model/Pet.java": (
                b"package com.example.model;\npublic class Pet {}\n"
            ),
            "src/main/java/com/example/web/C.java": (
                b"package com.example.web;\n"
                b"import com.example.model.Pet;\n"
                b"public class C { void go() { new Pet(); } }\n"
            ),
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            path = "src/main/java/com/example/web/C.java"
            edges, _ = resolver.resolve_file(analyses[path], index)
        hits = [edge for edge in edges if edge["raw_name"] == "Pet"]
        self.assertEqual(hits[0]["resolver"], "import_scoped")
        self.assertEqual(hits[0]["to_path"], "src/main/java/com/example/model/Pet.java")


class JsAliasTest(unittest.TestCase):
    def test_at_alias_maps_to_project_file(self) -> None:
        files = {
            "src/utils/request.js": b"export function get(url) { return url; }\n",
            "src/pages/home.js": (
                b'import { get } from "@/utils/request";\n'
                b'function load() { get("/x"); }\n'
            ),
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, _ = resolver.resolve_file(analyses["src/pages/home.js"], index)
        imports = [edge for edge in edges if edge["kind"] == "import"]
        self.assertEqual(imports[0]["to_path"], "src/utils/request.js")
        calls = [edge for edge in edges if edge["raw_name"] == "get"]
        self.assertEqual(calls[0]["to_path"], "src/utils/request.js")


class CommonJsRequireTest(unittest.TestCase):
    def test_require_alias_resolves_to_module_export(self) -> None:
        files = {
            "lib/app.js": (
                b"function createApplication() {}\n"
                b"module.exports = createApplication;\n"
            ),
            "index.js": (b'const express = require("./lib/app");\nexpress();\n'),
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, _ = resolver.resolve_file(analyses["index.js"], index)
        calls = [edge for edge in edges if edge["raw_name"] == "express"]
        self.assertEqual(calls[0]["resolver"], "commonjs_export")
        self.assertEqual(calls[0]["to_path"], "lib/app.js")
        self.assertEqual(calls[0]["to_name"], "createApplication")


class LanguageFamilyTest(unittest.TestCase):
    def test_global_unique_does_not_cross_language_families(self) -> None:
        files = {
            "src/a.ts": b"function go() { foo(); }\n",
            "pkg/b.py": b"def foo():\n    pass\n",
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            edges, unresolved = resolver.resolve_file(analyses["src/a.ts"], index)
        self.assertNotIn("foo", {edge["raw_name"] for edge in edges})
        self.assertIn(
            ("foo", "no_binding"), {(u["raw_name"], u["reason"]) for u in unresolved}
        )


class ExternalReasonTest(unittest.TestCase):
    def test_receiver_call_is_external(self) -> None:
        files = {"a.py": b"def run(items):\n    items.append(1)\n"}
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            _, unresolved = resolver.resolve_file(analyses["a.py"], index)

        self.assertEqual([row["reason"] for row in unresolved], ["external"])

    def test_unknown_function_stays_no_binding(self) -> None:
        files = {"a.py": b"def run():\n    missing_helper()\n"}
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            _, unresolved = resolver.resolve_file(analyses["a.py"], index)

        self.assertEqual([row["reason"] for row in unresolved], ["no_binding"])

    def test_project_type_receiver_stays_no_binding(self) -> None:
        files = {"src/a.swift": b"class Helper {}\nfunc go() {\n    Helper.run()\n}\n"}
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            _, unresolved = resolver.resolve_file(analyses["src/a.swift"], index)

        reasons = {(row["raw_name"], row["reason"]) for row in unresolved}
        self.assertIn(("run", "no_binding"), reasons)

    def test_chained_swift_receiver_is_external(self) -> None:
        files = {
            "src/a.swift": (
                b"func go() {\n"
                b'    let key = Bundle.main.object(forInfoDictionaryKey: "k")\n'
                b'    let font = Text("x").font(.body)\n'
                b"}\n"
            )
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            _, unresolved = resolver.resolve_file(analyses["src/a.swift"], index)

        reasons = {(row["raw_name"], row["reason"]) for row in unresolved}
        self.assertIn(("object", "external"), reasons)
        self.assertIn(("font", "external"), reasons)

    def test_swift_attributes_and_defer_are_not_references(self) -> None:
        files = {
            "src/a.swift": (
                b"@MainActor\nfinal class A {\n"
                b"    func run() {\n        defer { cleanup() }\n    }\n}\n"
            )
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            _, unresolved = resolver.resolve_file(analyses["src/a.swift"], index)

        names = {row["raw_name"] for row in unresolved}
        self.assertNotIn("MainActor", names)
        self.assertNotIn("defer", names)

    def test_python_literal_receiver_is_external(self) -> None:
        files = {"a.py": b'def run(items):\n    return " ".join(items)\n'}
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            _, unresolved = resolver.resolve_file(analyses["a.py"], index)

        reasons = {(row["raw_name"], row["reason"]) for row in unresolved}
        self.assertIn(("join", "external"), reasons)

    def test_python_builtin_and_external_import_are_external(self) -> None:
        files = {
            "a.py": (
                b"from collections import Counter\n"
                b"def run():\n    Counter()\n    raise ValueError('bad')\n"
            )
        }
        with tempfile.TemporaryDirectory() as root:
            index, analyses = _index(root, files)
            _, unresolved = resolver.resolve_file(analyses["a.py"], index)

        reasons = {(row["raw_name"], row["reason"]) for row in unresolved}
        self.assertIn(("Counter", "external"), reasons)
        self.assertIn(("ValueError", "external"), reasons)
