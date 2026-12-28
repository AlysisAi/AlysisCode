"""A damaged saved database never ends the chats that need it, and is never deleted."""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import pytest

from alysis_code.damaged_database import recover_damaged_database
from alysis_code.ide.mcp_oauth_lifecycle import McpOAuthFlowRegistry
from alysis_code.ide.prompt_queue import (
    DurablePromptQueue,
    PromptQueueConfig,
    PromptQueueStorageError,
)
from alysis_code.ide.stdio_bridge import StdioBridge
from alysis_code.ide.structured_state import DurableStructuredState
from alysis_code.local_memory import MemoryStore, _memory_context


def _zeros(data: bytes) -> bytes:
    return bytes(len(data))


def _half(data: bytes) -> bytes:
    return data[: len(data) // 2 + 100]


def _start_only(data: bytes) -> bytes:
    return data[:4096]


def _other_contents(data: bytes) -> bytes:
    return "Δεν είναι βάση δεδομένων.\n".encode() * 400


every_damage = pytest.mark.parametrize("damage", [_zeros, _half, _start_only, _other_contents])


def _damage(path: Path, damage) -> bytes:
    for side in ("-wal", "-shm"):
        path.with_name(path.name + side).unlink(missing_ok=True)
    data = damage(path.read_bytes())
    path.write_bytes(data)
    return data


def _queue(path: Path) -> DurablePromptQueue:
    return DurablePromptQueue(path, config=PromptQueueConfig(busy_timeout_seconds=0.2))


def _enqueue(queue: DurablePromptQueue, key: str) -> None:
    queue.enqueue(session_id="chat", idempotency_key=key, payload={"message": f"Γεια {key}"})


@every_damage
def test_a_damaged_queue_is_kept_aside_and_the_engine_starts(tmp_path: Path, damage) -> None:
    path = tmp_path / "prompt-queue.sqlite3"
    first = _queue(path)
    for number in range(40):
        _enqueue(first, f"a{number}")
    kept = _damage(path, damage)

    _enqueue(_queue(path), "after")

    assert [item.payload["message"] for item in _queue(path).list(session_id="chat")] == [
        "Γεια after"
    ]
    aside = tmp_path / "prompt-queue.unreadable-1.sqlite3"
    assert aside.read_bytes() == kept


def test_a_second_damaged_queue_does_not_replace_the_first_one_kept(tmp_path: Path) -> None:
    path = tmp_path / "prompt-queue.sqlite3"
    for _ in range(2):
        _queue(path)
        _damage(path, _zeros)
    _queue(path)
    assert (tmp_path / "prompt-queue.unreadable-1.sqlite3").exists()
    assert (tmp_path / "prompt-queue.unreadable-2.sqlite3").exists()


def test_damage_met_later_costs_one_step_only(tmp_path: Path) -> None:
    path = tmp_path / "prompt-queue.sqlite3"
    queue = _queue(path)
    _enqueue(queue, "before")
    _damage(path, _other_contents)
    with pytest.raises(PromptQueueStorageError):
        _enqueue(queue, "lost")
    _enqueue(queue, "after")
    assert len(queue.list(session_id="chat")) == 1


def test_a_queue_that_is_only_in_use_stays_where_it_is(tmp_path: Path) -> None:
    path = tmp_path / "prompt-queue.sqlite3"
    _enqueue(_queue(path), "waiting")
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("PRAGMA locking_mode = EXCLUSIVE")
    other.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(PromptQueueStorageError):
            _enqueue(_queue(path), "refused")
    finally:
        other.close()
    assert not list(tmp_path.glob("*unreadable*"))
    assert len(_queue(path).list(session_id="chat")) == 1


def test_a_queue_of_a_newer_version_stays_where_it_is(tmp_path: Path) -> None:
    path = tmp_path / "prompt-queue.sqlite3"
    _queue(path)
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 99")
    db.close()
    with pytest.raises(PromptQueueStorageError, match="not supported"):
        _queue(path)
    assert not list(tmp_path.glob("*unreadable*"))


def test_a_sound_or_missing_database_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "some.sqlite3"
    assert recover_damaged_database(path)
    assert not path.exists()
    _queue(path)
    before = path.read_bytes()
    assert recover_damaged_database(path)
    assert path.read_bytes() == before


@every_damage
def test_damaged_questions_are_kept_aside(tmp_path: Path, damage) -> None:
    path = tmp_path / "state" / "questions.sqlite3"
    (tmp_path / "work").mkdir()

    def store() -> DurableStructuredState:
        return DurableStructuredState(owner_id="owner", workspace_root=tmp_path / "work", path=path)

    store()
    kept = _damage(path, damage)
    store()
    if damage is not _start_only:
        assert (path.parent / "questions.unreadable-1.sqlite3").read_bytes() == kept


@every_damage
def test_a_damaged_memory_is_kept_aside_and_chats_go_on(tmp_path: Path, damage) -> None:
    store = MemoryStore(tmp_path / "memory")
    with store.transaction() as db:
        db.executemany(
            "INSERT INTO settings VALUES (?, ?)", [(f"k{n}", "ä" * 300) for n in range(60)]
        )
    kept = _damage(store.path, damage)

    # Damage in the middle is met by the read itself, which fails once.
    for _ in range(2):
        try:
            assert store.snapshot()["enabled"] is True
            break
        except sqlite3.Error:
            continue
    assert store.snapshot()["enabled"] is True
    aside = store.home / "memory.unreadable-1.sqlite3"
    assert aside.read_bytes() == kept
    # The person and the model are told, until the kept file is gone.
    current = store.snapshot(accessible_only=True)
    assert current["damaged_files"] == [str(aside)]
    assert str(aside) in _memory_context(current)
    aside.unlink()
    assert str(aside) not in _memory_context(store.snapshot(accessible_only=True))


@every_damage
def test_damaged_sign_ins_in_progress_do_not_stop_the_engine(tmp_path: Path, damage) -> None:
    path = tmp_path / "oauth.sqlite3"
    redirects = ("http://127.0.0.1:8765/oauth/callback",)
    McpOAuthFlowRegistry(object(), path, redirect_allowlist=redirects)
    kept = _damage(path, damage)
    McpOAuthFlowRegistry(object(), path, redirect_allowlist=redirects)
    assert (tmp_path / "oauth.unreadable-1.sqlite3").read_bytes() == kept


@pytest.mark.parametrize("where", ["a file", "the queue"])
def test_the_app_hears_that_the_disk_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    out = io.StringIO()
    bridge = StdioBridge(stdout=out)
    queue = _queue(tmp_path / "prompt-queue.sqlite3")

    def full(_request: object) -> None:
        if where == "a file":
            raise OSError(28, "No space left on device", "/home/Άννα/secret")
        with queue._transaction() as db:
            db.execute("PRAGMA max_page_count = 1")
            db.execute("CREATE TABLE more AS SELECT zeroblob(900000)")

    monkeypatch.setattr(bridge, "_dispatch", full)
    bridge.process_line('{"protocol_version": "1", "id": "r", "method": "health", "params": {}}\n')

    error = json.loads(out.getvalue())["error"]
    assert (error["code"], error["message"]) == ("disk_full", "No space left on device.")
