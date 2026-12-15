from uuid import uuid4

from alysis_code.bots.background import BackgroundStore
from alysis_code.bots.models import BotInput, CancelTaskInput, TaskInput
from alysis_code.bots.store import Store


def setup(tmp_path):
    store = Store(tmp_path / "owl.sqlite")
    owl = store.save_bot("fixture", BotInput(name="Research", purpose="Check background work"))
    chat = store.create_chat("fixture", owl["id"], "Main")
    other = store.create_chat("fixture", owl["id"], "Separate")
    return store, chat, other


def enqueue(store, chat, text):
    return store.enqueue("fixture", chat["id"], TaskInput(message=text, request_id=uuid4().hex))


def start_worker(store, chat):
    task = enqueue(store, chat, "Check the notes.")
    assert store.claim("fixture")["id"] == task["id"]
    background = BackgroundStore(store, "fixture")
    background.submit(task, "Check the notes", [{"role": "user", "content": task["message"]}])
    assert background.claim()["id"] == task["id"]
    return task


def test_observed_background_worker_is_visible_while_owl_claims_a_new_message(tmp_path):
    store, chat, _ = setup(tmp_path)
    worker = start_worker(store, chat)
    followup = enqueue(store, chat, "Please also note the date.")
    assert store.claim("fixture")["id"] == followup["id"]
    store.event("fixture", worker["id"], "tool_started", {"name": "read_file"})
    store.event("fixture", worker["id"], "action_approval_requested", {"name": "save_file"})
    projected = next(
        task["background_worker"]
        for task in store.conversation("fixture", chat["id"])["tasks"]
        if task["id"] == worker["id"]
    )
    assert projected["id"] == worker["id"]
    assert projected["conversation_id"] == chat["id"]
    assert projected["state"] == "running"
    assert projected["presence"]["state"] == "waiting"
    assert projected["presence"]["code"] == "waiting_approval"
    assert "text" not in projected["presence"]
    assert projected["steps"] == 1
    store.finish("fixture", worker["id"], "completed", content="Checked one note.")
    events = store.task("fixture", worker["id"])["events"]
    assert [event["kind"] for event in events if event["kind"].startswith("worker.")] == [
        "worker.started",
        "worker.presence",
        "worker.presence",
        "worker.done",
    ]
    assert events[-1]["data"]["worker"]["result_summary"] == "Checked one note."


def test_conversation_stop_cancels_worker_and_turn_without_publishing_late_reply(tmp_path):
    store, chat, other = setup(tmp_path)
    worker = start_worker(store, chat)
    foreground = enqueue(store, chat, "What is new?")
    assert store.claim("fixture")["id"] == foreground["id"]
    unrelated = enqueue(store, other, "Keep this request.")
    assert CancelTaskInput().scope == "task"
    assert CancelTaskInput(scope="owl").scope == "owl"
    assert CancelTaskInput(scope="conversation").scope == "conversation"
    store.cancel("fixture", foreground["id"], conversation=True)
    store.finish("fixture", worker["id"], "completed", content="Too late")
    store.finish("fixture", foreground["id"], "completed", content="Also too late")
    assert store.task("fixture", worker["id"])["status"] == "cancelled"
    assert store.task("fixture", foreground["id"])["status"] == "cancelled"
    assert store.task("fixture", unrelated["id"])["status"] == "queued"
    assert all(
        message["role"] != "assistant"
        for message in store.conversation("fixture", chat["id"])["messages"]
    )
    event = store.task("fixture", worker["id"])["events"][-1]
    assert event["kind"] == "worker.cancelled"
    assert event["data"]["worker"]["result_summary"] is None


def test_stopped_reply_keeps_only_already_published_sections(tmp_path):
    from alysis_code.bots.answer_sections import context_at_start

    store, chat, _ = setup(tmp_path)
    task = enqueue(store, chat, "Check the notes.")
    key = task["id"]
    store.claim("fixture")
    context, _, _ = context_at_start(store, task)
    for text in ("Old section", "First checked finding."):
        if text != "Old section":
            store.event("fixture", key, "reply_sections_reset", {})
        store.event(
            "fixture", key, "reply_section", {"number": 1, "text": text, "context": context}
        )
    store.show_reply_draft("fixture", key, "Unchecked draft.")
    store.cancel("fixture", key)
    store.finish("fixture", key, "completed", content="Late answer.")
    stopped = store.task("fixture", key)
    assert stopped["status"] == "cancelled"
    assert stopped["output"] == "First checked finding."
    assert stopped["events"][-1]["data"]["stopped"]
    assert store.conversation("fixture", chat["id"])["messages"][-1]["content"] == stopped["output"]


def test_stop_before_claim_and_during_execution_leave_only_one_terminal(tmp_path):
    store, chat, _ = setup(tmp_path)
    for running in (False, True):
        task = enqueue(store, chat, "Check records")
        key = task["id"]
        store.claim("fixture")
        queue = BackgroundStore(store, "fixture")
        queue.submit(task, "Check records", [{"role": "user", "content": task["message"]}])
        if running:
            assert queue.claim()["id"] == key
            store.event("fixture", key, "tool_started", {"name": "list_files"})
        for _ in range(3):
            store.cancel("fixture", key)
        assert not queue.claim()
        store.event("fixture", key, "tool_completed", {"name": "list_files"})
        store.event(
            "fixture",
            key,
            "progress_note",
            {"milestone": True, "message_id": "late", "text": "late"},
        )
        store.finish("fixture", key, "completed", content="late")
        done = store.task("fixture", key)
        assert done["status"] == "cancelled" and not done["output"]
        kinds = [e["kind"] for e in done["events"]]
        assert kinds.count("worker.cancelled") == 1
        assert kinds.count("cancelling") <= 1
        assert "tool_completed" not in kinds and "worker.milestone" not in kinds


def test_interrupted_instruction_is_not_a_process_restart(tmp_path):
    store, chat, _ = setup(tmp_path)
    worker = start_worker(store, chat)
    store.finish("fixture", worker["id"], "interrupted", publish_reply=False)
    event = store.task("fixture", worker["id"])["events"][-1]
    assert event["kind"] == "worker.failed" and event["data"]["code"] == "worker_failed"
    assert "reason" not in event["data"] and "text" not in event["data"]
