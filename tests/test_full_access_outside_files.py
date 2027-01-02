"""With Full access the file tools reach what a command there reaches, and nothing more."""

import io
import json
import os

import pytest
from rich.console import Console
from test_approval_review import _Surface

from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.config import AppConfig
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_store import SessionStore
from alysis_code.surface import StandingApproval


@pytest.fixture
def place(tmp_path, monkeypatch):
    # Not below the folder of Alysis's own data, as on a person's computer.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(home / "private-config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(home / "private-data"))
    (home / "private-config").mkdir()
    (home / "private-data").mkdir()
    (home / "private-data" / "chat.json").write_text("own data", encoding="utf-8")
    root = home / "task"
    root.mkdir()
    outside = home / "Λογιστικά 2026"
    outside.mkdir()
    return root, outside, home


def _tools(root, tmp_path, *, mode="fullaccess", sandbox=None, standing=None, **options):
    cfg = AppConfig(extra_fields={"shell_sandbox": sandbox or {"mode": "off"}})
    surface = _Surface(standing=standing)
    tools = build_tools(
        root=root,
        console=Console(file=io.StringIO()),
        surface=surface,
        store=SessionStore(
            enabled=False,
            sessions_dir=tmp_path / "sessions",
            repo_root=str(root),
            cwd=str(root),
            session_id="s",
        ),
        mode=mode,
        yes=False,
        cfg=cfg,
        verification_enabled=False,
        skills_enabled=False,
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        **options,
    )
    return tools, surface


def test_file_tools_work_outside_the_project_without_asking(place, tmp_path):
    root, outside, home = place
    tools, surface = _tools(root, tmp_path)
    note = outside / "Σημείωση.txt"

    tools["fs_write"].run({"path": str(note), "content": "ένα\n"})
    assert "ένα" in json.dumps(tools["fs_read"].run({"path": str(note)}), ensure_ascii=False)
    tools["fs_edit"].run(
        {
            "path": str(note),
            "edits": [{"op": "replace_exact", "target": "ένα", "replacement": "δύο"}],
        }
    )
    assert note.read_text(encoding="utf-8") == "δύο\n"
    assert note.name in json.dumps(
        tools["fs_list"].run({"root_path": str(outside)}), ensure_ascii=False
    )
    assert "δύο" in json.dumps(
        tools["search_rg"].run({"pattern": "δύο", "root_path": str(outside)}), ensure_ascii=False
    )
    # Between the project and an outside folder, both ways.
    tools["fs_copy"].run({"source_path": str(note), "destination_path": "δικό μου.txt"})
    tools["fs_move"].run(
        {"source_path": "δικό μου.txt", "destination_path": str(home / "Bilder.txt")}
    )
    assert (home / "Bilder.txt").read_text(encoding="utf-8") == "δύο\n"
    assert list(root.iterdir()) == []
    copy = outside / "neu" / "Größe.txt"
    tools["fs_mkdir"].run({"path": str(copy.parent)})
    tools["fs_copy"].run({"source_path": str(note), "destination_path": str(copy)})
    assert copy.read_text(encoding="utf-8") == "δύο\n"
    tools["fs_move"].run({"source_path": str(copy), "destination_path": str(outside / "b.txt")})
    tools["fs_delete"].run({"path": str(outside / "b.txt")})
    assert sorted(p.name for p in outside.iterdir()) == ["neu", note.name]
    assert surface.requests == []


def test_a_file_directly_in_the_home_folder_is_reached(place, tmp_path):
    root, _, home = place
    tools, _ = _tools(root, tmp_path)
    (home / "todo.md").write_text("eins\n", encoding="utf-8")
    assert "eins" in json.dumps(tools["fs_read"].run({"path": str(home / "todo.md")}))
    tools["fs_write"].run({"path": str(home / "nuevo.md"), "content": "dos\n"})
    assert (home / "nuevo.md").read_text(encoding="utf-8") == "dos\n"


@pytest.mark.skipif(os.name == "nt", reason="Links need a privilege on Windows")
def test_a_link_leads_where_it_does_for_a_command_but_not_to_own_data(place, tmp_path):
    root, outside, home = place
    tools, _ = _tools(root, tmp_path)
    (outside / "a.txt").write_text("texte\n", encoding="utf-8")
    (home / "raccourci").symlink_to(outside)
    assert "texte" in json.dumps(tools["fs_read"].run({"path": str(home / "raccourci" / "a.txt")}))
    (home / "own").symlink_to(home / "private-data")
    with pytest.raises(AgentRuntimeError, match="private host state"):
        tools["fs_read"].run({"path": str(home / "own" / "chat.json")})


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("fs_read", lambda home: {"path": str(home / "private-data" / "chat.json")}),
        (
            "fs_write",
            lambda home: {"path": str(home / "private-config" / "config.json"), "content": "{}"},
        ),
        ("fs_delete", lambda home: {"path": str(home / "private-data" / "chat.json")}),
        ("fs_list", lambda home: {"root_path": str(home)}),
        ("search_rg", lambda home: {"root_path": str(home), "pattern": "own"}),
        (
            "fs_move",
            lambda home: {
                "source_path": str(home / "private-data" / "chat.json"),
                "destination_path": str(home / "Λογιστικά 2026" / "chat.json"),
            },
        ),
        ("fs_read", lambda home: {"path": str(home / ".ssh" / "id_ed25519")}),
        (
            "fs_write",
            lambda home: {"path": str(home / "other" / ".git" / "config"), "content": "x"},
        ),
    ],
)
def test_own_data_keys_and_git_settings_stay_closed(place, tmp_path, tool, arguments):
    root, _, home = place
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_ed25519").write_text("key", encoding="utf-8")
    (home / "other" / ".git").mkdir(parents=True)
    tools, _ = _tools(root, tmp_path)
    with pytest.raises(
        AgentRuntimeError, match="private host state|protected host state|Credential|metadata"
    ) as refused:
        tools[tool].run(arguments(home))
    assert "own data" not in str(refused.value)
    assert (home / "private-data" / "chat.json").read_text(encoding="utf-8") == "own data"
    assert not (home / "private-config" / "config.json").exists()
    assert not (home / "other" / ".git" / "config").exists()


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("fs_copy", {"source_path": ".ssh/id_ed25519", "destination_path": "Λογιστικά 2026/k"}),
        ("fs_copy", {"source_path": ".aws/credentials", "destination_path": "task/k"}),
        ("fs_copy", {"source_path": "task/a", "destination_path": ".kube/config"}),
        ("fs_move", {"source_path": "Λογιστικά 2026/a", "destination_path": ".ssh/config"}),
        ("fs_move", {"source_path": ".ssh/id_ed25519", "destination_path": "task/k"}),
        ("fs_delete", {"paths": [".ssh/id_ed25519", "Λογιστικά 2026/a"]}),
        ("fs_delete", {"paths": ["task/a", "alias/id_ed25519"]}),
        ("fs_mkdir", {"path": ".gnupg/νέο"}),
        ("fs_edit", {"path": ".ssh/id_ed25519"}),
        ("search_rg", {"root_path": ".ssh", "pattern": "."}),
        ("symbol_search", {"root_path": ".ssh", "query": "a"}),
        ("asset_view", {"path": ".ssh/id_ed25519"}),
    ],
)
def test_a_key_folder_is_closed_whatever_else_the_call_names(place, tmp_path, tool, arguments):
    root, outside, home = place
    for folder in (".ssh", ".aws", ".kube", ".gnupg"):
        (home / folder).mkdir()
    (home / ".ssh" / "id_ed25519").write_text("key", encoding="utf-8")
    (home / ".aws" / "credentials").write_text("key", encoding="utf-8")
    if os.name != "nt":
        (home / "alias").symlink_to(home / ".ssh")
    elif "alias/id_ed25519" in arguments.get("paths", ()):
        pytest.skip("Links need a privilege on Windows")
    for folder in (root, outside):
        (folder / "a").write_text("ένα", encoding="utf-8")
    before = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    tools, _ = _tools(root, tmp_path)
    full = {
        key: [str(home / item) for item in value]
        if isinstance(value, list)
        else str(home / value)
        if "path" in key
        else value
        for key, value in arguments.items()
    }
    if tool == "fs_edit":
        full["edits"] = [{"op": "replace_exact", "target": "key", "replacement": "x"}]
    with pytest.raises(AgentRuntimeError, match="Credential"):
        tools[tool].run(full)
    assert {p: p.read_bytes() for p in home.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("backend", ["rg", "python"])
def test_a_search_outside_leaves_key_folders_out_and_says_so(place, tmp_path, monkeypatch, backend):
    from alysis_code.tools import search

    root, outside, _ = place
    keys = outside / "αντίγραφο" / ".ssh"
    keys.mkdir(parents=True)
    (keys / "notes.py").write_text("def canary(): pass\n", encoding="utf-8")
    (outside / "open.py").write_text("def canary(): pass\n", encoding="utf-8")
    if backend == "python":
        monkeypatch.setattr(search, "_rg_available", lambda: False)
    tools, _ = _tools(root, tmp_path)
    where = {"root_path": str(outside)}
    for name, args in {
        "search_rg": {"pattern": "canary", "include_hidden": True},
        "symbol_search": {"query": "canary"},
        "fs_list": {"globs": ["**/*", "αντίγραφο/.ssh/*"]},
    }.items():
        result = tools[name].run({**where, **args, "without_keys": False})
        shown = json.dumps(result, ensure_ascii=False)
        assert "open.py" in shown and "notes.py" not in shown
        assert result["key_folders_left_out"]["folders"] == ["αντίγραφο/.ssh"]
    # The project's own are left out too, and named when the search met them.
    (root / ".ssh").mkdir()
    (root / ".ssh" / "own.py").write_text("def canary(): pass\n", encoding="utf-8")
    result = tools["search_rg"].run({"pattern": "canary", "include_hidden": True})
    assert result["matches"] == [] and "key_folders_left_out" not in result
    assert result["secret_files_left_out"]["files"] == [".ssh/"]


@pytest.mark.parametrize("tool", ["fs_read", "fs_write", "fs_edit", "fs_delete", "fs_list"])
def test_a_deny_rule_wins_over_full_access(place, tmp_path, tool):
    root, outside, _ = place
    note = outside / "a.txt"
    note.write_text("ένα\n", encoding="utf-8")
    tools, surface = _tools(
        root, tmp_path, standing=StandingApproval("deny", "a rule of the person")
    )
    arguments = {
        "fs_write": {"path": str(note), "content": "x"},
        "fs_edit": {
            "path": str(note),
            "edits": [{"op": "replace_exact", "target": "ένα", "replacement": "x"}],
        },
        "fs_list": {"root_path": str(outside)},
    }.get(tool, {"path": str(note)})
    with pytest.raises(AgentRuntimeError) as refused:
        tools[tool].run(arguments)
    assert refused.value.denial_code == "approval_denied_by_policy"
    assert note.read_text(encoding="utf-8") == "ένα\n"
    assert surface.requests == []


@pytest.mark.parametrize(
    ("mode", "sandbox"),
    [
        # Commands stay in the project here, so the file tools do too.
        ("fullaccess", {"mode": "strict", "strict_under_full_access": True}),
        ("fullaccess", {"mode": "off", "filesystem_access": "read-only"}),
        ("readonly", None),
    ],
)
def test_other_settings_keep_the_project_boundary(place, tmp_path, mode, sandbox):
    root, outside, _ = place
    (outside / "a.txt").write_text("ένα\n", encoding="utf-8")
    tools, _ = _tools(root, tmp_path, mode=mode, sandbox=sandbox)
    with pytest.raises(AgentRuntimeError, match="Path escapes root"):
        tools["fs_read"].run({"path": str(outside / "a.txt")})


def test_a_role_that_may_write_only_some_files_keeps_the_boundary(place, tmp_path):
    root, outside, _ = place
    tools, _ = _tools(root, tmp_path, persona_allow_write_globs=["docs/**"])
    with pytest.raises(AgentRuntimeError):
        tools["fs_write"].run({"path": str(outside / "a.txt"), "content": "x"})
    assert not (outside / "a.txt").exists()
