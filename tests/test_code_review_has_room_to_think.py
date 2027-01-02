"""A review's answer that the output limit cut off is asked for again, so that it can finish."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from alysis_code.code_review import (
    ChatReviewerClient,
    CodeReviewEngine,
    ReviewRequest,
    ReviewResponseError,
)
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.output_limit import EXPECTED_REPLY_TOKENS
from alysis_code.llm.provider_limits import ProviderRetrySettings

ROOM = 128_000
REPORT = json.dumps({"verdict": "approve", "overview": "Όλα καλά.", "findings": []})


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "τιμή.py").write_text("total = 1\n", encoding="utf-8")
    return tmp_path


class Service:
    """Answers in both protocols. The replies whose numbers are in ``cut`` stop at their limit,
    after the text in ``begun`` or, with ``tool``, in the middle of a tool call. A request with
    the thinking level ``refused`` is refused."""

    def __init__(
        self, *, cut: set[int], begun: str = "", tool: bool = False, refused: str = ""
    ) -> None:
        self.cut, self.begun, self.tool, self.refused = cut, begun, tool, refused
        self.asked: list[tuple[int, str | None]] = []
        self.said: list[Any] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        effort = body.get("reasoning_effort") or (body.get("reasoning") or {}).get("effort")
        self.asked.append((body.get("max_output_tokens") or body.get("max_tokens"), effort))
        self.said.append(body.get("messages") or body.get("input"))
        if effort and effort == self.refused:
            return httpx.Response(400, json={"error": {"message": "This level isn't offered."}})
        cut = len(self.asked) in self.cut
        if request.url.path.endswith("/responses"):
            return httpx.Response(200, json=self._responses(cut))
        message: dict[str, Any] = {"role": "assistant", "content": self.begun if cut else REPORT}
        if cut and self.tool:
            function = {"name": "read_file", "arguments": '{"path": "τιμή.py"}'}
            message["tool_calls"] = [{"id": "c1", "type": "function", "function": function}]
        choice = {"index": 0, "message": message, "finish_reason": "length" if cut else "stop"}
        return httpx.Response(200, json={"id": "x", "choices": [choice]})

    def _responses(self, cut: bool) -> dict[str, Any]:
        if not cut:
            return {"status": "completed", "output_text": REPORT, "output": []}
        return {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "incomplete",
                    "content": [{"type": "output_text", "text": self.begun}],
                }
            ]
            if self.begun
            else [],
        }


def _client(kind: type[Any], service: Service, *, effort: str | None = "high") -> Any:
    client = kind(
        base_url="https://provider.invalid/v1",
        api_key="test-key",
        model="test-model",
        provider_key="openai",
        transport=httpx.MockTransport(service),
    )
    client.reasoning_effort = effort
    client.set_declared_output_limit(128_000)
    return client


def _review(repo: Path, client: Any):
    return CodeReviewEngine(repo, ChatReviewerClient(client)).review(ReviewRequest.working_tree())


both = pytest.mark.parametrize("kind", [OpenAICompatClient, OpenAIResponsesClient])
ROOM = EXPECTED_REPLY_TOKENS


@both
@pytest.mark.parametrize("which", [1, 2, 3])
def test_a_model_that_thinks_to_the_limit_is_asked_to_think_less(
    repo: Path, kind: type[Any], which: int
) -> None:
    """Looking around, the second look and the report each go on, and the next one thinks again."""
    service = Service(cut={which})
    result = _review(repo, _client(kind, service))
    assert result.summary.overview == "Όλα καλά."
    assert result.summary.warnings == ()
    expected = [(ROOM, "high")] * 3
    expected.insert(which, (ROOM, "low"))
    assert service.asked == expected
    assert service.said[which] == service.said[which - 1]


@both
def test_more_room_comes_only_after_that(repo: Path, kind: type[Any]) -> None:
    service = Service(cut={1, 2})
    assert _review(repo, _client(kind, service)).summary.warnings == ()
    assert service.asked[:3] == [(ROOM, "high"), (ROOM, "low"), (4 * ROOM, "low")]


@both
@pytest.mark.parametrize(("effort", "begun"), [("high", "Βρήκα "), ("low", ""), ("none", "")])
def test_less_thinking_is_not_tried_where_it_cannot_help(
    repo: Path, kind: type[Any], effort: str, begun: str
) -> None:
    service = Service(cut={1}, begun=begun)
    assert _review(repo, _client(kind, service, effort=effort)).summary.warnings == ()
    assert service.asked[1][0] == 4 * ROOM
    assert service.asked[1][1] == service.asked[0][1]


def test_a_level_that_the_service_refuses_is_left_alone(repo: Path) -> None:
    service = Service(cut={1}, refused="low")
    assert _review(repo, _client(OpenAICompatClient, service)).summary.warnings == ()
    assert service.asked[2] == (4 * ROOM, "high")


@pytest.mark.parametrize(("declared", "room"), [(20_000, 20_000), (None, 2 * ROOM)])
def test_no_reply_is_asked_to_be_longer_than_the_model_writes(
    repo: Path, declared: int | None, room: int
) -> None:
    service = Service(cut={1}, begun="Βρήκα ")
    client = _client(OpenAICompatClient, service)
    client.set_declared_output_limit(declared)
    _review(repo, client)
    assert service.asked[1][0] == room


def test_a_tool_call_that_was_cut_off_is_not_run(repo: Path) -> None:
    service = Service(cut={1}, tool=True)
    result = _review(repo, _client(OpenAICompatClient, service))
    assert service.said[1] == service.said[0]
    assert result.summary.warnings == ()


@both
def test_an_answer_that_never_fits_says_so(repo: Path, kind: type[Any]) -> None:
    service = Service(cut=set(range(1, 50)))
    with pytest.raises(ReviewResponseError, match="output limit"):
        _review(repo, _client(kind, service))
    assert len(service.asked) == 6  # Looking around, and then the change alone.


@pytest.mark.parametrize("tools", [True, False])
def test_a_model_may_think_for_longer_than_a_silence_may_last(repo: Path, tools: bool) -> None:
    streamed: list[bool] = []

    class Slow(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            streamed.append(body.get("stream") is True)
            says = REPORT if "one JSON object only" in str(body["messages"][-1]) else "Noted."
            if not tools:
                says = REPORT
            message = {"role": "assistant", "content": says}
            try:
                if not streamed[-1]:
                    time.sleep(0.8)  # Such a service says nothing until the whole answer is there.
                    self._begin("application/json")
                    whole = {"choices": [{"message": message, "finish_reason": "stop"}]}
                    self.wfile.write(json.dumps(whole).encode())
                    return
                self._begin("text/event-stream")
                for _ in range(8):
                    time.sleep(0.1)
                    self._event({"delta": {"reasoning_content": "Σκέφτομαι. "}})
                self._event({"delta": message, "finish_reason": "stop"})
                self.wfile.write(b"data: [DONE]\n\n")
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _begin(self, kind: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.end_headers()

        def _event(self, choice: dict[str, Any]) -> None:
            self.wfile.write(f"data: {json.dumps({'choices': [choice]})}\n\n".encode())
            self.wfile.flush()

        def log_message(self, *_args: Any) -> None:
            pass

    class Client(OpenAICompatClient):
        supports_tool_calling = tools

    server = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        client = Client(
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            api_key="synthetic",
            model="test-model",
            timeout_s=0.4,
            provider_retry_settings=ProviderRetrySettings(max_retries=0),
        )
        result = CodeReviewEngine(repo, ChatReviewerClient(client)).review(
            ReviewRequest.working_tree()
        )
        assert result.summary.overview == "Όλα καλά."
        assert streamed and all(streamed)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
