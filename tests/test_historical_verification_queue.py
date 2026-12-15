"""Synthetic durability and fencing coverage for historical queue receipts."""

import sqlite3

import pytest

from alysis_code.ide.prompt_queue import (
    DurablePromptQueue,
    HistoricalVerification,
    PromptLeaseLost,
    PromptState,
)

RECEIPT = HistoricalVerification("verified_success", 2, 1)


def _claim(queue, session="old", *, started=True, key="first"):
    queue.enqueue(session_id=session, idempotency_key=key, payload={"message": "synthetic"})
    lease = queue.claim_next(session_id=session, owner_id="fixture", lease_seconds=10)
    assert lease is not None
    if started:
        queue.mark_execution_started(**_fence(lease))
    return lease


def _fence(lease):
    return {
        "session_id": lease.item.session_id,
        "prompt_id": lease.item.prompt_id,
        "lease_token": lease.lease_token,
    }


def _read(queue, lease, *, session=None, prompt=None, sequence=None):
    return queue.completed_historical_verification(
        session_id=session or lease.item.session_id,
        prompt_id=prompt or lease.item.prompt_id,
        sequence=lease.item.sequence if sequence is None else sequence,
    )


def test_rebound_receipt_persists_with_only_exact_current_queue_identity(tmp_path):
    path = tmp_path / "queue.sqlite3"
    queue = DurablePromptQueue(path)
    lease = _claim(queue)
    sibling = _claim(queue, "sibling")
    assert _read(queue, lease) is None
    assert (
        queue.rebind_recoverable(source_session_id="old", target_session_id="resumed")["active"]
        == 1
    )
    assert (
        queue.complete(**_fence(lease), historical_verification=RECEIPT).state
        is PromptState.COMPLETED
    )
    reopened = DurablePromptQueue(path)
    receipt = _read(reopened, lease, session="resumed")
    assert receipt == RECEIPT
    assert receipt.as_payload() == {
        "schema_version": 1,
        "outcome": "verified_success",
        "observed_passing_checks": 2,
        "artifact_check_count": 1,
    }
    assert _read(reopened, lease) is None
    assert _read(reopened, lease, session="resumed", prompt=sibling.item.prompt_id) is None
    assert _read(reopened, lease, session="resumed", sequence=sibling.item.sequence) is None
    assert _read(reopened, lease, session="resumed", sequence=True) is None
    assert _read(reopened, sibling) is None


def test_wrong_or_expired_fence_cannot_commit_receipt_or_terminal_state(tmp_path):
    now = [100.0]
    queue = DurablePromptQueue(tmp_path / "queue.sqlite3", clock=lambda: now[0])
    lease = _claim(queue)
    fence = _fence(lease)
    with pytest.raises(PromptLeaseLost):
        queue.complete(
            **(fence | {"lease_token": "unrelated-lease"}), historical_verification=RECEIPT
        )
    now[0] = lease.expires_at
    with pytest.raises(PromptLeaseLost):
        queue.complete(**fence, historical_verification=RECEIPT)
    assert _read(queue, lease) is None
    assert queue.list(session_id="old")[0].state is PromptState.RUNNING


@pytest.mark.parametrize(
    ("terminal_method", "started", "receipt"),
    [
        ("fail", True, None),
        ("cancel_claimed", True, None),
        ("complete", True, None),
        ("complete", False, RECEIPT),
        ("complete", True, HistoricalVerification("verified_success", True, 1)),
        ("complete", True, HistoricalVerification("completed_unverified", 0, 10001)),
        ("complete", True, HistoricalVerification("other", 0, 0)),
    ],
)
def test_nonqualifying_terminal_paths_do_not_store_receipt(
    tmp_path, terminal_method, started, receipt
):
    queue = DurablePromptQueue(tmp_path / "queue.sqlite3")
    lease = _claim(queue, started=started)
    fields = _fence(lease)
    if terminal_method == "complete":
        fields["historical_verification"] = receipt
    getattr(queue, terminal_method)(**fields)
    assert _read(queue, lease) is None


def test_previous_v2_database_is_upgraded_without_inventing_receipts(tmp_path):
    path = tmp_path / "queue.sqlite3"
    queue = DurablePromptQueue(path)
    terminal = _claim(queue)
    queue.complete(**_fence(terminal))
    # Recreate the prior V2 schema by removing only the newly added side table.
    # The fixture has only normal queue rows and no historical evidence.
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE prompt_queue_verification_receipts")
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2

    upgraded = DurablePromptQueue(path)
    assert _read(upgraded, terminal) is None
    assert upgraded.list(session_id="old")[0].state is PromptState.COMPLETED
    new_lease = _claim(upgraded, key="second")
    receipt = HistoricalVerification("completed_unverified", 0, 10000)
    upgraded.complete(**_fence(new_lease), historical_verification=receipt)
    assert _read(DurablePromptQueue(path), new_lease) == receipt
