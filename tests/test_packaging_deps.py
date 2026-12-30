import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PackagingDependencyTest(unittest.TestCase):
    def test_memory_extra_requires_spacy(self) -> None:
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        memory = data["project"]["optional-dependencies"]["memory"]
        self.assertTrue(
            any(item.startswith("mem0ai[nlp]") for item in memory),
            memory,
        )
        lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
        self.assertIn("\nspacy==", f"\n{lock}")

    def test_dev_extra_and_lock_include_mypy(self) -> None:
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        dev = data["project"]["optional-dependencies"]["dev"]
        self.assertTrue(any(item.startswith("mypy") for item in dev), dev)
        lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
        for name in ("mypy==", "mypy_extensions==", "librt=="):
            self.assertIn(f"\n{name}", f"\n{lock}")

    def test_mypy_covers_full_repo(self) -> None:
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        mypy = data["tool"]["mypy"]
        self.assertEqual(mypy["files"], ["src", "tests", "scripts"])
        self.assertTrue(mypy["strict"])
        self.assertEqual(mypy["mypy_path"], "src")
        self.assertTrue(mypy.get("explicit_package_bases"))
        self.assertNotIn("follow_imports", mypy)
        self.assertNotIn("ignore_missing_imports", mypy)
        overrides = data["tool"]["mypy"]["overrides"]
        missing = [
            module
            for item in overrides
            if item.get("ignore_missing_imports")
            for module in item["module"]
        ]
        self.assertEqual(
            sorted(missing),
            sorted(["yaml", "mem0", "mem0.*", "jieba", "onnxruntime", "psutil"]),
        )


if __name__ == "__main__":
    unittest.main()
