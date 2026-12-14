"""The AI sources an agent can think with: which are connected, and which model a pick runs on.

Every key and account here is made up; nothing reads a real one or the network.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from alysis_code import account_login, ai_sources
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
    # Nothing is known of the plan's models, so the gateway is the judge of the one picked.
    assert sources.pick("some-model").model == "some-model"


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


def test_a_listing_that_timed_out_is_not_kept_as_the_models() -> None:
    """A read that comes back with no models for a source that had them is a listing that timed
    out, not a source that lost its models. Keeping it hid every model from the host for the whole
    keep window, so a session opened with only Auto to pick."""
    reads: list[int] = []
    now = [0.0]
    full = AiSources((TIERED,))
    empty = AiSources((AiSource(TIERED.profile, TIERED.kind, TIERED.name, (), ""),))

    def read() -> AiSources:
        reads.append(1)
        # The second read is the one that timed out; the third is a healthy listing again.
        return empty if len(reads) == 2 else full

    catalog = SourceCatalog(
        read=read,
        connected=lambda: frozenset({TIERED.profile}),
        keep_seconds=60,
        clock=lambda: now[0],
    )
    assert [m.id for m in catalog.sources().get(TIERED.profile).models] == [
        m.id for m in TIERED.models
    ]
    now[0] = 61
    # The listing timed out: this read has no models, and must not be kept.
    assert catalog.sources().get(TIERED.profile).models == ()
    # The next call reads again instead of serving the empty list from the cache.
    assert [m.id for m in catalog.sources().get(TIERED.profile).models] == [
        m.id for m in TIERED.models
    ]
    assert len(reads) == 3


def test_a_source_that_never_had_models_is_still_kept() -> None:
    """Only a source that had models and lost them is re-read; one that never had any is kept, so
    a plan whose catalog is unreadable does not make every call go to the network."""
    reads: list[int] = []
    empty = AiSources((AiSource(TIERED.profile, TIERED.kind, TIERED.name, (), ""),))

    def read() -> AiSources:
        reads.append(1)
        return empty

    catalog = SourceCatalog(
        read=read,
        connected=lambda: frozenset({TIERED.profile}),
        keep_seconds=60,
        clock=lambda: 0.0,
    )
    catalog.sources()
    catalog.sources()
    assert len(reads) == 1


def test_a_model_whose_availability_could_not_be_checked_is_still_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``unchecked`` is the availability check failing just now, not the plan refusing the model.

    Dropping it hid every model from the host whenever the gateway's listing couldn't be read, so
    an ACP session opened with nothing but Auto to pick. ``pending`` is the real refusal and stays
    out.
    """
    _add(_ALYSIS)
    save_persisted_profile_key("alysis", "slk_made_up")
    rows = [
        {"model": "open", "label": "Open", "unavailable": None, "plan": {"price_tier": "economy"}},
        {
            "model": "unverified",
            "label": "Unverified",
            "unavailable": "unchecked",
            "plan": {"price_tier": "economy"},
        },
        {"model": "soon", "label": "Soon", "unavailable": "pending", "plan": {}},
    ]
    monkeypatch.setattr(account_login, "account_model_rows", lambda _key: rows)
    sources = ai_sources.read_sources()
    assert [one.id for one in sources.plan.models] == ["open", "unverified"]
    # The gateway is the judge of a model the plan's own list couldn't confirm.
    assert sources.pick("unverified").model == "unverified"
