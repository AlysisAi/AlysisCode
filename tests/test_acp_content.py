from __future__ import annotations

from pathlib import Path

import pytest

from alysis_code.acp.errors import INVALID_PARAMS, AcpError
from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers
from alysis_code.acp.prompt import MAX_PROMPT_IMAGES, read_prompt
from alysis_code.mcp.config import host_server_id, with_host_servers
from alysis_code.mcp.models import ResolvedMcpConfig


def _rejects(call, *args, **kwargs) -> str:
    with pytest.raises(AcpError) as raised:
        call(*args, **kwargs)
    assert raised.value.code == INVALID_PARAMS
    return raised.value.message


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def test_prompt_text_keeps_every_text_and_names_links_and_resources() -> None:
    text = read_prompt(
        [
            {"type": "text", "text": "Φτιάξε ένα CSV με τους 10 πρώτους πρώτους αριθμούς."},
            {"type": "resource_link", "uri": "file:///tmp/notes.md", "name": "notes.md"},
            {
                "type": "resource",
                "resource": {"uri": "file:///tmp/a.py", "text": "x = '```'\n"},
            },
            {"type": "resource", "resource": {"uri": "file:///tmp/b.bin", "blob": "AAAA"}},
        ]
    ).text
    assert text.startswith("Φτιάξε ένα CSV")
    assert "[notes.md](file:///tmp/notes.md)" in text
    # A fence longer than any run of backticks inside keeps the resource's text whole.
    assert "file:///tmp/a.py\n````\nx = '```'\n\n````" in text
    assert text.endswith("file:///tmp/b.bin")


@pytest.mark.parametrize(
    "blocks",
    [
        [],
        "text",
        [{"type": "text", "text": "  "}],
        [{"type": "audio", "data": "AAAA", "mimeType": "audio/wav"}],
        # Images: an unknown type, data that isn't base64, bytes of another type, none at all.
        [{"type": "image", "data": PNG, "mimeType": "image/svg+xml"}],
        [{"type": "image", "data": "not base64!", "mimeType": "image/png"}],
        [{"type": "image", "data": PNG, "mimeType": "image/jpeg"}],
        [{"type": "image", "data": "", "mimeType": "image/png"}],
        [{"type": "image", "data": PNG, "mimeType": "image/png"}] * (MAX_PROMPT_IMAGES + 1),
        [{"type": "video"}],
        [{"type": "resource_link", "name": "no address"}],
    ],
)
def test_prompt_text_refuses_what_the_agent_did_not_offer(blocks) -> None:
    _rejects(read_prompt, blocks)


def test_a_prompt_takes_images_beside_its_text_or_alone() -> None:
    image = {"type": "image", "data": PNG, "mimeType": "image/png"}
    prompt = read_prompt([{"type": "text", "text": "Τι δείχνει η εικόνα;"}, image])
    assert prompt.text == "Τι δείχνει η εικόνα;"
    assert [i.mime_type for i in prompt.images] == ["image/png"]
    assert prompt.images[0].data.startswith(b"\x89PNG")
    alone = read_prompt([image, image])
    assert alone.text == "" and len(alone.images) == 2


def test_stdio_and_http_servers_become_session_servers() -> None:
    stdio, http = resolve_acp_mcp_servers(
        [
            {
                "name": "Computer",
                "command": "/usr/bin/node",
                "args": ["proxy.js", "--kind", "computer"],
                "env": [{"name": "HARNESS_URL", "value": "http://127.0.0.1:4100"}],
            },
            {
                "type": "http",
                "name": "Browser tools",
                "url": "http://127.0.0.1:4100/mcp/browser",
                "headers": [{"name": "Authorization", "value": "Bearer fixture"}],
            },
        ],
        http=True,
    )
    assert (stdio.id, stdio.transport, stdio.command) == ("computer", "stdio", "/usr/bin/node")
    assert stdio.args == ("proxy.js", "--kind", "computer")
    assert stdio.env == {"HARNESS_URL": "http://127.0.0.1:4100"}
    assert stdio.enabled is True and stdio.enabled_in is None
    # The host mounted both for this session: their tools are sent up front, not behind search.
    assert stdio.schemas_up_front is True and http.schemas_up_front is True
    assert (http.id, http.transport, http.url) == (
        "browser-tools",
        "http",
        "http://127.0.0.1:4100/mcp/browser",
    )
    assert http.headers == {"Authorization": "Bearer fixture"}
    # The values stay out of anything printed about the server.
    assert "fixture" not in repr(http)
    assert "127.0.0.1:4100" not in repr(stdio)


@pytest.mark.parametrize(
    ("servers", "http", "says"),
    [
        (
            [{"type": "http", "name": "web", "url": "https://example.test/mcp", "headers": []}],
            False,
            "HTTP",
        ),
        (
            [{"type": "sse", "name": "old", "url": "https://example.test/sse", "headers": []}],
            True,
            "SSE",
        ),
        ([{"name": "x", "command": "run", "args": "not-a-list", "env": []}], True, "args"),
        ([{"name": "x", "command": "run", "args": [], "env": {"A": "1"}}], True, "env"),
        ([{"name": "x", "command": " ", "args": [], "env": []}], True, "command"),
        ([{"type": "http", "name": "x", "url": "file:///etc/passwd", "headers": []}], True, "url"),
        (
            [{"type": "http", "name": "x", "url": "http://example.test/mcp", "headers": []}],
            True,
            "https",
        ),
        ([{"command": "run", "args": [], "env": []}], True, "name"),
        ({"name": "x"}, True, "list"),
    ],
)
def test_malformed_servers_are_refused_with_a_reason(servers, http, says) -> None:
    assert says in _rejects(resolve_acp_mcp_servers, servers, http=http)


def test_server_names_in_any_script_get_valid_distinct_ids() -> None:
    assert host_server_id("Café Tools") == "cafe-tools"
    greek = host_server_id("Υπολογιστής")
    chinese = host_server_id("电脑")
    assert greek.startswith("server-") and chinese.startswith("server-")
    assert greek != chinese
    assert greek == host_server_id("Υπολογιστής")


def test_host_servers_never_replace_configured_ones(tmp_path: Path) -> None:
    configured = resolve_acp_mcp_servers(
        [{"name": "computer", "command": "configured", "args": [], "env": []}], http=False
    )
    config = ResolvedMcpConfig(
        workspace_root=tmp_path,
        user_config_path=tmp_path / "mcp.json",
        project_config_path=tmp_path / ".alysis" / "mcp.json",
        user_config_present=True,
        project_config_present=False,
        servers=configured,
    )
    host = resolve_acp_mcp_servers(
        [
            {"name": "computer", "command": "first", "args": [], "env": []},
            {"name": "Computer", "command": "second", "args": [], "env": []},
        ],
        http=False,
    )
    merged = with_host_servers(config, host)
    assert [(server.id, server.command) for server in merged.servers] == [
        ("computer", "configured"),
        ("computer-2", "first"),
        ("computer-3", "second"),
    ]
    assert with_host_servers(config, ()) is config


def _context(text: str) -> dict:
    return {"type": "text", "text": text, "annotations": {"audience": ["assistant"]}}


def test_text_meant_for_the_model_only_is_context_not_the_request() -> None:
    clock = "Current time when this message was sent: 2026-12-05 06:10 (Europe/Athens)"
    recalled = "Recalled for this message: an earlier reply used “n,prime” and mdfind -name."
    prompt = read_prompt(
        [
            _context(clock),
            _context(recalled),
            {"type": "text", "text": "Φτιάξε το primes.csv"},
            {"type": "resource_link", "uri": "file:///w/notes.md", "name": "notes.md"},
            _context(
                "Context from the app, updated since this conversation started: memory notes."
            ),
        ]
    )
    assert prompt.text == "Φτιάξε το primes.csv\n\n[notes.md](file:///w/notes.md)"
    assert prompt.context[:2] == (clock, recalled)
    assert len(prompt.context) == 3


@pytest.mark.parametrize(
    "annotations",
    [
        None,
        {"audience": ["user", "assistant"]},
        {"audience": ["user"]},
        {"audience": []},
        {"audience": "assistant"},
        {"priority": 0.2},
    ],
)
def test_text_for_the_person_too_stays_in_the_request(annotations) -> None:
    block = {"type": "text", "text": "added"}
    if annotations is not None:
        block["annotations"] = annotations
    prompt = read_prompt([block, {"type": "text", "text": "the question"}])
    assert prompt.text == "added\n\nthe question"
    assert prompt.context == ()


def test_a_prompt_of_context_alone_is_read_whole_so_it_still_runs() -> None:
    prompt = read_prompt([_context("Continue the pending work.")])
    assert prompt.text == "Continue the pending work."
    assert prompt.context == ()


def test_owl_files_alone_do_not_turn_host_notes_into_a_request() -> None:
    note = _context("A saved preference")
    file = {"type": "resource", "resource": {"uri": "file:///memo", "text": "Other words"}}
    prompt = read_prompt([note, file], owl=True)
    assert (
        prompt.text and "A saved preference" not in prompt.text and "Other words" not in prompt.text
    )
    assert prompt.context == ("A saved preference", "file:///memo\n```\nOther words\n```")
    _rejects(read_prompt, [note], owl=True)


def test_annotated_resource_link_follows_its_audience() -> None:
    link = {
        "type": "resource_link",
        "uri": "file:///brief",
        "annotations": {"audience": ["assistant"]},
    }
    prompt = read_prompt([link, {"type": "text", "text": "Go"}])
    assert prompt.text == "Go"
    assert prompt.context == ("file:///brief",)


def test_image_size_limit_counts_the_final_base64_group(monkeypatch) -> None:
    import base64

    monkeypatch.setattr("alysis_code.acp.prompt.MAX_PROMPT_IMAGE_BYTES", 8)
    raw = b"\x89PNG\r\n\x1a\n"
    block = {"type": "image", "mimeType": "image/png", "data": base64.b64encode(raw).decode()}
    assert read_prompt([block]).images[0].data == raw
    _rejects(read_prompt, [{**block, "data": base64.b64encode(raw + b"x").decode()}])
    _rejects(read_prompt, [{**block, "mimeType": []}])


def test_a_malformed_block_is_named_by_its_place_in_the_whole_prompt() -> None:
    with pytest.raises(AcpError) as caught:
        read_prompt([_context("note"), {"type": "text", "text": "q"}, {"type": "text"}])
    assert caught.value.code == INVALID_PARAMS
    assert "prompt[2]" in caught.value.message
