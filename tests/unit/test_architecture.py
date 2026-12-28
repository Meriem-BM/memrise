"""The layer boundaries from AGENTS.md, checked against real imports."""

import ast
from pathlib import Path

import memrise

ROOT = Path(memrise.__file__).parent
DOMAIN = ("consolidation", "graph", "learning", "read", "write")
FORBIDDEN = {
    "core": ("integrations", "runtime", "schemas", "ports", *DOMAIN),
    "ports": ("integrations", "runtime", "schemas"),
    **dict.fromkeys(DOMAIN, ("integrations", "runtime")),
    "integrations": ("runtime.memory", "runtime.bootstrap", "runtime.factory"),
}


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_layers_only_depend_inward() -> None:
    violations = [
        f"{path.relative_to(ROOT)} imports {name}"
        for layer, targets in FORBIDDEN.items()
        for path in (ROOT / layer).rglob("*.py")
        for name in _imports(path)
        if any(f"{name}.".startswith(f"memrise.{target}.") for target in targets)
    ]
    assert violations == []


def test_only_integrations_touch_the_database_or_model_sdk() -> None:
    violations = [
        f"{path.relative_to(ROOT)} imports {name}"
        for path in ROOT.rglob("*.py")
        if path.relative_to(ROOT).parts[0] != "integrations"
        for name in _imports(path)
        if name.split(".")[0] in {"sqlalchemy", "psycopg", "pgvector", "openai"}
    ]
    assert violations == []
