"""Signing in to Alysis again, or as somebody else, while an owl's chat is open.

A new sign-in is a new account key. The chat's next message runs on it, as a chat opened now would,
and nothing the previous account had granted outlives it.
"""

from dataclasses import replace

import pytest

from alysis_code.config import _data_dir
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_owl_reload import setup
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Model
from tests.test_acp_session_load import workspace as workspace
from tests.test_owl_worker_files import Author, answer, approval, launch
from tests.test_owl_worker_scope import _connected, _terminal


def _sign_in(world, plan, account):
    world.connected["alysis"] = replace(plan, account_scope=account)


def _identify(world, monkeypatch, engine):
    def identity():
        plan = world.connected.get("alysis")
        return frozenset(world.connected), plan.account_scope if plan else ""

    monkeypatch.setattr(engine.agent._source_catalog, "_identity", identity)


def _refused(engine, sid, turn, text):
    reply = engine.answer(engine.request("session/prompt", _owl_prompt(sid, turn, text)))
    return "error" in reply


@pytest.mark.parametrize("signed_out_between", [False, True])
@pytest.mark.parametrize("text", ["Συνέχισε, παρακαλώ.", "Go on.", "继续"])
def test_an_open_chat_answers_after_a_new_sign_in(workspace, monkeypatch, signed_out_between, text):
    model = _Model("Έτοιμο.")
    with _connected(workspace, monkeypatch, model) as (engine, world):
        plan = world.connected["alysis"]
        _sign_in(world, plan, "first")
        _identify(world, monkeypatch, engine)
        sid = engine.call("session/new", setup(engine))["sessionId"]
        engine.call("session/prompt", _owl_prompt(sid, "one", "Γεια"))
        loads = []
        call = engine.agent._call

        def watched(method, params):
            if method == "session.setModel":
                loads.append(params)
            return call(method, params)

        monkeypatch.setattr(engine.agent, "_call", watched)
        if signed_out_between:
            world.connected.pop("alysis")
            assert _refused(engine, sid, "out", text)
        _sign_in(world, plan, "second")
        for turn in ("two", "three"):
            assert engine.call("session/prompt", _owl_prompt(sid, turn, text))["stopReason"] == (
                "end_turn"
            )
        assert engine.agent._session(sid).choice.source.account_scope == "second"
        # The new account's key is read once, before anything is sent with it.
        assert [one.get("reload_profile") for one in loads] == [True]


def test_a_model_the_new_account_lacks_is_never_borrowed_from_the_old_one(workspace, monkeypatch):
    model = _Model("Έτοιμο.")
    with _connected(workspace, monkeypatch, model) as (engine, world):
        plan = world.connected["alysis"]
        _sign_in(world, plan, "first")
        _identify(world, monkeypatch, engine)
        sid = engine.call("session/new", setup(engine))["sessionId"]
        engine.call("session/set_model", {"sessionId": sid, "modelId": "small"})
        others = tuple(one for one in plan.models if one.id != "small")
        _sign_in(world, replace(plan, models=others), "second")
        asked = len(model.requests)
        assert _refused(engine, sid, "two", "你好")
        assert len(model.requests) == asked


def test_a_grant_waiting_from_the_old_account_is_not_used_by_the_new_one(workspace, monkeypatch):
    with _connected(workspace, monkeypatch, Author()) as (engine, world):
        plan = world.connected["alysis"]
        _sign_in(world, plan, "first")
        _identify(world, monkeypatch, engine)
        sid = launch(engine)
        ask = approval(engine)
        path = (
            _data_dir()
            / "owl-outputs"
            / ask["params"]["_meta"]["alysis"]["owlWorker"]["file"]["path"]
        )
        _sign_in(world, plan, "second")
        engine.call("session/prompt", _owl_prompt(sid, "next", "Άλλο;"))
        answer(engine, ask)
        assert _terminal(engine)["kind"] in {"worker.failed", "worker.cancelled"}
        assert not path.exists()
