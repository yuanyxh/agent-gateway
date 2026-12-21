import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PackagingDependencyTest(unittest.TestCase):
    def test_memory_extra_requires_spacy(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        memory = data["project"]["optional-dependencies"]["memory"]
        self.assertTrue(
            any(item.startswith("mem0ai[nlp]") for item in memory),
            memory,
        )
        lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
        self.assertIn("\nspacy==", f"\n{lock}")


if __name__ == "__main__":
    unittest.main()
