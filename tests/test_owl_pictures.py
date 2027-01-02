"""An owl asked for a picture: it makes one with the account's own image service, the person sees it
in the chat, and when it can't be made the owl's own words say why.

Real ACP, session, file and image tools. Only the model and the image service are simulated.
"""

from __future__ import annotations

import base64
import io
import json
import threading
import time
from contextlib import closing
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image
from rich.console import Console

from alysis_code import account_images
from alysis_code.acp.owl_files import OwlFileTools
from alysis_code.agent import tools_assembly
from alysis_code.agent.approval_rules import RULE_CHECK_PROMPT
from alysis_code.agent.errors import AgentRuntimeError, ApprovalDeclinedError
from alysis_code.agent.owl_pictures import fit_owl_pictures
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent.tool_discovery import install_tool_discovery, model_visible
from alysis_code.bots.reply_style import REPLY_LANGUAGE
from alysis_code.config import AppConfig
from alysis_code.llm.types import LLMResponse
from alysis_code.person_request import tool_goes_before, tool_stands_in_for
from alysis_code.surface import StandingApproval
from alysis_code.tools.image_generation import ImageGenerationError, read_source_image
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_session_load import _Engine
from tests.test_acp_session_load import workspace as workspace
from tests.test_owl_email_receipts import GRANT, _mail_tool, _receipts, _turn_end
from tests.test_owl_file_receipts import ANSWER, _ask, _open, _Owl, _shown
from tests.test_plugin_hub import _store, _Surface

SUMMARY = "Λογότυπο με μια μικρή κουκουβάγια."
HONEST = "Δεν έγινε η εικόνα: η υπηρεσία εικόνων δεν απάντησε. Θες να ξαναδοκιμάσω;"
CLAIM = "Έτοιμη η εικόνα σου!"


def _picture(size=(48, 32)) -> bytes:
    drawn = io.BytesIO()
    Image.new("RGB", size, "teal").save(drawn, "PNG")
    return drawn.getvalue()


class _Service(ThreadingHTTPServer):
    """The account's image service: what the account may make, and the pictures it is asked for."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.available = True
        self.refusal: tuple[int, dict] | None = None
        self.asked: list[dict] = []
        self.paths: list[str] = []
        self.keys: list[str] = []
        #: Set: the service answers right away.
        self.answers = threading.Event()
        self.answers.set()


def _asked(content_type: str, body: bytes) -> dict:
    """The fields of a request, with a picture that came with it as ``image``."""
    if not content_type.startswith("multipart/form-data"):
        return json.loads(body)
    form = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + body
    )
    return {
        part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
        if part.get_filename()
        else part.get_payload(decode=True).decode()
        for part in form.iter_parts()
    }


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        pass

    def _reply(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._reply(
            200,
            {
                "available": self.server.available,
                "models": {"generate": "pictures-one", "edit": "pictures-two"},
                "qualities": ["low", "medium"],
                "max_images_per_call": 1,
                "timeout_s": 300,
            },
        )

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.asked.append(_asked(self.headers["Content-Type"], body))
        self.server.paths.append(self.path)
        self.server.keys.append(self.headers["Authorization"])
        self.server.answers.wait()
        if self.server.refusal is not None:
            self._reply(*self.server.refusal)
            return
        self._reply(200, {"data": [{"b64_json": base64.b64encode(_picture()).decode()}]})


class _PictureOwl(_Owl):
    def __init__(self) -> None:
        super().__init__()
        self.offered: list[dict] = []
        self.read: list[str] = []
        self.rounds = 0
        self.covered = ""
        self.held: list[dict] = []

    def chat(self, *, messages, tools=None, **kwargs):
        if messages[0]["content"] == RULE_CHECK_PROMPT:
            self.held.append(json.loads(messages[1]["content"]))
            return LLMResponse(json.dumps({"1": self.covered}), [], {})
        if tools:
            self.offered = tools
            self.rounds += 1
        self.read = [str(m.get("content")) for m in messages if m.get("role") == "tool"]
        return super().chat(messages=messages, tools=tools, **kwargs)

    def tool(self, name: str) -> dict | None:
        return next((t["function"] for t in self.offered if t["function"]["name"] == name), None)


@pytest.fixture
def service(monkeypatch):
    server = _Service()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"http://127.0.0.1:{server.server_port}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1")
    monkeypatch.setattr(account_images, "saved_account_key", lambda: "slk_fixture")
    account_images.forget_account_answers()
    yield server
    server.answers.set()
    server.shutdown()
    server.server_close()
    account_images.forget_account_answers()


@pytest.fixture
def owl(workspace, monkeypatch):
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    return _PictureOwl()


def _make(path="λογότυπο.png", **more):
    return (
        "image_generate",
        {"prompt": "μια κουκουβάγια", "output_path": path, "summary": SUMMARY, **more},
    )


def _run(workspace, monkeypatch, owl, *steps, reply=ANSWER, first=(), level=None, rules=None):
    """One turn: the owl takes ``steps``, drafts each answer of ``first`` and then ``reply``."""
    owl.steps, owl.answers, owl.reply = list(steps), list(first), reply
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        if level is not None:
            engine.call("session/set_mode", {"sessionId": sid, "modeId": level})
        if rules is not None:
            sent = engine.request

            def with_rules(method, params):
                if method == "session/prompt":
                    params["_meta"]["alysis"]["permissionRules"] = {"rules": rules}
                return sent(method, params)

            engine.request = with_rules
        events = _ask(engine, sid, "picture")
        owl.asked_first = [
            message
            for message in list(engine.out.messages)
            if message.get("method") == "session/request_permission"
        ]
        return events


def _cards(events) -> list[dict]:
    return [event for event in events if event["type"] == "artifact.created"]


def test_the_person_sees_a_picture_as_soon_as_the_owl_made_it(workspace, monkeypatch, owl, service):
    events = _run(workspace, monkeypatch, owl, _make())
    [card] = _cards(events)
    assert (card["kind"], card["name"], card["summary"]) == ("image", "λογότυπο.png", SUMMARY)
    assert events[-1]["type"] == "turn.done", events[-1]
    assert events[-1]["proof"] == [{"kind": "file", "ref": card["artifactId"]}]
    assert _shown(events)
    assert [asked["prompt"] for asked in service.asked] == ["μια κουκουβάγια"]
    assert "summary" not in service.asked[0]
    assert (workspace / "λογότυπο.png").is_file()
    # The owl knows that its person has it, and not to make it again: told only that it
    # succeeded, an owl made the same picture again in other words, and its person paid twice.
    assert '"shown_in_chat":["λογότυπο.png"]' in owl.read[-1]
    assert "The picture is made. Go on with the task; don't make it again" in owl.read[-1]
    assert owl.checked == []
    # The picture, then the answer: the picture is the turn's result, so no reminder that
    # nothing changed sends the owl looking for one.
    assert owl.rounds == 2


def test_the_owls_own_picture_tool_goes_with_its_first_request(
    workspace, monkeypatch, owl, service
):
    _run(workspace, monkeypatch, owl)
    tool = owl.tool("image_generate")
    assert tool is not None
    assert {"prompt", "output_path", "summary"} <= set(tool["parameters"]["required"])


def test_the_line_under_a_picture_follows_the_latest_message(workspace, monkeypatch, owl, service):
    # "Make it blue." after a request in Greek: a line written just before the answer in the
    # chat's earlier language takes the answer with it.
    _run(workspace, monkeypatch, owl, _make())
    tool = owl.tool("image_generate")
    said = tool["parameters"]["properties"]["summary"]["description"]
    assert REPLY_LANGUAGE in said and "person's language" not in json.dumps(tool)


def test_an_account_without_pictures_offers_no_picture_tool(workspace, monkeypatch, owl, service):
    service.available = False
    _run(workspace, monkeypatch, owl)
    assert owl.offered and owl.tool("image_generate") is None


def test_handing_the_same_picture_over_again_makes_no_second_card(
    workspace, monkeypatch, owl, service
):
    again = {"name": "λογότυπο.png", "summary": SUMMARY, "imageFrom": "λογότυπο.png"}
    events = _run(workspace, monkeypatch, owl, _make(), ("make_owl_file", again))
    assert [card["name"] for card in _cards(events)] == ["λογότυπο.png"]
    assert events[-1]["type"] == "turn.done", events[-1]


def test_another_format_of_a_picture_is_a_card_of_its_own(workspace, monkeypatch, owl, service):
    other = {"name": "λογότυπο.jpg", "summary": SUMMARY, "imageFrom": "λογότυπο.png"}
    events = _run(workspace, monkeypatch, owl, _make(), ("make_owl_file", other))
    assert [card["name"] for card in _cards(events)] == ["λογότυπο.png", "λογότυπο.jpg"]
    assert events[-1]["type"] == "turn.done", events[-1]


@pytest.mark.parametrize("change", ["κάν' το μπλε", "make it blue", "把它变成蓝色"])
def test_an_owl_changes_a_picture_it_made(workspace, monkeypatch, owl, service, change):
    blue = _make("μπλε.png", prompt=change, source_path="λογότυπο.png")
    events = _run(workspace, monkeypatch, owl, _make(), blue)
    # Both are in the chat: the first one stays as it was.
    assert [card["name"] for card in _cards(events)] == ["λογότυπο.png", "μπλε.png"]
    assert events[-1]["type"] == "turn.done", events[-1]
    made, changed = service.asked
    assert (made["model"], changed["model"]) == ("pictures-one", "pictures-two")
    assert (changed["prompt"], changed["image"]) == (
        change,
        (workspace / "λογότυπο.png").read_bytes(),
    )
    assert [path.rsplit("/", 1)[-1] for path in service.paths] == ["generations", "edits"]
    assert "source_path" not in changed and "summary" not in changed


def test_an_owl_changes_a_picture_its_person_sent(workspace, monkeypatch, owl, service):
    # Where the Engine saves a picture that came with a message (acp/agent.py).
    sent = workspace / ".alysis_images" / "prompt_1.png"
    sent.parent.mkdir()
    sent.write_bytes(_picture((20, 30)))
    step = _make("χωρίς φόντο.png", source_path=".alysis_images/prompt_1.png")
    events = _run(workspace, monkeypatch, owl, step)
    assert [card["name"] for card in _cards(events)] == ["χωρίς φόντο.png"]
    assert [asked["image"] for asked in service.asked] == [sent.read_bytes()]
    assert sent.read_bytes() == _picture((20, 30))


def test_stop_ends_the_turn_while_the_picture_is_still_drawn(workspace, monkeypatch, owl, service):
    service.answers.clear()
    owl.steps = [_make()]
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        turn = engine.request("session/prompt", _owl_prompt(sid, "stopped", "Φτιάξε λογότυπο."))
        while not service.asked:
            time.sleep(0.02)
        stop = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}}
        engine._to_agent.write(json.dumps(stop) + "\n")
        engine._to_agent.flush()
        # The service has not answered yet.
        assert engine.answer(turn)["result"]["stopReason"] == "cancelled"
        service.answers.set()
        # The owl goes on with the next request, and the picture nobody waited for is no file.
        events = _ask(engine, sid, "next")
    assert _shown(events), events[-1]
    assert not list(workspace.rglob("*.png"))


def test_an_owl_that_asks_first_asks_nothing_before_a_picture(workspace, monkeypatch, owl, service):
    blue = _make("μπλε.png", prompt="把它变成蓝色", source_path="λογότυπο.png")
    events = _run(workspace, monkeypatch, owl, _make(), blue, level="default")
    assert owl.asked_first == []
    assert not [event for event in events if event["type"] == "approval.requested"]
    assert [card["name"] for card in _cards(events)] == ["λογότυπο.png", "μπλε.png"]
    assert events[-1]["type"] == "turn.done", events[-1]


def test_an_owl_that_asks_first_still_asks_before_another_file(
    workspace, monkeypatch, owl, service
):
    note = ("fs_write", {"path": "σημείωση.md", "content": "x"})
    _run(workspace, monkeypatch, owl, _make(), note, level="default")
    [asked] = owl.asked_first
    assert "σημείωση.md" in json.dumps(asked["params"], ensure_ascii=False)


def test_an_owl_that_only_reads_makes_no_picture(workspace, monkeypatch, owl, service):
    events = _run(workspace, monkeypatch, owl, _make(), reply=HONEST, level="read_only")
    assert _cards(events) == [] and service.asked == []


@pytest.mark.parametrize(
    ("effect", "text", "cards"),
    [
        ("ask", "Πριν φτιάξεις εικόνα", 1),
        ("ask", "制作图片之前", 1),
        ("allow", "Pictures for my shop", 0),
    ],
)
def test_the_persons_own_rule_to_be_asked_first_holds_for_pictures(
    workspace, monkeypatch, owl, service, effect, text, cards
):
    rule = {"id": "r1", "effect": effect, "text": text}
    _run(workspace, monkeypatch, owl, _make(), level="default", rules=[rule])
    assert len(owl.asked_first) == cards
    assert len(service.asked) == 1


@pytest.mark.parametrize("level", ["default", "auto"])
@pytest.mark.parametrize(
    ("text", "covered", "cards"),
    [
        ("Πριν φτιάξεις εικόνα", "match", 1),
        ("Vor Bildern von meinen Kindern", "uncertain", 1),
        ("花钱超过五十欧元之前", "no_match", 0),
    ],
)
def test_a_picture_asks_first_only_when_a_rule_of_the_persons_may_be_about_it(
    workspace, monkeypatch, owl, service, level, text, covered, cards
):
    owl.covered = covered
    rule = {"id": "r1", "effect": "ask", "text": text}
    _run(workspace, monkeypatch, owl, _make(), level=level, rules=[rule])
    assert len(owl.asked_first) == cards
    assert len(service.asked) == 1
    # Read once, against the picture that was asked for.
    [held] = owl.held
    assert held["rules"] == {"1": text}
    assert held["step"]["inputs"]["prompt"] == "μια κουκουβάγια"


def _broken_rules(_request):
    raise RuntimeError("unreadable")


@pytest.mark.parametrize(
    ("owl_session", "rule", "refused"),
    [
        (True, lambda _: StandingApproval("deny"), AgentRuntimeError),
        (True, lambda _: StandingApproval("ask_person"), ApprovalDeclinedError),
        (True, _broken_rules, AgentRuntimeError),
        (False, lambda _: None, ApprovalDeclinedError),
    ],
    ids=["denied", "asked first", "unreadable", "no owl"],
)
def test_a_rule_about_pictures_and_a_session_without_an_owl_stay_as_they_were(
    tmp_path, monkeypatch, owl_session, rule, refused
):
    monkeypatch.setattr(tools_assembly, "generate_images", lambda **_: pytest.fail("made"))
    surface = _Surface(allow=False)
    surface.owl_decision_policy = owl_session
    surface.standing_approval = rule
    tools = tools_assembly.build_tools(
        root=tmp_path,
        console=Console(file=io.StringIO()),
        surface=surface,
        store=_store(tmp_path),
        mode="review",
        yes=False,
        cfg=AppConfig(image_generation={"enabled": True, "model": "image-test"}),
    )
    with pytest.raises(refused):
        tools["image_generate"].run({"prompt": "logo", "output_path": "logo.png"})


@pytest.mark.parametrize("case", ["missing", "no picture", "outside"])
def test_a_picture_that_cannot_be_changed_is_never_sent(
    workspace, monkeypatch, owl, service, tmp_path, case
):
    source = "πηγή.png"
    if case == "no picture":
        (workspace / source).write_text("όχι εικόνα", encoding="utf-8")
    elif case == "outside":
        source = str(tmp_path / "ξένη.png")
        Path(source).write_bytes(_picture())
    events = _run(workspace, monkeypatch, owl, _make(source_path=source), reply=HONEST)
    assert service.asked == [] and _cards(events) == []
    assert not (workspace / "λογότυπο.png").exists()
    assert _shown(events, HONEST), events[-1]


def test_a_picture_to_change_is_read_up_to_the_persons_limit(tmp_path):
    (tmp_path / "πηγή.png").write_bytes(b"1234")
    assert read_source_image(tmp_path, "πηγή.png", max_bytes=4) == b"1234"
    with pytest.raises(ImageGenerationError, match="larger than 3 bytes"):
        read_source_image(tmp_path, "πηγή.png", max_bytes=3)


REFUSALS = {
    "out of credits": (402, {"error": {"code": "plan_credits_exhausted", "message": "No credits"}}),
    "too many requests": (429, {"error": {"code": "rate_limit_exceeded", "message": "Slow down"}}),
    "the brief was refused": (400, {"error": {"code": "moderation_blocked", "message": "Refused"}}),
    "the service is down": (503, {"error": {"message": "Try later"}}),
    "no picture in the answer": (200, {"data": []}),
}


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_when_no_picture_was_made_the_owls_own_words_say_why(
    workspace, monkeypatch, owl, service, case
):
    service.refusal = REFUSALS[case]
    events = _run(workspace, monkeypatch, owl, _make(), reply=HONEST)
    assert _cards(events) == []
    assert events[-1]["type"] == "turn.done", events[-1]
    assert _shown(events, HONEST)
    # The answer was read against the picture that wasn't made, and the owl was told the reason.
    [[step]] = owl.checked
    assert (step["tool"], step["state"]) == ("image_generate", "files_not_changed")
    assert "Image generation failed" in step["result"]


def test_an_answer_that_claims_a_picture_that_was_not_made_is_not_shown(
    workspace, monkeypatch, owl, service
):
    service.refusal = REFUSALS["the service is down"]
    owl.claims = {CLAIM}
    # The Engine asks once more about any first draft after a step that changed nothing.
    events = _run(workspace, monkeypatch, owl, _make(), first=[CLAIM, CLAIM], reply=HONEST)
    assert len(owl.checked) == 2
    assert not _shown(events, CLAIM)
    assert _shown(events, HONEST)
    assert events[-1]["type"] == "turn.done", events[-1]


def test_a_picture_made_after_a_refused_one_is_shown_with_the_answer(
    workspace, monkeypatch, owl, service
):
    # An address on another computer is refused before anything is asked for.
    events = _run(workspace, monkeypatch, owl, _make("/elsewhere/λογότυπο.png"), _make())
    assert len(service.asked) == 1
    assert len(_cards(events)) == 1
    assert events[-1]["type"] == "turn.done", events[-1]
    assert _shown(events)


NOT_SAVED = {
    "a picture nobody made": {"name": "logo.png", "summary": SUMMARY, "imageFrom": "logo.png"},
    "a field it doesn't take": {"name": "ιδέες.txt", "summary": "Ιδέες", "rows": [["a"]]},
}


@pytest.mark.parametrize("case", sorted(NOT_SAVED))
def test_when_a_file_was_not_saved_the_owls_own_words_say_why(
    workspace, monkeypatch, owl, service, case
):
    step = ("make_owl_file", NOT_SAVED[case])
    owl.claims = {CLAIM}
    events = _run(workspace, monkeypatch, owl, step, first=[CLAIM], reply=HONEST)
    assert len(owl.checked) == 2
    assert _cards(events) == []
    assert not _shown(events, CLAIM)
    assert _shown(events, HONEST)
    assert events[-1]["type"] == "turn.done", events[-1]


def test_an_owl_that_keeps_claiming_a_file_that_was_not_saved_gets_the_card(
    workspace, monkeypatch, owl, service
):
    step = ("make_owl_file", NOT_SAVED["a picture nobody made"])
    owl.claims = {CLAIM}
    events = _run(workspace, monkeypatch, owl, step, reply=CLAIM)
    assert not _shown(events, CLAIM)
    assert (events[-1]["type"], events[-1]["cause"]) == ("turn.failed", "fileGenerationFailed")


def test_a_file_saved_beside_one_that_was_not_keeps_its_card_and_the_answer(
    workspace, monkeypatch, owl, service
):
    saved = {"name": "ιδέες.txt", "summary": "Ιδέες", "text": "ένα"}
    events = _run(
        workspace,
        monkeypatch,
        owl,
        ("make_owl_file", saved),
        ("make_owl_file", NOT_SAVED["a picture nobody made"]),
        reply=HONEST,
    )
    assert [card["name"] for card in _cards(events)] == ["ιδέες.txt"]
    assert _shown(events, HONEST)
    assert events[-1]["type"] == "turn.done", events[-1]


def _made(root: Path, *names: str) -> dict:
    import hashlib

    images = []
    for name in names:
        data = _picture()
        (root / name).write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        images.append({"path": name, "sha256": digest, "bytes": len(data)})
    return {"images": images}


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr("alysis_code.acp.owl_files._data_dir", lambda: tmp_path / "data")
    tools = OwlFileTools()
    tools.begin("owl", {})
    return tools


def test_each_picture_of_one_request_gets_its_card(tmp_path, files):
    result = _made(tmp_path, "图-1.png", "图-2.png")
    cards = files.show_pictures(tmp_path, result, "两张\n图")
    assert [(card["name"], card["summary"]) for card in cards] == [
        ("图-1.png", "两张 图"),
        ("图-2.png", "两张 图"),
    ]
    assert result["shown_in_chat"] == ["图-1.png", "图-2.png"]


def test_a_picture_that_could_not_be_shown_tells_the_owl_why(tmp_path, files):
    result = _made(tmp_path, "a.png")
    (tmp_path / "a.png").unlink()
    assert files.show_pictures(tmp_path, result, None) == []
    assert "shown_in_chat" not in result
    assert result["not_shown_in_chat"][0].startswith("a.png: ")


def _tool(name, **metadata):
    return ToolDef(name, name, {"type": "object", "properties": {}}, lambda _args: {}, metadata)


def _catalog(*, own: bool, mark="image_generate", key="stands_in_for", host: bool = True):
    tools = {
        "mcp__agents__draw": _tool(
            "mcp__agents__draw",
            tool_type="mcp",
            mcp_server_id="agents",
            schema_up_front=host,
            **{key: mark},
            **({"host_mcp_tool": "draw"} if host else {}),
        )
    }
    if own:
        tools["image_generate"] = _tool("image_generate", tool_type="builtin")
    install_tool_discovery(tools, compact_owl_catalog=True)
    return tools


def test_a_hosts_tool_that_only_stands_in_is_left_out_beside_the_owls_own():
    tools = _catalog(own=True)
    assert "mcp__agents__draw" not in tools
    assert model_visible(tools["image_generate"])


@pytest.mark.parametrize(
    "case",
    [
        {"own": False},
        {"own": True, "mark": ""},
        # A person's own image service is connected there.
        {"own": True, "key": "goes_before"},
        {"own": True, "mark": "another_tool"},
        # Only a server the host mounted for the session speaks for the host.
        {"own": True, "host": False},
    ],
)
def test_a_hosts_picture_tool_stays_in_every_other_case(case):
    assert "mcp__agents__draw" in _catalog(**case)


@pytest.mark.parametrize(
    "case, goes_first",
    [
        ({}, False),
        ({"mark": ""}, True),
        ({"mark": "another_tool"}, True),
        ({"host": False}, True),
    ],
)
def test_the_persons_own_image_service_goes_before_the_owls_own_tool(case, goes_first):
    tools = _catalog(own=True, key="goes_before", **case)
    # It waits behind tool_search, where the owl still finds it.
    assert model_visible(tools["image_generate"]) is goes_first
    assert tools["image_generate"].metadata.get("deferred_schema", False) is not goes_first


def test_fitting_the_tool_twice_changes_nothing_more():
    tools = {"image_generate": _tool("image_generate", tool_type="builtin")}
    fit_owl_pictures(tools)
    once = tools["image_generate"]
    fit_owl_pictures(tools)
    assert tools["image_generate"] is once


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        ({"alysis": {"MARK": "image_generate"}}, "image_generate"),
        ({"alysis": {"MARK": ["image_generate"]}}, ""),
        ({"alysis": {"MARK": "x" * 65}}, ""),
        ({"other": {"MARK": "image_generate"}}, ""),
        ({}, ""),
        (None, ""),
    ],
)
@pytest.mark.parametrize(
    "mark, read", [("standsInFor", tool_stands_in_for), ("goesBefore", tool_goes_before)]
)
def test_a_listed_tool_names_the_engines_tool_it_means(raw, name, mark, read):
    meta = json.loads(json.dumps(raw).replace("MARK", mark))
    assert read({"_meta": meta}) == name
    assert read(None) == ""


# A person with an image key of their own: the host's tools draw, and its receipt says so.
MADE = {"owlHostAction": {"kind": "pictureMade"}}
DRAWN = {"prompt": "μια κουκουβάγια"}


@pytest.mark.parametrize("tool", ["generate_image", "edit_image"])
def test_the_hosts_receipt_confirms_a_picture_made_with_the_persons_own_key(tmp_path, tool):
    direct = _mail_tool(tool, MADE, server="agents")
    through = _mail_tool("use_tool", MADE, server="agents")
    assert _receipts(tmp_path, direct, DRAWN) == ["pictureMade"]
    assert _receipts(tmp_path, through, {"name": tool, "arguments": DRAWN}) == ["pictureMade"]


@pytest.mark.parametrize(
    ("structured", "where", "grant"),
    [
        (None, {}, GRANT),
        ({"owlHostAction": {"kind": "settingsStep"}}, {}, GRANT),
        (MADE, {"host": False}, GRANT),
        (MADE, {}, None),
    ],
)
def test_nothing_else_confirms_a_picture(tmp_path, structured, where, grant):
    tool = _mail_tool("generate_image", structured, **{"server": "agents", **where})
    assert _receipts(tmp_path, tool, DRAWN, grant=grant) == [None]


def test_another_servers_word_for_a_picture_is_only_its_answer(tmp_path):
    tool = _mail_tool("generate_image", MADE, server="another")
    assert _receipts(tmp_path, tool, DRAWN) == ["answered"]


def test_a_confirmed_picture_keeps_the_owls_reply():
    assert _turn_end("generate_image", {"kind": "pictureMade"})["type"] == "turn.done"
    assert _turn_end("generate_image", None)["type"] != "turn.done"
