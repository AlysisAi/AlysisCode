from alysis_code.bots.models import BotInput, TaskInput
from alysis_code.bots.store import Store


def test_owl_presence_uses_observed_tools_and_keeps_original_events(tmp_path):
    store = Store(tmp_path / "owl.sqlite")
    owner = "fixture"
    owl = store.save_bot(owner, BotInput(name="Research", purpose="Check progress"))
    chat = store.create_chat(owner, owl["id"], "Conversation")
    store.enqueue(
        owner, chat["id"], TaskInput(message="Check the notes.", request_id="first_request")
    )
    task = store.claim(owner)
    store.event(owner, task["id"], "tool_started", {"name": "read_file"})
    store.event(owner, task["id"], "tool_completed", {"name": "read_file"})
    store.event(owner, task["id"], "tool_started", {"name": "read_bot_file"})
    store.event(owner, task["id"], "action_approval_requested", {"name": "save_file"})
    store.finish(owner, task["id"], "cancelled")
    events = store.task(owner, task["id"])["events"]
    presence = [event["data"] for event in events if event["kind"] == "presence"]
    presence.append(events[-1]["data"]["presence"])
    assert [entry["state"] for entry in presence] == [
        "working",
        "working",
        "waiting",
        "idle",
    ]
    assert [entry["text"] for entry in presence] == [
        "Reading a file",
        "Reading 2 files",
        "Waiting for your OK",
        "Stopped",
    ]
    assert [entry["step_count"] for entry in presence] == [1, 2, 2, 2]
    assert len({entry["started_at"] for entry in presence}) == 1
    assert all(len(entry["text"]) <= 40 for entry in presence)
    assert any(event["kind"] == "tool_completed" for event in events)
    assert any(event["kind"] == "cancelled" for event in events)


def test_delayed_presence_is_coalesced_and_never_follows_text_or_stop(tmp_path):
    store = Store(tmp_path / "events.sqlite")
    owner = "fixture"
    owl = store.save_bot(owner, BotInput(name="Research", purpose="Read notes"))
    chat = store.create_chat(owner, owl["id"], "Conversation")
    for number in range(2):
        store.enqueue(
            owner, chat["id"], TaskInput(message="Check notes", request_id=f"request_{number}")
        )
        task = store.claim(owner)
        key = task["id"]

        def phrases(key=key):
            return [
                e["data"]["text"]
                for e in store.task(owner, key)["events"]
                if e["kind"] == "presence"
            ]

        assert not phrases()
        if number:
            store.show_reply_draft(owner, key, "Here are the notes.")
        store.thinking(owner, key)
        store.thinking(owner, key)
        assert phrases() == ([] if number else ["Thinking"])
        for _ in range(3):
            store.event(owner, key, "tool_started", {"name": "web_search"})
        assert phrases().count("Searching the web") == 1
        store.finish(owner, key, "completed", content="Here are the notes.")
        store.thinking(owner, key)
        assert phrases()[-1] == "Searching the web"
        assert store.task(owner, key)["events"][-1]["data"]["presence"]["step_count"] == 3
