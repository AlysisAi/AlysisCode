from __future__ import annotations

import os
from collections.abc import Collection, Iterable
from pathlib import Path

from ..branding import canonical_user_config_dir
from ..config import AppConfig
from .loader import load_skill_bundle
from .models import DiscoveredSkills, SkillBundle, SkillDiscoveryIssue
from .paths import bundled_skill_root

_PROJECT_SKILL_ROOT_SPECS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("native", (".alysis_skills",), ".alysis_skills"),
    ("interop", (".agents", "skills"), ".agents/skills"),
    ("interop", (".claude", "skills"), ".claude/skills"),
    ("interop", (".github", "skills"), ".github/skills"),
)
_USER_SKILL_ROOT_SPECS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("native", ("skills",), "skills"),
    ("interop", (".config", "agents", "skills"), ".config/agents/skills"),
    ("interop", (".claude", "skills"), ".claude/skills"),
    ("interop", (".copilot", "skills"), ".copilot/skills"),
)


def project_skill_root_relative_paths() -> tuple[tuple[str, ...], ...]:
    return tuple(parts for _, parts, _ in _PROJECT_SKILL_ROOT_SPECS)


def resolve_skills_enabled(cfg: AppConfig | None) -> bool:
    if cfg is None:
        return True
    return bool(getattr(cfg, "skills_enabled", True))


def resolve_bundled_skills_enabled(cfg: AppConfig | None) -> bool:
    if cfg is None:
        return True
    return bool(getattr(cfg, "bundled_skills_enabled", True))


def resolve_user_skills_enabled(cfg: AppConfig | None) -> bool:
    if cfg is None:
        return True
    return bool(getattr(cfg, "user_skills_enabled", True))


def offer_skills_for_tools(
    discovered: DiscoveredSkills, tool_names: Collection[str]
) -> DiscoveredSkills:
    """The skills a session offers: those whose declared ``uses_tools`` it all has.

    A skill that declares no tools is offered exactly as before. Discovery issues are kept.
    """
    names = frozenset(tool_names)
    ordered = tuple(skill for skill in discovered.ordered if skill.usable_with(names))
    if len(ordered) == len(discovered.ordered):
        return discovered
    return DiscoveredSkills(
        skills={key: skill for key, skill in discovered.skills.items() if skill.usable_with(names)},
        ordered=ordered,
        issues=discovered.issues,
    )


def discover_skills(
    *,
    focus_path: Path,
    workspace_root: Path | None = None,
    user_config_dir: Path | None = None,
    home_dir: Path | None = None,
    cfg: AppConfig | None = None,
) -> DiscoveredSkills:
    resolved_focus = focus_path.expanduser().resolve()
    if resolved_focus.is_file():
        resolved_focus = resolved_focus.parent
    resolved_workspace_root = (
        workspace_root.expanduser().resolve() if workspace_root is not None else resolved_focus
    )
    if resolved_workspace_root.is_file():
        resolved_workspace_root = resolved_workspace_root.parent
    project_ancestors = _project_search_ancestors(
        focus_path=resolved_focus,
        workspace_root=resolved_workspace_root,
    )
    issues: list[SkillDiscoveryIssue] = []
    resolved: dict[str, SkillBundle] = {}
    ordered: list[SkillBundle] = []
    # Workspace skills that are not used, each with the skill that keeps the name.
    left_out: list[tuple[SkillBundle, SkillBundle]] = []

    def _consider(skill: SkillBundle) -> None:
        primary_key = skill.name.casefold()
        holder = resolved.get(primary_key)
        if holder is not None:
            if skill.source_scope != "user" or not holder.from_workspace:
                return
            # A skill of the person's own keeps its name. The workspace's skill of that name came
            # with the project and is not used in its place.
            ordered[:] = [item for item in ordered if item is not holder]
            left_out.append((holder, skill))
        resolved[primary_key] = skill
        ordered.append(skill)

    project_roots: list[tuple[int | None, str, Path, str]] = [
        (ancestor_distance, source_kind, ancestor_path.joinpath(*parts), source_family)
        for ancestor_distance, ancestor_path in project_ancestors
        for source_kind, parts, source_family in _PROJECT_SKILL_ROOT_SPECS
    ]
    if cfg is not None and cfg.skills_folder:
        # First: the agent's own skill is not replaced by one of the same name in the workspace.
        project_roots.insert(0, (None, "interop", Path(cfg.skills_folder), "host"))
    for ancestor_distance, source_kind, root, source_family in project_roots:
        try:
            if not root.exists() or not root.is_dir():
                continue
            bundle_paths = sorted(child for child in root.iterdir() if child.is_dir())
        except OSError as exc:
            issues.append(
                SkillDiscoveryIssue(
                    source_path=root,
                    message=f"failed to scan skill root: {exc}",
                )
            )
            continue
        for bundle_path in bundle_paths:
            if _holds_no_skill(bundle_path, source_kind=source_kind):
                continue
            skill, issue = load_skill_bundle(
                bundle_path=bundle_path,
                source_scope="project",
                source_kind="native" if source_kind == "native" else "interop",
                source_family=source_family,
                ancestor_distance=ancestor_distance,
            )
            if issue is not None:
                issues.append(issue)
                continue
            assert skill is not None
            if skill.name.casefold() in resolved:
                continue
            _consider(skill)

    canonical_user_root = (
        user_config_dir.expanduser().resolve()
        if user_config_dir is not None
        else canonical_user_config_dir().resolve()
    )
    resolved_home_dir = (
        home_dir.expanduser().resolve() if home_dir is not None else Path.home().resolve()
    )
    user_skill_root_specs = _USER_SKILL_ROOT_SPECS if resolve_user_skills_enabled(cfg) else ()
    for source_kind, parts, source_family in user_skill_root_specs:
        base_root = canonical_user_root if source_kind == "native" else resolved_home_dir
        root = base_root.joinpath(*parts)
        try:
            if not root.exists() or not root.is_dir():
                continue
            bundle_paths = sorted(child for child in root.iterdir() if child.is_dir())
        except OSError as exc:
            issues.append(
                SkillDiscoveryIssue(
                    source_path=root,
                    message=f"failed to scan skill root: {exc}",
                )
            )
            continue
        for bundle_path in bundle_paths:
            if _holds_no_skill(bundle_path, source_kind=source_kind):
                continue
            skill, issue = load_skill_bundle(
                bundle_path=bundle_path,
                source_scope="user",
                source_kind="native" if source_kind == "native" else "interop",
                source_family=source_family,
                ancestor_distance=None,
            )
            if issue is not None:
                issues.append(issue)
                continue
            assert skill is not None
            _consider(skill)

    # Every name a skill from outside the workspace answers to stays with that skill: its name,
    # its folder's name and its other names. A workspace skill called by one of them is not used.
    # This comes before the built-in skills: a workspace skill that is used may replace one of
    # those by its name, one that is left out may not.
    answered_by: dict[str, SkillBundle] = {}
    for skill in ordered:
        if skill.from_workspace:
            continue
        for lookup_key in skill.lookup_keys():
            answered_by.setdefault(lookup_key, skill)
    for skill in tuple(ordered):
        primary_key = skill.name.casefold()
        if skill.from_workspace and primary_key in answered_by:
            ordered[:] = [item for item in ordered if item is not skill]
            del resolved[primary_key]
            left_out.append((skill, answered_by[primary_key]))
    for skill, holder in left_out:
        if skill.bundle_path.resolve() == holder.bundle_path.resolve():
            # One folder found twice, as when the person works in their home folder: nothing is
            # missing.
            continue
        issues.append(
            SkillDiscoveryIssue(
                source_path=skill.bundle_path,
                message=_name_kept_message(holder),
            )
        )

    if resolve_bundled_skills_enabled(cfg):
        root = bundled_skill_root()
        try:
            bundle_paths = (
                sorted(child for child in root.iterdir() if child.is_dir())
                if root.exists() and root.is_dir()
                else []
            )
        except OSError as exc:
            issues.append(
                SkillDiscoveryIssue(
                    source_path=root,
                    message=f"failed to scan bundled skill root: {exc}",
                )
            )
            bundle_paths = []
        for bundle_path in bundle_paths:
            skill, issue = load_skill_bundle(
                bundle_path=bundle_path,
                source_scope="bundled",
                source_kind="bundled",
                source_family="bundled",
                ancestor_distance=None,
            )
            if issue is not None:
                issues.append(issue)
                continue
            assert skill is not None
            _consider(skill)

    return DiscoveredSkills(
        skills=dict(sorted(resolved.items(), key=lambda item: item[0])),
        ordered=tuple(ordered),
        issues=tuple(issues),
    )


def _name_kept_message(holder: SkillBundle) -> str:
    """Why a workspace skill is not used. The text is fixed: it holds nothing the project wrote."""
    if holder.source_scope == "user":
        return "not used: a skill of your own has this name"
    return "not used: a skill from outside this project has this name"


def resolve_skill_by_name(
    skill_registry: dict[str, SkillBundle] | None,
    raw_name: str,
) -> SkillBundle | None:
    if not skill_registry:
        return None
    candidate = str(raw_name or "").strip()
    if not candidate:
        return None
    lowered = candidate.casefold()
    direct = skill_registry.get(lowered)
    if direct is not None:
        return direct
    return _first_skill_answering(skill_registry.values(), lowered)


def _first_skill_answering(skills: Iterable[SkillBundle], lookup_key: str) -> SkillBundle | None:
    """The skill a name stands for: the one called so, then one that also answers to it.

    Among the skills that only also answer to the name, one from outside the workspace comes
    before a workspace skill, so that a project can't answer for a skill it did not bring.
    """
    answering = [skill for skill in skills if lookup_key in skill.lookup_keys()]
    for skill in answering:
        if skill.name.casefold() == lookup_key:
            return skill
    for skill in answering:
        if not skill.from_workspace:
            return skill
    return answering[0] if answering else None


def _holds_no_skill(bundle_path: Path, *, source_kind: str) -> bool:
    """Whether a folder in a skill root is something else, not a skill that is broken.

    Other tools keep more than skills in their skill folders, such as groups of downloaded
    skills, and version control adds hidden folders anywhere. In Alysis's own folders a visible
    folder without a SKILL.md is reported, because it was most likely meant to be a skill.
    """
    if source_kind == "native" and not bundle_path.name.startswith("."):
        return False
    try:
        return all(name.casefold() != "skill.md" for name in os.listdir(bundle_path))
    except OSError:
        return False


def _project_search_ancestors(
    *,
    focus_path: Path,
    workspace_root: Path,
) -> list[tuple[int, Path]]:
    ancestors: list[tuple[int, Path]] = []
    current = focus_path
    distance = 0
    while True:
        ancestors.append((distance, current))
        if current == workspace_root:
            break
        if workspace_root not in current.parents:
            break
        current = current.parent
        distance += 1
    return ancestors
