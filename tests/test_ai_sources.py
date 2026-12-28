"""The AI sources an agent can think with: which are connected, and which model a pick runs on.

Every key and account here is made up; nothing reads a real one or the network.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from alysis_code import account_login, ai_sources
from alysis_code.account_model_list import forget_model_lists
from alysis_code.ai_sources import (
    AUTO,
    MAXI,
    AiSource,
    AiSources,
    ModelNotOffered,
    PlanModel,
    SourceCatalog,
    SourceModel,
    SourceNotConnected,
    credits_spent,
    route_plan,
)
from alysis_code.config import (
    load_config,
    save_config,
    save_persisted_api_key,
    save_persisted_profile_key,
)
from alysis_code.profiles import ProfileSpec, add_profile, set_active_profile


def _model(
    name: str, tier: str | None, rate: int | None, *, images: bool = False, output: int = 0
) -> PlanModel:
    rates = (
        None
        if rate is None
        else {"input": rate, "cached_input": rate // 10, "cache_write": rate, "output": output}
    )
    return PlanModel(name, name.upper(), tier=tier, reads_images=images, rates=rates)


def _plan(*models: SourceModel, default: str = "") -> AiSource:
    return AiSource("alysis", "plan", "Alysis", tuple(models), default)


_OPENAI = AiSource("openai", "key", "OpenAI", (SourceModel("m/one", "One"),), "m/one")
_CHATGPT = AiSource("chatgpt", "account", "ChatGPT", (SourceModel("c", "C"),), "c")

TIERED = _plan(
    _model("small", "economy", 10),
    _model("tiny", "economy", 5),
    _model("seeing", "economy", 20, images=True),
    _model("big", "frontier", 900, images=True),
    _model("medium", "standard", 100),
)


@pytest.mark.parametrize(
    ("pick", "images", "model"),
    [(AUTO, False, "tiny"), (AUTO, True, "seeing"), (MAXI, False, "medium"), (MAXI, True, "big")],
)
def test_auto_and_maxi_follow_the_plans_own_tiers_and_prices(
    pick: str, images: bool, model: str
) -> None:
    assert route_plan(TIERED, pick, images=images) == model


def test_a_plan_without_tiers_is_split_at_the_middle_of_its_prices() -> None:
    plan = _plan(_model("c", None, 30), _model("a", None, 10), _model("d", None, 40))
    assert route_plan(plan, AUTO) == "a"
    assert route_plan(plan, MAXI) == "d"


def test_one_price_for_everything_has_no_maxi() -> None:
    plan = _plan(_model("a", None, 10), _model("b", None, 10))
    assert route_plan(plan, AUTO) == "a"
    assert route_plan(plan, MAXI) is None
    assert AiSources((plan,)).offers_maxi() is False


def test_a_plan_whose_prices_are_unknown_runs_its_default_model() -> None:
    plan = _plan(SourceModel("x", "X"), SourceModel("y", "Y"), default="y")
    assert route_plan(plan, AUTO) == "y"
    assert route_plan(plan, MAXI) is None


def test_a_picture_goes_to_a_model_that_reads_them_wherever_the_plan_has_one() -> None:
    plan = _plan(_model("small", "economy", 1), _model("big", "standard", 9, images=True))
    assert route_plan(plan, AUTO, images=True) == "big"
    # No model reads them: the engine tells the model what it was given instead.
    blind = _plan(_model("small", "economy", 1), _model("big", "standard", 9))
    assert route_plan(blind, AUTO, images=True) == "small"
    assert route_plan(blind, MAXI, images=True) == "big"


def test_an_agent_starts_on_the_plan_then_on_what_the_person_uses() -> None:
    assert AiSources((TIERED, _OPENAI), active="openai").first().value == AUTO
    assert AiSources((_CHATGPT, _OPENAI), active="openai").first().value == "openai::m/one"
    assert AiSources((_CHATGPT, _OPENAI), active="gone").first().value == "chatgpt::c"
    with pytest.raises(SourceNotConnected):
        AiSources(()).first()


def test_a_pick_runs_on_the_source_it_names_and_on_no_other() -> None:
    sources = AiSources((TIERED, _OPENAI))
    assert sources.pick("openai::m/one").source is _OPENAI
    assert sources.pick("big").source is TIERED
    # A model someone typed on their own key: the provider decides.
    assert sources.pick("openai::brand-new").model == "brand-new"
    for value in ("chatgpt::c", "anthropic::big"):
        with pytest.raises(SourceNotConnected):
            sources.pick(value)
    for value in ("m/one", "alysis::big", "openai::"):
        with pytest.raises(ModelNotOffered):
            sources.pick(value)
    # Signed out of Alysis: a plan model is never run on someone's own key.
    for value in (AUTO, MAXI, "big"):
        with pytest.raises(SourceNotConnected):
            AiSources((_OPENAI,), active="openai").pick(value)


def test_credits_are_counted_at_the_plans_rates_and_never_guessed() -> None:
    plan = _plan(_model("a", "economy", 1_000_000, output=3_000_000))
    row = {
        "model": "a",
        "prompt_tokens": 100,
        "cache_read_input_tokens": 40,
        "cache_creation_input_tokens": 10,
        "completion_tokens": 7,
    }
    # 50 fresh + 40 cached at a tenth + 10 written + 7 out at three times.
    assert credits_spent(plan, [], [row]) == 50 + 4 + 10 + 21
    assert credits_spent(plan, [row], [row]) == 0
    assert credits_spent(plan, [], [row, {"model": "unknown", "prompt_tokens": 1}]) is None
    assert credits_spent(_OPENAI, [], [row]) is None


# What is connected ------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    for name in ("ALYSIS_API_KEY", "OPENAI_API_KEY", "MADE_UP_KEY"):
        monkeypatch.delenv(name, raising=False)


def _add(*profiles: ProfileSpec, active: str | None = None) -> None:
    cfg = load_config()
    for profile in profiles:
        add_profile(cfg, profile)
    if active:
        set_active_profile(cfg, active)
    save_config(cfg)


_ALYSIS = ProfileSpec(name="alysis", base_url="https://gateway.example.test/v1")
_MINE = ProfileSpec(
    name="mine",
    base_url="https://api.example.test/v1",
    api_key_env="MADE_UP_KEY",
    default_model="μ",
)


def _connected() -> list[tuple[str, str]]:
    return [(one.profile.name, one.kind) for one in ai_sources.connections()]


def test_only_a_source_with_its_own_sign_in_or_key_is_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(_ALYSIS, _MINE, active="mine")
    assert _connected() == []
    # A key saved for no provider in particular isn't this one's, even while it is the active one.
    save_persisted_api_key("sk-unscoped")
    monkeypatch.setenv("ALYSIS_API_KEY", "sk-generic")
    assert _connected() == []
    monkeypatch.setenv("MADE_UP_KEY", "sk-from-its-own-variable")
    assert _connected() == [("mine", "key")]
    monkeypatch.delenv("MADE_UP_KEY")
    save_persisted_profile_key("mine", "sk-saved")
    save_persisted_profile_key("alysis", "slk_made_up")
    assert _connected() == [("alysis", "plan"), ("mine", "key")]


def test_an_app_hears_that_an_ai_is_connected_without_an_alysis_account() -> None:
    from alysis_code.cli_impl.commands.root import _whoami_payload

    _add(_MINE, active="mine")
    assert _whoami_payload(load_config())["ai_connected"] is False
    save_persisted_profile_key("mine", "sk-saved")
    payload = _whoami_payload(load_config())
    assert (payload["authenticated"], payload["ai_connected"]) == (False, True)
    assert "sk-saved" not in str(payload)


def test_an_account_is_connected_while_it_is_signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    from alysis_code.provider_auth import store

    cfg = load_config()
    add_profile(
        cfg,
        ProfileSpec(
            name="chatgpt-codex", auth_provider="openai-codex", base_url="https://x.example.test/v1"
        ),
        allow_auth_profile_update=True,
    )
    save_config(cfg)
    monkeypatch.setattr(store, "load_provider_token", lambda _id: None)
    assert _connected() == []
    monkeypatch.setattr(store, "load_provider_token", lambda _id: object())
    assert _connected() == [("chatgpt-codex", "account")]


def test_two_keys_for_one_provider_are_told_apart() -> None:
    _add(
        ProfileSpec(name="work", base_url="https://api.example.test/v1"),
        ProfileSpec(name="home", base_url="https://api.example.test/v1"),
    )
    save_persisted_profile_key("work", "sk-one")
    save_persisted_profile_key("home", "sk-two")
    names = [one.name for one in ai_sources.connections()]
    assert len(set(names)) == 2


def test_the_plans_models_come_from_its_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    _add(_ALYSIS)
    save_persisted_profile_key("alysis", "slk_made_up")
    rates = {"input": 1, "cached_input": 1, "cache_write": 1, "output": 2}
    rows = [
        {
            "model": "a",
            "label": "Model A",
            "unavailable": None,
            "plan": {"price_tier": "economy", "microusd_per_million": rates, "image_input": "none"},
        },
        {
            "model": "b",
            "label": "Model B",
            "unavailable": None,
            "plan": {
                "price_tier": "premium",
                "microusd_per_million": {**rates, "output": 9},
                "input_modalities": ["text", "image"],
            },
        },
        {"model": "soon", "label": "Soon", "unavailable": "pending", "plan": {}},
    ]
    monkeypatch.setattr(account_login, "account_model_rows", lambda _key: rows)
    sources = ai_sources.read_sources()
    assert [one.id for one in sources.plan.models] == ["a", "b"]
    assert sources.pick(AUTO).model == "a"
    assert sources.pick(AUTO, images=True).model == "b"
    assert sources.pick(MAXI).model == "b"


def test_partial_listing_only_routes_confirmed_models(monkeypatch: pytest.MonkeyPatch) -> None:
    _add(_ALYSIS)
    save_persisted_profile_key("alysis", "fixture-account")
    rows = [
        {"model": "open", "label": "Διαθέσιμο", "unavailable": None, "plan": {}},
        {"model": "unverified", "label": "未確認", "unavailable": "unchecked", "plan": {}},
        {"model": "soon", "label": "Soon", "unavailable": "pending", "plan": {}},
    ]
    monkeypatch.setattr(account_login, "account_model_rows", lambda _key: rows)
    sources = ai_sources.read_sources()
    assert [model.id for model in sources.plan.models] == ["open"]
    assert sources.pick("open").model == "open"
    for model in ("unverified", "soon"):
        with pytest.raises(ModelNotOffered):
            sources.pick(model)


def test_a_list_that_is_slow_or_broken_never_holds_up_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(_ALYSIS, _MINE)
    save_persisted_profile_key("alysis", "slk_made_up")
    save_persisted_profile_key("mine", "sk-made-up")
    release = threading.Event()
    monkeypatch.setattr(account_login, "account_model_rows", lambda _key: release.wait(30) and None)
    started = time.monotonic()
    sources = ai_sources.read_sources(seconds=0.2)
    release.set()
    assert time.monotonic() - started < 10
    assert [(one.profile, [m.id for m in one.models]) for one in sources.sources] == [
        ("alysis", []),
        ("mine", ["μ"]),
    ]
    assert sources.plan.discovery_incomplete
    with pytest.raises(ModelNotOffered):
        sources.pick("some-model")


@pytest.mark.parametrize("answer", ["fails", "slow", "empty", "full"])
def test_an_account_list_that_was_not_read_says_so(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    from alysis_code import provider_auth
    from alysis_code.provider_auth import store

    cfg = load_config()
    add_profile(
        cfg,
        ProfileSpec(
            name="chatgpt-codex",
            auth_provider="openai-codex",
            base_url="https://x.example.test/v1",
            default_model="std",
        ),
        allow_auth_profile_update=True,
    )
    save_config(cfg)
    _add(_MINE)
    save_persisted_profile_key("mine", "sk-made-up")
    monkeypatch.setattr(store, "load_provider_token", lambda _id: object())
    effort = provider_auth.ProviderReasoningEffort("medium", "Medium")
    release = threading.Event()

    class Account:
        display_name = "ChatGPT"

        def route_credential_scope(self):
            return "first-sign-in"

        def list_models(self):
            if answer == "fails":
                raise provider_auth.ProviderAuthError("Could not load models.")
            if answer == "slow":
                release.wait(30)
            if answer != "full":
                return ()
            return (provider_auth.ProviderModel("std", "Std", reasoning_efforts=(effort,)),)

    monkeypatch.setattr(provider_auth, "create_provider_auth", lambda _id: Account())
    try:
        sources = ai_sources.read_sources(seconds=0.2 if answer == "slow" else 10)
    finally:
        release.set()
    account = sources.get("chatgpt-codex")
    assert [model.id for model in account.models] == ["std"]
    assert account.discovery_incomplete is (answer != "full")
    assert account.models[0].efforts == (("medium",) if answer == "full" else ())
    # A key's models are the ones this computer knows, so there is nothing left to read.
    assert sources.get("mine").discovery_incomplete is False


class _SlowAccount:
    """A ChatGPT account on a busy computer: ``answers`` holds what each read brings, and an
    Event is a read that only answers once it is set."""

    display_name = "ChatGPT"
    sign_in = "first-sign-in"

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.reads = 0

    def route_credential_scope(self):
        return self.sign_in

    def list_models(self):
        from alysis_code import provider_auth

        self.reads += 1
        answer = self.answers.pop(0)
        if isinstance(answer, threading.Event):
            answer.wait(30)
        elif isinstance(answer, Exception):
            raise answer
        effort = provider_auth.ProviderReasoningEffort("medium", "Medium")
        return tuple(
            provider_auth.ProviderModel(model, model, reasoning_efforts=(effort,))
            for model in ("std", "другая")
        )


@pytest.fixture
def slow_account(monkeypatch: pytest.MonkeyPatch):
    from alysis_code import provider_auth
    from alysis_code.provider_auth import store

    cfg = load_config()
    profile = ProfileSpec(
        name="chatgpt-codex",
        auth_provider="openai-codex",
        base_url="https://x.example.test/v1",
        default_model="std",
    )
    add_profile(cfg, profile, allow_auth_profile_update=True)
    save_config(cfg)
    monkeypatch.setattr(store, "load_provider_token", lambda _id: object())

    def signed_in(*answers) -> _SlowAccount:
        account = _SlowAccount(*answers)
        monkeypatch.setattr(provider_auth, "create_provider_auth", lambda _id: account)
        return account

    return signed_in


def test_an_account_list_that_comes_late_is_used_at_the_next_look(slow_account) -> None:
    late = threading.Event()
    account = slow_account(late)
    logged: list[str] = []
    catalog = SourceCatalog(clock=lambda: 0.0, read_seconds=0.1, log=logged.append)
    try:
        first = catalog.sources().get("chatgpt-codex")
        assert first.discovery_incomplete and [m.id for m in first.models] == ["std"]
        assert catalog.sources().get("chatgpt-codex") == first  # nobody waits for it again
    finally:
        reader = catalog._pending["chatgpt-codex:first-sign-in"]
        late.set()
    reader.result(timeout=10)
    read = catalog.sources().get("chatgpt-codex")
    assert not read.discovery_incomplete and account.reads == 1
    assert [(m.id, m.efforts) for m in read.models] == [
        ("std", ("medium",)),
        ("другая", ("medium",)),
    ]
    assert logged == ["the models of chatgpt-codex were not read: no answer within 0.1 seconds"]


def test_an_account_keeps_its_last_list_when_a_later_read_fails(slow_account) -> None:
    broken = RuntimeError("Κωδικός: sk-made-up")
    account = slow_account(None, broken, broken)
    now = [0.0]
    logged: list[str] = []
    catalog = SourceCatalog(clock=lambda: now[0], log=logged.append)
    good = catalog.sources().get("chatgpt-codex")
    now[0] = 301
    kept = catalog.sources().get("chatgpt-codex")
    assert kept.discovery_incomplete and kept.models == good.models
    assert len(logged) == 1 and "RuntimeError in list_models, line " in logged[0]
    assert "sk-made-up" not in logged[0] and "Κωδικός" not in logged[0]
    # Another sign-in is another account: it never shows the previous one's models.
    account.sign_in = "second-sign-in"
    now[0] = 400
    assert [m.id for m in catalog.sources().get("chatgpt-codex").models] == ["std"]


def test_an_unread_account_list_is_asked_for_again_soon() -> None:
    from dataclasses import replace

    reads = iter(
        (AiSources((replace(_CHATGPT, discovery_incomplete=True),)), AiSources((_CHATGPT,)))
    )
    now = [0.0]
    catalog = SourceCatalog(
        read=lambda: next(reads),
        connected=lambda: frozenset({_CHATGPT.profile}),
        clock=lambda: now[0],
    )
    assert catalog.sources().get("chatgpt").discovery_incomplete
    now[0] = 10  # not at every message: a source that doesn't answer would hold each of them up
    assert catalog.sources().get("chatgpt").discovery_incomplete
    now[0] = 31
    assert not catalog.sources().get("chatgpt").discovery_incomplete
    now[0] = 200
    assert catalog.sources().get("chatgpt") == _CHATGPT


def test_the_list_is_read_again_when_a_source_is_connected_and_from_time_to_time() -> None:
    connected = {"alysis"}
    reads: list[int] = []
    now = [0.0]

    def read() -> AiSources:
        reads.append(1)
        return AiSources(tuple(s for s in (TIERED, _OPENAI) if s.profile in connected))

    catalog = SourceCatalog(
        read=read, connected=lambda: frozenset(connected), keep_seconds=60, clock=lambda: now[0]
    )
    catalog.sources()
    catalog.sources()
    assert len(reads) == 1
    connected.add("openai")
    assert catalog.sources().get("openai") is not None and len(reads) == 2
    now[0] = 61
    catalog.sources()
    assert len(reads) == 3
    connected.discard("openai")
    with pytest.raises(SourceNotConnected, match="OpenAI"):
        catalog.require(_OPENAI)
    catalog.require(TIERED)


@pytest.mark.parametrize("recovers", [False, True])
def test_a_vanished_listing_gets_one_fresh_read_without_reusing_old_routes(recovers):
    full = AiSources((TIERED,))
    empty = AiSources((AiSource(TIERED.profile, TIERED.kind, TIERED.name),))
    after = full if recovers else empty
    reads = iter((full, empty, after))
    now = [0.0]
    catalog = SourceCatalog(
        read=lambda: next(reads),
        connected=lambda: frozenset({TIERED.profile}),
        keep_seconds=60,
        clock=lambda: now[0],
    )
    assert catalog.sources() == full
    now[0] += 61
    missing = catalog.sources()
    assert missing == empty and missing.previous_plan is None
    with pytest.raises(ModelNotOffered):
        missing.pick(TIERED.models[0].id)
    assert catalog.sources() == after
    assert catalog.sources() == after
    assert next(reads, None) is None


def test_a_source_that_never_had_models_is_still_kept():
    empty = AiSources((AiSource(TIERED.profile, TIERED.kind, TIERED.name),))
    reads = iter((empty,))
    catalog = SourceCatalog(read=lambda: next(reads), connected=lambda: frozenset({TIERED.profile}))
    assert catalog.sources() == empty
    assert catalog.sources() == empty


def test_plan_discovery_overlaps_independent_lookups_and_distinguishes_empty(monkeypatch):
    from types import SimpleNamespace

    from alysis_code import account_images

    rendezvous = threading.Barrier(3, timeout=1)

    def answer(value):
        rendezvous.wait()
        return value

    status = SimpleNamespace(
        billing={
            "paid": {"credit_unit_version": "paid-base-display-v1", "models": [{"model": "a"}]}
        }
    )
    monkeypatch.setattr(account_login, "gateway_models", lambda key, **kw: answer(["a"]))
    monkeypatch.setattr(account_login, "fetch_trial_status", lambda cfg, key: answer(status))
    monkeypatch.setattr(account_images, "picture_models", lambda key: answer(frozenset()))
    assert [m.id for m in ai_sources._plan_models("fixture")] == ["a"]

    monkeypatch.setattr(account_images, "picture_models", lambda key: frozenset())
    monkeypatch.setattr(account_login, "fetch_trial_status", lambda cfg, key: status)
    monkeypatch.setattr(account_login, "gateway_models", lambda key, **kw: None)
    assert ai_sources._plan_models("fixture") is None
    monkeypatch.setattr(account_login, "gateway_models", lambda key, **kw: [])
    assert ai_sources._plan_models("fixture") == ()
    monkeypatch.setattr(account_login, "gateway_models", lambda key, **kw: ["a"])
    monkeypatch.setattr(account_login, "fetch_trial_status", lambda cfg, key: None)
    assert ai_sources._plan_models("fixture") is None


def test_discovery_recovers_late_response_without_duplicate_requests_or_account_leak(monkeypatch):
    _add(_ALYSIS)
    save_persisted_profile_key("alysis", "fixture-first")
    ready, release = threading.Event(), threading.Event()
    calls = []

    def lookup(key):
        calls.append(True)
        ready.set()
        if len(calls) == 1:
            assert release.wait(5)
            return TIERED.models
        return None if len(calls) < 4 else ()

    monkeypatch.setattr(ai_sources, "_plan_models", lookup)
    now = [0.0]
    catalog = SourceCatalog(clock=lambda: now[0], read_seconds=0.1)
    try:
        initial = catalog.sources()
        assert ready.is_set() and initial.plan.discovery_incomplete
        assert initial.plan.discovery_pending
        assert not initial.plan.models and initial.previous_plan is None
    finally:
        release.set()
    recovered = catalog.sources()
    assert recovered.plan.models == TIERED.models and len(calls) == 1
    assert not recovered.plan.discovery_incomplete
    assert not recovered.plan.discovery_pending
    now[0] += 301
    incomplete = catalog.sources()
    assert incomplete.plan.discovery_incomplete and not incomplete.plan.models
    assert not incomplete.plan.discovery_pending
    assert incomplete.previous_plan == recovered.plan
    save_persisted_profile_key("alysis", "fixture-second")
    switched = catalog.sources()
    assert switched.plan.discovery_incomplete and switched.previous_plan is None
    with pytest.raises(SourceNotConnected):
        catalog.require(recovered.plan)
    verified = catalog.sources()
    assert not verified.plan.discovery_incomplete and verified.previous_plan is None
    with pytest.raises(ModelNotOffered):
        verified.pick(TIERED.models[0].id)
    assert not verified.plan.models and len(calls) == 4


@pytest.mark.parametrize("code, expected", [(401, []), (403, []), (429, None), (503, None)])
def test_gateway_denial_differs_from_temporary_failure(monkeypatch, code, expected):
    import urllib.error

    class Denied:
        def open(self, *args, **kwargs):
            raise urllib.error.HTTPError("https://example.invalid", code, "", {}, None)

    monkeypatch.setattr(account_login.urllib.request, "build_opener", lambda *args: Denied())
    assert account_login.gateway_models("fixture") == expected


@pytest.fixture
def listing(monkeypatch):
    import io
    import json
    import urllib.error

    from alysis_code import account_images

    _add(_ALYSIS)
    save_persisted_profile_key("alysis", "fixture-account")
    status = json.loads((Path(__file__).parent / "fixtures/account-status.json").read_bytes())
    status["billing"].update(
        unlimited_credits=True, free_allowance_microusd=None, burn_7d_microusd=600000
    )
    state = {
        "status": (200, status),
        "gateway": (200, {"data": [{"id": "glm-5.3-flash"}, {"id": "picture"}]}),
        "reads": [],
    }

    class Service:
        def open(self, request, timeout):
            if request.full_url.endswith("/account-status"):
                code, payload = state["status"]
            elif request.full_url.endswith("/models"):
                state["reads"].append(True)
                busy = state.get("busy")
                code, payload = busy.pop(0) if busy else state["gateway"]
            elif request.full_url.endswith("/capabilities"):
                code, payload = 200, {"available": True, "models": {"generate": "picture"}}
            else:
                pytest.fail("Unexpected discovery endpoint")
            body = io.BytesIO(json.dumps(payload).encode())
            if code != 200:
                headers = {"Retry-After": state["wait"]} if "wait" in state else {}
                raise urllib.error.HTTPError(request.full_url, code, "", headers, body)
            return body

    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", "https://relay.example.invalid/functions/v1")
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", "https://relay.example.invalid/functions/v1/llm/v1")
    monkeypatch.setattr(account_login, "account_opener", lambda *args: Service())
    monkeypatch.setattr(account_images, "account_opener", lambda *args: Service())
    monkeypatch.setattr(account_images, "_answers", {})
    return state


@pytest.mark.parametrize("paid", [False, True])
def test_listing_obeys_served_models_without_inferring_a_limit_from_funding(listing, paid):
    import json

    billing = listing["status"][1]["billing"]
    if paid:
        catalog = json.loads(
            (Path(__file__).parent / "fixtures/pro-plan-catalog.json").read_bytes()
        )
        billing.update(
            tier="pro",
            paid=dict(catalog, burn_5h_microusd=0),
            unlimited_credits=False,
            free_allowance_microusd=0,
        )
    plan = SourceCatalog().sources().plan
    assert not plan.discovery_incomplete
    assert [model.id for model in plan.models] == ["glm-5.3-flash"]
    assert bool(plan.models[0].plan_id) is paid


@pytest.mark.parametrize("code", [403, 429, 503])
def test_status_read_failure_never_invents_plan_access_or_weekly_limit(listing, code):
    listing["status"] = (code, {"error": "rate_limited"})
    plan = SourceCatalog().sources().plan
    assert plan.discovery_incomplete and not plan.models
    assert not plan.discovery_pending and not plan.discovery_limit


def test_model_limit_does_not_wait_for_slow_status_or_pictures(listing, monkeypatch):
    from alysis_code import account_images

    release = threading.Event()
    listing["gateway"] = (429, {"error": {"code": "rate_limit_exceeded"}})
    monkeypatch.setattr(account_login, "fetch_trial_status", lambda *a, **kw: release.wait(5))
    monkeypatch.setattr(account_images, "picture_models", lambda key: release.wait(5))
    try:
        catalog = SourceCatalog(read_seconds=0.5)
        refused = catalog.sources().plan
        assert not refused.discovery_pending
        assert refused.discovery_limit == "rateLimited"
        assert catalog.sources().plan == refused
        assert len(listing["reads"]) == 1
    finally:
        release.set()


@pytest.mark.parametrize(
    "code, body, limit",
    [
        (429, {"error": {"code": "plan_limit_reached"}}, "usageLimit"),
        (429, {"error": {"code": "rate_limited_week"}}, "rateLimited"),
        (
            429,
            {
                "error": {
                    "code": "rate_limit_exceeded",
                    "type": "rate_limit_exceeded",
                    "message": "Weekly fair-use limit reached (your account credit allowance in 7 days). Retry as usage ages out.",
                }
            },
            "rateLimited",
        ),
        (429, {"error": {"message": "plan_limit_reached"}}, "rateLimited"),
        (429, {"error": {"code": "plan_limit_reached", "padding": "x" * 4097}}, "rateLimited"),
        (429, {"error": "busy"}, "rateLimited"),
        (429, {"error": {"code": "rate_limited_5h"}}, "rateLimited"),
        (503, {"error": {"code": "rate_limited_week"}}, None),
        (403, {"error": {"code": "rate_limited_week"}}, None),
    ],
)
def test_model_limit_is_typed_scoped_and_recovers(listing, code, body, limit):
    from alysis_code.acp.agent import _first_choice
    from alysis_code.acp.errors import AcpError

    now = [0.0]
    catalog = SourceCatalog(clock=lambda: now[0])
    success = listing["gateway"]
    assert catalog.sources().plan.models
    now[0] += 301
    forget_model_lists()  # The list other processes share is as old.
    listing["gateway"] = (code, body)
    denied = catalog.sources()
    assert not denied.plan.models and not denied.plan.discovery_pending
    assert denied.plan.discovery_incomplete is (code != 403)
    with pytest.raises(AcpError) as failure:
        _first_choice(denied)
    source = failure.value.data["alysis"]["aiSource"]
    assert source.get("modelDiscoveryLimit") == limit
    assert "modelDiscoveryPending" not in source
    assert source["reason"] == ("modelNotOffered" if code == 403 else "modelDiscoveryIncomplete")
    if limit:
        assert denied.previous_plan is None
        assert catalog.sources().plan.discovery_limit == limit
        assert len(listing["reads"]) == 2
        save_persisted_profile_key("alysis", "different-account")
        assert catalog.sources().plan.discovery_limit == limit
        assert len(listing["reads"]) == 3
        now[0] += 31
        listing["gateway"] = success
        assert catalog.sources().plan.models
        assert len(listing["reads"]) == 4


@pytest.mark.parametrize("asked_before", [False, True])
@pytest.mark.parametrize("refused_by", [("gateway", "status"), ("status",)])
def test_a_sign_in_the_account_ended_asks_for_a_new_one(listing, refused_by, asked_before):
    """It is neither an outage, where waiting helps, nor a model that is gone."""
    from alysis_code.acp.agent import _first_choice, _picked
    from alysis_code.acp.errors import AcpError

    _add(_ALYSIS, _MINE)
    save_persisted_profile_key("mine", "fixture-provider")
    now = [0.0]
    catalog = SourceCatalog(clock=lambda: now[0])
    working = {name: listing[name] for name in refused_by}
    if asked_before:
        assert catalog.sources().plan.models
        now[0] += 301
    listing.update(dict.fromkeys(refused_by, (401, {"error": "invalid_key"})))
    refused = catalog.sources()
    for choose in (_first_choice, lambda found: _picked(found, "glm-5.3-flash")):
        with pytest.raises(AcpError) as failure:
            choose(refused)
        source = failure.value.data["alysis"]["aiSource"]
        # As when nobody is signed in: the host offers the sign-in.
        assert source["reason"] == "notConnected" and not source.get("name")
    # The person's own key doesn't depend on the plan's sign-in.
    assert refused.pick("mine::model-a").source.kind == "key"
    # Accepted again, by a new sign-in or a restored account, it works from the next message.
    listing.update(working)
    assert catalog.sources().plan.models


_BUSY = (429, {"error": {"code": "rate_limit_exceeded"}})


def test_a_listing_turned_away_for_a_moment_is_asked_again(listing, monkeypatch):
    waits = []
    monkeypatch.setattr(account_login.time, "sleep", waits.append)
    listing.update(busy=[_BUSY, _BUSY], wait="1")
    plan = SourceCatalog().sources().plan
    assert [model.id for model in plan.models] == ["glm-5.3-flash"]
    assert len(listing["reads"]) == 3
    # Never sooner than the gateway asked for.
    assert len(waits) == 2 and all(1 <= wait <= 2 for wait in waits)


@pytest.mark.parametrize(
    "refusal, wait, limit",
    [
        (_BUSY, "3600", "rateLimited"),
        ((429, {"error": {"code": "plan_limit_reached"}}), "1", "usageLimit"),
    ],
)
def test_a_listing_refused_for_longer_is_reported_at_once(
    listing, monkeypatch, refusal, wait, limit
):
    monkeypatch.setattr(account_login.time, "sleep", lambda wait: pytest.fail("It waited"))
    listing.update(gateway=refusal, wait=wait)
    assert SourceCatalog().sources().plan.discovery_limit == limit
    assert len(listing["reads"]) == 1


def test_account_replaced_while_discovery_in_flight_discards_old_result(monkeypatch):
    first = ai_sources.Connection(_ALYSIS, "plan", "Alysis", "fixture-first")
    second = ai_sources.Connection(_ALYSIS, "plan", "Alysis", "fixture-second")
    connected = [first]
    monkeypatch.setattr(ai_sources, "connections", lambda *args: tuple(connected))

    def discover(key):
        connected[0] = second
        return TIERED.models

    monkeypatch.setattr(ai_sources, "_plan_models", discover)
    result = SourceCatalog().sources()
    assert result.plan.account_scope == second.account_scope
    assert result.plan.discovery_incomplete and not result.plan.models
    assert result.previous_plan is None


@pytest.mark.parametrize("signed_in, other", [(False, False), (False, True), (True, False)])
def test_owls_connections_only_is_local_and_minimal(monkeypatch, signed_in, other):
    from alysis_code.cli_impl.commands.root import _whoami_payload

    _add(_ALYSIS, _MINE)
    if signed_in:
        save_persisted_profile_key("alysis", "fixture-account")
    if other:
        save_persisted_profile_key("mine", "fixture-provider")
    monkeypatch.setenv("ALYSIS_OWLS_CONNECTIONS_ONLY", "1")

    def unexpected(*args, **kwargs):
        pytest.fail("The local connection probe must not read account or gateway data")

    monkeypatch.setattr(account_login, "fetch_trial_status", unexpected)
    monkeypatch.setattr(account_login, "gateway_models", unexpected)
    assert _whoami_payload(load_config()) == {
        "authenticated": signed_in,
        "ai_connected": signed_in or other,
    }
    monkeypatch.setenv("ALYSIS_OWLS_CONNECTIONS_ONLY", "0")
    monkeypatch.setattr(account_login, "fetch_trial_status", lambda cfg: None)
    assert "billing_status" in _whoami_payload(load_config())
