"""Pictures in Work, Code and the terminal: a chat makes one and changes one with the account's own
image service, whichever model it uses, also one the person attached.

Real session, tools and image requests. Only the model and the image service are simulated.
"""

from __future__ import annotations

import json
import re
from contextlib import closing
from pathlib import Path

import pytest
from PIL import Image

from alysis_code.agent.prompt_context import archived_owl_messages
from alysis_code.agent.task_artifact_binding import declared_changed_output_paths
from alysis_code.agent_loop import _build_user_message, create_session
from alysis_code.config import AppConfig, ImageGenerationConfig
from alysis_code.ide.approval_binding import normalize_approval_action
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.tools.registry import require_builtin_tool_metadata
from tests.test_owl_pictures import _picture
from tests.test_owl_pictures import service as service
from tests.test_plugin_hub import _Surface

ASKS = [
    ("κάνε το φόντο μπλε", "φωτογραφία γάτας.png"),
    ("make the background blue", "cat.png"),
    ("把背景变成蓝色", "猫.png"),
]


class _Model:
    """Takes the steps it is given, then answers. A step can read what the model was sent."""

    model = "test-model"
    temperature = 0.2

    def __init__(self, *steps) -> None:
        self.steps = list(steps)
        self.requests: list[list[dict]] = []
        self.offered: dict[str, dict] = {}

    def chat(self, *, messages, tools=None, **_kwargs):
        self.requests.append(json.loads(json.dumps(messages)))
        self.offered = {t["function"]["name"]: t["function"] for t in tools or []}
        if not self.steps:
            return LLMResponse(content="Έτοιμο.", tool_calls=[], raw={})
        step = self.steps.pop(0)
        call = ToolCall(f"step-{len(self.requests)}", "image_generate", step(messages))
        return LLMResponse(content="", tool_calls=[call], raw={})


def _attached(messages) -> str:
    """The file of the first image of the latest message with images, as the model is told it."""
    text = [
        part["text"]
        for message in messages
        if message.get("role") == "user" and isinstance(message.get("content"), list)
        for part in message["content"]
        if part.get("type") == "text"
    ]
    named = re.search(r'image 1 is ("(?:[^"\\]|\\.)*")', "\n".join(text))
    assert named, text
    return json.loads(named.group(1))


@pytest.fixture
def chat(tmp_path, monkeypatch, service):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    root = tmp_path / "project"
    root.mkdir()

    def start(model, *, mode="auto", surface=None, images=None, **options):
        session = create_session(
            cfg=AppConfig(
                model="test-model",
                stream=False,
                web_search_mode="off",
                image_generation=images or ImageGenerationConfig(),
            ),
            root=root,
            mode=mode,
            yes=False,
            max_steps=6,
            no_log=True,
            api_key_override="override-key",
            verification_enabled=False,
            surface=surface or _Surface(allow=False),
            **options,
        )
        session.client = model
        return closing(session)

    return root, start


def _attach(root: Path, name: str) -> Path:
    # Where the app and the terminal save a picture added to a message.
    image = root / ".alysis_images" / name
    image.parent.mkdir(exist_ok=True)
    image.write_bytes(_picture((20, 30)))
    return image


@pytest.mark.parametrize("sees", [True, False], ids=["sees images", "reads text only"])
@pytest.mark.parametrize(("ask", "name"), ASKS)
def test_a_chat_changes_a_picture_the_person_attached(chat, service, ask, name, sees):
    root, start = chat
    image = _attach(root, name)
    model = _Model(
        lambda messages: {
            "prompt": ask,
            "output_path": f"Work outputs/{name}",
            "source_path": _attached(messages),
        }
    )
    if not sees:
        model._text_only_model = model.model
    surface = _Surface(allow=False)
    with start(model, surface=surface) as session:
        assert session.run_turn(ask, image_paths=[str(image)]) == 0
    (asked,) = service.asked
    assert (asked["model"], asked["prompt"]) == ("pictures-two", ask)
    assert asked["image"] == image.read_bytes() == _picture((20, 30))
    with Image.open(root / "Work outputs" / name) as changed:
        assert changed.size == (48, 32)
    assert service.paths[0].endswith("/images/edits")
    # The chat makes files on its own: nothing was asked, and the picture was made all the same.
    assert surface.requests == []


def test_a_chat_changes_a_picture_it_made(chat, service):
    root, start = chat
    model = _Model(
        lambda _: {"prompt": "eine Eule", "output_path": "Eule.png"},
        lambda _: {"prompt": "mach sie grün", "output_path": "2.png", "source_path": "Eule.png"},
    )
    with start(model) as session:
        assert session.run_turn("Zeichne eine Eule und mach sie dann grün") == 0
    assert [asked["model"] for asked in service.asked] == ["pictures-one", "pictures-two"]
    assert service.asked[1]["image"] == (root / "Eule.png").read_bytes()
    assert (root / "2.png").is_file()


@pytest.mark.parametrize("allow", [True, False])
def test_a_chat_that_asks_first_says_which_picture_it_changes(chat, service, allow):
    root, start = chat
    (root / "λογότυπο.png").write_bytes(_picture())
    model = _Model(
        lambda _: {
            "prompt": "κάν' το μπλε",
            "output_path": "μπλε.png",
            "source_path": "λογότυπο.png",
        }
    )
    surface = _Surface(allow=allow)
    with start(model, mode="review", surface=surface) as session:
        session.run_turn("κάν' το μπλε")
    (request,) = surface.requests
    assert request.files == ["μπλε.png"]
    assert request.preview.startswith("Change a picture\npicture: λογότυπο.png\n")
    # The app's card: a file is written, no program is controlled.
    assert normalize_approval_action(request, project_root=root)["access"] == "write"
    # A no makes nothing, and costs nothing.
    assert len(service.asked) == (1 if allow else 0)
    assert (root / "μπλε.png").exists() is allow


@pytest.mark.parametrize(
    ("ask", "path", "shown"),
    [
        ("Ζωγράφισε μια γάτα", "Work outputs/chat_1/γάτα.png", True),
        ("画一只猫，保存到 public/猫.png", "public/猫.png", True),
        ("Add a page about cats to the site", "public/hero.png", False),
    ],
    ids=["in the chat's own folder", "where the person said", "a file of the project"],
)
def test_a_picture_is_one_of_the_replys_files_like_any_other(chat, monkeypatch, ask, path, shown):
    """What the app shows as a card under the answer (session.outputArtifacts)."""
    root, start = chat
    monkeypatch.setenv("ALYSIS_DESKTOP_TASK_OUTPUT_DIRECTORY", "Work outputs/chat_1")
    model = _Model(lambda _: {"prompt": "a cat", "output_path": path})
    with start(model) as session:
        assert session.run_turn(ask) == 0
        state = session._turn_execution_state
        assert declared_changed_output_paths(state, root=root) == ([path] if shown else [])
        # A picture is no code: nothing has to be tested because of it.
        assert state.material_edit_count == 0
        (root / path).unlink()
        assert declared_changed_output_paths(state, root=root) == []


def test_the_tool_offers_what_the_image_service_takes(chat):
    _root, start = chat
    own = ImageGenerationConfig(enabled=True, base_url="https://images.example/v1", model="own")
    for images, most in ((None, 1), (own, 4)):
        model = _Model()
        with start(model, images=images) as session:
            assert session.run_turn("γεια") == 0
        properties = model.offered["image_generate"]["parameters"]["properties"]
        assert properties["count"]["maximum"] == most
        assert "source_path" in properties and "summary" not in properties


def test_the_model_is_told_only_of_files_its_tools_can_open(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "εκτός.png"
    outside.write_bytes(_picture())
    inside = _attach(root, "μέσα.png")
    message, logged = _build_user_message(
        root=root, instruction="σύγκρινε", image_paths=[str(outside), str(inside)]
    )
    text = message["content"][-1]["text"]
    assert text.startswith("σύγκρινε\n\n[Attachment context: 2 images attached")
    assert 'image 2 is ".alysis_images/μέσα.png"' in text and "image 1 is" not in text
    assert str(tmp_path) not in text
    # What the person wrote is kept as they wrote it.
    assert logged["content"] == "σύγκρινε"


def test_an_owls_request_keeps_the_note_its_saved_history_leaves_out(tmp_path):
    image = _attach(tmp_path, "γάτα.png")
    message, _ = _build_user_message(
        root=tmp_path, instruction="δες", image_paths=[str(image)], owl_authored=True
    )
    assert "γάτα.png" not in message["content"][-1]["text"]
    (kept,) = archived_owl_messages([message])
    assert [part["text"] for part in kept["content"]] == [
        "δες",
        "[Earlier image data omitted from saved history.]",
    ]


def test_the_step_names_the_picture_it_changes():
    shown = require_builtin_tool_metadata("image_generate").rich.input_preview_formatter
    new = {"prompt": "κουκουβάγια", "output_path": "α.png"}
    assert shown(new) == "α.png x1 - κουκουβάγια"
    assert shown({**new, "source_path": "β.png"}) == "β.png -> α.png x1 - κουκουβάγια"


def test_a_picture_it_made_is_the_turns_result(chat):
    """Asked for a picture, the picture is the result: no second round to find a change.

    The app's chats and owls finish a turn with the completion check (a step budget per turn).
    """
    root, start = chat
    model = _Model(lambda _: {"prompt": "a red apple", "output_path": "apple.png"})
    with start(model, enable_chat_turn_step_budget=True) as session:
        assert session.run_turn("Draw me a picture of a red apple") == 0
        state = session._turn_execution_state
        assert (root / "apple.png").exists()
        assert state.latest_completion_certificate, "the completion check ran"
        assert "no_material_edits" not in state.latest_completion_certificate["problems"]
        # The picture, then the answer: no reminder that nothing changed.
        assert len(model.requests) == 2
        # Still no code: nothing has to be tested because of it.
        assert state.material_edit_count == 0


def test_a_picture_that_was_never_made_still_owes_an_answer(chat, service):
    root, start = chat
    service.refusal = (500, {"error": {"message": "The image service is down."}})
    model = _Model(lambda _: {"prompt": "a red apple", "output_path": "apple.png"})
    with start(model, enable_chat_turn_step_budget=True) as session:
        session.run_turn("Draw me a picture of a red apple")
        state = session._turn_execution_state
        assert not (root / "apple.png").exists()
        assert "no_material_edits" in state.latest_completion_certificate["problems"]
