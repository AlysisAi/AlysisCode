import json
from types import SimpleNamespace

import pytest

from alysis_code.account_login import ProjectAvatarError
from alysis_code.bots import owl_avatar
from alysis_code.provider_auth.base import ProviderLoginRequiredError


@pytest.fixture
def connected(monkeypatch):
    cfg = SimpleNamespace(model="fixture-model")
    monkeypatch.setattr(owl_avatar, "load_config", lambda: cfg)
    monkeypatch.setattr(
        owl_avatar, "get_active_profile", lambda _: SimpleNamespace(auth_provider="session")
    )
    monkeypatch.setattr(owl_avatar, "resolve_api_key", lambda _: SimpleNamespace(key=None))
    return cfg


def test_avatar_design_uses_the_connected_model(connected, monkeypatch):
    def make_client(**params):
        assert params["cfg"] is connected and params["model"] == connected.model
        assert 0 < params["timeout_s"] <= 3
        assert params["enable_thinking"] is False

        def chat(*, messages):
            assert json.loads(messages[-1]["content"]) == {"name": "Αστερία"}
            item = {"colors": ["#c8769d"], "pixels": ["..dddddddd.."] * 8}
            return SimpleNamespace(content=json.dumps(item))

        return SimpleNamespace(chat=chat)

    monkeypatch.setattr(owl_avatar, "make_llm_client", make_client)
    item = owl_avatar.design_owl_avatar("  Αστερία  ")
    assert item["colors"] == ["#c8769d"]
    assert len(item["pixels"]) == 32 and all(len(row) == 32 for row in item["pixels"])


@pytest.mark.parametrize(
    "palette",
    [
        ["#CA8811", "#22AACC"],
        {"2": "#22AACC", "1": "#CA8811"},
        {"d": "#232323", "2": "#22AACC", "1": "#CA8811"},
    ],
)
def test_palette_symbols_keep_their_colours_and_the_owls_outline(connected, monkeypatch, palette):
    connected.model = "another-model"
    row = "...d1221d..."

    def make_client(**params):
        assert params["model"] == connected.model

        def chat(*, messages):
            assert json.loads(messages[-1]["content"]) == {"name": "星空"}
            item = json.dumps({"colors": palette, "pixels": [row] * 8})
            return SimpleNamespace(content=f"```json\n{item}\n```")

        return SimpleNamespace(chat=chat)

    monkeypatch.setattr(owl_avatar, "make_llm_client", make_client)
    item = owl_avatar.design_owl_avatar("星空")
    assert item["colors"] == ["#ca8811", "#22aacc"]
    assert item["pixels"] == ["." * 32] * 4 + ["." * 10 + row + "." * 10] * 8 + ["." * 32] * 20


@pytest.mark.parametrize(
    "palette",
    [
        {"d": "invalid", "1": "#FFFFFF"},
        {"d": "#000000", "1": []},
        {"2": "#FFFFFF"},
        {"1": "#FFFFFF", "3": "#000000"},
        {"1": "#FFFFFF", "extra": "#000000"},
        {str(i): "#FFFFFF" for i in range(1, 6)},
        [],
        None,
    ],
)
def test_invalid_or_ambiguous_palette_is_rejected(palette):
    text = json.dumps({"colors": palette, "pixels": ["...d1111d..."] * 8})
    assert owl_avatar._accessory(text) is None


@pytest.mark.parametrize(
    "reply",
    [None, "[]" * 100_000, "[" * 5_000 + "]" * 5_000],
    ids=["empty", "large", "deep"],
)
def test_unusable_model_output_is_a_design_failure(reply):
    assert owl_avatar._accessory(reply) is None


class ProviderFailure(RuntimeError):
    def __init__(self, status):
        super().__init__("Sensitive provider detail")
        self.provider_status_code = status


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (ConnectionRefusedError(), "offline"),
        (TimeoutError(), "unavailable"),
        (ProviderFailure(429), "rate_limited"),
        (ProviderFailure(401), "signed_out"),
        (ProviderLoginRequiredError(), "signed_out"),
    ],
)
def test_design_errors_give_the_host_a_safe_recovery_reason(
    connected, monkeypatch, failure, reason
):
    def failed(**_):
        raise failure

    monkeypatch.setattr(owl_avatar, "make_llm_client", failed)
    with pytest.raises(ProjectAvatarError) as error:
        owl_avatar.design_owl_avatar("Comète")
    assert error.value.reason == reason
    assert "Sensitive provider detail" not in str(error.value)


def test_invalid_model_pixels_report_a_fallback_reason(connected, monkeypatch):
    monkeypatch.setattr(
        owl_avatar,
        "make_llm_client",
        lambda **_: SimpleNamespace(
            chat=lambda **_: SimpleNamespace(content='{"colors":[],"pixels":["no"]}')
        ),
    )
    with pytest.raises(ProjectAvatarError, match="invalid pixel design") as error:
        owl_avatar.design_owl_avatar("Orion")
    assert error.value.reason == "unavailable"


def test_invalid_name_fails_before_loading_model(monkeypatch):
    def no_config():
        pytest.fail("No model should be selected for an empty name")

    monkeypatch.setattr(owl_avatar, "load_config", no_config)
    with pytest.raises(ProjectAvatarError) as error:
        owl_avatar.design_owl_avatar(" ")
    assert error.value.reason == "invalid"
