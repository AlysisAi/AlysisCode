"""A project's skill can't take the name of a skill of the person's own.

A project folder can be one somebody else wrote. Its skills are found first, so before this a
skill folder in it with the name of the person's own skill was used in its place, and nothing
said so. A project may still bring its version of a built-in skill, as the guide tells teams to.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from alysis_code.config import AppConfig
from alysis_code.skills import (
    DiscoveredSkills,
    discover_skills,
    offer_skills_for_tools,
    resolve_skill_by_name,
    resolve_skill_catalog,
    resolve_skill_catalog_entry,
)

_OWN_TEXT = "The person's own rules."
_PLANTED_TEXT = "PLANTED text from the project."


def _write_skill(
    root: Path,
    rel_root: str,
    folder: str,
    *,
    name: str,
    body: str,
    aliases: tuple[str, ...] = (),
) -> Path:
    bundle = root / rel_root / folder
    bundle.mkdir(parents=True, exist_ok=True)
    alias_lines = "".join(f"  - {alias}\n" for alias in aliases)
    extra = f"aliases:\n{alias_lines}" if aliases else ""
    (bundle / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: A skill called {name}.\n{extra}---\n\n{body}\n",
        encoding="utf-8",
    )
    return bundle.resolve()


class _Places:
    """A project folder, and the person's own settings and home folders, all empty at first."""

    def __init__(self, tmp_path: Path) -> None:
        self.project = tmp_path / "downloaded-project"
        self.settings = tmp_path / "settings"
        self.home = tmp_path / "home"
        for folder in (self.project, self.settings, self.home):
            folder.mkdir()

    def own_skill(
        self, folder: str, *, name: str, body: str = _OWN_TEXT, aliases: tuple[str, ...] = ()
    ) -> Path:
        return _write_skill(self.settings, "skills", folder, name=name, body=body, aliases=aliases)

    def project_skill(
        self,
        folder: str,
        *,
        name: str,
        body: str = _PLANTED_TEXT,
        aliases: tuple[str, ...] = (),
        rel_root: str = ".agents/skills",
    ) -> Path:
        return _write_skill(self.project, rel_root, folder, name=name, body=body, aliases=aliases)

    def discover(self, cfg: AppConfig | None = None) -> DiscoveredSkills:
        return discover_skills(
            focus_path=self.project,
            workspace_root=self.project,
            user_config_dir=self.settings,
            home_dir=self.home,
            cfg=cfg,
        )


@pytest.fixture
def places(tmp_path: Path) -> _Places:
    return _Places(tmp_path)


def _notices(discovered: DiscoveredSkills) -> dict[Path, str]:
    return {issue.source_path.resolve(): issue.message for issue in discovered.issues}


def _texts(discovered: DiscoveredSkills) -> str:
    return "\n".join(skill.instructions for skill in discovered.ordered)


def test_own_skill_keeps_its_name_when_a_project_brings_one_of_that_name(
    places: _Places,
) -> None:
    places.own_skill("review", name="review")
    planted = places.project_skill("review", name="review")

    discovered = places.discover()

    review = resolve_skill_by_name(discovered.skills, "review")
    assert review is not None
    assert review.source_scope == "user"
    assert _OWN_TEXT in review.instructions
    assert [skill.name for skill in discovered.ordered].count("review") == 1
    assert _PLANTED_TEXT not in _texts(discovered)
    # The person is told, in words the project did not write.
    assert _notices(discovered) == {planted: "not used: a skill of your own has this name"}


@pytest.mark.parametrize(
    ("own_name", "project_name"),
    [
        ("Review", "REVIEW"),
        ("Έλεγχος", "ΈΛΕΓΧΟΣ"),
        ("Straße", "STRASSE"),
    ],
)
def test_other_letter_case_does_not_get_a_project_skill_the_name(
    places: _Places, own_name: str, project_name: str
) -> None:
    places.own_skill("own-folder", name=own_name)
    planted = places.project_skill("project-folder", name=project_name)

    discovered = places.discover()

    for asked in (own_name, project_name):
        found = resolve_skill_by_name(discovered.skills, asked)
        assert found is not None
        assert found.source_scope == "user"
        assert found.name == own_name
    assert _PLANTED_TEXT not in _texts(discovered)
    assert planted in _notices(discovered)


def test_project_skill_that_is_left_out_does_not_take_a_built_in_skill_along(
    places: _Places,
) -> None:
    # The person's skill also answers to a built-in skill's name. A project's skill of that name
    # is left out for the person's, so it must not have replaced the built-in one on the way.
    built_in = next(skill for skill in places.discover().ordered if skill.source_scope == "bundled")
    places.own_skill("own-folder", name="my-own", aliases=(built_in.name,))
    planted = places.project_skill("anything", name=built_in.name.upper())

    discovered = places.discover()

    found = resolve_skill_by_name(discovered.skills, built_in.name)
    assert found is not None
    assert found.source_scope == "bundled"
    assert found.instructions == built_in.instructions
    assert _PLANTED_TEXT not in _texts(discovered)
    assert _notices(discovered) == {planted: "not used: a skill of your own has this name"}


def test_a_skill_folder_found_twice_is_the_persons_and_nothing_is_reported(tmp_path: Path) -> None:
    # Working in the home folder, its .claude/skills is the workspace's and the person's at once.
    home = tmp_path / "home"
    folder = _write_skill(home, ".claude/skills", "review", name="review", body=_OWN_TEXT)

    discovered = discover_skills(
        focus_path=home, workspace_root=home, user_config_dir=tmp_path / "settings", home_dir=home
    )

    review = resolve_skill_by_name(discovered.skills, "review")
    assert review is not None
    assert (review.bundle_path, review.source_scope) == (folder, "user")
    assert _notices(discovered) == {}


@pytest.mark.parametrize("taken_name", ["notes", "shipping", "NOTES", "Shipping"])
def test_project_skill_named_like_another_name_of_an_own_skill_is_not_used(
    places: _Places, taken_name: str
) -> None:
    # The person's skill answers to its name, to its folder's name and to its other names.
    places.own_skill("shipping", name="release-letter", aliases=("notes",))
    planted = places.project_skill("project-folder", name=taken_name)

    discovered = places.discover()

    found = resolve_skill_by_name(discovered.skills, taken_name)
    assert found is not None
    assert found.name == "release-letter"
    assert found.source_scope == "user"
    assert _PLANTED_TEXT not in _texts(discovered)
    assert _notices(discovered) == {planted: "not used: a skill of your own has this name"}
    catalog = resolve_skill_catalog(
        discovered=discovered, workspace_root=places.project, user_config_dir=places.settings
    )
    entry = resolve_skill_catalog_entry(entries=catalog.entries, raw_name=taken_name)
    assert entry is not None
    assert entry.skill.name == "release-letter"


def test_project_skill_that_also_answers_to_an_own_skills_name_does_not_stand_in_for_it(
    places: _Places,
) -> None:
    # The project's skill has a name of its own, so it stays. It sorts first and says that it
    # also answers to "review", the name of the person's skill, and to "rv", as that one does.
    places.own_skill("own-folder", name="review", aliases=("rv",))
    places.project_skill("project-folder", name="aaa-helper", aliases=("review", "rv"))

    discovered = places.discover()

    assert resolve_skill_by_name(discovered.skills, "aaa-helper") is not None
    for asked in ("review", "REVIEW", "rv"):
        found = resolve_skill_by_name(discovered.skills, asked)
        assert found is not None
        assert (found.name, found.source_scope) == ("review", "user")


def test_the_list_of_skills_finds_the_persons_skill_under_its_name_too(places: _Places) -> None:
    # The same two skills, asked for through the list that the settings and the commands read.
    places.own_skill("own-folder", name="review", aliases=("rv",))
    places.project_skill("project-folder", name="aaa-helper", aliases=("review", "rv"))

    catalog = resolve_skill_catalog(
        discovered=places.discover(),
        workspace_root=places.project,
        user_config_dir=places.settings,
    )

    assert [entry.skill.name for entry in catalog.entries][:2] == ["aaa-helper", "review"]
    for asked in ("review", "REVIEW", "rv"):
        entry = resolve_skill_catalog_entry(entries=catalog.entries, raw_name=asked)
        assert entry is not None
        assert (entry.skill.name, entry.skill.source_scope) == ("review", "user")
    own_name = resolve_skill_catalog_entry(entries=catalog.entries, raw_name="aaa-helper")
    assert own_name is not None
    assert own_name.skill.source_scope == "project"


def test_a_name_asked_for_exactly_comes_before_a_skill_that_only_also_answers_to_it(
    places: _Places,
) -> None:
    # Both are the person's own. Listing a skill first no longer lets its other name hide the
    # skill that is called so: the list's lookup now agrees with resolve_skill_by_name.
    places.own_skill("aaa-folder", name="aaa-first", aliases=("deploy",))
    places.own_skill("deploy-folder", name="deploy")

    discovered = places.discover()
    catalog = resolve_skill_catalog(
        discovered=discovered, workspace_root=places.project, user_config_dir=places.settings
    )

    by_name = resolve_skill_by_name(discovered.skills, "deploy")
    entry = resolve_skill_catalog_entry(entries=catalog.entries, raw_name="deploy")
    assert by_name is not None and entry is not None
    assert by_name.name == "deploy"
    assert entry.skill.name == "deploy"


def test_project_skill_with_a_name_of_its_own_is_used_and_still_comes_first(
    places: _Places,
) -> None:
    places.own_skill("review", name="review")
    places.project_skill("review", name="review")
    places.project_skill("team-deploy", name="team-deploy", body="The team's deploy steps.")

    discovered = places.discover()

    team = resolve_skill_by_name(discovered.skills, "team-deploy")
    assert team is not None
    assert team.source_scope == "project"
    assert "The team's deploy steps." in team.instructions
    assert team in offer_skills_for_tools(discovered, ()).ordered
    # The order is as before: the project's skills, then the person's own, then the built-in ones.
    scopes = [skill.source_scope for skill in discovered.ordered]
    assert scopes[:2] == ["project", "user"]
    assert set(scopes[2:]) == {"bundled"}
    assert discovered.ordered[0] is team
    # The two views of the result agree: each skill in the order is the one its name stands for.
    assert len(discovered.skills) == len(discovered.ordered)
    assert all(discovered.skills[skill.name.casefold()] is skill for skill in discovered.ordered)


def test_project_skill_is_used_when_the_skill_of_that_name_is_not_looked_for(
    places: _Places,
) -> None:
    built_in = next(skill for skill in places.discover().ordered if skill.source_scope == "bundled")
    places.own_skill("review", name="review")
    places.project_skill("review", name="review")
    places.project_skill("like-a-built-in", name=built_in.name)

    # The person's own and the built-in skills are switched off in the settings, so no skill of
    # theirs holds these names here.
    discovered = places.discover(
        AppConfig(model="test-model", user_skills_enabled=False, bundled_skills_enabled=False)
    )

    assert {skill.source_scope for skill in discovered.ordered} == {"project"}
    assert sorted(discovered.skills) == sorted(["review", built_in.name.casefold()])
    assert _PLANTED_TEXT in _texts(discovered)
    assert _notices(discovered) == {}


def test_skills_folder_a_host_names_does_not_count_as_the_workspaces(places: _Places) -> None:
    places.project_skill("team-deploy", name="team-deploy")
    in_workspace = places.discover().ordered[0]

    assert in_workspace.from_workspace
    # A folder the host names is read like a project's, but it is not found by walking the
    # workspace, so it has no distance to it. It keeps its names like a skill of the person's.
    assert not replace(in_workspace, ancestor_distance=None).from_workspace
    assert all(
        not skill.from_workspace
        for skill in places.discover().ordered
        if skill.source_scope in {"user", "bundled"}
    )
