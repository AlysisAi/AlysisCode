"""New Owls must not reach old Owls' own modules in ``bots/``.

Old Owls (``src/alysis_code/bots/``) is removed once New Owls has taken over. New Owls still runs
on part of ``bots/``: the owl's own computer, its desktop and browser, Cloud computers, files and
the owl texts both share. This test pins that part. Removing the rest of ``bots/`` then cannot
break New Owls, and New Owls cannot quietly come to depend on old Owls again.

It follows every import from the Engine outside ``bots/`` into ``bots/`` and on inside it, lazy
imports within functions included and imports made only for type checkers left out, plus the
files a module starts by file name or module name (the desktop worker and the files mounted beside
it, the Cloud workers, the VM runner), which no import shows.
"""

from __future__ import annotations

import ast
import re
from functools import cache
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "alysis_code"
BOTS = PACKAGE / "bots"

# Old Owls' own command, ``alysis bots``: removed with old Owls.
OLD_OWLS_ENTRY_POINTS = frozenset({"cli_impl/commands/bots.py"})

# What New Owls and the rest of the Engine use from bots/. A module added here is New Owls
# depending on one more part of bots/: it must not be one that is removed with old Owls.
SHARED_WITH_NEW_OWLS = frozenset(
    {
        # The owl's computer and its VM.
        "computer",
        "computer_context",
        "computer_locale",
        "computer_readiness",
        "device_computers",
        "diagnostics",
        "local_hcs",
        "local_resources",
        "local_vm",
        "presence",
        "vm_guest",
        "vm_runner",
        # Its desktop and screen.
        "desktop",
        "desktop_accessibility",
        "desktop_elements",
        "desktop_linux",
        "desktop_rfb",
        "desktop_worker",
        "human_input",
        "linux_display",
        "screen_channel",
        # Its browser.
        "browser",
        "browser_drafts",
        "browser_effects",
        "browser_images",
        "browser_linux",
        "browser_state",
        "browser_tools",
        "browser_trust",
        "browser_view",
        # Cloud computers.
        "allocation_ledger",
        "cloud_browser",
        "cloud_browser_worker",
        "cloud_desktop",
        "cloud_desktop_worker",
        "cloud_reply_parts",
        "compute",
        "compute_azure_stream",
        "computer_stream_worker",
        "hosted_maintenance",
        "object_storage",
        "private_input",
        # Files and workspaces.
        "artifact_validation",
        "assignment_computer",
        "connector_results",
        "documents",
        "files",
        "package_access",
        "store_basics",
        "workbook_values",
        "workspace_archive",
        "workspace_files",
        "workspace_objects",
        "workspaces",
        # Owl texts and settings.
        "models",
        "owl_avatar",
        "owl_data",
        "owl_language",
        "owl_rules",
        "owl_setup",
        "owl_system",
        "reply_style",
        "routine_access",
        "time_zone",
        "tool_parameters",
    }
)

_NAMED_MODULE = re.compile(r"\balysis_code\.bots\.([a-z_0-9]+)")


def _module(path: Path) -> str:
    parts = list(path.relative_to(PACKAGE.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _type_checking_only(node: ast.AST) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _walk(node: ast.AST):
    """Every node, leaving out the bodies of ``if TYPE_CHECKING:`` blocks."""
    for child in ast.iter_child_nodes(node):
        if _type_checking_only(child):
            for other in child.orelse:
                yield other
                yield from _walk(other)
            continue
        yield child
        yield from _walk(child)


def _bots_modules_named(path: Path) -> set[str]:
    """The bots/ modules a file imports, starts by module name or mounts by file name."""
    module = _module(path)
    package = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
    found: set[str] = set()
    text = path.read_text(encoding="utf-8")
    if path.parent != BOTS and "bots" not in text:
        return found

    def add(dotted: str) -> None:
        parts = dotted.split(".")
        if parts[:2] == ["alysis_code", "bots"] and len(parts) > 2:
            found.add(parts[2])

    for node in _walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            dotted = ".".join([*base, *([node.module] if node.module else [])])
            add(dotted)
            for alias in node.names:
                add(f"{dotted}.{alias.name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.update(_NAMED_MODULE.findall(node.value))
        elif (
            path.parent == BOTS
            and isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "with_name"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.endswith(".py")
        ):
            found.add(node.args[0].value[: -len(".py")])
    return {name for name in found if (BOTS / f"{name}.py").is_file()}


@cache
def _reached_from_outside_bots() -> dict[str, str]:
    """Each bots/ module the rest of the Engine reaches, with one file that leads to it."""
    reached: dict[str, str] = {}
    pending: list[tuple[str, str]] = []
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE).as_posix()
        if relative.startswith("bots/") or relative in OLD_OWLS_ENTRY_POINTS:
            continue
        pending += [(name, relative) for name in sorted(_bots_modules_named(path))]
    while pending:
        name, via = pending.pop()
        if name in reached:
            continue
        reached[name] = via
        pending += [
            (other, f"bots/{name}.py") for other in sorted(_bots_modules_named(BOTS / f"{name}.py"))
        ]
    return reached


def test_new_owls_reaches_only_the_part_of_bots_it_shares() -> None:
    reached = _reached_from_outside_bots()
    beyond = {name: via for name, via in reached.items() if name not in SHARED_WITH_NEW_OWLS}
    assert not beyond, (
        "New Owls reaches old Owls' own modules in bots/ (module: the file that leads to it): "
        f"{dict(sorted(beyond.items()))}. Depend on a shared module instead, or move what is "
        "needed into one; old Owls' modules are removed with old Owls."
    )


def test_old_owls_store_stays_out_of_new_owls() -> None:
    # The store imports most of old Owls; the computer code needs only the names in store_basics.
    assert "store" not in _reached_from_outside_bots()
    assert "store" not in SHARED_WITH_NEW_OWLS


def test_the_shared_list_names_only_modules_that_exist_and_are_used() -> None:
    reached = set(_reached_from_outside_bots())
    assert SHARED_WITH_NEW_OWLS <= {path.stem for path in BOTS.glob("*.py")}
    assert not SHARED_WITH_NEW_OWLS - reached, (
        "No longer used outside old Owls, so it can go from SHARED_WITH_NEW_OWLS: "
        f"{sorted(SHARED_WITH_NEW_OWLS - reached)}"
    )
