"""The modules depend on each other in one direction only."""

import ast
from pathlib import Path

import kb

SOURCE = Path(kb.__file__).parent

# Each module may import only these, and itself. cli.py, worker.py and evaluation.py may import
# anything.
ALLOWED = {
    "settings": set(),
    "storage": {"settings"},
    "access": {"settings", "storage"},
    "connectors": {"settings", "storage", "access"},
    "ingest": {"settings", "storage", "access", "connectors"},
    "search": {"settings", "storage", "access"},
    "api": {"settings", "storage", "access", "search"},
}


def imported_modules(path):
    """The top-level modules of kb that a file imports, anywhere in it."""
    names = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path} has a relative import, which this test can't check"
            names += [f"{node.module}.{alias.name}" for alias in node.names]
    return {name.split(".")[1] for name in names if name.startswith("kb.")}


def test_modules_import_only_what_they_may():
    wrong = []
    for path in SOURCE.rglob("*.py"):
        file = path.relative_to(SOURCE)
        module = file.parts[0].removesuffix(".py")
        if module in ("__init__", "cli", "worker", "evaluation"):
            continue
        wrong += [
            f"{file} imports {m}" for m in imported_modules(path) - ALLOWED[module] - {module}
        ]
    assert wrong == []
