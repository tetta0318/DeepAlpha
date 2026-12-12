"""Statically check the package dependency directions (3A-10)."""

import ast
from pathlib import Path
import sys
from unittest import TestCase

SOURCE = Path(__file__).resolve().parents[2] / "src" / "deepalpha"
PACKAGES = {"cli", "workflow", "research", "workspace", "gleaner"}
FORBIDDEN = {"research": PACKAGES - {"research"}, "gleaner": {"research", "workflow", "cli"},
             "workspace": {"research", "workflow", "cli"}}


def imported_packages(path: Path, package: str) -> set[str]:
    """Return the top-level names this file imports, mapping deepalpha imports to their package."""
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                names = [node.module or ""]
            elif node.level == 1:
                continue
            else:
                names = [(node.module or "").split(".")[0] or " ".join(a.name for a in node.names)]
                found.update(names)
                continue
        else:
            continue
        for name in names:
            parts = name.split(".")
            found.add(parts[1] if parts[0] == "deepalpha" and len(parts) > 1 else parts[0])
    return found


class BoundaryTests(TestCase):
    def test_package_directions(self):  # 3A-10
        for package, banned in FORBIDDEN.items():
            files = sorted((SOURCE / package).glob("*.py"))
            self.assertTrue(files)
            for path in files:
                with self.subTest(file=f"{package}/{path.name}"):
                    self.assertFalse(imported_packages(path, package) & banned)

    def test_research_uses_standard_library_only(self):  # 3A-10
        for path in sorted((SOURCE / "research").glob("*.py")):
            with self.subTest(file=path.name):
                self.assertLessEqual(imported_packages(path, "research"), set(sys.stdlib_module_names))

    def test_detector_sees_violations(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            sample = Path(directory) / "x.py"
            sample.write_text("from ..workflow import x\nimport deepalpha.cli\nfrom deepalpha.gleaner import y\n")
            self.assertEqual(imported_packages(sample, "research"), {"workflow", "cli", "gleaner"})
