from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alysis_code import account_login, alysis_cloud
from alysis_code.cli import app
from alysis_code.config import (
    AgentRuntimeSettings,
    AppConfig,
    ExecutionConfig,
    config_transaction,
    credentials_path,
    load_config,
    load_persisted_profile_keys,
    resolve_api_key,
    save_config,
    save_persisted_profile_key,
)
from alysis_code.profile_presets import get_preset, make_profile_from_preset
from alysis_code.profiles import ProfileSpec, add_profile, get_profile, set_active_profile

_GATEWAY_KEY = "slk_test-1111-2222-3333-4444"
_USER_CODE = "ABCD-EFGH"
_DEVICE_CODE = "device-code-secret-hex"


class _StubDeviceFlowServer:
    """Stands in for the `device-code` + `device-token` edge functions.

    Behaviour is driven by ``approve_after``: the Nth poll returns approved
    with the key; earlier polls return pending. ``terminal`` overrides every
    poll with a fixed terminal status (e.g. "denied", "expired").
    """

    def __init__(
        self,
        *,
        approve_after: int = 1,
        terminal: str | None = None,
        trouble: dict[int, str] | None = None,
        interval: float = 0,
    ) -> None:
        self.polls = 0
        self.code_requests: list[dict] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # noqa: A002
                return

            def _reply(self, payload: dict) -> None:
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _break(self, trouble: str) -> None:
                self.close_connection = True
                if trouble == "not http":
                    self.wfile.write(b"<html>Sign in to the hotel network</html>\r\n")
                    return
                status = {"503": 503, "429": 429, "html": 502}.get(trouble, 200)
                data = b"<html>Bad gateway</html>"
                if trouble in {"503", "429"}:
                    data = b'{"error": "Login service temporarily unavailable. Please retry."}'
                self.send_response(status)
                self.send_header(
                    "Content-Length", "500" if trouble == "cut short" else str(len(data))
                )
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if self.path.endswith("/device-code"):
                    outer.code_requests.append(body)
                    self._reply(
                        {
                            "device_code": _DEVICE_CODE,
                            "user_code": _USER_CODE,
                            "verification_url": "https://example.test/activate",
                            "verification_url_complete": (
                                f"https://example.test/activate?code={_USER_CODE}"
                            ),
                            # interval 0 keeps the tests fast.
                            "interval": interval,
                            "expires_in": 900,
                        }
                    )
                    return
                if self.path.endswith("/device-token"):
                    assert body.get("device_code") == _DEVICE_CODE
                    outer.polls += 1
                    if trouble and outer.polls in trouble:
                        self._break(trouble[outer.polls])
                        return
                    if terminal is not None:
                        self._reply({"status": terminal})
                        return
                    if outer.polls >= approve_after:
                        self._reply({"status": "approved", "key": _GATEWAY_KEY})
                    else:
                        self._reply({"status": "pending"})
                    return
                self.send_error(404)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _config_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", "https://cloud.example.invalid/api")
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("ALYSIS_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def _noop_browser(opened: list[str]):
    def _open(url: str) -> bool:
        opened.append(url)
        return True

    return _open


def test_alysis_preset_offers_current_free_models_without_paid_defaults() -> None:
    preset = get_preset("alysis")
    assert preset is not None
    assert preset.api_key_env is None
    assert preset.suggested_models[0] == "glm-5.3-flash"
    # The reviewed paid catalog grows without making its routes Free/offline defaults.
    free_models = (
        "glm-5.3-flash",
        "gpt-6-luna",
        "claude-haiku-5-5",
    )
    assert preset.suggested_models[:3] == free_models
    assert set(preset.suggested_models) == set(free_models) | set(preset.paid_models)
    assert {"gpt-6.1-terra", "mistral-large-4", "reflection-beam"} <= set(preset.paid_models)
    from alysis_code.profile_presets import model_options_for_preset

    assert [row[0] for row in model_options_for_preset(preset)] == [
        "glm-5.3-flash",
        "gpt-6-luna",
        "claude-haiku-5-5",
    ]
    assert set(preset.suggested_model_descriptions) == set(preset.suggested_models)
    profile = make_profile_from_preset(preset, name="alysis")
    assert profile.default_model == "glm-5.3-flash"
    # The old Xiaomi campaign no longer supplies hosted model aliases.
    from alysis_code.profile_presets import canonical_model_alias_for_preset

    for model in ("mimo", "mimo-v2.5-pro", "mimo-v2-flash", "mimo-v2.5"):
        assert canonical_model_alias_for_preset(preset, model) == model


@pytest.mark.parametrize(
    "legacy_model",
    [
        "deepseek-flash",
        "deepseek-v4-flash",
        "deepseek-v4-flash-vision-exp",
        "deepseek-v4.1-flash-expires-on-0910",
    ],
)
def test_login_migrates_retired_hosted_models(tmp_path: Path, monkeypatch, legacy_model) -> None:
    from alysis_code.profiles import ProfileSpec, add_profile

    _config_env(tmp_path, monkeypatch)
    cfg = load_config()
    add_profile(
        cfg,
        ProfileSpec(
            name="alysis", base_url=alysis_cloud.gateway_base_url(), default_model=legacy_model
        ),
    )
    save_config(cfg)
    result = account_login._activate_alysis_profile(cfg, email="me@example.com")
    assert result.model == "glm-5.3-flash"
    assert load_config().model == "glm-5.3-flash"


def test_login_status_defaults_to_logged_out(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    cfg = load_config()
    status = account_login.login_status(cfg)
    assert status.logged_in is False
    assert status.active is False


def test_logout_when_not_logged_in_returns_false(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    cfg = load_config()
    assert account_login.logout(cfg) is False


def test_approval_url_pins_host_to_configured_site(monkeypatch) -> None:
    """The server never gets to choose which website login opens.

    A remote response with a different origin cannot redirect sign-in away
    from the configured account site.
    """
    monkeypatch.delenv("ALYSIS_SITE_URL", raising=False)
    monkeypatch.delenv("ALYSIS_ACCOUNT_SITE_URL", raising=False)
    site = alysis_cloud.account_site_url()

    supplied = f"https://example.com/activate?code={_USER_CODE}"
    assert (
        account_login._approval_url(supplied, user_code=_USER_CODE)
        == f"{site}/activate?code={_USER_CODE}"
    )

    # Any foreign origin is rewritten; path and query survive.
    assert (
        account_login._approval_url("https://evil.example/activate?code=XX", user_code=_USER_CODE)
        == f"{site}/activate?code=XX"
    )

    # Missing or unusable server values fall back to the local activate URL.
    for empty in ("", "   ".strip(), "://nonsense"):
        assert _USER_CODE in account_login._approval_url(empty, user_code=_USER_CODE)
        assert account_login._approval_url(empty, user_code=_USER_CODE).startswith(site)


def test_approval_url_follows_site_override(monkeypatch) -> None:
    """Staging/local deployments still steer the browser via ALYSIS_SITE_URL."""
    monkeypatch.delenv("ALYSIS_ACCOUNT_SITE_URL", raising=False)
    monkeypatch.setenv("ALYSIS_SITE_URL", "https://staging.example.test")
    assert (
        account_login._approval_url(
            f"https://alysiscode.com/activate?code={_USER_CODE}", user_code=_USER_CODE
        )
        == f"https://staging.example.test/activate?code={_USER_CODE}"
    )


def test_login_full_flow_wires_gateway_key_as_bearer(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer(approve_after=3)  # a couple of pending polls first
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    opened: list[str] = []
    try:
        cfg = load_config()
        result = account_login.login(cfg, browser_opener=_noop_browser(opened), timeout_s=30)

        # The browser was pointed at the approval page with the code prefilled,
        # on OUR site — not the "https://example.test" host the stub returned.
        assert opened and _USER_CODE in opened[0]
        assert opened[0].startswith(alysis_cloud.account_site_url())
        assert "example.test" not in opened[0]
        # The CLI kept polling until approval.
        assert stub.polls == 3

        # Result reflects an active alysis profile with the fresh-login default model.
        assert result.profile_name == "alysis"
        assert result.model == "gpt-6-luna"
        assert result.base_url.rstrip("/").endswith("/v1")

        # The gateway key is persisted as the alysis profile key.
        assert load_persisted_profile_keys()["alysis"] == _GATEWAY_KEY

        # Reloaded config has alysis active with the default model.
        reloaded = load_config()
        assert reloaded.extra_fields["active_profile"] == "alysis"
        assert reloaded.model == "gpt-6-luna"

        # The crucial wiring: resolve_api_key returns the gateway key as the
        # Bearer for the alysis profile (so requests hit the gateway authed).
        resolution = resolve_api_key(reloaded, profile_name="alysis")
        assert resolution.key == _GATEWAY_KEY

        status = account_login.login_status(reloaded)
        assert status.logged_in is True
        assert status.active is True
        assert status.key_preview is not None and status.key_preview.startswith("slk_")
    finally:
        stub.close()


@pytest.mark.parametrize("chosen", ["key", "subscription", "environment", "local", "agent"])
def test_signing_in_never_changes_the_source_the_person_chose(
    tmp_path: Path, monkeypatch, chosen: str
) -> None:
    """Whatever the agent thinks with stays, working right now or not."""
    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer()
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    cfg = load_config()
    if chosen == "environment":
        # The stock profile with a model; its key is in a variable this shell doesn't have.
        cfg.model = "gpt-made-up"
    elif chosen == "agent":
        cfg.agent_runtimes["outside-agent"] = AgentRuntimeSettings(
            adapter="sample-cli", executable="outside-agent"
        )
        cfg.execution = ExecutionConfig(backend="delegated", runtime="outside-agent")
    else:
        add_profile(
            cfg,
            ProfileSpec(
                name="mine",
                base_url={
                    "key": "https://api.example.test/v1",
                    "subscription": "https://plan.example.test/v1",
                    "local": "http://127.0.0.1:11434/v1",
                }[chosen],
                default_model="μοντέλο-1" if chosen == "local" else "model-1",
            ),
        )
        set_active_profile(cfg, "mine")
    save_config(cfg)
    before = load_config()
    try:
        # The config a sign-in starts with may be minutes old: it must not be written back.
        result = account_login.login(
            AppConfig(model="stale"), browser_opener=_noop_browser([]), timeout_s=10
        )
    finally:
        stub.close()

    after = load_config()
    assert result.active is False
    assert after.extra_fields["active_profile"] == before.extra_fields["active_profile"]
    assert (after.model, after.base_url) == (before.model, before.base_url)
    assert after.execution == before.execution
    # Signed in all the same, with the plan ready to be chosen.
    assert load_persisted_profile_keys()["alysis"] == _GATEWAY_KEY
    assert get_profile(after, "alysis") is not None


def test_the_account_is_the_first_source_where_nothing_was_chosen(
    tmp_path: Path, monkeypatch
) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer()
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    # An app may save settings of its own before anyone signs in.
    cfg = load_config()
    cfg.update_check_enabled = False
    save_config(cfg)
    try:
        result = account_login.login(load_config(), browser_opener=_noop_browser([]), timeout_s=10)
    finally:
        stub.close()
    assert result.active is True
    assert load_config().extra_fields["active_profile"] == "alysis"
    assert load_config().update_check_enabled is False


def test_setup_where_the_person_picks_alysis_chooses_it(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer()
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    cfg = load_config()
    add_profile(cfg, ProfileSpec(name="mine", base_url="https://api.example.test/v1"))
    set_active_profile(cfg, "mine")
    save_config(cfg)
    try:
        account_login.login(
            load_config(), browser_opener=_noop_browser([]), timeout_s=10, choose_source=True
        )
    finally:
        stub.close()
    assert load_config().extra_fields["active_profile"] == "alysis"


def test_picking_alysis_keeps_a_setting_changed_while_the_browser_was_open(
    tmp_path: Path, monkeypatch
) -> None:
    _config_env(tmp_path, monkeypatch)
    save_config(AppConfig())
    server = _StubDeviceFlowServer(approve_after=1)
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{server.base_url}/functions/v1")

    def browser(_url: str) -> bool:
        with config_transaction() as elsewhere:
            elsewhere.llm_timeout_s = 77
        return True

    try:
        cfg = load_config()
        account_login.login(cfg, browser_opener=browser, choose_source=True, use_code=True)
        saved = load_config()
        assert saved.llm_timeout_s == 77
        for config in (cfg, saved):
            assert config.extra_fields["active_profile"] == "alysis"
    finally:
        server.close()


@pytest.mark.parametrize("damage", [b"", b"\0" * 64, b'{"profile_keys": {"al', b"[]", b"\xff\xfe"])
def test_a_damaged_sign_in_file_never_blocks_signing_in(
    tmp_path: Path, monkeypatch, damage: bytes
) -> None:
    _config_env(tmp_path, monkeypatch)
    save_persisted_profile_key("mine", "sk-kept")  # an API key, in the protected store
    credentials_path().write_bytes(damage)
    server = _StubDeviceFlowServer(approve_after=1)
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{server.base_url}/functions/v1")
    try:
        # Said plainly, with the way out.
        shown = CliRunner().invoke(app, ["whoami"])
        assert shown.exit_code == 1 and "alysis login" in shown.output
        status = json.loads(CliRunner().invoke(app, ["whoami", "--json"]).stdout)
        assert status["authenticated"] is False and "damaged" in status["error"]
        out = CliRunner().invoke(app, ["logout"])
        assert out.exit_code == 1 and "damaged" in out.output

        account_login.login(load_config(), browser_opener=_noop_browser([]), use_code=True)
        assert load_persisted_profile_keys() == {"alysis": _GATEWAY_KEY, "mine": "sk-kept"}
        # Kept, not deleted.
        aside = credentials_path().with_name("credentials.unreadable-1.json")
        assert aside.read_bytes() == damage
    finally:
        server.close()


def test_keys_behind_a_locked_keyring_outlive_a_damaged_sign_in_file(
    tmp_path: Path, monkeypatch
) -> None:
    from alysis_code import saved_keys

    _config_env(tmp_path, monkeypatch)
    save_persisted_profile_key("mine", "sk-kept")
    credentials_path().write_bytes(b"")

    def locked(_store: Path) -> dict[str, str]:
        raise saved_keys.SavedKeysLocked("locked")

    with monkeypatch.context() as keyring:
        keyring.setattr(saved_keys, "_open", locked)
        save_persisted_profile_key("alysis", _GATEWAY_KEY)
        assert load_persisted_profile_keys() == {"alysis": _GATEWAY_KEY}

    assert load_persisted_profile_keys() == {"alysis": _GATEWAY_KEY, "mine": "sk-kept"}
    save_persisted_profile_key("other", "sk-new")
    assert load_persisted_profile_keys() == {
        "alysis": _GATEWAY_KEY,
        "mine": "sk-kept",
        "other": "sk-new",
    }


def test_a_key_can_be_saved_over_a_damaged_file(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    credentials_path().parent.mkdir(parents=True, exist_ok=True)
    credentials_path().write_bytes(b"")
    save_persisted_profile_key("mine", "sk-new")
    assert load_persisted_profile_keys() == {"mine": "sk-new"}


@pytest.mark.parametrize("trouble", ["503", "429", "html", "cut short", "not http"])
def test_one_lost_answer_does_not_end_the_wait_for_approval(
    tmp_path: Path, monkeypatch, trouble: str
) -> None:
    _config_env(tmp_path, monkeypatch)
    server = _StubDeviceFlowServer(approve_after=3, trouble={2: trouble})
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{server.base_url}/functions/v1")
    try:
        account_login.login(load_config(), browser_opener=_noop_browser([]), use_code=True)
        assert server.polls == 3
        assert load_persisted_profile_keys()["alysis"] == _GATEWAY_KEY
    finally:
        server.close()


def test_a_service_that_stays_down_is_named_when_the_wait_ends(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    server = _StubDeviceFlowServer(trouble=dict.fromkeys(range(1, 1000), "503"), interval=0.2)
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{server.base_url}/functions/v1")
    try:
        with pytest.raises(account_login.AlysisLoginError, match="temporarily unavailable"):
            account_login.login(
                load_config(), browser_opener=_noop_browser([]), use_code=True, timeout_s=1
            )
    finally:
        server.close()


@pytest.mark.parametrize("finished", [True, False])
def test_switching_account_ends_the_old_one_only_once_the_new_one_is_saved(
    tmp_path: Path, monkeypatch, finished: bool
) -> None:
    _config_env(tmp_path, monkeypatch)
    save_persisted_profile_key("alysis", "slk_old")
    server = _StubDeviceFlowServer(approve_after=1, terminal=None if finished else "denied")
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{server.base_url}/functions/v1")
    revoked: list[tuple[str, str]] = []
    monkeypatch.setattr(
        account_login,
        "_revoke_key",
        lambda key: revoked.append((key, load_persisted_profile_keys()["alysis"])),
    )
    options = {"browser_opener": _noop_browser([]), "use_code": True, "replace_account": True}
    try:
        if finished:
            account_login.login(load_config(), **options)
            assert revoked == [("slk_old", _GATEWAY_KEY)]
        else:
            with pytest.raises(account_login.AlysisLoginError):
                account_login.login(load_config(), **options)
            assert revoked == []
            assert load_persisted_profile_keys()["alysis"] == "slk_old"
    finally:
        server.close()


@pytest.mark.parametrize("answer", [200, 503, None])
def test_signing_out_never_claims_the_server_ended_access_when_it_did_not(
    tmp_path: Path, monkeypatch, answer: int | None
) -> None:
    from types import SimpleNamespace

    from rich.console import Console

    from alysis_code.cli_impl.chat.commands import _handle_chat_command

    class _Gateway(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(answer or 200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    _config_env(tmp_path, monkeypatch)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Gateway)
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", f"http://127.0.0.1:{server.server_port}/v1")
    if answer is None:  # offline
        server.server_close()
    else:
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
    try:
        save_persisted_profile_key("alysis", "slk_old")
        chat = Console(record=True, width=200)
        _handle_chat_command(
            input_text="/logout",
            root=tmp_path,
            session=SimpleNamespace(cfg=load_config()),
            pending_images=[],
            console=chat,
            record_local_command=False,
        )
        assert load_persisted_profile_keys() == {}
        save_persisted_profile_key("alysis", "slk_old")
        terminal = CliRunner().invoke(app, ["logout"])
        assert load_persisted_profile_keys() == {}
        said = [" ".join(text.split()) for text in (chat.export_text(), terminal.output)]
        for text in said:
            assert "Logged out." in text
            assert ("was not ended there" in text) is (answer != 200)
        assert ("was revoked" in said[0]) is (answer == 200)
    finally:
        if answer is not None:
            server.shutdown()
            server.server_close()


def test_login_denied_persists_nothing(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer(terminal="denied")
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    try:
        with pytest.raises(account_login.AlysisLoginError, match="rejected"):
            account_login.login(load_config(), browser_opener=_noop_browser([]), timeout_s=10)
        assert "alysis" not in load_persisted_profile_keys()
    finally:
        stub.close()


def test_login_expired_code_raises(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer(terminal="expired")
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    try:
        with pytest.raises(account_login.AlysisLoginError, match="expired"):
            account_login.login(load_config(), browser_opener=_noop_browser([]), timeout_s=10)
        assert "alysis" not in load_persisted_profile_keys()
    finally:
        stub.close()


def test_login_then_logout_clears_key(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer()
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    try:
        cfg = load_config()
        account_login.login(cfg, browser_opener=_noop_browser([]), timeout_s=10)
        assert load_persisted_profile_keys().get("alysis") == _GATEWAY_KEY

        reloaded = load_config()
        assert account_login.logout(reloaded) is True
        assert "alysis" not in load_persisted_profile_keys()
    finally:
        stub.close()


def test_login_preserves_user_chosen_model_across_relogin(tmp_path: Path, monkeypatch) -> None:
    from dataclasses import replace

    from alysis_code.config import save_config
    from alysis_code.profiles import add_profile, get_profile

    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer()
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    try:
        # A fresh connect defaults to GPT-6 Luna (free credits).
        first = account_login.login(load_config(), browser_opener=_noop_browser([]), timeout_s=10)
        assert first.model == "gpt-6-luna"

        # Simulate the user picking another model in `/config`.
        cfg = load_config()
        add_profile(cfg, replace(get_profile(cfg, "alysis"), default_model="deepseek-v4-pro"))
        save_config(cfg)

        # Re-login must keep that choice instead of clobbering it back.
        second = account_login.login(load_config(), browser_opener=_noop_browser([]), timeout_s=10)
        assert second.model == "deepseek-v4-pro"
        assert load_config().model == "deepseek-v4-pro"
    finally:
        stub.close()


@pytest.mark.parametrize("existing_hosted_profile", [False, True])
def test_choosing_the_account_replaces_an_outside_agent(
    tmp_path: Path, monkeypatch, existing_hosted_profile: bool
) -> None:
    from dataclasses import replace

    from alysis_code.config import AgentRuntimeSettings, ExecutionConfig, save_config
    from alysis_code.profiles import add_profile, get_profile, set_active_profile

    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer()
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    gateway_url = f"{stub.base_url}/hosted/v1"
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", gateway_url)
    try:
        cfg = load_config()
        byok = replace(
            make_profile_from_preset(get_preset("openai"), name="my-api-provider"),
            default_model="gpt-4.1",
            reasoning_effort="low",
        )
        add_profile(cfg, byok)
        set_active_profile(cfg, byok.name)
        if existing_hosted_profile:
            add_profile(
                cfg,
                replace(
                    make_profile_from_preset(get_preset("alysis"), name="alysis"),
                    default_model="deepseek-v4-pro",
                    reasoning_effort="high",
                ),
            )
        cfg.execution = ExecutionConfig(backend="delegated", runtime="sample-agent")
        runtime = AgentRuntimeSettings(
            adapter="sample-cli",
            executable="sample-agent",
            model="gpt-5.6-sol",
            reasoning_effort="high",
            timeout_seconds=90,
        )
        cfg.agent_runtimes["sample-agent"] = runtime
        save_config(cfg)

        result = account_login.login(
            load_config(), browser_opener=_noop_browser([]), timeout_s=10, choose_source=True
        )

        reloaded = load_config()
        assert reloaded.execution.backend == "native"
        assert reloaded.execution.runtime is None
        assert reloaded.extra_fields["active_profile"] == "alysis"
        assert reloaded.base_url == gateway_url
        assert reloaded.model == ("deepseek-v4-pro" if existing_hosted_profile else "gpt-6-luna")
        assert result.model == reloaded.model
        assert result.base_url == gateway_url
        assert get_profile(reloaded, byok.name) == byok
        assert reloaded.agent_runtimes["sample-agent"] == runtime
        assert resolve_api_key(reloaded, profile_name="alysis").key == _GATEWAY_KEY
        if existing_hosted_profile:
            assert get_profile(reloaded, "alysis").reasoning_effort == "high"
            assert reloaded.llm_reasoning_effort == "high"
    finally:
        stub.close()


@pytest.mark.parametrize("legacy_model", ["mimo", "mimo-v2.5-pro", "mimo-v2-flash", "mimo-v2.5"])
def test_login_does_not_redirect_old_xiaomi_campaign_model(
    tmp_path: Path, monkeypatch, legacy_model: str
) -> None:
    # An unsupported campaign model must not silently select another provider's model.
    from dataclasses import replace

    from alysis_code.config import save_config
    from alysis_code.profiles import add_profile, get_profile

    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer()
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub.base_url}/functions/v1")
    try:
        account_login.login(load_config(), browser_opener=_noop_browser([]), timeout_s=10)
        cfg = load_config()
        add_profile(cfg, replace(get_profile(cfg, "alysis"), default_model=legacy_model))
        save_config(cfg)

        again = account_login.login(load_config(), browser_opener=_noop_browser([]), timeout_s=10)
        assert again.model == legacy_model
        reloaded = load_config()
        assert reloaded.model == legacy_model
        assert reloaded.extra_fields["active_profile"] == "alysis"
        assert reloaded.base_url == alysis_cloud.gateway_base_url()
    finally:
        stub.close()


def test_fetch_trial_status_returns_none(tmp_path: Path, monkeypatch) -> None:
    # No CLI status endpoint yet: plan/credits live on the account page. The
    # None path is the documented contract callers degrade on.
    _config_env(tmp_path, monkeypatch)
    assert account_login.fetch_trial_status(load_config()) is None


def test_format_trial_status_line_expired() -> None:
    status = account_login.TrialStatus(
        plan="trial",
        email=None,
        trial_ends_at="2000-01-01T00:00:00+00:00",
        tokens_total=1000,
        tokens_used=1000,
        tokens_remaining=0,
    )
    line = account_login.format_trial_status_line(status)
    assert line is not None
    assert "expired" in line
    assert "1,000 / 1,000 tokens used" in line


def test_format_trial_status_line_empty_returns_none() -> None:
    status = account_login.TrialStatus(None, None, None, None, None, None)
    assert account_login.format_trial_status_line(status) is None


class _StubModelsServer:
    """Stands in for the gateway's GET /v1/models discovery route."""

    def __init__(self, model_ids: list[str], *, status_code: int = 200) -> None:
        body = json.dumps(
            {"object": "list", "data": [{"id": mid, "object": "model"} for mid in model_ids]}
        ).encode()

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if not self.path.endswith("/models"):
                    self.send_error(404)
                    return
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def test_list_trial_models_parses_gateway_allowlist(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubModelsServer(["deepseek-flash", "deepseek-v4-pro"])
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", f"{stub.base_url}/v1")
    try:
        models = account_login.list_trial_models(load_config())
        assert models == ["deepseek-flash", "deepseek-v4-pro"]
    finally:
        stub.close()


def test_list_trial_models_empty_when_unreachable(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubModelsServer(["deepseek-flash"])
    base_url = stub.base_url
    stub.close()  # nothing is listening now -> connection refused
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", f"{base_url}/v1")
    assert account_login.list_trial_models(load_config()) == []


# ---------------------------------------------------------------------------
# Browser sign-in: /connect hands the key back to 127.0.0.1 (no code to compare)
# ---------------------------------------------------------------------------
import base64  # noqa: E402
import hashlib  # noqa: E402
import http.client  # noqa: E402
from urllib.parse import parse_qs, urlsplit  # noqa: E402

_SESSION_ID = "30000000-0000-4000-8000-000000000001"
_ONE_TIME_CODE = "c" * 64


class _StubDesktopSignInServer:
    """Stands in for the `desktop-sign-in` edge function (and, for fallbacks, nothing else)."""

    def __init__(self, *, token_status: str = "approved") -> None:
        self.started: list[dict] = []
        self.tokens: list[dict] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not self.path.endswith("/desktop-sign-in"):
                    self.send_error(404)
                    return
                if body.get("action") == "start":
                    outer.started.append(body)
                    reply = {
                        "session_id": _SESSION_ID,
                        "url": "https://example.test/connect",
                        "expires_in": 600,
                    }
                elif body.get("action") == "token":
                    outer.tokens.append(body)
                    reply = (
                        {"status": "approved", "key": _GATEWAY_KEY}
                        if token_status == "approved"
                        else {"status": token_status}
                    )
                else:
                    self.send_error(400)
                    return
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class _FakeWebsite:
    """The person on /connect pressing Continue: the browser is sent to the CLI's loopback page."""

    def __init__(
        self, stub: _StubDesktopSignInServer, *, states: list[str | None] | None = None
    ) -> None:
        self.stub = stub
        self.opened: list[str] = []
        self.locations: list[str] = []
        self.states = states or [None]
        self._threads: list[threading.Thread] = []

    def __call__(self, url: str) -> bool:
        self.opened.append(url)
        start = self.stub.started[-1]
        for state in self.states:
            thread = threading.Thread(
                target=self._visit,
                args=(start["redirect_port"], state or start["state"]),
                daemon=True,
            )
            thread.start()
            if state:  # an old tab: answered at once, before the real visit
                thread.join(timeout=5)
            self._threads.append(thread)
        return True

    def _visit(self, port: int, state: str) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        connection.request("GET", f"/callback?code={_ONE_TIME_CODE}&state={state}")
        response = connection.getresponse()
        self.locations.append(f"{response.status} {response.getheader('Location')}")
        connection.close()

    def join(self) -> None:
        for thread in self._threads:
            thread.join(timeout=10)


def _browser_env(monkeypatch: pytest.MonkeyPatch, stub_url: str) -> None:
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", f"{stub_url}/functions/v1")
    monkeypatch.setattr(account_login, "_browser_sign_in_possible", lambda: True)


def test_browser_sign_in_hands_the_key_back_without_a_code(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDesktopSignInServer()
    _browser_env(monkeypatch, stub.base_url)
    website = _FakeWebsite(stub)
    printed: list[str] = []
    try:
        result = account_login.login(
            load_config(), browser_opener=website, output_write=printed.append, timeout_s=30
        )
        website.join()
        # The page is on our site, whatever the server said, and no code is shown anywhere.
        assert website.opened == [
            f"{alysis_cloud.account_site_url()}/connect?session={_SESSION_ID}"
        ]
        assert not any("one-time code" in line.lower() for line in printed)
        assert any(line.startswith("Continue in your browser:") for line in printed)
        # PKCE: the verifier redeemed is the one whose S256 started the session.
        start, token = stub.started[0], stub.tokens[0]
        digest = hashlib.sha256(token["code_verifier"].encode()).digest()
        assert start["code_challenge"] == base64.urlsafe_b64encode(digest).decode().rstrip("=")
        assert 43 <= len(token["code_verifier"]) <= 128
        assert token["code"] == _ONE_TIME_CODE
        assert 1024 <= start["redirect_port"] <= 65535
        assert start["installation_id"] and start["client_name"].startswith("alysis-cli @ ")
        # The browser tab ends on the website's outcome page.
        assert website.locations == [f"302 {alysis_cloud.account_site_url()}/connect/done"]
        assert result.profile_name == "alysis"
        assert load_persisted_profile_keys()["alysis"] == _GATEWAY_KEY
    finally:
        stub.close()


@pytest.mark.parametrize("failure", ["profile", "key"])
def test_browser_reports_failure_if_the_desktop_cannot_save_the_session(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDesktopSignInServer()
    _browser_env(monkeypatch, stub.base_url)
    website = _FakeWebsite(stub)

    def fail_save(*args: object, **kwargs: object) -> None:
        raise OSError("Local storage unavailable")

    target = "_connect_alysis_profile" if failure == "profile" else "save_persisted_profile_key"
    monkeypatch.setattr(account_login, target, fail_save)
    try:
        with pytest.raises(account_login.AlysisLoginError, match="couldn't save"):
            account_login.login(load_config(), browser_opener=website, timeout_s=30)
        website.join()
        assert len(stub.tokens) == 1
        assert "alysis" not in load_persisted_profile_keys()
        assert website.locations == [
            f"302 {alysis_cloud.account_site_url()}/connect/done?status=failed"
        ]
    finally:
        stub.close()


def test_browser_sign_in_ignores_another_tab_and_reports_an_expired_code(
    tmp_path: Path, monkeypatch
) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDesktopSignInServer(token_status="expired")
    _browser_env(monkeypatch, stub.base_url)
    # An old tab with another state first; it must not end the sign-in.
    website = _FakeWebsite(stub, states=["another-state-from-an-old-tab", None])
    try:
        with pytest.raises(account_login.AlysisLoginError, match="expired"):
            account_login.login(load_config(), browser_opener=website, timeout_s=30)
        website.join()
        done = f"{alysis_cloud.account_site_url()}/connect/done?status=failed"
        assert website.locations == [f"302 {done}", f"302 {done}"]
        assert len(stub.tokens) == 1
        assert "alysis" not in load_persisted_profile_keys()
    finally:
        stub.close()


def test_browser_sign_in_times_out_when_the_browser_never_comes_back(
    tmp_path: Path, monkeypatch
) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDesktopSignInServer()
    _browser_env(monkeypatch, stub.base_url)
    try:
        with pytest.raises(account_login.AlysisLoginError, match="Timed out"):
            account_login.login(load_config(), browser_opener=_noop_browser([]), timeout_s=1)
        assert stub.tokens == []
    finally:
        stub.close()


def test_backend_without_browser_sign_in_falls_back_to_the_code(
    tmp_path: Path, monkeypatch
) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDeviceFlowServer()  # answers 404 to desktop-sign-in, like an older backend
    _browser_env(monkeypatch, stub.base_url)
    opened: list[str] = []
    try:
        account_login.login(load_config(), browser_opener=_noop_browser(opened), timeout_s=10)
        assert len(opened) == 1 and "/activate?code=" in opened[0]
        assert load_persisted_profile_keys()["alysis"] == _GATEWAY_KEY
    finally:
        stub.close()


def test_device_option_uses_the_code_even_with_a_browser(tmp_path: Path, monkeypatch) -> None:
    _config_env(tmp_path, monkeypatch)
    desktop = _StubDesktopSignInServer()
    device = _StubDeviceFlowServer()
    _browser_env(monkeypatch, device.base_url)
    opened: list[str] = []
    try:
        account_login.login(
            load_config(), browser_opener=_noop_browser(opened), timeout_s=10, use_code=True
        )
        assert "/activate?code=" in opened[0]
        assert desktop.started == [] and len(device.code_requests) == 1
    finally:
        desktop.close()
        device.close()


@pytest.mark.parametrize(
    ("env", "wsl", "platform_name", "expected"),
    [
        ({}, False, "win32", True),
        ({}, False, "darwin", True),
        ({"DISPLAY": ":0"}, False, "linux", True),
        ({"WAYLAND_DISPLAY": "wayland-0"}, False, "linux", True),
        ({}, False, "linux", False),
        ({"SSH_CONNECTION": "10.0.0.2 5000 10.0.0.1 22"}, False, "darwin", False),
        ({"SSH_TTY": "/dev/pts/1", "DISPLAY": ":0"}, False, "linux", False),
        ({"DISPLAY": ":0"}, True, "linux", False),
    ],
)
def test_browser_sign_in_only_where_a_local_browser_can_reach_loopback(
    monkeypatch, env, wsl, platform_name, expected
) -> None:
    for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(account_login, "is_wsl", lambda: wsl)
    monkeypatch.setattr(account_login.sys, "platform", platform_name)
    assert account_login._browser_sign_in_possible() is expected


def test_reloading_the_page_while_the_code_is_redeemed_never_says_it_failed(
    tmp_path: Path, monkeypatch
) -> None:
    _config_env(tmp_path, monkeypatch)
    stub = _StubDesktopSignInServer()
    _browser_env(monkeypatch, stub.base_url)
    website = _FakeWebsite(stub)
    redeem = account_login._post_json

    def redeem_with_a_reload(url: str, payload: dict) -> dict:
        if payload.get("action") == "token":
            start = stub.started[-1]
            reload = threading.Thread(
                target=website._visit, args=(start["redirect_port"], start["state"]), daemon=True
            )
            reload.start()
            website._threads.append(reload)
            reload.join(0.5)  # answered now only if it doesn't wait for the outcome
        return redeem(url, payload)

    monkeypatch.setattr(account_login, "_post_json", redeem_with_a_reload)
    try:
        account_login.login(load_config(), browser_opener=website, timeout_s=30)
        website.join()
        assert website.locations == [f"302 {alysis_cloud.account_site_url()}/connect/done"] * 2
        assert len(stub.tokens) == 1
    finally:
        stub.close()


def test_loopback_page_answers_only_its_callback() -> None:
    callback = account_login._LoopbackCallback(
        state="s" * 32, done_url="https://alysiscode.test/connect/done"
    )
    try:
        for path in ("/", "/favicon.ico", "/callback/../x"):
            connection = http.client.HTTPConnection("127.0.0.1", callback.port, timeout=5)
            connection.request("GET", path)
            assert connection.getresponse().status == 404
            connection.close()
        connection = http.client.HTTPConnection("127.0.0.1", callback.port, timeout=5)
        connection.request("GET", "/callback?code=not-hex&state=" + "s" * 32)
        response = connection.getresponse()
        assert response.status == 302
        assert parse_qs(urlsplit(response.getheader("Location")).query) == {"status": ["failed"]}
        assert response.getheader("Referrer-Policy") == "no-referrer"
        connection.close()
        assert callback.wait(0.1) is None
    finally:
        callback.close()
