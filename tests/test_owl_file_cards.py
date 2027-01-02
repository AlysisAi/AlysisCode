"""An owl's card for a file step says what the step does and names each file once."""

import io
import json
import os
from pathlib import Path

import pytest
from rich.console import Console

from alysis_code.acp.owl_decisions import approval_card
from alysis_code.agent.action_approval import found_deletes, with_deletes
from alysis_code.agent.errors import ApprovalDeclinedError
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.approval_scope import approval_request_is_destructive
from alysis_code.config import AppConfig
from alysis_code.ide.approval_binding import approval_file_paths
from tests.test_plugin_hub import _store, _Surface
from tests.test_scoped_access import access as _access_fixture

access = _access_fixture

#: A folder outside every project, spelled as the system this runs on spells it.
_ELSEWHERE = str(Path(Path.cwd().anchor, "srv"))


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
        ("fs_write", {"path": "ν.md", "content": "x"}, "Create this file?", {"File": "ν.md"}),
        (
            "fs_write",
            {"path": "a.txt", "content": "y"},
            "Allow this file change?",
            {"File": "a.txt"},
        ),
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
@pytest.mark.parametrize(
    "folder", ["", os.path.join(_ELSEWHERE, "λογαριασμοί", "")], ids=["inside", "outside"]
)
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
    folder = os.path.join(_ELSEWHERE, *["a folder with a long name"] * 9, "")
    files = [f"{folder}φόροι.pdf", f"{folder}税.pdf"]
    payload = {"approval_kind": "publish", "files": files}
    title = approval_card(payload, {}, workspace=tmp_path)["title"]
    assert f"{os.sep}φόροι.pdf, …" in title and title.endswith(f"{os.sep}税.pdf)?")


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
            "files": ["/srv/app-data/task-workspaces/7f1c/budget.csv"],
            "metadata": {"destructive": True, "owl_file_replace": True},
        },
        {},
    )
    assert "app-data" not in json.dumps(card)
    assert card["title"] == "Replace budget.csv?" and card["warning"] == "irreversible"
    # The card said the same words three times: as its title, its action and its scope.
    assert card["details"] == []


def test_the_card_for_page_pictures_names_the_file_they_show():
    card = approval_card(
        {
            "approval_kind": "fs_write",
            "preview": "Create verification files for Πλάνο.docx: Task reviews/3f9a",
            "files": ["Task reviews/3f9a"],
            "metadata": {"purpose": "verification_files", "source_artifact": "Πλάνο.docx"},
        },
        {},
    )
    assert card["title"] == "Save pictures of this file's pages to look at them?"
    assert card["details"] == [{"label": "File", "value": "Πλάνο.docx"}]
    assert card["raw"]["operationId"] == "filePictures"


@pytest.mark.parametrize(
    ("new", "step", "operation"),
    [
        (False, "Allow this file change", "fileChangePictures"),
        (True, "Create this file", "fileCreatePictures"),
    ],
)
def test_one_card_for_a_file_and_its_page_pictures_names_the_file_and_both_steps(
    new, step, operation
):
    card = approval_card(
        {
            "approval_kind": "fs_write",
            "preview": "Create document: Πλάνο.docx",
            "files": ["Πλάνο.docx", "Task reviews/3f9a"],
            "metadata": {
                "purpose": "document_with_verification_files",
                "source_artifact": "Πλάνο.docx",
                **({"new_files": True} if new else {}),
            },
        },
        {},
    )
    assert card["title"] == f"{step}, and save pictures of its pages to look at them?"
    assert card["details"] == [{"label": "File", "value": "Πλάνο.docx"}]
    assert card["raw"]["operationId"] == operation


def _outside_card(access, tool: str, arguments: dict) -> dict:
    """The card of the question the engine really asks before a step in a folder outside."""
    manager, _, requests, _ = access
    # As in a chat, where an approved read holds until the next message.
    manager.events_since = lambda _: ([], 0)
    manager.external_file_root(tool, arguments)
    [request] = requests
    return approval_card(
        {
            "approval_kind": request.kind,
            "reason": request.reason,
            "preview": request.preview,
            "files": approval_file_paths(request.files, project_root=manager.root),
            "metadata": dict(request.metadata),
        },
        {"rawInput": arguments},
        workspace=manager.root,
    )


@pytest.mark.parametrize("name", ["report.csv", "Κόστη Οκτωβρίου.csv", "费用.csv"])
@pytest.mark.parametrize("tool", ["fs_read", "asset_view", "artifact_check"])
def test_a_read_outside_the_owls_folder_is_never_called_a_change(access, tool, name):
    extra = access[1]
    (extra / name).write_text("x", encoding="utf-8")
    card = _outside_card(access, tool, {"path": str(extra / name)})
    assert card["title"] == "Read this file outside the owl's folder?"
    assert card["raw"]["operationId"] == "fileReadOutside" and "warning" not in card
    assert card["details"] == [
        {"label": "File", "value": name},
        {"label": "Folder", "value": str(extra)},
        {
            "label": "Also allows",
            "value": "reading any file in this folder and the folders in it until your next message",
        },
    ]
    assert str(extra / name) in json.loads(card["raw"]["request"])["files"]


@pytest.mark.parametrize("tool", ["fs_list", "search_rg", "symbol_search"])
def test_a_look_through_a_folder_outside_says_so(access, tool):
    extra = access[1]
    card = _outside_card(access, tool, {"root_path": str(extra), "query": "τιμή"})
    assert card["title"] == "Look through this folder outside the owl's folder?"
    assert card["raw"]["operationId"] == "folderReadOutside"
    assert [row["label"] for row in card["details"]] == ["Folder", "Also allows"]
    assert json.loads(card["raw"]["request"])["files"] == [str(extra)]


@pytest.mark.parametrize(
    ("tool", "arguments", "title", "rows"),
    [
        ("fs_write", {"path": "νέο.md", "content": "x"}, "Change this file", {"File": "νέο.md"}),
        ("fs_edit", {"path": "data.txt"}, "Change this file", {"File": "data.txt"}),
        ("fs_delete", {"path": "data.txt"}, "Delete this file", {"File": "data.txt"}),
        (
            "fs_delete",
            {"paths": ["data.txt", "β.txt"]},
            "Delete these files",
            {"Files": "data.txt\nβ.txt"},
        ),
        ("fs_mkdir", {"path": "新"}, "Create this folder", {"Folder": "新"}),
    ],
)
def test_a_step_that_gets_more_than_reading_outside_still_says_so(
    access, tool, arguments, title, rows
):
    extra = access[1]
    for name in ("data.txt", "β.txt"):
        (extra / name).write_text("x", encoding="utf-8")
    arguments = {
        key: str(extra / value)
        if key == "path"
        else [str(extra / item) for item in value]
        if key == "paths"
        else value
        for key, value in arguments.items()
    }
    card = _outside_card(access, tool, arguments)
    assert card["title"] == f"{title} outside the owl's folder?"
    shown = {row["label"]: row["value"] for row in card["details"]}
    assert rows.items() <= shown.items() and "Also allows" not in shown
    assert shown["In" if tool == "fs_mkdir" else "Folder"] == str(extra)


def test_a_copy_outside_says_from_where_and_to_where(access):
    extra = access[1]
    (extra / "a.txt").write_text("x", encoding="utf-8")
    arguments = {"source_path": str(extra / "a.txt"), "destination_path": str(extra / "β.txt")}
    card = _outside_card(access, "fs_copy", arguments)
    assert card["title"] == "Copy this file outside the owl's folder?"
    assert {row["label"]: row["value"] for row in card["details"]} == {
        "From": str(extra / "a.txt"),
        "To": str(extra / "β.txt"),
    }


def test_a_read_that_gets_more_than_reading_is_not_called_one():
    payload = {
        "approval_kind": "sandbox_access",
        "files": ["/srv/data/a.csv", "/srv/data"],
        "metadata": {"tool": "fs_read", "access": "write"},
    }
    assert approval_card(payload, {})["title"] == "Allow this change (/srv/data/a.csv, /srv/data)?"
    payload["metadata"]["access"] = "read"
    assert approval_card(payload, {})["title"].startswith("Read this file")


def test_a_windows_folder_outside_is_named_whole_and_once():
    folder = "C:\\Users\\Μαρία\\Documents\\Λογαριασμοί"
    card = approval_card(
        {
            "approval_kind": "sandbox_access",
            "files": [folder + "\\Ιούνιος.xlsx", folder],
            "reason": "",
            "metadata": {"tool": "fs_read", "access": "read"},
        },
        {},
    )
    assert [row["value"] for row in card["details"][:2]] == [
        "Ιούνιος.xlsx",
        folder,
    ]
    assert folder in json.loads(card["raw"]["request"])["files"]


def test_a_read_that_holds_for_one_step_does_not_promise_more(access):
    manager, extra, requests, _ = access
    manager.external_file_root("fs_read", {"path": str(extra / "α.txt")})
    [request] = requests
    card = approval_card(
        {
            "approval_kind": request.kind,
            "reason": request.reason,
            "files": request.files,
            "metadata": dict(request.metadata),
        },
        {},
    )
    assert [row["label"] for row in card["details"]] == ["File", "Folder"]


def test_files_of_one_name_are_told_apart_by_their_folder(access):
    extra = access[1]
    (extra / "παλιά").mkdir()
    names = ["x.txt", os.path.join("παλιά", "x.txt")]
    for name in names:
        (extra / name).write_text("x", encoding="utf-8")
    card = _outside_card(access, "fs_delete", {"paths": [str(extra / name) for name in names]})
    assert card["details"] == [
        {"label": "Files", "value": "\n".join(names)},
        {"label": "Folder", "value": str(extra)},
    ]


def _command_payload(access, command: str) -> dict:
    """The question the engine asks when a command wants to read outside, as a host gets it."""
    manager, extra, requests, _ = access
    manager.prepare({"read_folders": [str(extra)]}, command=command, tool="shell_run")
    [request] = requests
    found = found_deletes(request, root=manager.root, dialect=lambda _: "posix")
    if found is not None:
        request = with_deletes(request, found)
    return {
        "approval_kind": request.kind,
        "command": request.command,
        "reason": request.reason,
        "files": approval_file_paths(request.files, project_root=manager.root),
        "destructive": approval_request_is_destructive(request),
        "metadata": dict(request.metadata),
    }


def test_a_command_that_only_reads_outside_is_not_called_a_change(access):
    payload = _command_payload(access, "wc -l δαπάνες.csv")
    card = approval_card(payload, {}, workspace=access[0].root)
    assert card["title"] == "Run this command and let it read outside the owl's folder?"
    assert card["action"].startswith("run this command")
    assert card["raw"]["operationId"] == "commandReadOutside" and "warning" not in card
    assert {row["label"]: row["value"] for row in card["details"]} == {
        "Command": "wc -l δαπάνες.csv",
        "Folder": str(access[1]),
        "May read there": "For this step only",
    }
    # One that may change files there, or reach the internet, still asks for a change.
    for more in ("write", "network", "control"):
        payload["metadata"]["access"] = more
        assert approval_card(payload, {})["title"].startswith("Allow this change")


@pytest.mark.skipif(os.name == "nt", reason="the command is written for a POSIX shell")
def test_a_command_that_also_deletes_says_what_and_warns(access):
    manager, extra, *_ = access
    for name in ("γ.txt", "a;b.txt"):
        (manager.root / name).write_text("x", encoding="utf-8")
    command = f"rm γ.txt 'a;b.txt' && cat {extra}/x"
    card = approval_card(_command_payload(access, command), {}, workspace=manager.root)
    rows = {row["label"]: row["value"] for row in card["details"]}
    assert rows["What it deletes"].startswith("Deletes 2 files for good: γ.txt, a;b.txt")
    assert rows["May read there"] == "For this step only" and rows["Command"] == command
    assert (card["intent"], card["warning"]) == ("destructive", "irreversible")


def _patch(*names: tuple[str, bool]) -> str:
    return "".join(
        f"diff --git a/{name} b/{name}\n"
        + ("new file mode 100644\n--- /dev/null\n" if new else f"--- a/{name}\n")
        + f"+++ b/{name}\n"
        + ("@@ -0,0 +1 @@\n+κείμενο\n" if new else "@@ -1 +1 @@\n-x\n+κείμενο\n")
        for name, new in names
    )


@pytest.mark.parametrize(
    ("names", "title", "operation"),
    [
        ([("νέο.txt", True)], "Create this file?", "fileCreate"),
        ([("νέο.txt", True), ("新.txt", True)], "Create these files?", "filesCreate"),
        ([("νέο.txt", True), ("a.txt", False)], "Allow these file changes?", "filesChange"),
    ],
)
def test_only_a_step_whose_files_are_all_new_says_create(tmp_path, names, title, operation):
    (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")
    card = _asked(tmp_path, "git_apply_patch", {"patch": _patch(*names)})
    assert (card["title"], card["raw"]["operationId"]) == (title, operation)
