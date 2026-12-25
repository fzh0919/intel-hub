"""AST architecture gate enforcing L0-L5 layer boundaries, cycles, LOC caps, and zero-silent-failure."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"

HARD_FILE_LOC = 600
SOFT_FILE_LOC = 450
SOFT_FUNC_LOC = 60

ALLOWED_IMPORTS: dict[str, set[str]] = {
    "L0": set(),
    "L1": {"L0"},
    "L2": {"L0", "L1"},
    "L3": {"L0", "L1"},
    "L4": {"L0", "L1", "L2", "L3"},
    "L5": {"L0", "L1", "L2", "L3", "L4"},
}


def module_name_from_path(path: Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def classify_layer(mod: str) -> str:
    if mod in {"src", "src.version", "src.redaction", "src.config"} or mod.startswith("src.common"):
        return "L0"
    if mod.startswith("src.storage"):
        return "L1"
    if mod.startswith("src.collectors"):
        return "L2"
    if mod.startswith("src.engine"):
        return "L3"
    if mod.startswith("src.pipeline"):
        return "L4"
    if mod.startswith("src.bot") or mod.startswith("src.api") or mod in {
        "src.backup_cli",
        "src.doctor",
        "src.dry_run",
        "src.briefing_preview",
        "src.breaking_alerts",
        "src.briefing_service",
        "src.liveness",
        "src.scheduler",
        "src.source_registry",
        "src.ops_notifier",
        "src.healthcheck",
        "src.main",
    }:
        return "L5"
    return "UNKNOWN"


def extract_src_imports(tree: ast.AST, current_mod: str) -> tuple[list[str], bool]:
    imports: list[str] = []
    imports_sqlite = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sqlite3":
                    imports_sqlite = True
                if alias.name == "src" or alias.name.startswith("src."):
                    imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "sqlite3":
                imports_sqlite = True
            if node.level > 0:
                parts = current_mod.split(".")
                base = parts[: max(0, len(parts) - node.level)]
                mod = ".".join([*base, mod]) if mod else ".".join(base)
            if mod == "src" or mod.startswith("src."):
                imports.append(mod)
                for alias in node.names:
                    if alias.name != "*":
                        imports.append(f"{mod}.{alias.name}")
    return imports, imports_sqlite


def _is_silent_body(body: list[ast.stmt]) -> bool:
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    )


def _is_broad_handler_type(node: ast.expr | None) -> bool:
    if node is None:
        return True
    if isinstance(node, ast.Name):
        return node.id in {"Exception", "BaseException"}
    if isinstance(node, ast.Tuple):
        return any(_is_broad_handler_type(elt) for elt in node.elts)
    return False


def check_silent_excepts(tree: ast.AST, rel: str) -> list[str]:
    errors: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and _is_silent_body(node.body):
            if _is_broad_handler_type(node.type):
                errors.append(f"{rel}:{node.lineno}: silent 'except ...: pass/...' is forbidden")
    return errors


def detect_cycles(graph: dict[str, set[str]]) -> list[str]:
    visiting: set[str] = set()
    visited: set[str] = set()
    cycles: list[str] = []

    def dfs(node: str, stack: list[str]) -> None:
        visiting.add(node)
        stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            if nxt in visiting:
                idx = stack.index(nxt)
                cycles.append(" -> ".join([*stack[idx:], nxt]))
            elif nxt not in visited and nxt in graph:
                dfs(nxt, stack)
        stack.pop()
        visiting.remove(node)
        visited.add(node)

    for node in sorted(graph):
        if node not in visited:
            dfs(node, [])
    return cycles


def main() -> int:
    if not SRC_DIR.exists():
        print("src/ directory missing", file=sys.stderr)
        return 1

    py_files = sorted(SRC_DIR.rglob("*.py"))
    errors: list[str] = []
    warnings: list[str] = []
    graph: dict[str, set[str]] = {}
    all_mods: dict[str, str] = {}

    for path in py_files:
        mod = module_name_from_path(path)
        all_mods[mod] = str(path.relative_to(ROOT))
        graph.setdefault(mod, set())

    for path in py_files:
        rel = str(path.relative_to(ROOT))
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        loc = len(lines)
        if loc > HARD_FILE_LOC:
            errors.append(f"{rel}: {loc} LOC exceeds hard cap {HARD_FILE_LOC}")
        elif loc > SOFT_FILE_LOC:
            warnings.append(f"{rel}: {loc} LOC exceeds soft cap {SOFT_FILE_LOC}")

        tree = ast.parse(text, filename=rel)
        mod = module_name_from_path(path)
        layer = classify_layer(mod)
        if layer == "UNKNOWN":
            errors.append(f"{rel}: module '{mod}' is outside L0-L5 architecture map")
            continue

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.end_lineno:
                fn_loc = node.end_lineno - node.lineno + 1
                if fn_loc > SOFT_FUNC_LOC:
                    warnings.append(f"{rel}:{node.lineno} {node.name}(): {fn_loc} LOC > {SOFT_FUNC_LOC}")

        errors.extend(check_silent_excepts(tree, rel))

        imports, imports_sqlite = extract_src_imports(tree, mod)
        if imports_sqlite and (mod.startswith("src.bot") or mod.startswith("src.api")):
            errors.append(f"{rel}: direct sqlite3 import forbidden in bot/ or api/")

        for imp in imports:
            target_layer = classify_layer(imp)
            if target_layer != "UNKNOWN" and target_layer != layer and target_layer not in ALLOWED_IMPORTS[layer]:
                errors.append(f"{rel} ({layer}): forbidden import '{imp}' ({target_layer})")
            if imp in graph and imp != mod:
                graph[mod].add(imp)

    for cycle in detect_cycles(graph):
        errors.append(f"circular import detected: {cycle}")

    for warn in warnings:
        print(f"WARN: {warn}")
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    print(f"audit_arch OK: {len(py_files)} files checked, {len(warnings)} warnings, 0 errors.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
