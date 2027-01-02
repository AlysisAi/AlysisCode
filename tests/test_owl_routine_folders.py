"""A routine's run reads the files of its owl's own chats without a card, and nothing else."""

import json
import sys
from contextlib import closing
from functools import partial
from types import SimpleNamespace

import pytest
from openpyxl import Workbook

from alysis_code.acp.owl_routine_folders import RoutineFolders, routine_folders
from alysis_code.agent.action_approval import decide_action_approval
from alysis_code.agent.errors import ApprovalDeclinedError
from alysis_code.agent.scoped_access import SandboxAccessApproval, ScopedAccess, asks_for_folders
from alysis_code.config import ConfigError
from alysis_code.host_file_policy import HostFilePolicy
from alysis_code.llm.types import LLMResponse
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.surface import ApprovalDecision
from alysis_code.surface.types import StandingApproval
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open
from tests.test_scoped_access import _bridge_session

workspace = _workspace_fixture


@pytest.fixture(params=["review", "auto"])
def run(request, tmp_path, monkeypatch):
    """A routine's run in its own folder, with every card it shows, answered with Deny."""
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "private-config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "private-data"))
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="windows-mxc"),
    )
    data = (tmp_path / "task-workspaces").resolve()
    chats = {name: data / "νίκη" / name for name in ("run", "chat", "chat-2")}
    other = data / "paul" / "chat"
    for folder in (*chats.values(), other):
        folder.mkdir(parents=True)
        (folder / "απόθεμα.txt").write_text("12 κουτιά", encoding="utf-8")
    bridge, session = _bridge_session(chats["run"])
    cards = []
    session.agent_session.owl_routine_reads = RoutineFolders(
        (str(chats["run"]), str(chats["chat"])), str(chats["chat"])
    ).lets_read
    surface = SimpleNamespace(
        standing_approval=partial(bridge._standing_approval, session),
        request_approval=lambda asked: cards.append(asked) or ApprovalDecision(False),
    )
    access = ScopedAccess(
        root=chats["run"],
        settings=ShellSandboxSettings(backend="windows-mxc"),
        enabled=True,
        policy=HostFilePolicy((), ()),
        approve=lambda asked: decide_action_approval(
            asked, mode=request.param, root=chats["run"], surface=surface, can_ask_person=True
        ),
        record=lambda *event: None,
    )
    yield SimpleNamespace(
        access=access, chats=chats, other=other, cards=cards, session=session, bridge=bridge
    )
    bridge.close()


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("fs_read", {"path": "απόθεμα.txt"}),
        ("asset_view", {"path": "απόθεμα.txt"}),
        ("document_operation", {"source": "απόθεμα.txt"}),
        ("fs_list", {"root_path": ""}),
        ("search_rg", {"root_path": "", "pattern": "κουτιά"}),
    ],
)
def test_a_read_in_a_chat_of_its_own_shows_no_card(run, tool, arguments):
    chat = run.chats["chat"]
    places = {k: str(chat / v) if k != "pattern" else v for k, v in arguments.items()}
    assert run.access.external_file_root(tool, places).path == str(chat)
    assert not run.cards


def test_a_way_round_to_a_chat_of_its_own_is_that_chat(run):
    chat, named = run.chats["chat"], {"root_path": str(run.chats["chat-2"] / ".." / "chat")}
    args = run.access.without_parent_steps("fs_list", named)
    assert args == {"root_path": str(chat)}
    assert run.access.external_file_root("fs_list", args).path == str(chat)
    assert not run.cards


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("fs_write", {"path": "απόθεμα.txt", "content": "0"}),
        ("fs_write", {"path": "new.txt", "content": "0"}),
        ("fs_edit", {"path": "απόθεμα.txt", "edits": []}),
        ("fs_delete", {"path": "απόθεμα.txt"}),
        ("fs_mkdir", {"path": "new"}),
    ],
)
def test_a_change_there_still_asks(run, tool, arguments):
    chat = run.chats["chat"]
    # A read before it opens nothing for the change.
    run.access.external_file_root("fs_read", {"path": str(chat / "απόθεμα.txt")})
    with pytest.raises(ApprovalDeclinedError):
        run.access.external_file_root(tool, {**arguments, "path": str(chat / arguments["path"])})
    assert len(run.cards) == 1


def test_a_command_with_the_folder_still_asks(run):
    with pytest.raises(ApprovalDeclinedError):
        run.access.prepare(
            {"read_folders": [str(run.chats["chat"])], "reason": "read"},
            command="cat απόθεμα.txt",
            tool="shell_run",
        )
    assert len(run.cards) == 1


def test_every_other_folder_still_asks(run):
    chat = run.chats["chat"]
    for place in (
        run.chats["chat-2"],  # A chat the host didn't name, whose name starts the same.
        run.other,
        run.other.parent.parent,
        chat / ".." / "chat-2",
        chat / ".." / ".." / "paul" / "chat",
    ):
        with pytest.raises(ApprovalDeclinedError):
            run.access.external_file_root(
                "fs_list", run.access.without_parent_steps("fs_list", {"root_path": str(place)})
            )
    assert [card.files[0] for card in run.cards] == [
        str(run.chats["chat-2"]),
        str(run.other),
        str(run.other.parent.parent),
        str(run.chats["chat-2"]),
        str(run.other),
    ]
    assert not any(".." in str(card) for card in run.cards)


@pytest.mark.skipif(sys.platform == "win32", reason="Links need rights there")
def test_a_link_out_of_the_folder_opens_nothing(run):
    chat = run.chats["chat"]
    (chat / "file").symlink_to(run.other / "απόθεμα.txt")
    (chat / "folder").symlink_to(run.other)
    for tool, place in (
        ("fs_read", {"path": str(chat / "file")}),
        ("fs_read", {"path": str(chat / "folder" / "απόθεμα.txt")}),
        ("fs_list", {"root_path": str(chat / "folder")}),
    ):
        with pytest.raises((ApprovalDeclinedError, ConfigError)):
            run.access.external_file_root(tool, place)
    # The chat's folder itself was replaced by one after the run began.
    chat.rename(chat.parent / "moved")
    chat.symlink_to(run.other)
    lets = run.session.agent_session.owl_routine_reads
    for place in (chat, run.other):
        asked = SandboxAccessApproval(
            kind="sandbox_access",
            reason="",
            preview="",
            files=[str(place)],
            metadata={"access": "read", "tool": "fs_list"},
        )
        assert not lets(asked)


def test_a_file_that_may_hold_a_secret_still_asks(run):
    (run.chats["chat"] / ".env").write_text("KEY=1", encoding="utf-8")
    with pytest.raises(ApprovalDeclinedError):
        run.access.external_file_root("fs_read", {"path": str(run.chats["chat"] / ".env")})
    assert len(run.cards) == 1


def test_the_persons_own_rules_come_first(run):
    folders = RoutineFolders((str(run.chats["chat"]),))
    engine, read = run.session.agent_session, {"path": str(run.chats["chat"] / "απόθεμα.txt")}
    engine.owl_routine_reads = partial(folders.lets_read, asked_about=lambda _: True)
    with pytest.raises(ApprovalDeclinedError):
        run.access.external_file_root("fs_read", read)
    engine.owl_routine_reads = folders.lets_read
    run.bridge._permission_policy_store.grant("ask", tool_pattern="sandbox_access")
    with pytest.raises(ApprovalDeclinedError):
        run.access.external_file_root("fs_read", read)
    assert len(run.cards) == 2


def test_a_silent_read_does_not_answer_for_the_next_file(run):
    # As in a real session, where a folder that was allowed counts for the rest of the turn.
    run.access.events_since = lambda cursor: ([], cursor)
    run.access.validate_reuse = lambda request: None
    chat = run.chats["chat"]
    (chat / "sub").mkdir()
    for place in ("σύμβαση.txt", "sub/σύμβαση.txt"):
        (chat / place).write_text("Ιδιωτικό", encoding="utf-8")
    run.session.agent_session.owl_routine_reads = partial(
        RoutineFolders((str(chat),)).lets_read,
        asked_about=lambda asked: "σύμβαση" in asked.command,
    )
    for _ in range(2):
        run.access.external_file_root("fs_read", {"path": str(chat / "απόθεμα.txt")})
        for place in ("σύμβαση.txt", "sub/σύμβαση.txt"):
            with pytest.raises(ApprovalDeclinedError):
                run.access.external_file_root("fs_read", {"path": str(chat / place)})
    assert len(run.cards) == 4


def test_a_slip_in_a_chats_name_is_told_and_not_asked_about(run):
    chat = run.chats["chat"]
    for place in (chat.parent / "caht" / "απόθεμα.txt", chat.parent.parent / "νίκι" / "chat" / "x"):
        with pytest.raises(ConfigError, match="no chat has that folder") as told:
            run.access.external_file_root("fs_read", {"path": str(place)})
        assert str(chat) in str(told.value)
    assert not run.cards
    # Something missing in a chat that is there, or anywhere else, is asked about as before.
    for place in (run.chats["chat-2"] / "x.txt", chat.parents[2] / "caht" / "x.txt"):
        with pytest.raises(ApprovalDeclinedError):
            run.access.external_file_root("fs_read", {"path": str(place)})
    # So is a change.
    with pytest.raises(ApprovalDeclinedError):
        run.access.external_file_root(
            "fs_write", {"path": str(chat.parent / "caht" / "x.txt"), "content": "0"}
        )
    assert len(run.cards) == 3


@pytest.mark.parametrize(
    "value",
    [[], {}, {"read": "x"}, {"read": ["chat"]}, {"read": [], "madeIn": "/chat"}, {"read": [1]}],
)
def test_another_shape_is_refused(value):
    with pytest.raises(ValueError):
        routine_folders(value)


def _prompts(workspace, monkeypatch, *turns):
    """What each turn's model read, and whether its reads in the chat's folder needed no card."""
    seen, chat = [], workspace.parent / "chat"
    chat.mkdir()
    asked = SandboxAccessApproval(
        kind="sandbox_access",
        reason="",
        preview=json.dumps({"tool": "fs_list"}),
        files=[str(chat.resolve())],
        metadata={"access": "read", "tool": "fs_list"},
    )

    with closing(_Engine(workspace, monkeypatch, _Model("x"))) as host:
        sid, _ = _open(host)

        class Model(_Model):
            def chat(self, *, messages, **kwargs):
                engine = host.agent._owl_activity.engine_sessions[sid]
                reads = engine.owl_routine_reads
                folder = json.dumps(str(chat.resolve()), ensure_ascii=False)[1:-1]
                told = folder in json.dumps(messages, ensure_ascii=False)
                seen.append((told, bool(reads and reads(asked))))
                return LLMResponse("Έτοιμο.", [], {})

        monkeypatch.setattr(_Model, "chat", Model.chat)
        for number, says in enumerate(turns):
            prompt = _owl_prompt(sid, f"turn-{number}", "Έλεγξε το απόθεμα.")
            folder = str(chat.resolve())
            prompt["_meta"]["alysis"].update(
                {"owlRoutineFolders": {"read": [folder], "madeIn": folder}, **says}
            )
            host.call("session/prompt", prompt)
            assert _owl_events(host, sid)[-1]["type"] == "turn.done"
    return seen


def test_only_a_routines_own_run_gets_them(workspace, monkeypatch):
    routine, event = {"owlRoutine": True}, {"owlRoutine": True, "owlRoutineEvent": True}
    seen = _prompts(workspace, monkeypatch, {}, event, routine)
    assert seen[0] == (False, False) and seen[1] == (False, False)
    assert seen[-1] == (True, True)


def test_they_end_with_the_run(workspace, monkeypatch):
    seen = _prompts(workspace, monkeypatch, {"owlRoutine": True}, {})
    assert seen[0] == (True, True) and seen[-1][1] is False


def _used(workspace, monkeypatch, use, *, folders=("chat",), level=None, chats=("chat", "chat-2")):
    """What ``use`` returns, called with the tools of a run in the middle of its turn."""
    out, home = {}, workspace.parent.resolve()
    for name in chats:
        (home / name).mkdir()
        (home / name / "απόθεμα.txt").write_text("12 κουτιά", encoding="utf-8")
    with closing(_Engine(workspace, monkeypatch, _Model("x"))) as host:
        sid, _ = _open(host)

        class Model(_Model):
            def chat(self, *, messages, **kwargs):
                if not out:
                    tools = host.agent._owl_activity.engine_sessions[sid].tools
                    out["used"] = use(home, lambda name, **args: _outcome(tools[name], args))
                    out["told"] = json.dumps(messages, ensure_ascii=False)
                return LLMResponse("Έτοιμο.", [], {})

        monkeypatch.setattr(_Model, "chat", Model.chat)
        prompt = _owl_prompt(sid, "turn-1", "Έλεγξε το απόθεμα.")
        read = [str(home / name) for name in folders]
        prompt["_meta"]["alysis"].update(
            {
                "owlRoutine": True,
                **({"owlRoutineFolders": {"read": read, "madeIn": read[0]}} if read else {}),
                **({"approvalLevel": level} if level else {}),
            }
        )
        host.call("session/prompt", prompt)
        events = _owl_events(host, sid)
        assert events[-1]["type"] == "turn.done"
        assert not [event for event in events if event["type"] == "approval.requested"]
    return out


def _outcome(tool, args):
    try:
        return json.dumps(tool.run(args), ensure_ascii=False)
    except Exception as error:  # noqa: BLE001 - which kind it is differs by tool
        return f"refused: {error}"


on_linux = pytest.mark.skipif(asks_for_folders(), reason="A step can be given a folder there")


@on_linux
@pytest.mark.parametrize("level", [None, "full"])
def test_a_run_reads_its_owls_chats_where_no_folder_can_be_asked_for(workspace, monkeypatch, level):
    def use(home, call):
        chat = home / "chat"
        read = call("fs_read", path=str(chat / "απόθεμα.txt"))
        way_round = call("fs_read", path=str(chat / ".." / "chat" / "απόθεμα.txt"))
        listed = call("fs_list", root_path=str(chat))
        found = call("search_rg", root_path=str(chat), pattern="κουτιά")
        return read, way_round, listed, found

    out = _used(workspace, monkeypatch, use, level=level)
    read, way_round, listed, found = out["used"]
    assert "12 κουτιά" in read and "12 κουτιά" in way_round
    assert "απόθεμα.txt" in listed and "απόθεμα.txt" in found
    assert "Nothing there can be changed from this run" in out["told"]


@on_linux
@pytest.mark.parametrize("level", [None, "full"])
def test_nothing_else_opens_there(workspace, monkeypatch, level):
    def use(home, call):
        chat, other = home / "chat", home / "chat-2"
        (chat / ".env").write_text("KEY=geheim-1", encoding="utf-8")
        (chat / "file").symlink_to(other / "απόθεμα.txt")
        (chat / "folder").symlink_to(other)
        here = str(chat / "απόθεμα.txt")
        closed = [
            call("fs_read", path=str(other / "απόθεμα.txt")),
            call("fs_read", path=str(chat / ".." / "chat-2" / "απόθεμα.txt")),
            call("fs_list", root_path=str(other)),
            call("fs_list", root_path=str(home)),
            call("fs_read", path=str(chat / "file")),
            call("fs_read", path=str(chat / "folder" / "απόθεμα.txt")),
            call("fs_list", root_path=str(chat / "folder")),
            call("fs_read", path=str(chat / ".env")),
            call("fs_write", path=here, content="0"),
            call("fs_write", path=str(chat / "νέο.txt"), content="0"),
            call("fs_edit", path=here, old_text="12", new_text="0"),
            call("fs_delete", path=here),
            call("fs_mkdir", path=str(chat / "νέος")),
            call("fs_move", source_path=here, destination_path="απόθεμα.txt"),
        ]
        searched = call("search_rg", root_path=str(chat), pattern="κουτιά|geheim")
        assert (chat / "απόθεμα.txt").read_text(encoding="utf-8") == "12 κουτιά"
        assert sorted(p.name for p in chat.iterdir()) == [".env", "file", "folder", "απόθεμα.txt"]
        return closed, searched

    closed, searched = _used(workspace, monkeypatch, use, level=level)["used"]
    assert [says for says in closed if not says.startswith("refused: ")] == []
    assert "geheim-1" not in searched and "chat-2" not in searched


@on_linux
@pytest.mark.parametrize("level", [None, "full"])
def test_a_search_there_leaves_out_what_may_hold_a_secret(workspace, monkeypatch, level):
    def use(home, call):
        chat = home / "chat"
        for name in ("id_rsa", "server.pem", "credentials.json", ".env", "secrets.py"):
            (chat / name).write_text("def geheim(): pass\n", encoding="utf-8")
        (chat / "open.py").write_text("def geheim(): pass\n", encoding="utf-8")
        where = {"root_path": str(chat)}
        return [
            call("search_rg", **where, pattern="geheim"),
            call("search_rg", **where, pattern="geheim", include_hidden=True),
            call("search_rg", **where, pattern="geheim", globs=["*", ".env"]),
            call("symbol_search", **where, query="geheim"),
        ]

    for found in _used(workspace, monkeypatch, use, level=level)["used"]:
        assert {match["path"] for match in json.loads(found)["matches"]} == {"open.py"}
        assert "geheim" not in json.dumps(json.loads(found)["secret_files_left_out"])
        assert "secrets.py" in json.loads(found)["secret_files_left_out"]["files"]


@on_linux
def test_a_table_there_is_read_and_a_file_with_a_second_place_is_not(workspace, monkeypatch):
    def use(home, call):
        book = Workbook()
        book.active["A1"] = "12 κουτιά"
        book.save(home / "chat" / "βιβλίο.xlsx")
        table = call("document_operation", action="read", source=str(home / "chat" / "βιβλίο.xlsx"))
        for output in (home / "chat" / "νέο.xlsx", home / "chat" / "βιβλίο.xlsx"):
            saved = call(
                "document_operation",
                action="recalculate",
                source=str(home / "chat" / "βιβλίο.xlsx"),
                output=str(output),
            )
            assert saved.startswith("refused: Nothing was written")
        (home / "chat-2" / "ξένο.txt").write_text("ξένο", encoding="utf-8")
        (home / "chat" / "δικό.txt").hardlink_to(home / "chat-2" / "ξένο.txt")
        return table, call("fs_read", path=str(home / "chat" / "δικό.txt"))

    table, linked = _used(workspace, monkeypatch, use)["used"]
    assert "12 κουτιά" in table
    assert linked.startswith("refused: ")


@pytest.mark.parametrize("settled", [True, False])
def test_only_the_routines_own_answer_opens_a_folder(tmp_path, settled):
    """A permission rule or an earlier "always" allows too, but never settles: it opens nothing."""
    root, chat = tmp_path / "run", tmp_path / "chat"
    root.mkdir()
    chat.mkdir()
    (chat / "απόθεμα.txt").write_text("12 κουτιά", encoding="utf-8")
    access = ScopedAccess(
        root=root,
        settings=ShellSandboxSettings(backend="off"),
        approve=lambda _request: pytest.fail("nobody may be asked"),
        enabled=False,
        policy=HostFilePolicy((), ()),
        record=lambda *_event: None,
        reads_freely=lambda _request: StandingApproval("allow", settled=settled),
    )
    folder = access.free_read_folder("fs_read", {"path": str(chat / "απόθεμα.txt")})
    assert (folder is not None) is settled
    assert access.free_read_folder("fs_write", {"path": str(chat / "απόθεμα.txt")}) is None


@on_linux
def test_a_run_without_folders_reads_none(workspace, monkeypatch):
    out = _used(
        workspace,
        monkeypatch,
        lambda home, call: call("fs_read", path=str(home / "chat" / "απόθεμα.txt")),
        folders=(),
    )
    assert out["used"].startswith("refused: ")


@on_linux
def test_a_slip_in_a_chats_name_is_told_there_too(workspace, monkeypatch):
    out = _used(
        workspace,
        monkeypatch,
        lambda home, call: call("fs_read", path=str(home / "caht" / "απόθεμα.txt")),
    )
    assert "no chat has that folder" in out["used"]
