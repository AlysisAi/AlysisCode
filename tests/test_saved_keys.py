"""Saved API keys: the protected store, and the plain file earlier versions wrote.

Every key here is made up, and every file is in the test's own folder.
"""

from __future__ import annotations

import errno
import json
import multiprocessing
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alysis_code import config, saved_keys
from alysis_code.config import (
    AppConfig,
    ConfigError,
    clear_persisted_profile_key,
    copied_profile_keys,
    credentials_path,
    get_api_key,
    load_persisted_profile_keys,
    plain_profile_keys,
    protect_persisted_profile_keys,
    rename_persisted_profile_key,
    save_persisted_api_key,
    save_persisted_profile_key,
    saved_keys_path,
)
from alysis_code.ide.management_settings import SETTINGS_HANDLERS
from alysis_code.profiles import ProfileSpec, add_profile, set_active_profile


@pytest.fixture(autouse=True)
def _own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    for name in ("ALYSIS_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "config"


def _plain_file(keys: dict[str, str], **rest: object) -> bytes:
    """credentials.json as an earlier version writes it."""
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"profile_keys": keys, **rest}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return path.read_bytes()


def _on_disk() -> bytes:
    return b"\n".join(p.read_bytes() for p in saved_keys_path().parent.iterdir() if p.is_file())


def test_a_saved_key_comes_back_and_is_never_written_plainly() -> None:
    # Past the check on what a request can carry: an earlier version saved any text.
    saved_keys.save_key(
        saved_keys_path(),
        "openai",
        "sk-made-up-κλειδί-one",
        load=config._load_credentials_data,
        save=config._save_credentials_data,
    )
    save_persisted_profile_key("anthropic", "sk-made-up-two")

    assert load_persisted_profile_keys() == {
        "openai": "sk-made-up-κλειδί-one",
        "anthropic": "sk-made-up-two",
    }
    assert b"sk-made-up" not in _on_disk()


def test_a_changed_key_changes_the_file_the_app_watches() -> None:
    save_persisted_profile_key("openai", "sk-made-up-one")
    first = credentials_path().read_bytes()
    save_persisted_profile_key("openai", "sk-made-up-two")
    assert credentials_path().read_bytes() != first


def test_the_account_sign_in_stays_where_every_version_reads_it() -> None:
    save_persisted_profile_key("alysis", "slk_made_up")
    assert json.loads(credentials_path().read_text(encoding="utf-8")) == {
        "profile_keys": {"alysis": "slk_made_up"}
    }
    assert not saved_keys_path().exists()


def test_keys_an_earlier_version_saved_are_read_and_left_alone() -> None:
    before = _plain_file({"openai": "sk-old", " DeepSeek ": "sk-old-two", "empty": ""})
    assert load_persisted_profile_keys() == {"openai": "sk-old", "deepseek": "sk-old-two"}
    assert credentials_path().read_bytes() == before
    assert not saved_keys_path().exists()


def test_reading_and_saving_never_move_another_profiles_key() -> None:
    _plain_file({"openai": "sk-old", "alysis": "slk_made_up"})
    save_persisted_profile_key("anthropic", "sk-new")
    saved = json.loads(credentials_path().read_text(encoding="utf-8"))
    assert saved["profile_keys"] == {"openai": "sk-old", "alysis": "slk_made_up"}
    assert list(saved["protected_keys"]) == ["anthropic"]


def test_a_key_an_earlier_version_saves_later_wins() -> None:
    save_persisted_profile_key("openai", "sk-ours")
    # An earlier version keeps what it doesn't know and writes the key it was given.
    saved = json.loads(credentials_path().read_text(encoding="utf-8"))
    saved["profile_keys"] = {"openai": "sk-theirs-later"}
    credentials_path().write_text(json.dumps(saved), encoding="utf-8")

    assert load_persisted_profile_keys()["openai"] == "sk-theirs-later"
    save_persisted_profile_key("openai", "sk-ours-again")
    assert load_persisted_profile_keys()["openai"] == "sk-ours-again"
    assert b"sk-theirs-later" not in credentials_path().read_bytes()


@pytest.mark.parametrize("plain", [True, False])
def test_removing_a_key_removes_it_everywhere(plain: bool) -> None:
    if plain:
        _plain_file({"openai": "sk-old"})
        protect_persisted_profile_keys()
    else:
        save_persisted_profile_key("openai", "sk-new")
    save_persisted_profile_key("anthropic", "sk-other")

    assert clear_persisted_profile_key("openai") is True
    assert load_persisted_profile_keys() == {"anthropic": "sk-other"}
    assert clear_persisted_profile_key("openai") is False


@pytest.mark.parametrize("plain", [True, False])
def test_a_renamed_profile_keeps_its_key(plain: bool) -> None:
    if plain:
        _plain_file({"one": "sk-one"})
    else:
        save_persisted_profile_key("one", "sk-one")
    assert rename_persisted_profile_key("one", "two") is True
    assert load_persisted_profile_keys() == {"two": "sk-one"}
    assert rename_persisted_profile_key("one", "three") is False


def test_copying_old_keys_over_checks_them_and_leaves_the_plain_file_readable() -> None:
    _plain_file({"openai": "sk-old", "anthropic": "sk-old-two", "alysis": "slk_made_up"})
    assert plain_profile_keys() == ("anthropic", "openai")
    assert copied_profile_keys() == ()

    result = protect_persisted_profile_keys()

    assert result.protected == ("anthropic", "openai")
    assert result.removed_from_plain == ()
    # Both are still there, and an app can tell: names, never keys.
    assert plain_profile_keys() == copied_profile_keys() == ("anthropic", "openai")
    answer = SETTINGS_HANDLERS["config.get"]({}, None)
    assert answer["unprotected"] == answer["unprotected_copied"] == ["anthropic", "openai"]
    assert "sk-old" not in json.dumps(answer, default=str)
    saved = json.loads(credentials_path().read_text(encoding="utf-8"))
    assert saved["profile_keys"] == {
        "openai": "sk-old",
        "anthropic": "sk-old-two",
        "alysis": "slk_made_up",
    }
    # The copies are real: with the plain ones gone they are what is read.
    saved["profile_keys"] = {}
    credentials_path().write_text(json.dumps(saved), encoding="utf-8")
    assert load_persisted_profile_keys() == {"openai": "sk-old", "anthropic": "sk-old-two"}


def test_old_keys_leave_the_plain_file_only_when_asked_and_only_once_copied() -> None:
    _plain_file({"openai": "sk-old", "alysis": "slk_made_up"}, api_key="sk-unscoped")
    result = protect_persisted_profile_keys(remove_plain=True)
    assert result.removed_from_plain == ("openai",)
    saved = json.loads(credentials_path().read_text(encoding="utf-8"))
    assert saved["profile_keys"] == {"alysis": "slk_made_up"}
    assert saved["api_key"] == "sk-unscoped"
    assert load_persisted_profile_keys() == {"openai": "sk-old", "alysis": "slk_made_up"}
    assert plain_profile_keys() == ()
    # Asked again, there is nothing left to do.
    assert protect_persisted_profile_keys(remove_plain=True).protected == ()


def test_a_copy_that_fails_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    before = _plain_file({"openai": "sk-old"})

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr("alysis_code.mcp.token_store.save_token_payload", refuse)
    with pytest.raises(ConfigError, match="protected store"):
        protect_persisted_profile_keys(remove_plain=True)
    assert credentials_path().read_bytes() == before
    assert load_persisted_profile_keys() == {"openai": "sk-old"}


def test_a_copy_that_comes_back_different_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    before = _plain_file({"openai": "sk-old"})
    from alysis_code.mcp import token_store

    real = token_store.save_token_payload

    def damage(path: Path, payload: dict[str, object]) -> None:
        real(path, {**payload, "keys": {"openai": "sk-something-else"}})

    monkeypatch.setattr(token_store, "save_token_payload", damage)
    with pytest.raises(ConfigError, match="protected store"):
        protect_persisted_profile_keys(remove_plain=True)
    assert credentials_path().read_bytes() == before


@pytest.mark.parametrize("damage", ["unreadable", "key-lost", "not-ours"])
def test_a_store_that_cannot_be_opened_takes_nothing_else_with_it(damage: str) -> None:
    save_persisted_profile_key("openai", "sk-made-up")
    save_persisted_profile_key("alysis", "slk_made_up")
    if damage == "unreadable":
        saved_keys_path().write_text("{not json", encoding="utf-8")
    elif damage == "key-lost":
        envelope = json.loads(saved_keys_path().read_text(encoding="utf-8"))
        envelope["ciphertext"] = envelope["nonce"] + envelope["ciphertext"]
        saved_keys_path().write_text(json.dumps(envelope), encoding="utf-8")
    else:
        saved_keys_path().write_text('{"hello": 1}', encoding="utf-8")
    broken = saved_keys_path().read_bytes()

    # Still signed in, and the key that can't be read is said to be so, by its profile's name.
    assert load_persisted_profile_keys() == {"alysis": "slk_made_up"}
    cfg = AppConfig()
    add_profile(cfg, ProfileSpec(name="openai", base_url="https://api.example.test/v1"))
    set_active_profile(cfg, "openai")
    with pytest.raises(ConfigError, match="saved for openai can't be unlocked"):
        get_api_key(cfg)

    # A key can be saved again at once, and what could not be opened is kept, not deleted.
    save_persisted_profile_key("anthropic", "sk-new")
    save_persisted_profile_key("openai", "sk-again")
    assert load_persisted_profile_keys() == {
        "alysis": "slk_made_up",
        "anthropic": "sk-new",
        "openai": "sk-again",
    }
    aside = saved_keys_path().with_name("saved_keys.unreadable-1.json")
    assert aside.read_bytes() == broken


def test_a_removed_key_never_comes_back_from_a_store_that_could_not_be_opened() -> None:
    save_persisted_profile_key("openai", "sk-made-up")
    intact = saved_keys_path().read_bytes()
    saved_keys_path().write_text("{not json", encoding="utf-8")
    assert clear_persisted_profile_key("openai") is True
    saved_keys_path().write_bytes(intact)
    assert load_persisted_profile_keys() == {}
    save_persisted_profile_key("anthropic", "sk-new")
    assert load_persisted_profile_keys() == {"anthropic": "sk-new"}


def test_someone_with_no_protected_key_never_opens_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Opening it can make the system ask the person to unlock their keyring."""
    _plain_file({"alysis": "slk_made_up"})

    def opened(*_args: object) -> None:
        raise AssertionError("the protected store was opened")

    monkeypatch.setattr(saved_keys, "_open", opened)
    assert load_persisted_profile_keys() == {"alysis": "slk_made_up"}


def test_the_unscoped_key_is_untouched() -> None:
    save_persisted_api_key("sk-unscoped")
    save_persisted_profile_key("openai", "sk-made-up")
    protect_persisted_profile_keys(remove_plain=True)
    assert config.load_persisted_api_key() == "sk-unscoped"


def _save_one(number: int) -> None:
    save_persisted_profile_key(f"p{number}", f"sk-made-up-{number}")


def test_keys_saved_at_the_same_time_are_all_kept() -> None:
    context = multiprocessing.get_context("spawn")
    with context.Pool(4) as pool:
        pool.map(_save_one, range(8))
    assert load_persisted_profile_keys() == {f"p{n}": f"sk-made-up-{n}" for n in range(8)}


def test_the_command_names_profiles_and_never_prints_a_key() -> None:
    from alysis_code.cli import app

    _plain_file({"openai": "sk-old-made-up", "alysis": "slk_made_up"})
    shown = CliRunner().invoke(app, ["config", "show"])
    assert json.loads(shown.stdout)["unprotected_keys"] == ["openai"]

    copied = CliRunner().invoke(app, ["profile", "protect-keys", "--json"])
    assert copied.exit_code == 0, copied.output
    assert json.loads(copied.stdout) == {"protected": ["openai"], "removed_from_plain": []}
    moved = CliRunner().invoke(app, ["profile", "protect-keys", "--remove-plain"])
    assert moved.exit_code == 0, moved.output
    assert "openai" in moved.output
    for result in (shown, copied, moved):
        assert "made-up" not in result.output and "made_up" not in result.output


@pytest.mark.parametrize("number", [errno.ENOSPC, errno.EACCES, errno.EROFS])
def test_a_key_that_cannot_be_saved_says_why_and_keeps_the_old_one(
    number: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.save_config(AppConfig())
    save_persisted_profile_key("mine", "sk-made-up-old")

    def refuse(*_args: object) -> None:
        # The system's own text is in the person's language on Windows, so only the number counts.
        raise OSError(number, "Ο δίσκος δεν δέχεται το αρχείο")

    with monkeypatch.context() as patch:
        patch.setattr("os.replace", refuse)
        with pytest.raises(ConfigError) as refused:
            save_persisted_profile_key("mine", "sk-made-up-new")
    assert f": {os.strerror(number)}." in str(refused.value)
    assert "sk-made-up" not in str(refused.value)
    assert load_persisted_profile_keys()["mine"] == "sk-made-up-old"


@pytest.mark.parametrize("damage", [b"", b"cut"])
def test_a_damaged_key_file_does_not_keep_new_keys_from_being_saved(damage: bytes) -> None:
    from alysis_code.mcp.token_store import filesystem_master_key_path

    save_persisted_profile_key("openai", "sk-made-up-one")
    key_file = filesystem_master_key_path(saved_keys_path())
    if not key_file.exists():
        pytest.skip("This computer keeps the key outside a file.")
    key_file.write_bytes(damage)
    saved_keys._cache = None  # As in a new engine.

    save_persisted_profile_key("anthropic", "sk-made-up-two")

    assert load_persisted_profile_keys()["anthropic"] == "sk-made-up-two"
    assert damage in [path.read_bytes() for path in key_file.parent.glob("*unreadable*")]
