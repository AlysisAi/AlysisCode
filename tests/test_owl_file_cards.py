"""An owl's card for a file step says what the step does and names each file once."""

import io
from pathlib import Path

import pytest
from rich.console import Console

from alysis_code.acp.owl_decisions import approval_card
from alysis_code.agent.errors import ApprovalDeclinedError
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.config import AppConfig
from alysis_code.ide.approval_binding import approval_file_paths
from tests.test_plugin_hub import _store, _Surface


def _asked(root: Path, tool: str, arguments: dict) -> dict:
    """The card of the approval the real tool asks for, which the person then declines."""
    surface = _Surface(allow=False)
    surface.owl_decision_policy = True
    tools = build_tools(
        root=root,
        console=Console(file=io.StringIO()),
        surface=surface,
        store=_store(root),
        mode="review",
        yes=False,
        cfg=AppConfig(model="test-model"),
    )
    with pytest.raises(ApprovalDeclinedError):
        tools[tool].run(arguments)
    [request] = surface.requests
    payload = {
        "approval_kind": request.kind,
        "preview": request.preview,
        # As the bridge hands them on: the full path of each.
        "files": approval_file_paths(request.files, project_root=root),
        "metadata": dict(request.metadata or {}),
    }
    return approval_card(payload, {"rawInput": arguments}, workspace=root)


@pytest.mark.parametrize("name", ["trip-ideas.txt", "σημειώσεις ταξιδιού.txt", "旅行/计划.md"])
@pytest.mark.parametrize("spelled", ["{}", "./{}"])
def test_a_delete_says_so_and_names_its_file_once(tmp_path, name, spelled):
    (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text("x", encoding="utf-8")
    card = _asked(tmp_path, "fs_delete", {"path": spelled.format(name)})
    assert card["title"] == "Delete this file?" and card["action"] == "delete this file"
    assert card["details"] == [{"label": "File", "value": name}]
    assert (card["intent"], card["warning"]) == ("destructive", "irreversible")
    assert card["raw"]["operationId"] == "fileDelete"
    assert (tmp_path / name).exists()


def test_a_delete_of_several_files_lists_each_and_counts_the_rest(tmp_path):
    names = [f"σελίδα-{number}.txt" for number in range(23)]
    for name in names:
        (tmp_path / name).write_text("x", encoding="utf-8")
    card = _asked(tmp_path, "fs_delete", {"paths": names[:2]})
    assert card["title"] == "Delete these files?"
    assert card["details"] == [{"label": "Files", "value": "\n".join(names[:2])}]
    many = _asked(tmp_path, "fs_delete", {"paths": names})
    assert many["details"][0]["value"].splitlines() == [*names[:20], "+3"]
    assert names[-1] in many["raw"]["request"]


def test_a_sensitive_file_says_whether_it_is_deleted_or_opened(tmp_path):
    (tmp_path / ".env").write_text("A=1", encoding="utf-8")
    delete = _asked(tmp_path, "fs_delete", {"path": ".env"})
    assert delete["title"] == "Delete this file?" and delete["warning"] == "irreversible"
    read = _asked(tmp_path, "fs_read", {"path": ".env"})
    assert read["title"] == "Open this file?" and "warning" not in read
    assert read["details"] == delete["details"] == [{"label": "File", "value": ".env"}]


@pytest.mark.parametrize(
    ("tool", "arguments", "title", "details"),
    [
        ("fs_write", {"path": "ν.md", "content": "x"}, "Allow this file change?", {"File": "ν.md"}),
        (
            "fs_move",
            {"source_path": "a.txt", "destination_path": "b/a.txt"},
            "Move this file?",
            {"From": "a.txt", "To": "b/a.txt"},
        ),
        (
            "fs_copy",
            {"source_path": "a.txt", "destination_path": "c.txt"},
            "Copy this file?",
            {"From": "a.txt", "To": "c.txt"},
        ),
        ("fs_mkdir", {"path": "Φωτογραφίες"}, "Create this folder?", {"Folder": "Φωτογραφίες"}),
    ],
)
def test_every_file_step_says_what_it_does(tmp_path, tool, arguments, title, details):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    card = _asked(tmp_path, tool, arguments)
    assert card["title"] == title and card["intent"] == "warning"
    assert {item["label"]: item["value"] for item in card["details"]} == details


@pytest.mark.parametrize("place", ["/home/person/Taxes", "/Users/person/Φόροι", "/srv/税务"])
def test_a_file_outside_the_owls_folder_goes_by_its_full_path(tmp_path, place):
    [outside, inside] = approval_file_paths(
        [f"{place}/2026.csv", "2026.csv"], project_root=tmp_path
    )
    payload = {"approval_kind": "fs_copy", "files": [outside, inside]}
    card = approval_card(payload, {}, workspace=tmp_path)
    assert card["details"] == [
        {"label": "From", "value": outside},
        {"label": "To", "value": "2026.csv"},
    ]
    other = approval_card({**payload, "approval_kind": "publish"}, {}, workspace=tmp_path)
    assert other["title"] == f"Allow this change ({outside}, 2026.csv)?"


def test_a_file_name_still_hides_what_no_card_shows(tmp_path):
    token = "sk-" + "a1B2" * 9
    payload = {"approval_kind": "fs_write", "files": [str(tmp_path / f"{token}.txt")]}
    [detail] = approval_card(payload, {}, workspace=tmp_path)["details"]
    assert token not in detail["value"] and detail["value"]


@pytest.mark.parametrize("sign", ["\u202e", "\u2067", "\x1b"])
@pytest.mark.parametrize("folder", ["", "/srv/λογαριασμοί/"])
def test_a_file_name_cannot_be_made_to_read_as_another_one(tmp_path, folder, sign):
    [file] = approval_file_paths([f"{folder}invoice{sign}fdp.exe"], project_root=tmp_path)
    payload = {"approval_kind": "fs_write", "files": [file]}
    [detail] = approval_card(payload, {}, workspace=tmp_path)["details"]
    assert detail["value"] == f"{folder}invoice\ufffdfdp.exe"


@pytest.mark.parametrize(
    "payload, arguments",
    [
        (
            {
                "approval_kind": "fs_delete",
                "preview": "Replace invoice\u202efdp.exe",
                "files": ["invoice\u202efdp.exe"],
                "metadata": {"destructive": True, "owl_file_replace": True},
            },
            {},
        ),
        ({"metadata": {"mcp_server_title": "Drive"}}, {"path": "invoice\u202efdp.exe"}),
        ({"approval_kind": "publish"}, {"name": "invoice\u202efdp.exe"}),
    ],
    ids=["replaced file", "path for an app", "name"],
)
def test_nothing_a_card_says_turns_a_file_name_around(tmp_path, payload, arguments):
    card = approval_card(payload, {"rawInput": arguments}, workspace=tmp_path)
    said = [card["title"], *(detail["value"] for detail in card["details"])]
    assert "invoice\ufffdfdp.exe" in card["title"] and "\u202e" not in "".join(said)


def test_a_long_name_keeps_what_kind_of_file_it_is(tmp_path):
    payload = {"approval_kind": "publish", "files": ["Τιμολόγιο.pdf" + " " * 190 + ".exe"]}
    assert approval_card(payload, {}, workspace=tmp_path)["title"].endswith(" .exe)?")


def test_a_long_path_keeps_the_files_own_name(tmp_path):
    folder = "/srv/" + "a folder with a long name/" * 9
    files = [f"{folder}φόροι.pdf", f"{folder}税.pdf"]
    payload = {"approval_kind": "publish", "files": files}
    title = approval_card(payload, {}, workspace=tmp_path)["title"]
    assert "/φόροι.pdf, …" in title and title.endswith("/税.pdf)?")


def test_any_other_card_names_a_thing_once_and_keeps_different_ones_apart():
    def scope(files, **arguments):
        payload = {"approval_kind": "publish", "files": files}
        card = approval_card(payload, {"rawInput": arguments})
        [value] = [item["value"] for item in card["details"] if item["label"] == "Scope"]
        return card["title"], value

    assert scope(["site/index.html"], path="site/index.html") == (
        "Allow this change (site/index.html)?",
        "site/index.html",
    )
    assert scope(["a.txt"], path="./a.txt", name="Αθήνα", target="Αθήνα")[1] == "Αθήνα · a.txt"
    # Names that only look alike once shortened or lower-cased are different things.
    assert scope(["notes/Plan.md"], path="notes/plan.md")[1] == "notes/plan.md · notes/Plan.md"
    long = "x" * 200
    assert scope([long + "1", long + "2"])[1] == f"…{'x' * 178}1 · …{'x' * 178}2"


def test_replacing_a_file_is_still_called_that():
    card = approval_card(
        {
            "approval_kind": "fs_delete",
            "preview": "Replace budget.csv",
            "files": ["budget.csv"],
            "metadata": {"destructive": True, "owl_file_replace": True},
        },
        {},
    )
    assert card["title"] == "Replace budget.csv?" and card["warning"] == "irreversible"
