"""A long run of places to fill in must not make the check for private text slow."""

from alysis_code import private_text


def test_a_run_of_places_to_fill_in_is_read_once(monkeypatch):
    places = 1500
    text = "password|" + "<PASSWORD|>" * places
    seen = 0
    is_blank = private_text._is_blank

    def counted(place: str) -> bool:
        nonlocal seen
        seen += 1
        return is_blank(place)

    monkeypatch.setattr(private_text, "_is_blank", counted)
    assert private_text.private_spans(text) == []
    # Each name looks no further than its own line, however many places follow it.
    assert seen < 100 * places
