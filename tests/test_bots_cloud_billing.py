import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from test_bots_cloud_desktop import Provider

from alysis_code.bots.cloud_billing import BillingSession, BillingUnavailable, CloudBilling
from alysis_code.bots.cloud_desktop import CloudDesktopFactory
from alysis_code.bots.compute import ComputerSpec

OWNER = "account:" + str(uuid4())
BOT = uuid4().hex


def receipt(**changes):
    return dict(
        schema_version=1,
        credits_per_hour=25,
        free_credits=50,
        free_credits_remaining=50,
        shared_credits_remaining=500,
        storage_limit_bytes=3_000_000_000,
        can_run=True,
        **changes,
    )


def test_ambiguous_billing_reply_retries_same_event_and_keeps_secret_private():
    requests = []

    def respond(req):
        requests.append(json.loads(req.content))
        if len(requests) == 1:
            raise httpx.ReadTimeout("synthetic-secret", request=req)
        return httpx.Response(200, json=receipt())

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        billing = CloudBilling("https://billing.invalid", "synthetic-secret", client=client)
        billing.request(OWNER, "begin", session=str(uuid4()), bot=BOT)
        assert requests[0] == requests[1]
        assert "synthetic-secret" not in repr(billing)


def test_upstream_errors_never_disclose_credentials_or_body():
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(500, text="secret"))
    ) as client:
        billing = CloudBilling("https://billing.invalid", "secret", client=client)
        with pytest.raises(BillingUnavailable) as exc:
            billing.request(OWNER, "status")
        assert "secret" not in str(exc.value)


def test_verified_plan_refresh_updates_storage_without_inferring_plan_from_client():
    limits = []
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=receipt()))
    ) as client:
        billing = CloudBilling("https://billing.invalid", "secret", client=client)
        account = billing.account(
            OWNER, SimpleNamespace(set_library_limit=lambda *args: limits.append(args))
        )
        account.admit()
        assert limits == [(OWNER, 3_000_000_000)]


def test_no_compute_is_created_when_credit_admission_fails(tmp_path):
    class NoCredits:
        def admit(self):
            raise BillingUnavailable("No credits")

    provider = Provider()
    factory = CloudDesktopFactory(
        OWNER, provider, ComputerSpec("image"), tmp_path, billing=NoCredits()
    )
    with pytest.raises(BillingUnavailable):
        factory(BOT, tmp_path, cancel=lambda: False)
    assert provider.allocations == {}


def test_readiness_starts_meter_once_and_cleanup_ends_it(tmp_path):
    calls = []

    class Meter:
        def close(self):
            calls.append("end")

    class Billing:
        def admit(self):
            calls.append("admit")

        def start(self, bot, stopped, *, running):
            assert running()
            assert any(action[-2] == "start" for action in provider.actions)
            calls.append("begin")
            return Meter()

    provider = Provider()
    factory = CloudDesktopFactory(
        OWNER, provider, ComputerSpec("image"), tmp_path, billing=Billing()
    )
    computer = factory(BOT, tmp_path, cancel=lambda: False)
    computer.close()
    assert calls == ["admit", "begin", "end"]
    assert all(state == "missing" for _, state in provider.allocations.values())


def beats(session, count):
    """Run the meter's loop for ``count`` heartbeats, then stop it."""
    left = [count]

    def wait(seconds):
        left[0] -= 1
        if isinstance(session._clock, Clock):
            session._clock.now += seconds
        return left[0] < 0

    session._stop = SimpleNamespace(wait=wait, set=lambda: None, is_set=lambda: False)
    session._run()


class Clock:
    """Time that passes only as the meter waits between heartbeats."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_heartbeat_exhaustion_requests_provider_pause_at_once():
    actions = []

    session = BillingSession(
        SimpleNamespace(request=lambda *args, **kwargs: {"can_run": False}),
        BOT,
        lambda: actions.append("pause"),
        running=lambda: True,
    )
    beats(session, 5)
    assert actions == ["pause"]


@pytest.mark.parametrize("unreachable", ["billing", "provider"])
def test_a_short_outage_keeps_the_computer_and_meters_it_again_in_a_new_session(unreachable):
    actions, requests = [], []
    down = [True]

    def request(operation, *, session, **kwargs):
        if down[0] and unreachable == "billing":
            raise BillingUnavailable("unavailable")
        requests.append((operation, session))
        return {"can_run": True}

    def running():
        if down[0] and unreachable == "provider":
            raise RuntimeError("The Cloud service's answer was lost")
        return True

    session = BillingSession(
        SimpleNamespace(request=request),
        BOT,
        lambda: actions.append("pause"),
        running=running,
        grace=60,
        clock=Clock(),
    )
    first = session.id
    beats(session, 4)  # 20 seconds without an answer
    assert actions == [] and session.active
    # Nothing is aborted or billed while the meter cannot tell whether the computer runs.
    assert requests == []
    down[0] = False
    beats(session, 2)
    assert actions == []
    assert session.id != first
    assert requests == [("abort", first), ("begin", session.id), ("tick", session.id)]


def test_an_outage_longer_than_the_grace_period_pauses_the_computer():
    actions = []

    def request(*args, **kwargs):
        raise BillingUnavailable("unavailable")

    session = BillingSession(
        SimpleNamespace(request=request),
        BOT,
        lambda: actions.append("pause"),
        running=lambda: True,
        grace=30,
        clock=Clock(),
    )
    beats(session, 6)
    assert actions == []
    beats(session, 1)
    assert actions == ["pause"]


def test_credits_that_ran_out_during_an_outage_pause_the_computer_when_billing_returns():
    actions = []
    down = [True]

    def request(operation, **kwargs):
        if down[0]:
            raise BillingUnavailable("unavailable")
        return {"can_run": operation == "abort"}

    session = BillingSession(
        SimpleNamespace(request=request),
        BOT,
        lambda: actions.append("pause"),
        running=lambda: True,
        clock=Clock(),
    )
    beats(session, 2)
    down[0] = False
    beats(session, 1)
    assert actions == ["pause"]


def test_a_computer_that_another_session_meters_is_left_alone():
    # As the billing database answers a session that a newer one of the same computer ended:
    # a new version of the service took the computer up beside the one that metered it.
    actions, requests = [], []

    def request(operation, **kwargs):
        requests.append(operation)
        return {"can_run": False, "reason": "ended"}

    session = BillingSession(
        SimpleNamespace(request=request),
        BOT,
        lambda: actions.append("pause"),
        running=lambda: True,
    )
    beats(session, 5)
    assert actions == [] and not session.active
    session.close()
    assert requests == ["tick"]


def test_stop_still_completes_when_final_billing_receipt_is_unavailable():
    def request(*args, **kwargs):
        raise BillingUnavailable("unavailable")

    session = BillingSession(
        SimpleNamespace(request=request), BOT, lambda: None, running=lambda: True
    )
    session.close()
    session.close()
    assert session._ended


def test_provider_sleep_aborts_metering_instead_of_charging_an_alive_local_handle():
    actions = []

    def request(operation, **kwargs):
        actions.append(operation)
        return {"can_run": False}

    session = BillingSession(
        SimpleNamespace(request=request),
        BOT,
        lambda: actions.append("pause"),
        running=lambda: False,
    )
    beats(session, 5)
    assert actions == ["abort", "pause"]


def test_memory_sleep_ends_one_meter_and_resume_begins_another(tmp_path):
    from test_bots_memory_sleep import MemoryProvider

    meters = []

    class Meter:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class Billing:
        def admit(self):
            pass

        def start(self, bot, on_exhausted, *, running):
            assert running()
            meter = Meter()
            meters.append(meter)
            return meter

    provider = MemoryProvider()
    factory = CloudDesktopFactory(
        OWNER, provider, ComputerSpec("image", suspend_mode="Memory"), tmp_path, billing=Billing()
    )
    first = factory(BOT, tmp_path, cancel=lambda: False)
    first.suspend(uuid4().hex)
    assert meters[0].closed
    assert provider.status(first.ref).state == "stopped"
    second = factory(BOT, tmp_path, cancel=lambda: False)
    assert len(meters) == 2 and not meters[1].closed
    second.close()
    assert meters[1].closed


def test_credit_exhaustion_retains_memory_and_fences_tools(tmp_path):
    from test_bots_memory_sleep import MemoryProvider

    provider = MemoryProvider()
    factory = CloudDesktopFactory(
        OWNER, provider, ComputerSpec("image", suspend_mode="Memory"), tmp_path
    )
    surface = factory(BOT, tmp_path, cancel=lambda: False)
    surface._computer._billing_exhausted()
    assert not surface.alive()
    assert provider.status(surface.ref).state == "stopped"
    assert not provider.deleted
    surface.close()
