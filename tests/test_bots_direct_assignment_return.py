import json
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from alysis_code.bots.models import (
    AssignmentInput,
    AssistantAssignmentApproval,
    AssistantOwlCreateInput,
    AssistantOwlDraftInput,
    BotInput,
    TaskInput,
)
from alysis_code.bots.runtime import BotRuntime
from alysis_code.bots.store import Conflict, NotFound, Store
from alysis_code.cancellation import EventCancellationToken
from alysis_code.llm.types import LLMResponse

OWNER = "business"
BRIEF = "Prépare la note pour le comité."
RESULT = "Trois mesures sont en attente. [Registre](https://example.test/registre)"
VERDICT = {"status": "met", "detail": "Le registre confirme les trois mesures."}


def lead_request(store, *, direct=True):
    lead = store.set_assistant(OWNER, True)["bot"]
    chat = store.create_chat(OWNER, lead["id"], "Comité", thread_request_id=uuid4().hex)
    task = store.enqueue(
        OWNER,
        chat["id"],
        TaskInput(request_id=uuid4().hex, message=BRIEF, assistant_direct_work=direct),
    )
    assert store.claim(OWNER)["id"] == task["id"]
    return lead, task


def new_owl_draft(store, source, **scope):
    draft = AssistantOwlDraftInput(
        name="Iris",
        purpose="Révisions",
        instructions="Vérifie les faits.",
        brief=BRIEF,
        expected_result="Trois mesures.",
        **scope,
    )
    store.propose_assistant_owl(OWNER, source["id"], draft)
    return draft


def existing_specialist(store, source, lead):
    worker = store.save_bot(OWNER, BotInput(name="Iris"))
    proposal = store.propose_assignment(
        OWNER,
        source["id"],
        AssignmentInput(
            recipient_bot_id=worker["id"], brief=BRIEF, expected_result="Trois mesures."
        ),
    )
    store.finish(OWNER, source["id"], "completed", content="À approuver.")
    return store.decide_assignment(OWNER, lead["id"], proposal["id"], "approve")


@pytest.mark.parametrize("create", [False, True], ids=["existing-owl", "new-owl"])
def test_verified_text_returns_once_to_its_own_direct_conversation(tmp_path, create):
    store = Store(tmp_path / "business.db")
    lead, source = lead_request(store)
    if create:
        draft = new_owl_draft(store, source)
        store.finish(OWNER, source["id"], "completed", content="À approuver.")
        approval = AssistantOwlCreateInput(
            **draft.model_dump(),
            source_task_id=source["id"],
            request_id=uuid4().hex,
            start_task=True,
        )
        approval = approval.model_copy(update={"brief": "Prépare la note corrigée."})
        with ThreadPoolExecutor(max_workers=2) as pool:
            saved, replay = pool.map(
                lambda req: store.approve_assistant_owl(OWNER, lead["id"], req),
                [approval, approval.model_copy(update={"request_id": uuid4().hex})],
            )
        assert (
            saved["bot"]["id"] == replay["bot"]["id"]
            and saved["assignment"]["id"] == replay["assignment"]["id"]
        )
        assignment = saved["assignment"]
        assert assignment["brief"] == approval.brief
    else:
        assignment = existing_specialist(store, source, lead)
    other = store.create_chat(OWNER, lead["id"], "Autre demande")
    assert other["id"] != source["chat_id"]
    child = store.claim(OWNER)
    assert child["id"] == assignment["child_task_id"]
    store.checkpoint_assignment_result(OWNER, child["id"], RESULT, output_file_ids=[])
    with pytest.raises(Conflict, match="exact specialist text"):
        store.finish(
            OWNER,
            child["id"],
            "completed",
            content="Unreviewed replacement",
            assignment_verification=VERDICT,
            assignment_output_file_ids=[],
        )
    assert store.task(OWNER, child["id"])["status"] == "running"

    def finish(_):
        store.finish(
            OWNER,
            child["id"],
            "completed",
            content=RESULT,
            assignment_verification=VERDICT,
            assignment_output_file_ids=[],
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(finish, range(2)))
    reopened = Store(store.path)
    delivery = reopened.claim(OWNER)
    assert delivery["chat_id"] == source["chat_id"]
    assert delivery["config"]["assignment_return"]["returned_files"] == []
    observed = []

    class Client:
        model = "fixture"
        supports_tool_calling = True

        def chat(self, *, messages, tools, **kwargs):
            assert not tools
            data = json.loads(messages[-1]["content"])
            assert data["result"] == RESULT and data["verification"] == VERDICT
            assert data["recipient_name"] == "Iris" and data["returned_files"] == []
            observed.append(data)
            return LLMResponse(RESULT, [], {})

    runtime = BotRuntime(reopened, OWNER, lambda _: Client())
    runtime.run(delivery, EventCancellationToken(threading.Event()))
    assert len(observed) == 1 and reopened.claim(OWNER) is None
    assert [m["content"] for m in reopened.conversation(OWNER, source["chat_id"])["messages"]] == [
        BRIEF,
        "À approuver.",
        RESULT,
    ]
    assert reopened.conversation(OWNER, other["id"])["messages"] == []
    assert reopened.list_files(OWNER, lead["id"]) == []


@pytest.mark.parametrize(
    "outcome",
    [
        "legacy",
        "missing",
        "unavailable",
        "needs_review",
        "disabled-at-review",
        "disabled-after-queue",
        "disabled-during-return",
    ],
)
def test_only_enabled_direct_leads_publish_verified_results(tmp_path, outcome):
    store = Store(tmp_path / "review.db")
    lead, source = lead_request(store, direct=outcome != "legacy")
    assignment = existing_specialist(store, source, lead)
    child = store.claim(OWNER)
    store.checkpoint_assignment_result(OWNER, child["id"], RESULT, output_file_ids=[])
    if outcome == "disabled-at-review":
        store.set_assistant(OWNER, False)
    verdict = (
        None
        if outcome == "missing"
        else {**VERDICT, "status": outcome if outcome in {"unavailable", "needs_review"} else "met"}
    )
    store.finish(OWNER, child["id"], "completed", content=RESULT, assignment_verification=verdict)
    delivery = store.claim(OWNER)
    if outcome.startswith("disabled-") and outcome != "disabled-at-review":
        assert delivery["chat_id"] == source["chat_id"]
        if outcome == "disabled-after-queue":
            store.set_assistant(OWNER, False)

        class Client:
            model = "fixture"
            supports_tool_calling = True

            def chat(self, **kw):
                assert outcome == "disabled-during-return"
                store.set_assistant(OWNER, False)
                return LLMResponse(RESULT, [], {})

        BotRuntime(store, OWNER, lambda _: Client()).run(
            delivery, EventCancellationToken(threading.Event())
        )
        assert store.task(OWNER, delivery["id"])["status"] == "cancelled"
    else:
        assert delivery is None
    assert [m["content"] for m in store.conversation(OWNER, source["chat_id"])["messages"]] == [
        BRIEF,
        "À approuver.",
    ]
    assert store.read_assignment(OWNER, lead["id"], assignment["id"])["result"] == RESULT


def test_source_bound_creation_and_computer_start_validate_the_saved_draft(tmp_path):
    store = Store(tmp_path / "draft.db")
    lead, source = lead_request(store)
    draft = new_owl_draft(store, source, work_scope="computer", access={"offline_computer": True})
    create = AssistantOwlCreateInput(
        **draft.model_dump(), start_task=False, request_id=uuid4().hex, source_task_id=source["id"]
    )
    with pytest.raises(Conflict):
        store.approve_assistant_owl(OWNER, lead["id"], create)
    store.finish(OWNER, source["id"], "completed", content="À vérifier.")
    with pytest.raises(Conflict):
        store.approve_assistant_owl(
            OWNER, lead["id"], create.model_copy(update={"name": "Wrong owl"})
        )
    with pytest.raises(NotFound):
        store.approve_assistant_owl(
            OWNER, lead["id"], create.model_copy(update={"source_task_id": uuid4().hex})
        )
    foreign = store.set_assistant("another workspace", True)["bot"]
    with pytest.raises(NotFound):
        store.approve_assistant_owl("another workspace", foreign["id"], create)
    changed_access = create.access.model_copy(update={"online_browser": True})
    with pytest.raises(Conflict):
        store.approve_assistant_owl(
            OWNER, lead["id"], create.model_copy(update={"access": changed_access})
        )
    created = store.approve_assistant_owl(OWNER, lead["id"], create)
    assert created["assignment"] is None
    worker = created["bot"]["id"]
    upload = store.save_bytes(OWNER, worker, "parts.csv", b"part,qty\nA,3")
    start = AssistantAssignmentApproval(
        recipient_bot_id=worker,
        source_task_id=source["id"],
        request_id=uuid4().hex,
        brief=BRIEF,
        expected_result=draft.expected_result,
        work_scope="computer",
        access={**draft.access.model_dump(), "file_ids": [upload["id"]]},
    )
    other = store.save_bot(OWNER, BotInput(name="Other owl"))
    with pytest.raises(Conflict):
        store.approve_assistant_owl(
            OWNER, lead["id"], start.model_copy(update={"recipient_bot_id": other["id"]})
        )
    started = store.approve_assistant_owl(OWNER, lead["id"], start)
    replay = store.approve_assistant_owl(
        OWNER, lead["id"], start.model_copy(update={"request_id": uuid4().hex})
    )
    assert started["assignment"]["id"] == replay["assignment"]["id"]
    assert store.claim(OWNER)["id"] == started["assignment"]["child_task_id"]
    assert store.claim(OWNER) is None
