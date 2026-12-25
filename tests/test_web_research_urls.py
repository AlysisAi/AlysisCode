"""Which addresses Alysis reads out of a message, in any script and punctuation."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from alysis_code.session_store import SessionStore
from alysis_code.web_research import (
    build_web_fetch_recovery_search_query,
    extract_public_web_urls,
)


def _store(tmp_path: Path, message: str) -> SessionStore:
    store = SessionStore(
        enabled=True,
        sessions_dir=tmp_path / "sessions",
        session_id="addresses",
        cwd=str(tmp_path),
        repo_root=str(tmp_path),
    )
    store.append("user_message", {"content": message})
    return store


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("看看https://example.com/a，谢谢", ["https://example.com/a"]),
        ("请打开 https://example.com/页面。谢谢", ["https://example.com/页面"]),
        ("（https://example.com/a）を見て", ["https://example.com/a"]),
        ("「https://example.com/a」", ["https://example.com/a"]),
        ("«https://example.com/a»", ["https://example.com/a"]),
        ("“https://example.com/a”", ["https://example.com/a"]),
        ("‘https://example.com/a’", ["https://example.com/a"]),
        ("Διάβασε το https://example.com/a· μετά πες μου", ["https://example.com/a"]),
        ("اقرأ https://example.com/a، ثم أجب", ["https://example.com/a"]),
        ("पढ़ें https://example.com/a।", ["https://example.com/a"]),
        ("(δες https://example.com/a)", ["https://example.com/a"]),
        ("Read this [from https://example.com/a], please", ["https://example.com/a"]),
        ("Look at https://example.com!", ["https://example.com"]),
        ("**Link: https://example.com/a**", ["https://example.com/a"]),
        ("https://example.com/a\u200b", ["https://example.com/a"]),
        ("https://example.com/a…", ["https://example.com/a"]),
        (
            "https://example.com/a、https://example.com/b和https://example.com/c",
            ["https://example.com/a", "https://example.com/b和https://example.com/c"],
        ),
        (
            "https://example.com/a,https://example.com/b;https://example.com/c",
            ["https://example.com/a", "https://example.com/b", "https://example.com/c"],
        ),
        # The address's own punctuation stays.
        (
            "(https://example.com/wiki/Athens_(Greece))",
            ["https://example.com/wiki/Athens_(Greece)"],
        ),
        ("a (b) https://example.com/x_(y)", ["https://example.com/x_(y)"]),
        ("https://example.com/Αθήνα,Ελλάδα;v=1", ["https://example.com/Αθήνα,Ελλάδα;v=1"]),
        (
            "https://example.com/web/https://example.org/a",
            ["https://example.com/web/https://example.org/a"],
        ),
    ],
)
def test_addresses_are_read_without_the_sentence_around_them(
    message: str, expected: list[str]
) -> None:
    assert [entry["url"] for entry in extract_public_web_urls(message)] == expected


@pytest.mark.parametrize(
    "address",
    [
        "https://example.com/wiki/モーニング娘。",
        "https://example.com/wiki/«Ελλάς»",
        "https://example.com/wiki/谁是谁？第二季",
    ],
)
def test_an_address_that_holds_such_punctuation_can_still_be_read(
    tmp_path: Path, address: str
) -> None:
    store = _store(tmp_path, f"Read {address} please")
    try:
        assert store.classify_web_fetch_url(address) == "user_provided"
    finally:
        store.close()


@pytest.mark.parametrize(
    "text", ["https://example.com/a，看", "(https://example.com/a) ", "，（「"]
)
def test_a_long_text_full_of_addresses_is_read_quickly(text: str) -> None:
    started = time.monotonic()
    extract_public_web_urls(text * 4000)
    assert time.monotonic() - started < 10


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "https://el.example.org/wiki/Αθήνα",
            "https://el.example.org/wiki/%CE%91%CE%B8%CE%AE%CE%BD%CE%B1",
        ),
        ("https://example.com/s?q=東京", "https://example.com/s?q=%e6%9d%b1%e4%ba%ac"),
        ("https://παράδειγμα.gr/x", "https://xn--hxajbheg2az3al.gr/x"),
        ("https://example.com/a|b", "https://example.com/a%7Cb"),
        ("https://example.com/%7Euser", "https://example.com/~user"),
    ],
)
def test_an_address_is_the_same_however_its_letters_are_written(
    tmp_path: Path, first: str, second: str
) -> None:
    for given, asked in ((first, second), (second, first)):
        store = _store(tmp_path, f"Read {given} now")
        try:
            assert store.classify_web_fetch_url(asked) == "user_provided"
        finally:
            store.close()


@pytest.mark.parametrize(
    "asked",
    [
        "https://example.com/a/b?x=1%262",
        "https://example.com/a%252Fb?x=1&2",
        "https://example.com/A%2Fb?x=1&2",
        "https://faß.example.com/a%2Fb?x=1&2",
        "http://example.com/a%2Fb?x=1&2",
        "https://example.com:8443/a%2Fb?x=1&2",
    ],
)
def test_another_address_is_not_taken_for_the_one_given(tmp_path: Path, asked: str) -> None:
    store = _store(
        tmp_path, "Read https://example.com/a%2Fb?x=1&2 and https://fass.example.com/a%2Fb?x=1&2"
    )
    try:
        assert store.classify_web_fetch_url(asked) is None
    finally:
        store.close()


@pytest.mark.parametrize(
    ("address", "query"),
    [
        ("https://docs.example.com/install/linux-guide", "docs.example.com install linux guide"),
        ("https://el.example.org/wiki/%CE%91%CE%B8%CE%AE%CE%BD%CE%B1", "el.example.org wiki Αθήνα"),
        ("https://example.in/wiki/हिन्दी_भाषा", "example.in wiki हिन्दी भाषा"),
        ("https://example.jp/東京タワー", "example.jp 東京タワー"),
    ],
)
def test_the_search_for_a_page_uses_the_words_of_its_address(address: str, query: str) -> None:
    assert build_web_fetch_recovery_search_query(address) == query
