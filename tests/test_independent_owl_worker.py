from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

from alysis_code.bots.action_review import ApprovalDecision, ReviewSettings
from alysis_code.bots.background import BackgroundStore
from alysis_code.bots.independent_workers import WorkerBrief, enqueue
from alysis_code.bots.models import BotInput, TaskInput
from alysis_code.bots.runtime import BotRuntime
from alysis_code.bots.store import Store
from alysis_code.llm.types import LLMResponse, ToolCall


def send(store, chat, text):
    return store.enqueue("owner", chat, TaskInput(message=text, request_id=uuid4().hex))


def setup(tmp_path):
    store = Store(tmp_path / "owl.sqlite")
    owl = store.save_bot("owner", BotInput(name="Owl", purpose="Research"))
    chat = store.create_chat("owner", owl["id"], "Chat")["id"]
    send(store, chat, "Origine confidentielle de la conversation")
    return store, chat, store.claim("owner")


def spawn(store, parent, index):
    return enqueue(
        store, "owner", parent, WorkerBrief(brief=f"Comparer les notes {index}"), str(index)
    )


def test_four_run_while_foreground_remains_available_and_fifth_waits(tmp_path):
    store, chat, parent = setup(tmp_path)
    receipts = [spawn(store, parent, index) for index in range(5)]
    assert spawn(store, parent, 0) == receipts[0]
    assert [r["queued"] for r in receipts] == [False, False, False, False, True]
    lanes = BackgroundStore(store, "owner")
    with ThreadPoolExecutor(max_workers=5) as pool:
        tasks = [
            task for task in pool.map(lambda _: lanes.claim(independent=True), range(5)) if task
        ]
    assert {task["id"] for task in tasks} == {receipt["worker_id"] for receipt in receipts[:4]}
    assert lanes.claim() is None
    store.finish("owner", parent["id"], "completed", content="Je m’en occupe.")
    followup = send(store, chat, "Bonjour ?")
    assert store.claim("owner")["id"] == followup["id"]
    store.finish("owner", followup["id"], "completed", content="Oui.")
    store.finish("owner", tasks[0]["id"], "completed", content="Comparaison terminée.")
    assert lanes.claim(independent=True)["id"] == receipts[4]["worker_id"]


def test_worker_context_and_conversation_stop_fence_in_flight_provider(tmp_path, monkeypatch):
    store, chat, parent = setup(tmp_path)
    active = spawn(store, parent, 0)["worker_id"]
    queued = spawn(store, parent, 1)["worker_id"]
    worker = BackgroundStore(store, "owner").claim(independent=True)
    store.finish("owner", parent["id"], "completed", content="I will check.")
    foreground = send(store, chat, "Follow up")
    assert store.claim("owner")["id"] == foreground["id"]
    reached = Event()
    release = Event()

    class Client:
        model = "test-model"
        supports_tool_calling = True

        def chat(self, *, messages, **kwargs):
            assert "Comparer les notes 0" in messages[-1]["content"]
            assert "Origine confidentielle" not in repr(messages)
            reached.set()
            assert release.wait(5)
            return LLMResponse("late result", [], {})

    runtime = BotRuntime(store, "owner", Client)
    monkeypatch.setattr(runtime, "_assignment_client", lambda *_: Client())
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(runtime._run_independent_worker, worker, runtime.task_token(active))
        try:
            assert reached.wait(5)
            store.cancel("owner", foreground["id"], conversation=True)
        finally:
            release.set()
        running.result(timeout=5)
    assert store.task("owner", active)["status"] == "cancelled"
    assert store.task("owner", queued)["status"] == "cancelled"
    assert "late result" not in repr(store.conversation("owner", chat)["messages"])


def test_restart_interrupts_running_worker_and_next_turn_gets_one_notice(tmp_path):
    store, chat, parent = setup(tmp_path)
    worker_id = spawn(store, parent, 0)["worker_id"]
    BackgroundStore(store, "owner").claim(independent=True)
    store.finish("owner", parent["id"], "completed", content="Working on it.")
    assert store.recover("owner") == 1
    task = store.task("owner", worker_id)
    assert task["status"] == "interrupted"
    event = task["events"][-1]
    assert event["kind"] == "worker.failed"
    assert event["data"]["reason"] == "interrupted"
    assert event["data"]["code"] == "worker_interrupted"
    assert event["data"]["message_id"] == worker_id
    assert "text" not in event["data"]
    for text in ["Are you back?", "Next"]:
        task = send(store, chat, text)
        assert store.claim("owner")["id"] == task["id"]
        store.finish("owner", task["id"], "completed", content="Yes.")
    conversation = store.conversation("owner", chat)
    assert [m["content"] for m in conversation["messages"] if m["role"] == "assistant"] == [
        "Working on it.",
        "Yes.",
        "Yes.",
    ]
    notices = [
        t["background_worker"]
        for t in conversation["tasks"]
        if t.get("background_worker", {}).get("code") == "worker_interrupted"
    ]
    assert [notice["message_id"] for notice in notices] == [worker_id]


def test_worker_approval_pauses_the_exact_action_and_owls_report_reaches_chat(
    tmp_path, monkeypatch
):
    store, chat, parent = setup(tmp_path)
    worker_id = spawn(store, parent, 0)["worker_id"]
    lanes = BackgroundStore(store, "owner")
    worker = lanes.claim(independent=True)
    store.finish("owner", parent["id"], "completed", content="Je commence.")
    calls = []

    class Client:
        model = "test-model"
        supports_tool_calling = True

        def chat(self, *, messages, **kwargs):
            calls.append(messages.copy())
            if len(calls) == 1:
                tool = ToolCall(
                    "draft", "save_file", {"name": "rapport.txt", "content": "Notes vérifiées"}
                )
                return LLMResponse("", [tool], {})
            return LLMResponse("Le rapport est enregistré.", [], {})

    runtime = BotRuntime(store, "owner", Client)
    runtime.action_review_enabled = True
    runtime.action_reviews.settings(parent["bot_id"], ReviewSettings(mode="review"))
    monkeypatch.setattr(runtime, "_assignment_client", lambda *_: Client())

    runtime._run_independent_worker(worker, runtime.task_token(worker_id))
    cards = runtime.action_reviews.list(parent["bot_id"])
    assert len(cards) == 1
    assert cards[0]["task_id"] == worker_id
    assert "Comparer les notes 0" in cards[0]["reason"]
    assert not store.list_files("owner", parent["bot_id"])
    runtime.action_reviews.decide(
        parent["bot_id"],
        cards[0]["id"],
        ApprovalDecision(action="allow", expected_revision=cards[0]["revision"]),
    )
    worker = lanes.claim(independent=True)
    assert worker["id"] == worker_id
    runtime._run_independent_worker(worker, runtime.task_token(worker_id))
    assert [file["name"] for file in store.list_files("owner", parent["bot_id"])] == ["rapport.txt"]
    assert store.task("owner", worker_id)["status"] == "completed"
    assert any(
        line["content"] == "Le rapport est enregistré."
        for line in store.conversation("owner", chat)["messages"]
    )
