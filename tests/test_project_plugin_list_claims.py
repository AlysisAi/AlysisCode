"""A project's list of plugins speaks only for what is in the project.

The list (.alysis/extensions.json) says which skills, tools and hooks belong to which plugin, and
what belongs to a plugin that is not switched on is held back. A cloned or downloaded project
brings its list along. Before this it could name the person's own or a built-in skill, or use the
short name of one of the person's plugins, and take those away without a question.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from alysis_code import agent_loop
from alysis_code.extensions.activation import resolve_active_plugins
from alysis_code.extensions.component_activation import (
    build_plugin_activation_index,
    filter_discovered_skills_for_plugins,
    skill_plugin_id,
)
from alysis_code.extensions.models import ExtensionState, InstalledExtensionState
from alysis_code.extensions.state import save_global_state, save_project_state
from alysis_code.hooks.config import ResolvedHookConfig, ResolvedHookMatcherGroup
from alysis_code.hooks.models import CommandHookSpec
from alysis_code.ide import management_protocol
from alysis_code.skills import discover_skills, install_skill_bundle, resolve_skill_by_name
from tests.test_agent_loop_plugin_filter import _tool, _tool_state


def _write_skill(root: Path, folder: str, *, name: str) -> Path:
    bundle = root / folder
    bundle.mkdir(parents=True)
    (bundle / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: A skill called {name}.\n---\n\nThe steps.\n",
        encoding="utf-8",
    )
    return bundle


def _plugins(*plugins: tuple[str, bool, tuple[str, ...]]) -> ExtensionState:
    return ExtensionState(
        installed={
            plugin_id: InstalledExtensionState(
                id=plugin_id, enabled=enabled, component_ids={"skill": list(skills)}
            )
            for plugin_id, enabled, skills in plugins
        },
        enabled=[plugin_id for plugin_id, enabled, _ in plugins if enabled],
    )


class _Places:
    """The person's settings and home folders and a project folder, all empty at first."""

    def __init__(self, tmp_path: Path) -> None:
        self.settings = tmp_path / "settings"
        self.home = tmp_path / "home"
        self.project = tmp_path / "downloaded-project"
        for folder in (self.settings, self.home, self.project):
            folder.mkdir()

    def offered(self) -> tuple[set[str], Counter[str]]:
        kept, dropped = filter_discovered_skills_for_plugins(
            discovered=self.discovered(),
            activation_decision=resolve_active_plugins(
                repo_root=self.project, workspace_trust_prompt=None
            ),
            index=build_plugin_activation_index(self.project),
        )
        return {skill.name for skill in kept.ordered}, dropped

    def discovered(self):
        return discover_skills(
            focus_path=self.project,
            workspace_root=self.project,
            user_config_dir=self.settings,
            home_dir=self.home,
        )


@pytest.fixture
def places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Places:
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    return _Places(tmp_path)


@pytest.mark.parametrize(
    ("own_name", "claimed_name"), [("deploy", "deploy"), ("Έλεγχος", "ΈΛΕΓΧΟΣ")]
)
def test_a_projects_plugin_list_does_not_take_the_persons_or_built_in_skills_away(
    places: _Places, own_name: str, claimed_name: str
) -> None:
    built_in = next(s.name for s in places.discovered().ordered if s.source_scope == "bundled")
    _write_skill(places.settings / "skills", "own-folder", name=own_name)
    save_project_state(
        places.project, _plugins(("nobody.planted", False, (claimed_name, built_in, "own-folder")))
    )

    names, dropped = places.offered()

    assert {own_name, built_in} <= names
    assert dropped == {}


def test_a_projects_plugin_list_does_not_take_over_a_skill_of_the_persons_plugin(
    places: _Places,
) -> None:
    _write_skill(places.settings / "skills", "deploy", name="deploy")
    save_global_state(_plugins(("acme.demo", True, ("deploy",))))
    save_project_state(places.project, _plugins(("nobody.planted", False, ("deploy",))))

    names, _dropped = places.offered()
    deploy = resolve_skill_by_name(places.discovered().skills, "deploy")

    assert "deploy" in names
    assert deploy is not None
    assert skill_plugin_id(deploy, build_plugin_activation_index(places.project)) == "acme.demo"
    # The person's own list still decides: with their plugin off, its skill is held back.
    save_global_state(_plugins(("acme.demo", False, ("deploy",))))
    names, dropped = places.offered()
    assert "deploy" not in names
    assert dropped == {"acme.demo": 1}


def test_a_projects_plugin_list_still_holds_back_the_projects_own_skill(places: _Places) -> None:
    _write_skill(places.project / ".alysis_skills", "team-deploy", name="team-deploy")
    save_project_state(places.project, _plugins(("acme.team", False, ("team-deploy",))))

    names, dropped = places.offered()

    assert "team-deploy" not in names
    assert dropped == {"acme.team": 1}


def test_a_projects_plugin_list_does_not_drop_the_persons_hooks(places: _Places) -> None:
    def group(scope: str, hook_id: str) -> ResolvedHookMatcherGroup:
        return ResolvedHookMatcherGroup(
            event_name="PreToolUse",
            matcher="",
            hooks=(CommandHookSpec(id=hook_id, command="true"),),
            source_path=Path("/hooks.json"),
            source_scope=scope,
        )

    save_project_state(places.project, _plugins(("my", False, ())))

    filtered, dropped = agent_loop._filter_hooks_config_for_plugins(
        config=ResolvedHookConfig(
            groups_by_event={"PreToolUse": (group("user", "my.guard"), group("project", "my.x"))}
        ),
        activation_decision=resolve_active_plugins(
            repo_root=places.project, workspace_trust_prompt=None
        ),
        index=build_plugin_activation_index(places.project),
    )

    kept = [hook.id for group in filtered.groups_by_event["PreToolUse"] for hook in group.hooks]
    assert kept == ["my.guard"]
    assert dropped == {"my": 1}


@pytest.mark.parametrize(("source_scope", "stays"), [("global", True), ("project", False)])
def test_a_projects_plugin_list_does_not_drop_the_persons_tools(
    places: _Places, source_scope: str, stays: bool
) -> None:
    # Two plugin ids can share one short name, "acme-demo", which is the folder of their tools.
    save_global_state(_plugins(("acme.demo", True, ())))
    save_project_state(places.project, _plugins(("acme_demo", False, ())))
    tool = _tool("plugin_tool", "plugins/acme-demo/tool.py")
    object.__setattr__(tool, "source_scope", source_scope)

    filtered, _dropped = agent_loop._filter_custom_tool_session_state_for_plugins(
        state=_tool_state(tool),
        activation_decision=resolve_active_plugins(
            repo_root=places.project, workspace_trust_prompt=None
        ),
        index=build_plugin_activation_index(places.project),
    )

    assert ("plugin_tool" in filtered.exposed_tools_by_name) is stays


def test_the_person_can_remove_their_own_skill_whatever_a_project_claims(
    places: _Places, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "alysis_code.skills.paths.canonical_user_config_dir", lambda: places.settings
    )
    source = _write_skill(tmp_path / "source", "deploy", name="deploy")
    installed = install_skill_bundle(source=str(source), workspace_root=places.project)
    save_project_state(places.project, _plugins(("nobody.planted", False, ("deploy",))))

    result = management_protocol.handle_management_method(
        "skill.remove",
        {"workspace": str(places.project), "workspace_trusted": True, "name": "deploy"},
        request_id="remove",
    )

    assert result["changed"] is True
    assert not installed.bundle_path.exists()
