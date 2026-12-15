"""A move claim holds one of today's owls in place while the desktop app moves it to New Owls.

The same checks run on the SQLite store, through the HTTP routes the app calls, and on the hosted
PostgreSQL store (with ALYSIS_BOTS_TEST_POSTGRES_DSN), where today's Cloud keeps its owls.
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from alysis_code.bots import move_claims
from alysis_code.bots.app import Settings, create_app
from alysis_code.bots.models import BotInput, BotOrganizeInput, TaskInput
from alysis_code.bots.move_claims import MoveClaimInput, MoveClaimRef
from alysis_code.bots.owl_move import summary
from alysis_code.bots.store import Conflict

TOKEN = "t" * 40
FIRST, SECOND, THIRD = "a" * 32, "b" * 32, "c" * 32


def sqlite_store(tmp_path):
    settings = Settings(
        tmp_path / "bots.db", TOKEN, "fixture", "https://example.invalid", "fixture"
    )
    app = create_app(settings)
    return app.state.store, settings.owner, None


def postgres_store(tmp_path):
    dsn = os.environ.get("ALYSIS_BOTS_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set ALYSIS_BOTS_TEST_POSTGRES_DSN to use disposable PostgreSQL 18")
    from alysis_code.bots.object_storage import LocalObjectStorage
    from alysis_code.bots.postgres import PostgresStore

    store = PostgresStore(
        dsn, objects=LocalObjectStorage(tmp_path / "objects"), state_directory=tmp_path / "pg"
    )
    return store, "account:" + str(uuid4()), store.close


@pytest.fixture(params=["sqlite", "postgres"])
def backend(request, tmp_path):
    store, owner, close = (sqlite_store if request.param == "sqlite" else postgres_store)(tmp_path)
    try:
        yield store, owner
    finally:
        if close:
            close()


def owl(store, owner, name="Ήρα", purpose="日本語の要約"):
    bot = store.save_bot(owner, BotInput(name=name, purpose=purpose))
    chat = store.create_chat(owner, bot["id"], "Συνομιλία")
    return bot["id"], chat["id"]


def claim(store, owner, bot_id, value, replaces=None):
    return move_claims.claim(store, owner, bot_id, MoveClaimInput(claim=value, replaces=replaces))


def archived(store, owner, bot_id):
    return next(b for b in store.list_bots(owner) if b["id"] == bot_id)["archived_at"] is not None


def listed_move(store, owner, bot_id):
    return next(b for b in store.list_bots(owner) if b["id"] == bot_id).get("move")


def test_a_claim_holds_the_owl_against_every_way_back(backend):
    store, owner = backend
    bot_id, chat_id = owl(store, owner)
    answer = claim(store, owner, bot_id, FIRST)
    assert answer["granted"] is True and answer["current"]["claim"] == FIRST
    assert archived(store, owner, bot_id)
    assert listed_move(store, owner, bot_id) == "moving"
    assert summary(store, owner, bot_id)["claim"]["claim"] == FIRST
    # A message, from any of the person's apps, would bring an archived owl back: not this one.
    with pytest.raises(Conflict):
        store.enqueue(owner, chat_id, TaskInput(message="Γεια σου", request_id="claim-msg-1"))
    with pytest.raises(Conflict):
        store.organize_bot(owner, bot_id, BotOrganizeInput(archived=False))
    with pytest.raises(Conflict):
        store.delete_bot(owner, bot_id)
    assert archived(store, owner, bot_id)
    # The same claim again is the same hold.
    assert claim(store, owner, bot_id, FIRST)["granted"] is True


def test_one_claim_at_a_time_and_a_takeover_names_the_current_one(backend):
    store, owner = backend
    bot_id, _ = owl(store, owner, name="Ζευς")
    assert claim(store, owner, bot_id, FIRST)["granted"]
    other = claim(store, owner, bot_id, SECOND)
    assert other == {"granted": False, "current": other["current"]}
    assert other["current"]["claim"] == FIRST
    # Taking over something that isn't the current claim is refused.
    assert claim(store, owner, bot_id, SECOND, replaces=THIRD)["granted"] is False
    taken = claim(store, owner, bot_id, SECOND, replaces=FIRST)
    assert taken["granted"] and taken["current"]["claim"] == SECOND
    # The earlier claim can no longer release or finish it.
    assert move_claims.release(store, owner, bot_id, MoveClaimRef(claim=FIRST))["released"] is False
    assert move_claims.moved(store, owner, bot_id, MoveClaimRef(claim=FIRST))["moved"] is False
    assert archived(store, owner, bot_id)


def test_a_working_owl_is_not_claimed(backend):
    store, owner = backend
    bot_id, chat_id = owl(store, owner, name="Owl")
    store.enqueue(owner, chat_id, TaskInput(message="Summarize this", request_id="claim-work-1"))
    with pytest.raises(Conflict):
        claim(store, owner, bot_id, FIRST)
    assert not archived(store, owner, bot_id)
    assert listed_move(store, owner, bot_id) is None


def test_release_puts_the_owl_back_as_it_was(backend):
    store, owner = backend
    live, chat_id = owl(store, owner, name="Αθηνά")
    resting, _ = owl(store, owner, name="休み")
    store.organize_bot(owner, resting, BotOrganizeInput(archived=True))
    for bot_id, before in ((live, False), (resting, True)):
        held = claim(store, owner, bot_id, FIRST)
        assert held["granted"] and held["current"]["archived_before"] is before
        assert move_claims.release(store, owner, bot_id, MoveClaimRef(claim=FIRST))["released"]
        assert listed_move(store, owner, bot_id) is None
    assert not archived(store, owner, live)
    assert archived(store, owner, resting)
    # Back where it was: a message reaches it again.
    store.enqueue(owner, chat_id, TaskInput(message="Γεια", request_id="claim-back-1"))


def test_moved_is_for_good(backend):
    store, owner = backend
    bot_id, chat_id = owl(store, owner, name="Ερμής")
    assert claim(store, owner, bot_id, FIRST)["granted"]
    assert move_claims.moved(store, owner, bot_id, MoveClaimRef(claim=FIRST))["moved"] is True
    assert listed_move(store, owner, bot_id) == "moved"
    assert move_claims.release(store, owner, bot_id, MoveClaimRef(claim=FIRST))["released"] is False
    assert claim(store, owner, bot_id, SECOND, replaces=FIRST)["granted"] is False
    with pytest.raises(Conflict):
        store.enqueue(owner, chat_id, TaskInput(message="Hello", request_id="claim-moved-1"))
    assert archived(store, owner, bot_id)
    # The person may still delete the archived original once its copy shows.
    store.delete_bot(owner, bot_id)
    assert all(b["id"] != bot_id for b in store.list_bots(owner))


def test_routes_and_capability(tmp_path):
    settings = Settings(
        tmp_path / "bots.db", TOKEN, "fixture", "https://example.invalid", "fixture"
    )
    app = create_app(settings)
    client = TestClient(app)
    client.headers["Authorization"] = "Bearer " + TOKEN
    assert "owl_move_claim" in client.get("/v1/status").json()["capabilities"]
    bot_id, _ = owl(app.state.store, settings.owner)
    held = client.post(f"/v1/bots/{bot_id}/move/claim", json={"claim": FIRST})
    assert held.status_code == 200 and held.json()["granted"] is True
    assert client.get(f"/v1/bots/{bot_id}/move").json()["claim"]["claim"] == FIRST
    assert client.patch(f"/v1/bots/{bot_id}/organize", json={"archived": False}).status_code == 409
    assert (
        client.post(f"/v1/bots/{bot_id}/move/claim", json={"claim": "not-hex"}).status_code == 422
    )
    assert client.post(f"/v1/bots/{bot_id}/move/moved", json={"claim": FIRST}).json()["moved"]
    assert [b["move"] for b in client.get("/v1/bots").json() if b["id"] == bot_id] == ["moved"]
