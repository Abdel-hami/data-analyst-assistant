"""Check first-party import cycles and application dependency boundaries.

Run with: uv run python scripts/check_architecture.py
This parses source without importing the application or opening its data.
"""

import ast
from pathlib import Path


def check() -> list[str]:
    root = Path(__file__).resolve().parents[1]
    package = root / "src" / "analyst"
    if not package.is_dir():
        package = root / "analyst"
    modules = {}
    for path in package.rglob("*.py"):
        parts = path.relative_to(package.parent).with_suffix("").parts
        name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        modules[name] = path

    graph = {name: set() for name in modules}
    errors = []
    for name, path in modules.items():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            candidates = []
            if isinstance(node, ast.Import):
                candidates = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    errors.append(f"{name}:{node.lineno}: use explicit package imports")
                base = node.module or ""
                candidates = [base, *(f"{base}.{alias.name}" for alias in node.names)]
            for target in candidates:
                if target.startswith(("tests", "evals", "scripts")):
                    errors.append(f"{name}:{node.lineno}: application imports development code {target}")
                if target in modules:
                    graph[name].add(target)

    restricted = {
        "analyst.sql": ("analyst.agent", "analyst.context", "analyst.knowledge",
                        "analyst.python", "analyst.persistence", "analyst.runtime",
                        "analyst.api", "analyst.cli"),
        "analyst.persistence": ("analyst.agent", "analyst.context", "analyst.knowledge",
                                "analyst.python", "analyst.sql", "analyst.runtime",
                                "analyst.api", "analyst.cli"),
        "analyst.context": ("analyst.agent", "analyst.knowledge", "analyst.python",
                            "analyst.sql", "analyst.persistence", "analyst.runtime",
                            "analyst.api", "analyst.cli"),
        "analyst.knowledge": ("analyst.agent", "analyst.python", "analyst.persistence",
                              "analyst.runtime", "analyst.api", "analyst.cli"),
        "analyst.python": ("analyst.agent", "analyst.runtime", "analyst.api", "analyst.cli"),
        "analyst.telemetry": ("analyst.agent", "analyst.context", "analyst.runtime"),
    }
    for name, targets in graph.items():
        for owner, forbidden in restricted.items():
            if name == owner or name.startswith(owner + "."):
                for target in targets:
                    if any(target == prefix or target.startswith(prefix + ".") for prefix in forbidden):
                        errors.append(f"Boundary violation: {name} -> {target}")

    visited, stack = set(), []

    def visit(name):
        if name in stack:
            errors.append("Import cycle: " + " -> ".join(stack[stack.index(name):] + [name]))
            return
        if name in visited:
            return
        stack.append(name)
        for target in sorted(graph[name]):
            visit(target)
        stack.pop()
        visited.add(name)

    for name in sorted(graph):
        visit(name)
    if not errors:
        print(f"PASS: {len(modules)} application modules; no import cycles or boundary violations")
    return errors


if __name__ == "__main__":
    failures = check()
    for failure in failures:
        print(failure)
    raise SystemExit(bool(failures))
