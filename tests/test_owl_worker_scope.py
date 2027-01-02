"""Authority changes while real ACP workers are running, idle or awaiting a file grant."""

from contextlib import closing, contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from alysis_code.ai_sources import AiSources, SourceCatalog
from alysis_code.config import _data_dir
from alysis_code.ide import stdio_bridge
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_owl_reload import Background, load, send, setup, update
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace
from tests.test_acp_sources import TAKES, _World
from tests.test_owl_worker_files import Author, answer, approval, launch


@contextmanager
def _connected(workspace, monkeypatch, model):
    def key(cfg):
        return SimpleNamespace(key="fixture", source="fixture")

    monkeypatch.setattr("alysis_code.agent.session.resolve_api_key", key)
    monkeypatch.setattr("alysis_code.ide.provider_switch.resolve_api_key", key)
    monkeypatch.setattr("alysis_code.ide.provider_switch.make_llm_client", lambda **_: model)
    world = _World(workspace.parent, monkeypatch)

    def config():
        cfg = world.config()
        cfg.stream = False
        cfg.skills_auto_invoke = False
        return cfg

    monkeypatch.setattr(stdio_bridge, "load_config", config)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        engine.agent._provided_catalog = SourceCatalog(
            read=lambda: AiSources(tuple(world.connected.values()), active=world.active),
            connected=lambda: frozenset(world.connected),
            keep_seconds=0,
        )
        engine.call("initialize", {"protocolVersion": 1, "clientCapabilities": TAKES})
        yield engine, world


def _terminal(engine, earlier=None):
    return update(
        engine.out.wait_for(
            lambda m: (
                update(m).get("kind") in {"worker.done", "worker.cancelled", "worker.failed"}
                and update(m)["worker"]["id"] != earlier
            ),
            timeout=5,
        )
    )


@pytest.mark.parametrize(
    "change",
    ["offline", "disconnected", "denied", "after_intent", "identity", "grant", "worker_grant"],
)
def test_pending_grant_cannot_survive_source_loss(workspace, monkeypatch, change):
    class Alternate(Author):
        def chat(self, **kwargs):
            reply = super().chat(**kwargs)
            if len(self.calls) == 1:
                reply.tool_calls[0].arguments["model"] = "seeing"
            return reply

    model = Alternate() if change == "worker_grant" else Author()
    with _connected(workspace, monkeypatch, model) as (engine, world):
        if change == "identity":
            world.connected["alysis"] = replace(world.connected["alysis"], account_scope="first")
            monkeypatch.setattr(
                engine.agent._source_catalog,
                "_identity",
                lambda: (frozenset(world.connected), world.connected["alysis"].account_scope),
            )
        sid = launch(engine)
        ask = approval(engine)
        job = ask["params"]["_meta"]["alysis"]["owlWorker"]
        path = _data_dir() / "owl-outputs" / job["file"]["path"]
        plan = world.connected["alysis"]
        if change == "after_intent":
            from alysis_code.acp.owl_worker_files import INTENT

            store = engine.agent._owl_activity.engine_sessions[sid].store
            append = store.append

            def disconnect(kind, payload, *args, **kwargs):
                event = append(kind, payload, *args, **kwargs)
                if kind == INTENT:
                    world.connected.pop("alysis")
                return event

            monkeypatch.setattr(store, "append", disconnect)
        elif change == "identity":
            world.connected["alysis"] = replace(plan, account_scope="replacement")
        elif change == "denied":
            world.connected["alysis"] = replace(plan, models=(), default_model="")
        elif change in {"grant", "worker_grant"}:
            target = "seeing" if change == "worker_grant" else "small"
            models = tuple(replace(m, output=1234) if m.id == target else m for m in plan.models)
            world.connected["alysis"] = replace(plan, models=models)
            if change == "worker_grant":
                load(engine, sid, setup(engine))
            else:
                engine.call("session/prompt", _owl_prompt(sid, "next", "继续"))
            world.connected["alysis"] = plan
        else:
            world.connected.pop("alysis")
        if change in {"disconnected", "denied"}:
            failed = engine.answer(
                engine.request("session/prompt", _owl_prompt(sid, "next", "Άλλο;"))
            )
            assert "error" in failed
            # A restored connection must not revive the old pending grant.
            world.connected["alysis"] = plan
        answer(engine, ask)
        result = _terminal(engine)
        assert not path.exists()
        assert result["kind"] in {"worker.failed", "worker.cancelled"}
        assert "artifact" not in result
        if change == "after_intent":
            assert result["reason"] == "uncertain"


@pytest.mark.parametrize(
    "change",
    [
        "profile",
        "selection",
        "plan",
        "offline",
        "transient",
        "launch_limit",
        "worker_effort",
        "worker_limit_reload",
    ],
)
def test_running_worker_rechecks_authority(workspace, monkeypatch, change):
    model = Background("Antwort", worker_model="seeing")
    with _connected(workspace, monkeypatch, model) as (engine, world):
        sid = engine.call("session/new", setup(engine))["sessionId"]
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", "Prüfen."))
            assert model.started.wait(5)
            if change == "offline":
                world.connected.pop("alysis")
            elif change in {"profile", "selection"}:
                value = "mine::vendor/m" if change == "profile" else "small"
                engine.call("session/set_model", {"sessionId": sid, "modelId": value})
            elif change in {"launch_limit", "worker_effort", "worker_limit_reload"}:
                plan = world.connected["alysis"]
                launch, worker, other = plan.models
                if change == "launch_limit":
                    launch = replace(launch, max_input=1234)
                elif change == "worker_effort":
                    worker = replace(worker, efforts=("low",), default_effort="low")
                else:
                    worker = replace(worker, output=1234)
                world.connected["alysis"] = replace(plan, models=(launch, worker, other))
                if change == "worker_limit_reload":
                    load(engine, sid, setup(engine))
                else:
                    engine.call("session/prompt", _owl_prompt(sid, "next", "你好"))
            else:
                plan = world.connected["alysis"]
                world.connected["alysis"] = replace(
                    plan, models=plan.models[:1], discovery_incomplete=change == "transient"
                )
                reply = engine.answer(
                    engine.request("session/prompt", _owl_prompt(sid, "next", "你好"))
                )
                assert ("error" in reply) == (change == "transient")
        finally:
            model.release.set()
        result = _terminal(engine)
        if change == "transient":
            assert result["kind"] == "worker.done" and result["text"] == model.reply
        else:
            assert result["kind"] == "worker.cancelled" and "text" not in result
            activity = engine.agent._owl_activity
            with activity.lock:
                assert not activity.idle and not activity.workers
                assert not engine.agent._sessions[sid].pending_worker_reports


def test_a_half_report_goes_with_its_disconnected_source(workspace, monkeypatch):
    class HalfWay(Background):
        def chat(self, **kwargs):
            reply = super().chat(**kwargs)
            cut = reply.content == self.reply
            return replace(reply, raw={"finish_reason": "length"}) if cut else reply

    model = HalfWay("Die erste Quelle ist von 2019.", worker_model="seeing")
    with _connected(workspace, monkeypatch, model) as (engine, world):
        sid = engine.call("session/new", setup(engine))["sessionId"]
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", "Prüfen."))
            assert model.started.wait(5)
            world.connected.pop("alysis")
        finally:
            model.release.set()
        result = _terminal(engine)
        assert result["kind"] == "worker.cancelled"
        assert model.reply not in str(engine.updates(sid))
        activity = engine.agent._owl_activity
        with activity.lock:
            log = activity.engine_sessions[sid].store.events_snapshot()
            assert model.reply not in str(log)
            assert not engine.agent._sessions[sid].pending_worker_reports


@pytest.mark.parametrize("when", ["followup", "reload", "dispatch"])
def test_refresh_rechecks_each_assigned_model(workspace, monkeypatch, when):
    from alysis_code.acp import worker_slots

    class Pair(Background):
        def chat(self, **kwargs):
            reply = super().chat(**kwargs)
            if reply.tool_calls:
                reply.tool_calls[1].arguments["model"] = "seeing"
            return reply

    monkeypatch.setattr(worker_slots, "CAPACITY", 1)
    model = Pair("Antwort", jobs=2)
    with _connected(workspace, monkeypatch, model) as (engine, world):
        sid = engine.call("session/new", setup(engine))["sessionId"]
        try:
            engine.call("session/prompt", _owl_prompt(sid, "start", "Prüfen."))
            assert model.started.wait(5)
            first, queued = engine.agent._owl_activity.workers.values()
            assert (first.model, queued.model) == ("small", "seeing")
            plan = world.connected["alysis"]
            primary, alternate, other = plan.models
            world.connected["alysis"] = replace(
                plan, models=(primary, replace(alternate, max_input=1234), other)
            )
            if when == "followup":
                engine.call("session/prompt", _owl_prompt(sid, "next", "继续"))
            elif when == "reload":
                load(engine, sid, setup(engine))
        finally:
            model.release.set()
        one = _terminal(engine)
        two = _terminal(engine, one["worker"]["id"])
        assert {u["worker"]["id"]: u["kind"] for u in (one, two)} == {
            first.id: "worker.done",
            queued.id: "worker.cancelled",
        }


class _Continued(_Model):
    resume = ""
    assign = True

    def chat(self, *, messages, tools=None, **kwargs):
        if any(t["function"]["name"] == "start_owl_worker" for t in tools or []):
            if self.resume and not self.assign:
                return LLMResponse(content="✓", tool_calls=[], raw={})
            args = {"brief": "比较资料", "handoff_reply": "✓"}
            if self.resume:
                args["resume_task"] = self.resume
            return LLMResponse(
                content="", tool_calls=[ToolCall("job", "start_owl_worker", args)], raw={}
            )
        return super().chat(messages=messages)


@pytest.mark.parametrize(
    "change", ["title", "expiry", "discard", "mode", "profile", "catalog", "image", "retirement"]
)
def test_resume_cannot_revive_obsolete_scope(workspace, monkeypatch, change):
    model = _Continued("第一个选择。")
    with _connected(workspace, monkeypatch, model) as (engine, world):
        params = setup(engine)
        sid = engine.call("session/new", params)["sessionId"]
        engine.call("session/prompt", _owl_prompt(sid, "first", "一"))
        model.resume = _terminal(engine)["worker"]["id"]
        activity = engine.agent._owl_activity
        with activity.lock:
            previous = activity.idle[model.resume]
            if change == "expiry":
                activity.idle[model.resume] = replace(previous, expires=0)
        if change == "title":
            params["_meta"]["alysis"]["owlProfile"]["title"] = "笔记"
            load(engine, sid, params)
        elif change in {"catalog", "image", "retirement"}:
            model.assign = False
            _harmless_refresh(engine, sid, world, change)
            model.assign = True
        elif change == "discard":
            send(engine, {"method": "_alysis/owls/discardWorkers", "params": {"sessionId": sid}})
        elif change == "mode":
            for mode in ("read_only", "default"):
                engine.call("session/set_mode", {"sessionId": sid, "modeId": mode})
        elif change == "profile":
            for choice in ("mine::vendor/m", "auto"):
                engine.call("session/set_model", {"sessionId": sid, "modelId": choice})
        assert len(model.requests) == 1
        engine.call("session/prompt", _owl_prompt(sid, "second", "二"))
        second = _terminal(engine, model.resume)
        assert second["kind"] == "worker.done"
        assert len(model.requests) == 2
        with activity.lock:
            child = activity.idle[second["worker"]["id"]].child_id
            keep = change in {"title", "catalog", "image", "retirement"}
            assert (child == previous.child_id) == keep
            if not keep:
                assert not engine.agent._session_or_none(previous.child_id)


def _harmless_refresh(engine, sid, world, change):
    from tests.test_acp_agent import _PNG

    prompt = _owl_prompt(sid, "refresh", "Τι βλέπεις;")
    image = change in {"image", "image_queued"}
    if image:
        prompt["prompt"].append({"type": "image", "data": _PNG, "mimeType": "image/png"})
    elif change in {"retirement", "replacement_reload"}:
        plan = world.connected["alysis"]
        launch, worker, other = plan.models
        models = (launch, worker)
        if change == "replacement_reload":
            models += (replace(other, id="replacement", output=65536),)
        world.connected["alysis"] = replace(plan, models=models)
    elif change == "aggregate":
        plan = world.connected["alysis"]
        world.connected["alysis"] = replace(
            plan, models=tuple(replace(m, plan_max_output=524288) for m in plan.models)
        )
    else:
        plan = world.connected["alysis"]
        world.connected["alysis"] = replace(
            plan,
            name="Συνδρομή",
            models=tuple(replace(m, name="名称" + m.id) for m in reversed(plan.models)),
        )
    if change in {"reload", "replacement_reload"}:
        load(engine, sid, setup(engine))
    engine.call("session/prompt", prompt)
    assert engine.agent._sessions[sid].choice.model == ("seeing" if image else "small")
    if change == "image_queued":
        return
    # Re-open after image routing to exercise the text default on load, too.
    params = setup(engine)
    params["_meta"]["alysis"]["owlProfile"]["title"] = "Νέος τίτλος"
    load(engine, sid, params)


@pytest.mark.parametrize(
    "change",
    ["catalog", "reload", "image", "image_queued", "retirement", "replacement_reload", "aggregate"],
)
def test_harmless_refresh_preserves_running_and_queued_tasks(workspace, monkeypatch, change):
    from alysis_code.acp import worker_slots

    monkeypatch.setattr(worker_slots, "CAPACITY", 1)
    alternate = "seeing" if change in {"retirement", "replacement_reload"} else None
    model = Background("Quellen.", jobs=2, worker_model=alternate)
    with _connected(workspace, monkeypatch, model) as (engine, world):
        if change == "aggregate":
            plan = world.connected["alysis"]
            world.connected["alysis"] = replace(
                plan,
                models=tuple(replace(m, output=32000, plan_max_output=384000) for m in plan.models),
            )
        if change == "image_queued":
            # The automatic text route need not appear on the image route's worker shortlist.
            plan = world.connected["alysis"]
            world.connected["alysis"] = replace(
                plan, models=tuple(replace(m, plan_id="plan_5") for m in plan.models)
            )
        sid = engine.call("session/new", setup(engine))["sessionId"]
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", "Prüfen."))
            assert model.started.wait(5)
            first, second = engine.agent._owl_activity.workers.values()
            assert (first.state, second.state) == ("running", "queued")
            _harmless_refresh(engine, sid, world, change)
            assert not first.cancelled and not second.cancelled
        finally:
            model.release.set()
        for expected in [first, second]:
            result = _terminal(engine, None if expected is first else first.id)
            assert result["kind"] == "worker.done" and result["message_id"] == expected.id


@pytest.mark.parametrize(
    "change", ["catalog", "reload", "image", "retirement", "replacement_reload"]
)
def test_harmless_refresh_retains_the_original_pending_grant(workspace, monkeypatch, change):
    with _connected(workspace, monkeypatch, Author()) as (engine, world):
        sid = launch(engine)
        ask = approval(engine)
        job = ask["params"]["_meta"]["alysis"]["owlWorker"]
        _harmless_refresh(engine, sid, world, change)
        answer(engine, ask)
        result = _terminal(engine)
        assert result["kind"] == "worker.done" and result["message_id"] == job["id"]
        assert result["artifact"]["verified"] and result["artifact"]["path"] == job["file"]["path"]
