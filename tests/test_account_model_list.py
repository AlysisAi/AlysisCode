"""One list of models for everyone who asks for the same account."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import alysis_code
from alysis_code import account_login, account_model_list
from alysis_code.config import AppConfig


class Gateway:
    def __init__(self) -> None:
        self.asked: list[str] = []
        self.models = ["thinker", "denker-ü"]
        self.status = 200
        self.takes = 0.0


@pytest.fixture
def gateway(monkeypatch):
    state = Gateway()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def do_GET(self) -> None:
            state.asked.append(self.headers.get("Authorization") or "")
            time.sleep(state.takes)
            body = json.dumps({"data": [{"id": model} for model in state.models]}).encode()
            self.send_response(state.status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}).start()
    base = f"http://127.0.0.1:{server.server_port}/functions/v1"
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", base)
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", f"{base}/llm/v1")
    yield state
    server.shutdown()
    server.server_close()


def _another_process() -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from alysis_code.account_login import gateway_models; print(gateway_models('slk_one'))",
        ],
        env={**os.environ, "PYTHONPATH": str(Path(alysis_code.__file__).parents[1])},
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def test_engines_that_start_together_ask_once(gateway) -> None:
    gateway.takes = 1.0
    engines = [_another_process() for _ in range(4)]
    answers = [engine.communicate(timeout=60)[0].strip() for engine in engines]
    assert answers == [str(gateway.models)] * 4
    assert len(gateway.asked) == 1

    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(lambda _: account_login.gateway_models("slk_one"), range(8)))
    assert len(gateway.asked) == 1


def test_another_sign_in_and_an_old_list_are_asked_for_anew(gateway, monkeypatch) -> None:
    account_login.gateway_models("slk_one")
    account_login.gateway_models("slk_two")
    account_login.gateway_models("slk_two")
    assert gateway.asked == ["Bearer slk_one", "Bearer slk_two"]

    monkeypatch.setattr(account_model_list, "_KEEP_S", 0.0)
    gateway.models = ["new"]
    assert account_login.gateway_models("slk_two") == ["new"]


@pytest.mark.parametrize("status, answer", [(401, []), (403, []), (429, None), (503, None)])
def test_a_refusal_or_failure_is_never_kept(gateway, status, answer) -> None:
    gateway.status = status
    assert account_login.gateway_models("slk_one") == answer
    gateway.status = 200
    assert account_login.gateway_models("slk_one") == gateway.models


def _billing(*models: str) -> dict:
    rows = [{"model": model} for model in models]
    return {"paid": {"credit_unit_version": "paid-base-display-v1", "models": rows}}


def test_a_changed_plan_asks_again_and_a_model_that_is_pending_only_once(
    gateway, monkeypatch
) -> None:
    monkeypatch.setattr(account_login, "load_persisted_profile_keys", lambda: {"alysis": "slk_x"})
    monkeypatch.setattr("alysis_code.account_images.picture_models", lambda key: frozenset())

    def available(*models: str) -> dict[str, bool]:
        billing = account_login.billing_with_model_availability(AppConfig(), _billing(*models))
        return {row["model"]: row["available"] for row in billing["paid"]["models"]}

    assert available("thinker") == {"thinker": True}
    gateway.models.append("bigger")
    assert available("thinker", "bigger", "soon") == {
        "thinker": True,
        "bigger": True,
        "soon": False,
    }
    assert len(gateway.asked) == 2
    available("thinker", "bigger", "soon")
    assert len(gateway.asked) == 2


def test_nobody_waits_long_for_someone_else(gateway, monkeypatch) -> None:
    monkeypatch.setattr(account_model_list, "_WAIT_S", 0.1)
    gateway.takes = 0.6
    with ThreadPoolExecutor(3) as pool:
        started = time.monotonic()
        answers = list(pool.map(lambda _: account_login.gateway_models("slk_one"), range(3)))
    assert answers == [gateway.models] * 3
    assert time.monotonic() - started < 1.5
    # Each finished turn is given back.
    account_model_list.forget_model_lists()
    assert account_login.gateway_models("slk_one") == gateway.models
