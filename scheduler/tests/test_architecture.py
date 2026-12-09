"""RF.3 / RF.6: enforced dependency direction, no cross-module private imports, no unused imports.

Parses the source with `ast`; nothing is imported. Allowed internal imports per package:
interfaces -> epoch; core -> core, interfaces, epoch; codex -> codex, interfaces, epoch;
workloads -> workloads, core, interfaces, epoch; sim -> sim, interfaces, epoch (plus the one documented
exception below); ops -> everything.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "allowance_scheduler"
PKG = "allowance_scheduler"

ALLOWED = {
    "core": {"core", "interfaces", "epoch"},
    "codex": {"codex", "interfaces", "epoch"},
    "workloads": {"workloads", "core", "interfaces", "epoch"},
    "sim": {"sim", "interfaces", "epoch"},
    "ops": {"ops", "core", "codex", "workloads", "sim", "interfaces", "epoch"},
    "interfaces": {"interfaces", "epoch"},
    "epoch": {"epoch"},
    "__init__": {"interfaces", "epoch"},
}
# Documented exception: the simulated workload builds a `ProfiledWorkload` (workloads.registry) and uses
# `core.taskqueue.RetryPolicy` for its demo tasks; it is a workload in its own right, not a fake provider.
EXCEPTIONS = {("sim/workload.py", "core"), ("sim/workload.py", "workloads")}

RAW_NAMES = {"raw", "params", "response", "result", "item", "message", "payload"}


def modules():
    return sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts)


def package_of(path: Path) -> str:
    rel = path.relative_to(SRC).parts
    return rel[0][:-3] if len(rel) == 1 else rel[0]


def resolve(path: Path, node: ast.ImportFrom) -> str | None:
    """Dotted module path, relative to the package root, imported by a `from` statement (None if external)."""
    if node.level:
        pkg_parts = list(path.relative_to(SRC).parts[:-1])  # the package containing this module
        base = pkg_parts[: len(pkg_parts) - (node.level - 1)]
        return ".".join(base + (node.module.split(".") if node.module else []))
    if node.module and node.module.split(".")[0] == PKG:
        return ".".join(node.module.split(".")[1:])
    return None


def internal_imports(path: Path):
    """Yield (node, imported module path, imported names) for imports of this package."""
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            mod = resolve(path, node)
            if mod is not None:
                yield node, mod, [a.name for a in node.names]
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == PKG:
                    yield node, ".".join(alias.name.split(".")[1:]), []


def targets(path: Path, mod: str, names: list[str]) -> set[str]:
    """Top-level areas touched by an import. `from . import x` inside the root package names `x` as the target."""
    if mod:
        return {mod.split(".")[0]}
    return {n for n in names if not n.startswith("__")}  # `from . import __version__` is the package root


def test_dependency_direction():
    violations = []
    for path in modules():
        pkg = package_of(path)
        rel = str(path.relative_to(SRC))
        for _, mod, names in internal_imports(path):
            for top in targets(path, mod, names):
                if top in ALLOWED[pkg] or (rel, top) in EXCEPTIONS:
                    continue
                violations.append(f"{rel} imports {mod or top}")
    assert violations == []


def test_no_cross_module_private_imports():
    bad = []
    for path in modules():
        for node, mod, names in internal_imports(path):
            if isinstance(node, ast.ImportFrom):
                for name in names:
                    if name.startswith("_") and not name.startswith("__"):
                        bad.append(f"{path.relative_to(SRC)} imports {name} from {mod}")
    assert bad == []


def unused_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    if path.name == "__init__.py":
        return []  # re-exports
    imported = {}
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            for alias in node.names:
                imported[(alias.asname or alias.name).split(".")[0]] = node.lineno
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    for n in ast.walk(tree):  # names inside string annotations
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and len(n.value) < 200:
            try:
                used |= {m.id for m in ast.walk(ast.parse(n.value, mode="eval")) if isinstance(m, ast.Name)}
            except SyntaxError:
                pass
    exported: set = set()
    for n in tree.body:
        if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in n.targets):
            exported = {e.value for e in ast.walk(n.value) if isinstance(e, ast.Constant)}
    return [f"{path.relative_to(SRC)}:{line} {name}" for name, line in imported.items()
            if name not in used and name not in exported]


def test_no_unused_imports():
    found = [item for path in modules() for item in unused_imports(path)]
    assert found == []


def test_every_module_has_a_docstring():
    missing = [str(p.relative_to(SRC)) for p in modules() if not ast.get_docstring(ast.parse(p.read_text()))]
    assert missing == []


def test_quota_and_executor_do_not_walk_raw_app_server_dicts():
    """RF.6: only `protocol.py` indexes raw message dicts; quota.py and executor.py use its typed results."""
    offenders = []
    for name in ("quota.py", "executor.py"):
        for node in ast.walk(ast.parse((SRC / "codex" / name).read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" \
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in RAW_NAMES:
                offenders.append(f"{name}:{node.lineno} {node.func.value.id}.get")
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id in RAW_NAMES \
                    and isinstance(node.ctx, ast.Load) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                offenders.append(f"{name}:{node.lineno} {node.value.id}[{node.slice.value!r}]")
    assert offenders == []
