"""Where a model's provider doesn't allow it (GPT-6 Luna and Claude Haiku in China, for one), a new
account starts on a model it can use there, owls on Auto think with one, and a refusal says why.

The account service leaves such models out of the account's list and refuses a request for one.
Every key and account here is made up.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from alysis_code import account_login
from alysis_code.acp.owl_routes import worker_models
from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.ai_sources import AUTO, MAXI, AiSource, Choice, PlanModel, route_plan
from alysis_code.bots import failures
from alysis_code.config import load_config
from alysis_code.crash_diagnostics import build_error_event_fields
from alysis_code.llm.openai_compat import OpenAICompatClient, alysis_not_offered_here
from alysis_code.llm.types import LLMError
from alysis_code.owls_failures import ErrorCause, exception_facts, model_cause

_KEY = "slk_test-region-0000-1111"
_DEVICE_CODE = "device-code-region"

# The gateway's words, for answers and for pictures.
_HERE = (
    "This model is not included in the models we can offer in your country or region, because the "
    "company that provides it does not support it there. Choose another model with /model. No "
    "credits were charged."
)
_IMAGES_HERE = (
    "This model is not included in the models that can read images in your country or region. "
    "Choose a model that reads images itself, or send the message without images. No credits were "
    "charged."
)
_PICTURES_HERE = (
    "Pictures are not available in your country or region, because the company that provides the "
    "picture model does not support it there. Nothing was charged."
)
_OUTSIDE_PLAN = (
    "This model is not available on your Alysis hosted plan. Choose another model with /model."
)


def _refusal(message: str, code: str = "model_not_allowed", status: int = 403) -> LLMError:
    return OpenAICompatClient._error_from_response(
        httpx.Response(status, json={"error": {"code": code, "message": message}})
    )


def _row(model: str, unavailable: str | None = None) -> dict[str, Any]:
    return {"model": model, "label": model, "unavailable": unavailable}


# ---------------------------------------------------------------- the model a new account starts on

_FREE_ANYWHERE = [_row("glm-5.3-flash"), _row("gpt-6-luna"), _row("claude-haiku-5-5")]
_ALPHA_IN_CHINA = [
    _row("glm-5.3-flash"),
    _row("gpt-6-luna", "pending"),
    _row("claude-haiku-5-5", "pending"),
    _row("deepseek-v4.1-flash"),
    _row("minimax-m3.1-flash"),
]


@pytest.mark.parametrize(
    ("rows", "starts_on"),
    [
        # Free elsewhere, and a paid plan elsewhere: GPT-6 Luna as before.
        (_FREE_ANYWHERE, "gpt-6-luna"),
        ([_row("glm-5.3-flash"), _row("gpt-6-luna"), _row("deepseek-v4.1-flash")], "gpt-6-luna"),
        # Free in China: the gateway lists only what may be used there.
        ([_row("glm-5.3-flash")], "glm-5.3-flash"),
        # A paid plan in China: the first model of the plan's list that is open there.
        (_ALPHA_IN_CHINA, "glm-5.3-flash"),
        ([_row("gpt-6-luna", "pending"), _row("deepseek-v4.1-flash")], "deepseek-v4.1-flash"),
        # Where only OpenAI refuses (Guam, for one), Free starts on its first other model.
        ([_row("glm-5.3-flash"), _row("claude-haiku-5-5")], "glm-5.3-flash"),
        # Nothing is known for sure: Luna, and the first answer says what to do.
        (None, "gpt-6-luna"),
        ([], "gpt-6-luna"),
        ([_row("gpt-6-luna", "pending"), _row("glm-5.3-flash", "pending")], "gpt-6-luna"),
        ([_row("glm-5.3-flash"), _row("gpt-6-luna", "unchecked")], "gpt-6-luna"),
    ],
)
def test_a_new_account_starts_on_a_model_it_can_use_where_it_is(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]] | None, starts_on: str
) -> None:
    asked: list[str] = []

    def catalog(key: str) -> list[dict[str, Any]] | None:
        asked.append(key)
        return rows

    monkeypatch.setattr(account_login, "account_model_catalog", catalog)
    assert account_login._starting_model(_KEY) == starts_on
    assert asked == [_KEY]


def test_a_list_that_fails_never_fails_the_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_key: str) -> None:
        raise RuntimeError("the list broke")

    monkeypatch.setattr(account_login, "account_model_catalog", broken)
    assert account_login._starting_model(_KEY) == "gpt-6-luna"


class _Service:
    """The account service in a place where only GLM 5.3 Flash may be used: device sign-in, the
    gateway's listing, and nothing else (account status and pictures aren't there)."""

    def __init__(self, listing: list[str]) -> None:
        self.listings = 0
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # noqa: A002
                return

            def _reply(self, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.endswith("/llm/v1/models"):
                    assert self.headers.get("Authorization") == f"Bearer {_KEY}"
                    outer.listings += 1
                    self._reply({"data": [{"id": model} for model in listing]})
                    return
                self.send_error(404)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                self.rfile.read(length)
                if self.path.endswith("/device-code"):
                    self._reply(
                        {
                            "device_code": _DEVICE_CODE,
                            "user_code": "WXYZ-1234",
                            "verification_url": "https://example.test/activate",
                            "verification_url_complete": "https://example.test/activate?c=1",
                            "interval": 0,
                            "expires_in": 900,
                        }
                    )
                    return
                if self.path.endswith("/device-token"):
                    self._reply({"status": "approved", "key": _KEY})
                    return
                self.send_error(404)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}/functions/v1"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def service_here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Service]:
    service = _Service(["glm-5.3-flash"])
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", service.url)
    for name in ("ALYSIS_GATEWAY_URL", "ALYSIS_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    try:
        yield service
    finally:
        service.close()


def test_signing_in_where_luna_is_refused_starts_on_the_model_offered_there(
    service_here: _Service,
) -> None:
    result = account_login.login(load_config(), browser_opener=lambda _url: True, timeout_s=10)
    assert result.model == "glm-5.3-flash"
    assert load_config().model == "glm-5.3-flash"
    assert service_here.listings == 1


def test_signing_in_again_keeps_the_model_and_asks_for_no_list(service_here: _Service) -> None:
    from dataclasses import replace

    from alysis_code.config import save_config
    from alysis_code.profiles import add_profile, get_profile

    account_login.login(load_config(), browser_opener=lambda _url: True, timeout_s=10)
    cfg = load_config()
    add_profile(cfg, replace(get_profile(cfg, "alysis"), default_model="minimax-m3.1-flash"))
    save_config(cfg)
    listings = service_here.listings

    again = account_login.login(load_config(), browser_opener=lambda _url: True, timeout_s=10)
    assert again.model == "minimax-m3.1-flash"
    assert service_here.listings == listings


@pytest.mark.parametrize(
    ("saved", "listing", "starts_on"),
    [
        # Setup in the terminal saves Luna before the sign-in and asks nobody about it.
        ("gpt-6-luna", ["glm-5.3-flash"], "glm-5.3-flash"),
        ("gpt-6-luna", ["glm-5.3-flash", "gpt-6-luna"], "gpt-6-luna"),
        # Any other saved model is the person's own choice.
        ("minimax-m3.1-flash", ["glm-5.3-flash"], "minimax-m3.1-flash"),
    ],
)
def test_a_model_that_setup_saved_unasked_is_no_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: str, listing: list[str], starts_on: str
) -> None:
    from dataclasses import replace

    from alysis_code.config import save_config
    from alysis_code.profile_presets import get_preset, make_profile_from_preset
    from alysis_code.profiles import add_profile, set_active_profile

    service = _Service(listing)
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "Ρυθμίσεις"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", service.url)
    monkeypatch.delenv("ALYSIS_GATEWAY_URL", raising=False)
    try:
        cfg = load_config()
        add_profile(
            cfg, replace(make_profile_from_preset(get_preset("alysis")), default_model=saved)
        )
        set_active_profile(cfg, "alysis")
        save_config(cfg)
        result = account_login.login(
            cfg,
            browser_opener=lambda _url: True,
            timeout_s=10,
            choose_source=True,
            model_chosen=False,
        )
    finally:
        service.close()
    assert result.model == cfg.model == load_config().model == starts_on


def test_luna_chosen_by_the_person_stays_where_it_is_refused(service_here: _Service) -> None:
    from dataclasses import replace

    from alysis_code.config import save_config
    from alysis_code.profile_presets import get_preset, make_profile_from_preset
    from alysis_code.profiles import add_profile

    cfg = load_config()
    luna = replace(make_profile_from_preset(get_preset("alysis")), default_model="gpt-6-luna")
    add_profile(cfg, luna)
    save_config(cfg)
    again = account_login.login(cfg, browser_opener=lambda _url: True, timeout_s=10)
    assert again.model == "gpt-6-luna"
    assert service_here.listings == 0


# ------------------------------------------------------------------------------- the refusal's kind


@pytest.mark.parametrize(
    ("message", "what"),
    [
        (_HERE, "not_offered_here"),
        # The chosen model still answers there without the pictures.
        (_IMAGES_HERE, "images_not_read_here"),
        (_PICTURES_HERE, "not_offered_here"),
    ],
)
def test_a_refusal_where_the_person_is_is_told_from_one_outside_the_plan(
    message: str, what: str
) -> None:
    refused = _refusal(message)
    assert alysis_not_offered_here(refused) == what
    wrapped = LLMError("LLM request failed")
    wrapped.__cause__ = refused
    assert build_error_event_fields(wrapped)["model_failure"] == what
    for structured in (False, True):
        facts = exception_facts(wrapped, structured=structured)
        assert facts["code"] == f"model_{what}"
        # Waiting changes nothing; another model can answer.
        assert model_cause(facts, "plan") == ErrorCause.PROVIDER_NOT_CONNECTED
        assert message not in repr(facts)
    assert failures.classify(wrapped, account=True, transient=False) == {
        "kind": failures.MODEL,
        "status": 403,
        "code": f"model_{what}",
    }


@pytest.mark.parametrize(
    ("message", "title", "body"),
    [
        (_HERE, "title.modelNotOfferedHere", "body.chooseModel"),
        (_IMAGES_HERE, "title.imagesNotReadHere", "body.chooseModelForImages"),
        (_OUTSIDE_PLAN, "title.providerNotConnected", "body.chooseModel"),
    ],
)
def test_an_owl_says_that_its_model_is_not_offered_where_the_person_is(
    message: str, title: str, body: str
) -> None:
    frames: list[dict[str, Any]] = []
    owl = OwlTurnStream(("turn", "owl"), frames.append, model_route="plan")
    facts = json.loads(json.dumps(exception_facts(_refusal(message), structured=True)))
    owl.fail(model_cause(facts, owl.model_route), facts=facts)

    failed = frames[-1]["event"]
    assert failed["type"] == "turn.failed" and failed["cause"] == "providerNotConnected"
    assert failed["copy"] == {
        "title": {"key": title},
        "body": {"key": body},
        "action": {"key": "action.chooseModel"},
    }
    assert ("country or region" in failed["reason"]) == (message != _OUTSIDE_PLAN)
    assert failed["next"] == {"label": "Choose a model", "action": "modelAccess"}
    assert failed["retryable"] is False


@pytest.mark.parametrize(
    ("message", "code", "status"),
    [
        (_OUTSIDE_PLAN, "model_not_allowed", 403),
        (_HERE, "permission_denied", 403),
        (_HERE, "rate_limit_exceeded", 429),
        ("This model is not included in your plan.", "model_not_allowed", 403),
    ],
)
def test_other_refusals_keep_their_own_kind(message: str, code: str, status: int) -> None:
    refused = _refusal(message, code, status)
    assert not alysis_not_offered_here(refused)
    assert build_error_event_fields(refused).get("model_failure") != "not_offered_here"
    for structured in (False, True):
        assert exception_facts(refused, structured=structured)["code"] != "model_not_offered_here"
    assert failures.classify(refused, account=True, transient=False).get("code") != (
        "model_not_offered_here"
    )
    assert not alysis_not_offered_here(ValueError(_HERE))


# --------------------------------------------------------------------- owls on Auto, by plan and place

_ECONOMY = {"input": 15, "output": 50}


def _offered(
    plan_id: str | None,
    *models: str,
    images: tuple[str, ...] = (),
    prices: dict[str, dict[str, int]] | None = None,
) -> AiSource:
    """The plan's models the account can use where it is, at their tiers (live, 30 Dec 2026)."""
    tiers = {
        "gpt-6-luna": ("economy", {"input": 10, "output": 50}),
        "claude-haiku-5-5": ("economy", {"input": 10, "output": 50}),
        "glm-5.3-flash": ("economy", _ECONOMY),
        "nemotron-3.5-super-vl": ("economy", _ECONOMY),
        "minimax-m3.1-flash": ("economy", {"input": 15, "output": 60}),
        "deepseek-v4.1-flash": ("economy", {"input": 30, "output": 120}),
        "gpt-6.1-terra": ("standard", {"input": 125, "output": 1000}),
        "kimi-k3": ("standard", {"input": 300, "output": 1500}),
        "mistral-large-4": ("standard", {"input": 70, "output": 210}),
        "claude-sonnet-5-5": ("premium", {"input": 200, "output": 1000}),
    }
    return AiSource(
        "alysis",
        "plan",
        "Alysis",
        tuple(
            PlanModel(
                model,
                model,
                tier=tiers[model][0] if plan_id else None,
                plan_id=plan_id,
                reads_images=model in images,
                rates=(prices or {}).get(model, tiers[model][1]) if plan_id else None,
            )
            for model in models
        ),
        models[0],
    )


_CHINA_ALPHA = (
    "glm-5.3-flash",
    "deepseek-v4.1-flash",
    "minimax-m3.1-flash",
    "kimi-k3",
    "mistral-large-4",
    "nemotron-3.5-super-vl",
)


@pytest.mark.parametrize(
    ("plan", "model"),
    [
        # Elsewhere, AL's rule: owl chats on Auto stay on GPT-6 Luna.
        (_offered("plan_5", "glm-5.3-flash", "gpt-6-luna", "claude-haiku-5-5"), "gpt-6-luna"),
        (_offered("plan_15", "glm-5.3-flash", "gpt-6-luna", "deepseek-v4.1-flash"), "gpt-6-luna"),
        # Where Luna is refused but Claude Haiku isn't: Haiku, as before.
        (
            _offered("plan_5", "glm-5.3-flash", "claude-haiku-5-5", "nemotron-3.5-super-vl"),
            "claude-haiku-5-5",
        ),
        # China, Alpha: GLM 5.3 Flash by name, not because it ties on price with Nemotron.
        (_offered("plan_5", *_CHINA_ALPHA), "glm-5.3-flash"),
        (_offered("plan_5", "nemotron-3.5-super-vl", "glm-5.3-flash", "kimi-k3"), "glm-5.3-flash"),
        # ... and still where another of its models becomes cheaper.
        (
            _offered(
                "plan_5", *_CHINA_ALPHA, prices={"minimax-m3.1-flash": {"input": 5, "output": 5}}
            ),
            "glm-5.3-flash",
        ),
        # China, Pro: DeepSeek V4.1 Flash, Pro's own alternate, before the last resort.
        (_offered("plan_15", *_CHINA_ALPHA, "claude-sonnet-5-5"), "deepseek-v4.1-flash"),
        # China, Free: the first model the gateway lists there.
        (_offered(None, "glm-5.3-flash"), "glm-5.3-flash"),
    ],
)
def test_owls_on_auto_think_with_a_model_offered_where_the_person_is(
    plan: AiSource, model: str
) -> None:
    assert route_plan(plan, AUTO) == model


def test_a_picture_in_china_goes_to_the_last_resort_that_reads_it() -> None:
    plan = _offered("plan_5", *_CHINA_ALPHA, images=("glm-5.3-flash", "minimax-m3.1-flash"))
    assert route_plan(plan, AUTO, images=True) == "glm-5.3-flash"


def test_maxi_and_the_owls_helpers_are_unchanged_by_the_last_resort() -> None:
    elsewhere = _offered("plan_5", "glm-5.3-flash", "gpt-6-luna", "claude-haiku-5-5")
    helpers = worker_models(Choice(AUTO, elsewhere, "gpt-6-luna"))
    assert [one.id for one in helpers] == ["gpt-6-luna", "claude-haiku-5-5"]
    china = _offered("plan_15", *_CHINA_ALPHA)
    helpers = worker_models(Choice(AUTO, china, "deepseek-v4.1-flash"))
    assert [one.id for one in helpers] == ["deepseek-v4.1-flash"]
    assert route_plan(_offered("plan_5", *_CHINA_ALPHA), MAXI) != "glm-5.3-flash"
