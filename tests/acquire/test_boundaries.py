"""Statically check that acquire depends only on the standard library and research's public entry."""

import ast
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "src" / "deepalpha" / "acquire"
STDLIB = set(sys.stdlib_module_names)


def imports(path):
    """Return (absolute module names, names imported from relative modules) of a file."""
    modules, relative = set(), []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                relative.extend((node.module, alias.name) for alias in node.names)
            else:
                modules.add(node.module)
                modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules, relative


class BoundaryTests(unittest.TestCase):
    def files(self):
        files = sorted(SOURCE.glob("*.py"))
        self.assertEqual({f.stem for f in files}, {"__init__", "transport", "robots", "fetch", "extract", "fixture"})
        return files

    def test_only_stdlib_and_research_public_entry(self):
        for path in self.files():
            modules, _ = imports(path)
            for name in modules:
                with self.subTest(file=path.name, module=name):
                    top = name.split(".")[0]
                    if top == "deepalpha":
                        self.assertEqual(name.split(".")[:2], ["deepalpha", "research"])
                        self.assertLessEqual(len(name.split(".")), 3)
                    else:
                        self.assertIn(top, STDLIB)

    def test_no_private_names_across_modules(self):
        for path in self.files():
            modules, relative = imports(path)
            for module, name in relative:
                with self.subTest(file=path.name, name=name):
                    self.assertFalse(name.startswith("_") or (module or "").startswith("_"))
            for name in modules:
                if name.startswith("deepalpha"):
                    self.assertFalse(any(p.startswith("_") for p in name.split(".")))

    def test_module_size_and_docstring(self):
        for path in self.files():
            with self.subTest(file=path.name):
                self.assertLessEqual(len(path.read_text().splitlines()), 500)
                self.assertTrue(ast.get_docstring(ast.parse(path.read_text())))

    def test_detector_sees_violations(self):
        with tempfile.TemporaryDirectory() as directory:
            sample = Path(directory) / "x.py"
            sample.write_text("import requests\nfrom deepalpha.workflow import x\nfrom .a import _p\n")
            modules, relative = imports(sample)
            self.assertIn("requests", modules)
            self.assertIn("deepalpha.workflow", modules)
            self.assertEqual(relative, [("a", "_p")])


if __name__ == "__main__":
    unittest.main()
