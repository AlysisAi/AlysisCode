"""Assignment-bound output via real ACP, bridge, store and local writer with a fake model."""

import hashlib
import json
import os
import threading
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from alysis_code.acp import owl_worker_files as files
from alysis_code.config import _data_dir
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace
from tests.test_owls_failures import _turn_event_validator

NAME = "Κείμενο.md"
CONTENT = "Δοκιμή σε αρχείο."
SUMMARY = "Το αρχείο είναι έτοιμο."
SOURCE = "person-message-17"


class Author(_Model):
    brief = "Ετοίμασε το αρχείο."

    def __init__(self, target=None, *, write=True):
        self.write = write
        super().__init__("Done.")
        self.target = target or {"operation": "create", "name": NAME}
        self.calls = []
        self.output = {"name": NAME, "text": CONTENT, "summary": SUMMARY}

    def chat(self, *, messages, tools=None, **kwargs):
        schemas = {t["function"]["name"]: t["function"]["parameters"] for t in tools or []}
        self.calls.append(schemas)
        if len(self.calls) == 1:
            tool = ToolCall(
                "launch",
                "start_owl_worker",
                {
                    "brief": self.brief,
                    "file": self.target,
                    "handoff_reply": "Το ετοιμάζω.",
                },
            )
        elif len(self.calls) == 2 and self.write:
            tool = ToolCall("publish", "make_owl_file", self.output)
        else:
            return super().chat(messages=messages)
        return LLMResponse(content="", tool_calls=[tool], raw={})


def setup(engine):
    params = engine.setup("")
    params["_meta"]["alysis"].update(
        owlTurnEvents=True,
        owlProfile={"owlId": "juniper", "name": "Juniper"},
        replay=False,
    )
    return params


def launch(engine, *, auto=False):
    sid = engine.call("session/new", setup(engine))["sessionId"]
    if auto:
        engine.call("session/set_mode", {"sessionId": sid, "modeId": "auto"})
    prompt = _owl_prompt(sid, "start", "Δημιούργησε ένα αρχείο.")
    prompt["_meta"]["alysis"].update(owlSource={"id": SOURCE}, owlWorkerFiles={"sourceId": SOURCE})
    engine.call("session/prompt", prompt)
    return sid


def approval(engine):
    return engine.out.wait_for(lambda m: m.get("method") == "session/request_permission", timeout=5)


def answer(engine, request, option="allow"):
    result = {"outcome": {"outcome": "selected", "optionId": option}}
    engine._to_agent.write(
        json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}) + "\n"
    )
    engine._to_agent.flush()


def wait(engine, kind):
    return engine.out.wait_for(
        lambda m: m.get("params", {}).get("update", {}).get("kind") == kind, timeout=5
    )["params"]["update"]


def test_file_permission_uses_the_public_assignment_label(workspace, monkeypatch):
    model = Author()
    model.brief = "mcp__test__private"
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        launch(engine)
        request = approval(engine)
        label = request["params"]["_meta"]["alysis"]["owlWorker"]
        worker = engine.agent._owl_activity.workers[label["id"]]
        assert worker.brief == model.brief
        assert label["brief"] == worker.public()["brief"] == "Background task"
        answer(engine, request)
        wait(engine, "worker.done")


def test_verified_worker_output_and_restart(workspace, monkeypatch):
    model = Author()
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        sid = launch(engine, auto=True)
        request = approval(engine)
        worker = request["params"]["_meta"]["alysis"]["owlWorker"]
        assert request["params"]["sessionId"] == sid
        assert [o["kind"] for o in request["params"]["options"]] == ["allow_once", "reject_once"]
        assert worker["file"] == {
            **model.target,
            "path": f"juniper/{datetime.now(UTC).date()}/{NAME}",
        }
        path = _data_dir() / "owl-outputs" / worker["file"]["path"]
        assert not path.exists()
        assert "file" in model.calls[0]["start_owl_worker"]["properties"]
        assert "make_owl_file" in model.calls[1]
        assert not {"start_owl_worker", "fs_write", "shell", "browser", "apply_patch"} & set(
            model.calls[1]
        )
        # A new foreground prompt stays usable while the request waits. Its own
        # worker tool has no authority over the earlier assignment.
        engine.call("session/prompt", _owl_prompt(sid, "other", "What time is it?"))
        assert "file" not in model.calls[-1]["start_owl_worker"]["properties"]
        answer(engine, request)
        answer(engine, request)
        result = wait(engine, "worker.done")
        assert path.read_text(encoding="utf-8") == CONTENT
        assert (
            result["artifact"]["artifactId"].split(".")[1]
            == hashlib.sha256(path.read_bytes()).hexdigest()
        )
        assert (
            path.resolve().relative_to((_data_dir() / "owl-outputs").resolve()).as_posix()
            == result["artifact"]["path"]
        )
        assert result["message_id"] == worker["id"] == result["artifact"]["turnId"]
        assert result["text"] == SUMMARY and result["sourceId"] == SOURCE
        assert result["worker"]["writes_file"] is True
        assert result["artifact"]["verified"] is True
        _turn_event_validator().validate(result["artifact"])
        assert not engine.agent._owl_activity.idle
        assert all(u["worker"]["writes_file"] for u in engine.updates(sid) if u.get("worker"))
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        reply = engine.call("session/load", {**setup(engine), "sessionId": sid})
        (restored,) = reply["_meta"]["alysis"]["owlWorkerResults"]
        assert restored["artifact"] == result["artifact"]
        assert restored["sourceId"] == SOURCE
        assert restored["worker"]["brief"] == NAME
        assert "preview" not in repr(restored) and CONTENT not in repr(restored)
        # Restoring a second time must neither write nor start another worker.
        calls = len(model.calls)
        path.write_text("changed")
        changed = engine.call("session/load", {**setup(engine), "sessionId": sid})
        (failed,) = changed["_meta"]["alysis"]["owlWorkerResults"]
        assert failed["kind"] == "worker.failed" and failed["reason"] == "uncertain"
        assert "artifact" not in failed and path.read_text() == "changed"
        assert failed["code"] == "worker_failed" and "text" not in failed
        # Clearing stops result recovery without releasing the original write reservation.
        store = engine.agent._bridge._sessions[sid].agent_session.store
        store.append("conversation_cleared", {})
        cleared = engine.call("session/load", {**setup(engine), "sessionId": sid})
        assert "owlWorkerResults" not in cleared["_meta"]["alysis"]
        assert SOURCE in engine.agent._sessions[sid].worker_outputs
        assert len(model.calls) == calls


def stop(engine, sid):
    engine._to_agent.write(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {
                    "sessionId": sid,
                    "_meta": {"alysis": {"command": {"type": "turn.stop", "turnId": "start"}}},
                },
            }
        )
        + "\n"
    )
    engine._to_agent.flush()


@pytest.mark.parametrize(
    "case", ["deny", "allow_session", "timeout", "stop", "slot", "scope", "collision", "symlink"]
)
def test_worker_file_requires_current_authority(workspace, monkeypatch, case):
    model = Author()
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        if case == "timeout":
            engine.agent._bridge._approval_timeout_seconds = 0.25
        sid = launch(engine)
        request = approval(engine)
        descriptor = request["params"]["_meta"]["alysis"]["owlWorker"]
        path = _data_dir() / "owl-outputs" / descriptor["file"]["path"]
        if case == "collision":
            path.parent.mkdir(parents=True)
            path.write_text("independent")
        if case == "symlink":
            path.parents[2].symlink_to(workspace, target_is_directory=True)
        if case == "slot":
            engine.agent._owl_activity.slots.release(descriptor["id"])
        if case == "scope":
            engine.call("session/set_mode", {"sessionId": sid, "modeId": "read_only"})
            engine.call("session/set_mode", {"sessionId": sid, "modeId": "default"})
        if case == "stop":
            stop(engine, sid)
        if case != "timeout":
            answer(engine, request, case if case in {"deny", "allow_session"} else "allow")
        wait(engine, "worker.cancelled" if case == "stop" else "worker.failed")
        answer(engine, request)
        assert not any(u.get("kind") == "worker.done" for u in engine.updates(sid))
        assert not list(workspace.rglob(NAME))
        if case == "collision":
            assert path.read_text() == "independent" and list(path.parent.iterdir()) == [path]
        else:
            assert not path.exists()


@pytest.mark.parametrize("change", ["none", "edit", "swap", "link", "remove"])
def test_replace_matches_the_file_at_assignment(workspace, monkeypatch, change):
    relative = f"juniper/2026-03-19/{NAME}"
    path = _data_dir() / "owl-outputs" / relative
    path.parent.mkdir(parents=True)
    path.write_text("initial")
    model = Author({"operation": "replace", "name": NAME, "path": relative})
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        launch(engine)
        request = approval(engine)
        assert request["params"]["_meta"]["alysis"]["owlWorker"]["file"] == model.target
        other = workspace / "other.md"
        other.write_text("initial")
        if change == "edit":
            path.write_text("changed")
        if change == "swap":
            other.replace(path)
        if change in {"remove", "link"}:
            path.unlink()
        if change == "link":
            path.symlink_to(other)
        answer(engine, request)
        if change == "none":
            update = wait(engine, "worker.done")
            assert update["artifact"]["path"] == relative
            assert path.read_text(encoding="utf-8") == CONTENT
        else:
            wait(engine, "worker.failed")
            if change == "remove":
                assert not path.exists()
            else:
                assert path.read_text() == ("changed" if change == "edit" else "initial")
            if change == "link":
                assert path.is_symlink() and other.read_text() == "initial"


@pytest.mark.parametrize(
    "case",
    ["redirect", "replace", "image", "false-receipt", "digest", "wrong-path", "pretend", "payment"],
)
def test_child_cannot_redirect_or_claim_unverified_output(workspace, monkeypatch, case):
    model = Author()
    if case == "redirect":
        model.output["name"] = "other.txt"
    elif case == "replace":
        model.output["replace"] = True
    elif case == "image":
        model.output["imageFrom"] = "/tmp/other.png"
    elif case == "payment":
        model.output["text"] = "4111 1111 1111 1111 09/29 345"
    elif case == "pretend":
        model.write = False
    else:
        original = files.create_output

        def malformed(*args, **kwargs):
            receipt = original(*args, **kwargs)
            if case == "false-receipt":
                receipt["verified"] = False
            elif case == "digest":
                receipt["artifactId"] = "0" * 32 + "." + "0" * 64
            else:
                receipt["path"] = "../other"
            return receipt

        monkeypatch.setattr(files, "create_output", malformed)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        launch(engine)
        update = wait(engine, "worker.failed")
        assert "artifact" not in update and "text" not in update
        assert update["code"] == "worker_failed"
        assert not any(m.get("method") == "session/request_permission" for m in engine.out.messages)
        assert not (_data_dir() / "owl-outputs").exists()


def test_stop_after_commit_preserves_proof_and_rejects_reuse(workspace, monkeypatch):
    model = Author()
    committed, release = threading.Event(), threading.Event()
    real_publish = files.Assignment._publish

    def pause(self, *args):
        real_publish(self, *args)
        committed.set()
        release.wait(5)

    monkeypatch.setattr(files.Assignment, "_publish", pause)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        sid = launch(engine)
        request = approval(engine)
        assignment = request["params"]["_meta"]["alysis"]["owlWorker"]
        tool = engine.agent._owl_activity.engine_sessions[assignment["id"]].tools["make_owl_file"]
        answer(engine, request)
        try:
            assert committed.wait(5)
            stop(engine, sid)
            # Round-trip on the host input stream orders cancellation before tool return.
            engine.call("initialize", {"protocolVersion": 1})
        finally:
            release.set()
        result = wait(engine, "worker.done")
        assert result["artifact"]["verified"] is True
        assert tool.run(model.output).get("error")
        assert (
            sum(m.get("method") == "session/request_permission" for m in engine.out.messages) == 1
        )
        assert assignment["id"] not in engine.agent._owl_activity.idle


@pytest.mark.parametrize("cut", ["before", "after", "mismatch", "malformed"])
def test_restart_checks_intent_without_replaying(workspace, monkeypatch, cut):
    model = Author()
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        sid = launch(engine)
        request = approval(engine)
        target = request["params"]["_meta"]["alysis"]["owlWorker"]["file"]
        path = _data_dir() / "owl-outputs" / target["path"]
        store = engine.agent._owl_activity.engine_sessions[sid].store
        append = store.append

        def interrupted(kind, data, *args, **kwargs):
            if kind == "owl_worker_event" and data.get("kind") in {"worker.failed", "worker.done"}:
                raise OSError("terminal record unavailable")
            if kind == files.INTENT and cut == "malformed":
                data = {**data, "artifact": {**data["artifact"], "verified": False}}
            return append(kind, data, *args, **kwargs)

        monkeypatch.setattr(store, "append", interrupted)
        if cut == "before":
            # Fail at the same commit boundary on both native output implementations.
            with files._folder("juniper", target["path"].split("/")[1], create=True) as folder:
                directory = type(folder)
            commit = directory.commit

            def unavailable(self, stage, dest, replacing):
                if dest == NAME and not replacing:
                    raise OSError("interrupted")
                return commit(self, stage, dest, replacing)

            monkeypatch.setattr(directory, "commit", unavailable)
        answer(engine, request)
        if cut == "before":
            failed = wait(engine, "worker.failed")
            assert failed["reason"] == "uncertain" and failed["sourceId"] == SOURCE
            assert not path.exists()
            path.write_bytes(
                CONTENT.encode("utf-8")
            )  # Equal bytes alone cannot identify our commit.
        else:
            wait(engine, "worker.done")
            if cut == "mismatch":
                path.write_text("external")
        prior = path.read_bytes()
    with closing(_Engine(workspace, monkeypatch, Author())) as engine:
        result = engine.call("session/load", {**setup(engine), "sessionId": sid})
        (restored,) = result["_meta"]["alysis"]["owlWorkerResults"]
        assert restored["worker"]["brief"] == NAME and restored["worker"]["writes_file"]
        assert restored["sourceId"] == SOURCE
        if cut == "after":
            _turn_event_validator().validate(restored["artifact"])
        else:
            assert restored["kind"] == "worker.failed" and restored["reason"] == "uncertain"
            assert "artifact" not in restored
        assert path.read_bytes() == prior
        assert not engine.agent._owl_activity.workers
        assert not engine.updates(sid)


@pytest.mark.parametrize(
    "case", ["no-offer", "wrong-source", "routine", "read-only", "restricted", "bad-id"]
)
def test_no_implicit_file_offer(workspace, monkeypatch, case):
    model = Author(write=False)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        handshake = engine.out.messages[0]["result"]["agentCapabilities"]
        assert handshake["_meta"]["alysis"]["owlWorkerFiles"] == 1
        sid = engine.call("session/new", setup(engine))["sessionId"]
        prompt = _owl_prompt(sid, "start", "Write a file.")
        info = prompt["_meta"]["alysis"]
        info.update(owlSource={"id": SOURCE}, owlWorkerFiles={"sourceId": SOURCE})
        if case == "no-offer":
            info.pop("owlWorkerFiles")
        elif case == "wrong-source":
            info["owlSource"] = {"id": "foreign"}
        elif case == "bad-id":
            info["owlWorkerFiles"] = {"sourceId": " "}
        elif case == "routine":
            info["owlRoutine"] = True
        elif case == "read-only":
            engine.call("session/set_mode", {"sessionId": sid, "modeId": "read_only"})
        elif case == "restricted":
            info["owlWorkers"] = False
        engine.call("session/prompt", prompt)
        assert "file" not in model.calls[0].get("start_owl_worker", {}).get("properties", {})
        assert not any(u.get("worker") for u in engine.updates(sid))
        assert not (_data_dir() / "owl-outputs").exists()


def test_source_cannot_auto_retry_after_denial_and_restart(workspace, monkeypatch):
    with closing(_Engine(workspace, monkeypatch, Author())) as engine:
        sid = launch(engine)
        answer(engine, approval(engine), "deny")
        wait(engine, "worker.failed")
    model = Author({"operation": "create", "name": "redirect.csv"})
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        engine.call("session/load", {**setup(engine), "sessionId": sid})
        prompt = _owl_prompt(sid, "again", "Write the file.")
        prompt["_meta"]["alysis"].update(
            owlSource={"id": SOURCE}, owlWorkerFiles={"sourceId": SOURCE}
        )
        engine.call("session/prompt", prompt)
        assert not any(u.get("worker") for u in engine.updates(sid))
        assert not any(m.get("method") == "session/request_permission" for m in engine.out.messages)
        # The second scripted call tries the same file through the foreground tool.
        assert len(model.calls) >= 2 and not (_data_dir() / "owl-outputs").exists()


@pytest.mark.parametrize(
    "name",
    [
        "../other.txt",
        "a\u202eb.txt",
        "a\u0085b.csv",
        ".hidden.md",
        " name.md",
        "x.png",
        "mcp__source__load.txt",
        "４１１１\u202f１１１１\u202f１１１１\u202f１１１１.txt",
        "a\n.txt",
    ],
)
def test_invalid_target_never_enters_queue(workspace, name):
    with pytest.raises(ValueError):
        files.Assignment.capture(SOURCE, "juniper", {"operation": "create", "name": name})


def test_worker_can_request_a_filename_that_mentions_a_tool(workspace):
    _data_dir().mkdir(exist_ok=True)
    spec = {"operation": "create", "name": "read_file.py"}
    task = files.Assignment.capture(SOURCE, "juniper", spec)
    assert task.descriptor["name"] == spec["name"]


def test_replacement_is_inside_this_owls_dated_directory(workspace):
    root = _data_dir() / "owl-outputs"
    other = root / "other" / "2026-03-19" / NAME
    other.parent.mkdir(parents=True)
    other.write_bytes(CONTENT.encode("utf-8"))
    (root / "juniper").symlink_to(root / "other", target_is_directory=True)
    for path in [
        f"other/2026-03-19/{NAME}",
        f"juniper/2026-03-19/{NAME}",
        f"juniper/../{NAME}",
        str(other),
    ]:
        with pytest.raises((OSError, ValueError)):
            files.Assignment.capture(
                SOURCE, "juniper", {"operation": "replace", "name": NAME, "path": path}
            )


def test_recovery_is_bounded_and_deduplicated(workspace, monkeypatch):
    with closing(_Engine(workspace, monkeypatch, Author())) as engine:
        sid = launch(engine)
        answer(engine, approval(engine))
        wait(engine, "worker.done")
        activity = engine.agent._owl_activity
        records = activity.engine_sessions[sid].store.events_snapshot()
        event = next(e["payload"] for e in records if e.get("type") == "owl_worker_event")
        intent = next(e["payload"] for e in records if e.get("type") == files.INTENT)
        events = []
        for i in range(20):
            identity = f"acp-owl-{i:032x}"
            source = f"source-{i}"
            events.extend(
                [
                    {
                        "type": "owl_worker_event",
                        "payload": {
                            **event,
                            "worker": {**event["worker"], "id": identity},
                            "sourceId": source,
                        },
                    },
                    {
                        "type": files.INTENT,
                        "payload": {
                            **intent,
                            "id": identity,
                            "sourceId": source,
                            "artifact": {**intent["artifact"], "turnId": identity},
                        },
                    },
                ]
            )
        parent = SimpleNamespace(
            session_id=sid, owl_id="juniper", owl_profile=True, worker_outputs={}
        )
        results = activity.restored(parent, events + events)
        assert [r["sourceId"] for r in results] == [f"source-{i}" for i in range(4, 20)]
        assert all(r["kind"] == "worker.done" for r in results)
        parent.owl_id = "other"
        assert not activity.restored(parent, events)


@pytest.mark.parametrize("stage", ["intent", "connected"])
def test_replace_changed_during_intent_write_never_overwrites(workspace, monkeypatch, stage):
    relative = f"juniper/2026-03-19/{NAME}"
    path = _data_dir() / "owl-outputs" / relative
    path.parent.mkdir(parents=True)
    path.write_text("before")
    model = Author({"operation": "replace", "name": NAME, "path": relative})
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        sid = launch(engine)
        request = approval(engine)
        store = engine.agent._owl_activity.engine_sessions[sid].store
        append = store.append

        activity = engine.agent._owl_activity
        connected = activity.source_connected
        durable = threading.Event()

        def concurrent_edit(kind, data, *args, **kwargs):
            result = append(kind, data, *args, **kwargs)
            if kind == files.INTENT:
                durable.set()
                if stage == "intent":
                    path.write_text("independent")
            return result

        def check_source(session):
            if stage == "connected" and durable.is_set():
                durable.clear()
                path.write_text("independent")
            return connected(session)

        monkeypatch.setattr(store, "append", concurrent_edit)
        monkeypatch.setattr(activity, "source_connected", check_source)
        answer(engine, request)
        wait(engine, "worker.failed")
        assert path.read_text() == "independent"


@pytest.mark.parametrize(
    "ext, data",
    [
        ("csv", {"rows": [["商品", "価格"], ["本", 4]]}),
        ("xlsx", {"sheets": [{"name": "商品", "rows": [["商品", "価格"], ["本", 4]]}]}),
        ("docx", {"text": "A report."}),
        ("pdf", {"text": "A report."}),
        ("py", {"text": "print(42)"}),
    ],
)
def test_document_and_table_receipts(workspace, monkeypatch, ext, data):
    name = f"報告.{ext}"
    model = Author({"operation": "create", "name": name})
    model.output = {"name": name, "summary": "報告書を作成しました。", **data}
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        launch(engine)
        answer(engine, approval(engine))
        result = wait(engine, "worker.done")
        artifact = result["artifact"]
        _turn_event_validator().validate(artifact)
        path = _data_dir() / "owl-outputs" / artifact["path"]
        assert path.name == name and path.stat().st_size == artifact["sizeBytes"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == artifact["artifactId"].split(".")[1]


def test_an_independent_creation_wins_at_the_commit_boundary(workspace):
    _data_dir().mkdir(parents=True, exist_ok=True)
    with files._folder("juniper", "2026-03-19", create=True) as folder:
        root = _data_dir() / "owl-outputs" / "juniper" / "2026-03-19"
        with os.fdopen(folder.create(".stage"), "wb") as stream:
            stream.write(b"draft")
        (root / NAME).write_bytes(b"other")
        with pytest.raises(FileExistsError):
            folder.commit(".stage", NAME, False)
        assert (root / NAME).read_bytes() == b"other"
        assert (root / ".stage").read_bytes() == b"draft"
        os.link(root / NAME, root / "alias.md")
        with pytest.raises((ValueError, OSError)):
            files._version(folder, NAME)


@pytest.mark.skipif(os.name != "nt", reason="Windows directory handles")
def test_windows_worker_retains_each_parent_and_rejects_case_aliases(workspace):
    _data_dir().mkdir(parents=True, exist_ok=True)
    root = _data_dir() / "owl-outputs"
    with files._folder("juniper", "2026-03-19", create=True) as folder:
        for directory in (root, root / "juniper", root / "juniper" / "2026-03-19"):
            with pytest.raises(PermissionError):
                directory.rename(directory.with_name("swapped"))
        with os.fdopen(folder.create("Report.md"), "wb") as stream:
            stream.write(b"draft")
        with pytest.raises(ValueError):
            files._version(folder, "report.md")
    root.rename(root.with_name("released"))


def test_unwritable_intent_blocks_publication(workspace, monkeypatch):
    with closing(_Engine(workspace, monkeypatch, Author())) as engine:
        sid = launch(engine)
        request = approval(engine)
        store = engine.agent._owl_activity.engine_sessions[sid].store
        append = store.append

        def unavailable(kind, data, *args, **kwargs):
            if kind == files.INTENT:
                raise OSError("intent unavailable")
            return append(kind, data, *args, **kwargs)

        monkeypatch.setattr(store, "append", unavailable)
        answer(engine, request)
        wait(engine, "worker.failed")
        root = _data_dir() / "owl-outputs"
        assert not any(path.is_file() for path in root.rglob("*"))


@pytest.mark.parametrize(
    ("name", "refused", "corrected"),
    [
        (
            "έξοδα.xlsx",
            {"sheets": [{"name": "A", "rows": [["Ποσό"], [3], ["=A2"]]}]},
            {"sheets": [{"name": "A", "rows": [["Ποσό"], [3], [{"formula": "=A2"}]]}]},
        ),
        (
            "指南.docx",
            {"text": "<h1>指南</h1>"},
            {"text": "# 指南", "style": {"title": {"size": 28, "align": "center"}}},
        ),
    ],
)
def test_a_task_corrects_content_that_could_not_become_the_file(
    workspace, monkeypatch, name, refused, corrected
):
    class Corrects(Author):
        def chat(self, *, messages, tools=None, **kwargs):
            if len(self.calls) == 2:
                self.told = str(messages)
                self.calls.append({})
                self.output = {"name": name, "summary": "Έτοιμο.", **corrected}
                return LLMResponse(
                    content="", tool_calls=[ToolCall("again", "make_owl_file", self.output)], raw={}
                )
            return super().chat(messages=messages, tools=tools, **kwargs)

    model = Corrects({"operation": "create", "name": name})
    model.output = {"name": name, "summary": "Έτοιμο.", **refused}
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        launch(engine)
        # The person is asked once, for the file that can be made.
        answer(engine, approval(engine))
        artifact = wait(engine, "worker.done")["artifact"]
    assert "submit again" in model.told
    assert artifact["name"] == name
    asked = [m for m in engine.out.messages if m.get("method") == "session/request_permission"]
    assert len(asked) == 1


def test_a_changed_request_replaces_the_task_that_was_making_the_file(workspace, monkeypatch):
    first, second = "Feiertage.md", "Feiertage Bayern.md"

    class Changes(Author):
        def chat(self, *, messages, tools=None, **kwargs):
            names = {t["function"]["name"] for t in tools or []}
            if (
                "start_owl_worker" in names
                and not getattr(self, "changed", False)
                and "Doch nur Bayern" in str(messages)
            ):
                self.changed = True
                call = ToolCall(
                    "change",
                    "start_owl_worker",
                    {
                        "brief": "Nur Bayern.",
                        "file": {"operation": "create", "name": second},
                        "replace_task": self.running,
                        "handoff_reply": "Ich stelle um.",
                    },
                )
                return LLMResponse(content="", tool_calls=[call], raw={})
            if "make_owl_file" in names and "start_owl_worker" not in names:
                name = second if getattr(self, "changed", False) else first
                output = {"name": name, "text": CONTENT, "summary": SUMMARY}
                return LLMResponse(
                    content="", tool_calls=[ToolCall("publish", "make_owl_file", output)], raw={}
                )
            return super().chat(messages=messages, tools=tools, **kwargs)

    model = Changes({"operation": "create", "name": first})
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        sid = launch(engine)
        old = approval(engine)
        model.running = old["params"]["_meta"]["alysis"]["owlWorker"]["id"]
        prompt = _owl_prompt(sid, "next", "Doch nur Bayern.")
        source = "person-message-18"
        prompt["_meta"]["alysis"].update(
            owlSource={"id": source}, owlWorkerFiles={"sourceId": source}
        )
        engine.call("session/prompt", prompt)
        wait(engine, "worker.cancelled")
        new = engine.out.wait_for(
            lambda m: m.get("method") == "session/request_permission" and m["id"] != old["id"],
            timeout=5,
        )
        # A late yes to the replaced task saves nothing.
        answer(engine, old)
        answer(engine, new)
        artifact = wait(engine, "worker.done")["artifact"]
    assert artifact["name"] == second
    saved = [p.name for p in (_data_dir() / "owl-outputs").rglob("*") if p.is_file()]
    assert saved == [second]


def test_a_second_file_of_one_message_is_made_by_the_owl_itself(workspace, monkeypatch):
    class Both(Author):
        def chat(self, *, messages, tools=None, **kwargs):
            names = {t["function"]["name"] for t in tools or []}
            if "start_owl_worker" in names:
                self.calls.append({})
                files = {1: self.target, 2: {**self.target, "name": "Αντίγραφο.docx"}}
                if target := files.get(len(self.calls)):
                    args = {"brief": self.brief, "file": target}
                    call = ToolCall(target["name"], "start_owl_worker", args)
                    return LLMResponse(content="", tool_calls=[call], raw={})
                self.told = str(messages)
                return super().chat(messages=messages)
            if "make_owl_file" in names and "start_owl_worker" not in names:
                call = ToolCall("publish", "make_owl_file", self.output)
                return LLMResponse(content="", tool_calls=[call], raw={})
            return super().chat(messages=messages, tools=tools, **kwargs)

    model = Both()
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        launch(engine)
        answer(engine, approval(engine))
        assert wait(engine, "worker.done")["artifact"]["name"] == NAME
    assert f"{NAME} is already being made" in model.told
    assert "make_owl_file" in model.told
