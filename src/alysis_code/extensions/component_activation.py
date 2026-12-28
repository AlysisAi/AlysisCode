"""Shared plugin ownership and filtering for session and management catalogs."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from ..skills.models import DiscoveredSkills, SkillBundle
from .activation import ActivationDecision
from .models import ExtensionState, normalize_extension_id, plugin_slug_from_id
from .state import load_global_state, load_project_state


@dataclass(frozen=True)
class PluginActivationIndex:
    """Which plugin a component belongs to, by the lists of installed plugins.

    The first two maps are the person's own list. The workspace has a list too, for the plugins
    installed into it. That one travels with a cloned or downloaded project, so it only speaks for
    what is in the workspace: a component of the person's that it names stays the person's.
    """

    slug_to_plugin_id: dict[str, str]
    skill_lookup_to_plugin_id: dict[str, str]
    workspace_slug_to_plugin_id: dict[str, str] = field(default_factory=dict)
    workspace_skill_lookup_to_plugin_id: dict[str, str] = field(default_factory=dict)

    def plugin_for_slug(self, slug: str, *, in_workspace: bool) -> str | None:
        if in_workspace and slug in self.workspace_slug_to_plugin_id:
            return self.workspace_slug_to_plugin_id[slug]
        return self.slug_to_plugin_id.get(slug)

    def plugin_for_skill_name(self, name: str, *, in_workspace: bool) -> str | None:
        key = name.strip().casefold()
        if in_workspace and key in self.workspace_skill_lookup_to_plugin_id:
            return self.workspace_skill_lookup_to_plugin_id[key]
        return self.skill_lookup_to_plugin_id.get(key)


def build_plugin_activation_index(repo_root: Path) -> PluginActivationIndex:
    own_slugs, own_skills = _claims(load_global_state())
    try:
        workspace_slugs, workspace_skills = _claims(load_project_state(repo_root))
    except (RuntimeError, ValueError):
        # The project's file can't be read or isn't in the expected form; the person's own counts.
        workspace_slugs, workspace_skills = {}, {}
    return PluginActivationIndex(
        slug_to_plugin_id=own_slugs,
        skill_lookup_to_plugin_id=own_skills,
        workspace_slug_to_plugin_id=workspace_slugs,
        workspace_skill_lookup_to_plugin_id=workspace_skills,
    )


def _claims(state: ExtensionState) -> tuple[dict[str, str], dict[str, str]]:
    """What one list says: the plugin behind each short name, and behind each skill name."""
    slugs: dict[str, str] = {}
    skills: dict[str, str] = {}
    for raw_plugin_id, record in state.installed.items():
        plugin_id = normalize_extension_id(record.id or raw_plugin_id)
        if not plugin_id:
            continue
        slugs[plugin_slug_from_id(plugin_id)] = plugin_id
        for skill_id in record.component_ids.get("skill", []):
            normalized_skill = str(skill_id or "").strip().casefold()
            if normalized_skill:
                skills[normalized_skill] = plugin_id
    return slugs, skills


def component_plugin_allowed(
    plugin_id: str | None,
    activation_decision: ActivationDecision,
    dropped_counts: Counter[str],
) -> bool:
    if plugin_id is None:
        return True
    normalized = normalize_extension_id(plugin_id)
    if normalized in activation_decision.enabled_plugin_ids:
        return True
    dropped_counts[normalized] += 1
    return False


def skill_plugin_id(skill: SkillBundle, index: PluginActivationIndex) -> str | None:
    for lookup_key in skill.lookup_keys():
        plugin_id = index.plugin_for_skill_name(lookup_key, in_workspace=skill.from_workspace)
        if plugin_id is not None:
            return plugin_id
    return None


def filter_discovered_skills_for_plugins(
    *,
    discovered: DiscoveredSkills,
    activation_decision: ActivationDecision,
    index: PluginActivationIndex,
) -> tuple[DiscoveredSkills, Counter[str]]:
    dropped_counts: Counter[str] = Counter()
    kept_ordered = tuple(
        skill
        for skill in discovered.ordered
        if component_plugin_allowed(
            skill_plugin_id(skill, index),
            activation_decision,
            dropped_counts,
        )
    )
    kept_keys = {skill.name.casefold() for skill in kept_ordered}
    kept_skills = {
        key: skill
        for key, skill in discovered.skills.items()
        if key.casefold() in kept_keys or skill.name.casefold() in kept_keys
    }
    return (
        DiscoveredSkills(
            skills=dict(sorted(kept_skills.items(), key=lambda item: item[0])),
            ordered=kept_ordered,
            issues=discovered.issues,
        ),
        dropped_counts,
    )
