from __future__ import annotations

import ast
import os
import posixpath
import re
from pathlib import Path, PurePosixPath
from typing import Any

from ..file_classification import BROAD_SOURCE_EXTENSIONS, CODE_SCAN_SKIP_DIR_NAMES
from ..repo_scan import scan_workspace
from ..sensitive_paths import secret_files_note, sensitive_path_category
from ..workspace_context import resolve_workspace_context
from .symbols import SymbolSearchError, search_symbols
from .test_discovery import (
    CHANGED_FILES_UNKNOWN,
    _git_changed_paths,
    discover_tests,
    is_read_for_names,
)

_MAX_FILE_BYTES = 512 * 1024
_MAX_SCAN_FILES = 900
_TS_SOURCES = {
    ".js": (".ts", ".tsx"),
    ".jsx": (".tsx",),
    ".mjs": (".mts",),
    ".cjs": (".cts",),
}
_IMPORT_RE = re.compile(
    r"""(?:import\s+[^'"]+\s+from\s+|export\s+[^'"]+\s+from\s+|require\()\s*['"]([^'"]+)['"]"""
)
_DYNAMIC_IMPORT_RE = re.compile(r"""import\(\s*['"]([^'"]+)['"]\s*\)""")
_DEFAULT_SKIP_DIRS = set(CODE_SCAN_SKIP_DIR_NAMES) | {
    ".git",
    ".hg",
    ".svn",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "vendor",
}


def repo_map(
    *,
    root: Path,
    paths: list[str] | None = None,
    symbols: list[str] | None = None,
    include_tests: bool = True,
    include_imports: bool = True,
    include_references: bool = False,
    depth: int = 2,
    max_items: int = 80,
) -> dict[str, Any]:
    root_abs = root.resolve()
    safe_max = max(1, min(int(max_items), 200))
    safe_depth = max(0, min(int(depth), 4))
    normalized_paths = _normalized_input_paths(root=root_abs, paths=paths or [])
    normalized_symbols = [str(symbol).strip() for symbol in (symbols or []) if str(symbol).strip()]
    changed_unknown = False
    if not normalized_paths:
        changed_paths = _git_changed_paths(root_abs)
        changed_unknown = changed_paths is None
        normalized_paths = (changed_paths or [])[:safe_max]

    secret_files: set[str] = set()
    symbol_matches = _symbol_matches(
        root_abs, normalized_symbols, safe_max=max(1, safe_max // 3), secret_files=secret_files
    )
    for match in symbol_matches:
        path = str(match.get("path") or "").strip()
        if path and path not in normalized_paths:
            normalized_paths.append(path)
            if len(normalized_paths) >= safe_max:
                break

    related = _RelatedCollector(limit=safe_max)
    for rel_path in normalized_paths:
        related.add(rel_path, reason="input path", confidence=1.0, source="input")
    for match in symbol_matches:
        path = str(match.get("path") or "").strip()
        if path:
            related.add(
                path, reason="matches requested symbol", confidence=0.88, source="symbol_search"
            )

    import_edges: list[dict[str, Any]] = []
    if include_imports and normalized_paths:
        import_edges = _collect_import_graph(
            root=root_abs,
            seed_paths=normalized_paths,
            related=related,
            max_depth=safe_depth,
            max_edges=safe_max,
            secret_files=secret_files,
        )

    test_result: dict[str, Any] = {}
    if include_tests:
        test_result, secret_tests = discover_tests(
            root=root_abs,
            paths=normalized_paths,
            symbols=normalized_symbols,
            include_commands=True,
            max_results=min(safe_max, 50),
        )
        secret_files.update(secret_tests)
        for test in test_result.get("candidate_tests") or []:
            if not isinstance(test, dict):
                continue
            path = str(test.get("path") or "").strip()
            if path:
                related.add(
                    path,
                    reason=str(test.get("reason") or "candidate test"),
                    confidence=_float(test.get("confidence"), fallback=0.7),
                    source="test_discover",
                )

    references: list[dict[str, Any]] = []
    if include_references:
        references = _collect_reference_hints(
            root=root_abs,
            paths=normalized_paths,
            symbols=normalized_symbols,
            max_items=min(safe_max, 50),
            secret_files=secret_files,
        )
        for ref in references:
            path = str(ref.get("path") or "").strip()
            if path:
                related.add(
                    path, reason="contains reference hint", confidence=0.55, source="reference"
                )

    scan = scan_workspace(context=resolve_workspace_context(root_abs)).to_dict()
    broad_commands = _dedupe(
        [
            *[str(item) for item in test_result.get("broad_commands") or [] if str(item).strip()],
            *[str(item) for item in scan.get("likely_test_commands") or [] if str(item).strip()],
        ]
    )[:10]

    return {
        "paths": normalized_paths[:safe_max],
        "symbols": normalized_symbols,
        "related_files": related.items(),
        "import_edges": import_edges[:safe_max],
        "candidate_tests": list(test_result.get("candidate_tests") or [])[:safe_max],
        "candidate_commands": list(test_result.get("candidate_commands") or [])[:safe_max],
        "broad_commands": broad_commands,
        "symbol_matches": symbol_matches[:safe_max],
        "references": references[:safe_max],
        **secret_files_note(secret_files, instead="Open one with fs_read if the task needs it."),
        "language_hints": list(scan.get("language_hints") or [])[:10],
        "manifests": list(scan.get("manifests") or [])[:10],
        "depth": safe_depth,
        "heuristic": True,
        **({"changed_files_note": CHANGED_FILES_UNKNOWN} if changed_unknown else {}),
    }


class _RelatedCollector:
    def __init__(self, *, limit: int) -> None:
        self.limit = limit
        self._items: dict[str, dict[str, Any]] = {}

    def add(self, path: str, *, reason: str, confidence: float, source: str) -> None:
        clean_path = str(path or "").strip().replace("\\", "/")
        while clean_path.startswith("./"):
            clean_path = clean_path[2:]
        if not clean_path or clean_path == ".":
            return
        existing = self._items.get(clean_path)
        if existing is None:
            if len(self._items) >= self.limit:
                return
            self._items[clean_path] = {
                "path": clean_path,
                "confidence": round(max(0.0, min(1.0, confidence)), 2),
                "reasons": [reason],
                "sources": [source],
            }
            return
        existing["confidence"] = round(
            max(float(existing.get("confidence") or 0.0), max(0.0, min(1.0, confidence))),
            2,
        )
        reasons = existing.setdefault("reasons", [])
        if reason and reason not in reasons:
            reasons.append(reason)
        sources = existing.setdefault("sources", [])
        if source and source not in sources:
            sources.append(source)

    def items(self) -> list[dict[str, Any]]:
        return sorted(
            self._items.values(),
            key=lambda item: (-float(item.get("confidence") or 0.0), str(item.get("path") or "")),
        )


def _float(value: Any, *, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        item = str(raw or "").strip()
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _normalized_input_paths(*, root: Path, paths: list[str]) -> list[str]:
    normalized: list[str] = []
    for raw in paths:
        value = str(raw or "").strip()
        if not value:
            continue
        value = value.replace("\\", "/")
        candidate = Path(value)
        try:
            resolved = (
                candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
            )
            value = resolved.relative_to(root).as_posix()
        except (OSError, ValueError):
            continue
        if value and value != ".":
            normalized.append(value)
    return _dedupe(normalized)


def _symbol_matches(
    root: Path, symbols: list[str], *, safe_max: int, secret_files: set[str]
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for symbol in symbols:
        try:
            result, left_out = search_symbols(
                root=root, query=symbol, max_results=safe_max, exact=False
            )
        except SymbolSearchError:
            continue
        secret_files.update(left_out)
        for match in result.get("matches") or []:
            if isinstance(match, dict):
                matches.append(dict(match))
                if len(matches) >= safe_max:
                    return matches
    return matches


def _collect_import_graph(
    *,
    root: Path,
    seed_paths: list[str],
    related: _RelatedCollector,
    max_depth: int,
    max_edges: int,
    secret_files: set[str],
) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    frontier = list(seed_paths)
    seen_paths: set[str] = set()
    depth = 0
    while frontier and depth <= max_depth and len(edges) < max_edges:
        next_frontier: list[str] = []
        for rel_path in frontier:
            if rel_path in seen_paths:
                continue
            seen_paths.add(rel_path)
            file_path = (root / rel_path).resolve()
            try:
                file_path.relative_to(root)
            except ValueError:
                continue
            if not file_path.is_file():
                continue
            if sensitive_path_category(rel_path):
                if is_read_for_names(rel_path):
                    secret_files.add(rel_path)
                continue
            if _too_large(file_path):
                continue
            imports = _imports_for_file(root=root, rel_path=rel_path, path=file_path)
            for target, import_name in imports:
                edge = {"from": rel_path, "to": target, "import": import_name, "depth": depth}
                if edge not in edges:
                    edges.append(edge)
                related.add(
                    target, reason=f"imported by {rel_path}", confidence=0.72, source="import"
                )
                if target not in seen_paths and target not in next_frontier:
                    next_frontier.append(target)
                if len(edges) >= max_edges:
                    break
        frontier = next_frontier
        depth += 1
    return edges


def _too_large(path: Path) -> bool:
    try:
        return path.stat().st_size > _MAX_FILE_BYTES
    except OSError:
        return True


def _imports_for_file(*, root: Path, rel_path: str, path: Path) -> list[tuple[str, str]]:
    suffix = path.suffix.lower()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if suffix == ".py":
        return _python_imports(root=root, rel_path=rel_path, text=text)
    if suffix in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
        return _js_ts_imports(root=root, rel_path=rel_path, text=text)
    return []


def _python_imports(*, root: Path, rel_path: str, text: str) -> list[tuple[str, str]]:
    try:
        tree = ast.parse(text, filename=rel_path)
    except SyntaxError:
        return []
    out: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = _resolve_python_module(root=root, module=alias.name)
                if target:
                    out.append((target, alias.name))
            continue
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            candidates = []
            if node.level:
                candidates.extend(_resolve_relative_python_modules(rel_path, module, node.level))
            if module:
                candidates.append(module)
            for candidate in candidates:
                target = _resolve_python_module(root=root, module=candidate)
                if target:
                    out.append((target, "." * node.level + module if node.level else module))
                    break
    return _dedupe_edges(out)


def _resolve_relative_python_modules(rel_path: str, module: str, level: int) -> list[str]:
    parts = list(PurePosixPath(rel_path).parent.parts)
    keep = max(0, len(parts) - max(0, level - 1))
    base = parts[:keep]
    module_parts = [part for part in module.split(".") if part]
    if module_parts:
        return [".".join([*base, *module_parts])]
    return [".".join(base)] if base else []


def _resolve_python_module(*, root: Path, module: str) -> str | None:
    parts = [part for part in module.split(".") if part]
    if not parts:
        return None
    candidates = [
        Path(*parts).with_suffix(".py"),
        Path(*parts) / "__init__.py",
        Path("src", *parts).with_suffix(".py"),
        Path("src", *parts) / "__init__.py",
    ]
    for candidate in candidates:
        path = root / candidate
        if path.is_file():
            return candidate.as_posix()
    return None


def _js_ts_imports(*, root: Path, rel_path: str, text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for pattern in (_IMPORT_RE, _DYNAMIC_IMPORT_RE):
        for match in pattern.finditer(text):
            spec = match.group(1)
            if not spec.startswith("."):
                continue
            target = _resolve_relative_js_import(root=root, rel_path=rel_path, spec=spec)
            if target:
                out.append((target, spec))
    return _dedupe_edges(out)


def _resolve_relative_js_import(*, root: Path, rel_path: str, spec: str) -> str | None:
    target = PurePosixPath(posixpath.normpath((PurePosixPath(rel_path).parent / spec).as_posix()))
    if target.parts[:1] == ("..",):
        return None
    candidates = [target]
    if target.name:
        # TypeScript names the compiled file: "./b.js" is b.ts here.
        candidates.extend(target.with_suffix(ext) for ext in _TS_SOURCES.get(target.suffix, ()))
        # Also for a name that has a dot of its own: "./user.service" is user.service.ts.
        extensions = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
        candidates.extend(target.with_name(target.name + ext) for ext in extensions)
    candidates.extend(target / f"index{ext}" for ext in (".ts", ".tsx", ".js", ".jsx"))
    for candidate in candidates:
        if (root / candidate).is_file():
            return candidate.as_posix()
    return None


def _dedupe_edges(edges: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, str]] = []
    for edge in edges:
        if edge in seen:
            continue
        seen.add(edge)
        out.append(edge)
    return out


def _collect_reference_hints(
    *,
    root: Path,
    paths: list[str],
    symbols: list[str],
    max_items: int,
    secret_files: set[str],
) -> list[dict[str, Any]]:
    """Lines that name one of them. Files left out as they may hold secrets go to ``secret_files``."""
    needles = _dedupe(
        [
            *[PurePosixPath(path).stem for path in paths if path],
            *[symbol.split(".")[-1] for symbol in symbols if symbol],
        ]
    )
    if not needles:
        return []
    out: list[dict[str, Any]] = []
    files_scanned = 0
    files = _iter_source_files(root)
    secret_files.update(
        rel for path in files if sensitive_path_category(rel := path.relative_to(root).as_posix())
    )
    for path in files:
        files_scanned += 1
        if files_scanned > _MAX_SCAN_FILES:
            break
        rel = path.relative_to(root).as_posix()
        if sensitive_path_category(rel) or _too_large(path):
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for lineno, line in enumerate(lines, start=1):
            for needle in needles:
                if needle and needle in line:
                    out.append(
                        {
                            "path": rel,
                            "line": lineno,
                            "text": line.strip()[:240],
                            "needle": needle,
                        }
                    )
                    break
            if len(out) >= max_items:
                return out
    return out


def _iter_source_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for current_root, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(dirname for dirname in dirnames if dirname not in _DEFAULT_SKIP_DIRS)
        for filename in sorted(filenames):
            path = Path(current_root) / filename
            rel = path.relative_to(root).as_posix()
            if path.suffix.lower() in BROAD_SOURCE_EXTENSIONS and not rel.startswith("."):
                files.append(path)
            if len(files) >= _MAX_SCAN_FILES:
                return files
    return files


repo_map.__test__ = False
