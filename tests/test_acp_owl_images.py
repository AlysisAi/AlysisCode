"""The pictures of an owl's message: as many as the app lets a person attach, whatever their names say."""

import base64

import pytest

from alysis_code.acp.errors import AcpError
from alysis_code.acp.prompt import read_prompt

PNG = b"\x89PNG\r\n\x1a\nrest"
WEBP = b"RIFF\x00\x00\x00\x00WEBPrest"


def image(raw: bytes, mime_type: str) -> dict:
    return {"type": "image", "data": base64.b64encode(raw).decode(), "mimeType": mime_type}


def test_an_owl_takes_the_ten_pictures_the_app_allows() -> None:
    prompt = read_prompt(
        [{"type": "text", "text": "Δες"}, *[image(PNG, "image/png")] * 10], owl=True
    )
    assert len(prompt.images) == 10


def test_a_picture_saved_under_the_wrong_extension_arrives_as_what_it_is() -> None:
    prompt = read_prompt([image(WEBP, "image/jpeg")], owl=True)
    assert [(i.mime_type, i.data) for i in prompt.images] == [("image/webp", WEBP)]
    assert prompt.context == ()


@pytest.mark.parametrize("words", [[], [{"type": "text", "text": "Τι δείχνει;"}]])
def test_a_picture_that_cannot_be_opened_is_told_and_the_message_still_runs(words) -> None:
    prompt = read_prompt([*words, image(b"not a picture", "image/png")], owl=True)
    assert prompt.images == () and prompt.text.strip()
    assert "could not be opened" in prompt.context[0]
    assert ("Τι δείχνει;" == prompt.text) is bool(words)


def test_the_other_pictures_of_the_message_still_arrive() -> None:
    prompt = read_prompt([image(PNG, "image/png"), image(b"broken", "image/jpeg")], owl=True)
    assert len(prompt.images) == 1 and prompt.context[0].startswith("[1 attached image(s)")


def test_another_app_is_still_told_its_picture_is_wrong() -> None:
    with pytest.raises(AcpError):
        read_prompt([image(WEBP, "image/jpeg")])
