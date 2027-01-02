"""Controller/transport qualification. Actual RAM preservation needs live Azure."""

import base64
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
from test_bots_cloud_desktop import Provider
from test_bots_compute import AzureWire
from test_bots_compute_capacity import isolated  # noqa: F401

import alysis_code
from alysis_code.bots.allocation_ledger import AllocationLedger
from alysis_code.bots.cloud_desktop import BROWSER_FEATURES, CloudDesktopFactory
from alysis_code.bots.compute import CommandReceipt, ComputeError, ComputerSpec, ComputeUncertain
from alysis_code.bots.desktop_linux import DesktopError
from alysis_code.bots.hosted_maintenance import MaintenanceLease
from alysis_code.bots.models import BotInput, TaskInput
from alysis_code.bots.workspace_objects import WorkspaceObjects
from alysis_code.bots.workspaces import WorkspaceError


class Passing:
    """A wait's clock (compute.wait_for), on which the time waited for passes at once."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class MemoryProvider(Provider):
    supports_memory_sleep = True

    def __init__(self):
        super().__init__()
        self.sources = {}
        self.starts = 0
        self.resumes = 0
        self.deleted = []

    def upload(self, ref, path, chunks, *, size, cancel):
        pytest.fail("Qualified image modules must not be overwritten by the controller")

    def start(self, ref):
        # As a provider's start: a stopped computer is woken, any other is answered as it is.
        if self.status(ref).state == "stopped":
            self.resumes += 1
            self.allocations[ref.resource_id] = (ref, "running")
            if self.mode == "lost-resume":
                raise ComputeUncertain("Lost resume receipt")
        return self.status(ref)

    def delete(self, ref):
        self.deleted.append(ref.resource_id)
        return super().delete(ref)

    def run(self, ref, argv, *, timeout):
        self.actions.append(argv)
        if argv[-2] == "start_memory":
            self.starts += 1
            ready = {"ready": True, "session": argv[-1], "uid": 1000, "memory_sleep": True}
            if self.mode == "wrong-uid":
                ready["uid"] = 0
            elif self.mode == "wrong-session":
                ready["session"] = "another-session"
            elif self.mode == "missing-memory":
                ready.pop("memory_sleep")
            return CommandReceipt(0, json.dumps(ready), "")
        request = json.loads(base64.b64decode(argv[-1]))
        result = {"ready": True, "uid": 1000, "memory_sleep": self.mode != "lost-memory"}
        if request["operation"] == "resume_memory":
            shown = {"browser-screen": "browser", "nothing-up": None}
            result["surface"] = shown.get(self.mode, "desktop")
        return CommandReceipt(
            0,
            json.dumps({"id": request["id"], "session": request["session"], "result": result}),
            "",
        )


def factory(tmp_path, provider):
    return CloudDesktopFactory(
        "owner", provider, ComputerSpec("image", suspend_mode="Memory"), tmp_path / "leases"
    )


@pytest.mark.parametrize("browser", [False, True])
def test_idle_memory_retains_owned_resource_and_reattaches_after_controller_restart(
    tmp_path, browser
):
    provider = MemoryProvider()
    first_factory = factory(tmp_path, provider)
    first = first_factory("bot", tmp_path, cancel=lambda: False)
    assert provider.sources == {}
    original = first.ref
    first.suspend(uuid4().hex)
    assert first._released
    assert provider.status(original).state == "stopped"
    assert not provider.deleted
    record = json.loads(first._record.read_text())
    assert record["state"] == "sleeping" and record["resume_kind"] == "memory"
    if browser:
        provider.mode = "browser-screen"
    second_factory = factory(tmp_path, provider)
    second = second_factory("bot", tmp_path, cancel=lambda: False)
    assert second.ref == original and provider.starts == 1 and provider.resumes == 1
    assert second._computer._resume_surface == ("browser" if browser else "desktop")
    requests = [
        json.loads(base64.b64decode(args[-1]))
        for args in provider.actions
        if len(args) > 4 and args[-2] != "start_memory"
    ]
    assert [request["operation"] for request in requests] == ["resume_memory"]
    assert not provider.deleted
    second.close()
    assert provider.deleted == [original.resource_id]


def test_a_computer_that_slept_before_its_desktop_was_up_opens_again(tmp_path):
    provider = MemoryProvider()
    first = factory(tmp_path, provider)("bot", tmp_path, cancel=lambda: False)
    first.suspend(uuid4().hex)
    provider.mode = "nothing-up"
    second = factory(tmp_path, provider)("bot", tmp_path, cancel=lambda: False)
    assert second.ref == first.ref and not provider.deleted
    # Nothing on its screen to come back to: whoever opens it starts the desktop.
    assert second._computer.memory_reopened is False
    second.close()


def test_a_browser_whose_start_was_stopped_is_not_started_again_after_sleep(tmp_path):
    provider = MemoryProvider()
    first = factory(tmp_path, provider)("bot", tmp_path, cancel=lambda: False)
    first.suspend(uuid4().hex)
    # The host never heard that the browser came up, and its record says so.
    assert json.loads(first._record.read_text())["browser_started"] is False
    provider.mode = "browser-screen"
    computers = CloudDesktopFactory(
        "owner",
        provider,
        ComputerSpec("image", suspend_mode="Memory"),
        tmp_path / "leases",
        browser_enabled=True,
    )
    second = computers("bot", tmp_path, cancel=lambda: False)
    operations = [
        json.loads(base64.b64decode(args[-1]))["operation"]
        for args in provider.actions
        if len(args) > 4 and args[-2] != "start_memory"
    ]
    assert "resume_memory" in operations and "browser_start" not in operations
    second.close()


@pytest.mark.parametrize("mode", ["lost-resume", "lost-memory"])
def test_uncertain_resume_never_erases_or_replaces_the_sleeping_computer(tmp_path, mode):
    provider = MemoryProvider()
    computers = factory(tmp_path, provider)
    first = computers("bot", tmp_path, cancel=lambda: False)
    first.suspend(uuid4().hex)
    provider.mode = mode
    with pytest.raises((ComputeUncertain, DesktopError)):
        computers("bot", tmp_path, cancel=lambda: False)
    assert not provider.deleted and len(provider.allocations) == 1
    provider.mode = None
    second = computers("bot", tmp_path, cancel=lambda: False)
    assert second.ref == first.ref and provider.starts == 1
    second.close()


@pytest.mark.parametrize(
    ("failure", "settled"),
    [
        ("lost-resume", "sleeping"),  # the start receipt was lost while the computer started
        ("lost-memory", "sleeping"),  # it started, but its memory could not be reconnected
        ("missing", "sleep_lost"),  # the provider no longer has the computer
        ("changing", "sleep_requested"),  # the provider cannot confirm any state yet
    ],
)
def test_a_wake_up_that_fails_never_leaves_the_computer_resuming(
    tmp_path, monkeypatch, failure, settled
):
    provider = MemoryProvider()
    computers = factory(tmp_path, provider)
    first = computers("bot", tmp_path, cancel=lambda: False)
    first.suspend(uuid4().hex)
    asleep = first.ref
    if failure == "missing":
        provider.allocations[asleep.resource_id] = (asleep, "missing")
    elif failure == "changing":
        provider.allocations[asleep.resource_id] = (asleep, "transitioning")
        # It is waited for as long as any computer that is waking.
        monkeypatch.setattr("alysis_code.bots.compute.time", Passing())
    else:
        provider.mode = failure
    with pytest.raises((ComputeUncertain, DesktopError)):
        computers("bot", tmp_path, cancel=lambda: False)
    record = json.loads(first._record.read_text())
    assert record["state"] == settled
    assert record["resource_id"] == asleep.resource_id and record["resume_kind"] == "memory"
    assert not provider.deleted
    if settled == "sleeping":
        # Put back to sleep with its memory, and it wakes normally next time.
        assert provider.status(asleep).state == "stopped"
        provider.mode = None
        again = computers("bot", tmp_path, cancel=lambda: False)
        assert again.ref == asleep and again.memory_reopened
        again.close()


def test_after_a_failed_wake_up_maintenance_and_the_capacity_slot_are_free(isolated, tmp_path):  # noqa: F811
    provider = MemoryProvider()
    store = isolated("owner")
    bot, computers = shared_factory(tmp_path, provider, store, "owner")
    computer = computers(bot, tmp_path, cancel=lambda: False)
    computer.suspend(uuid4().hex)
    provider.mode = "lost-memory"
    with pytest.raises(DesktopError, match="reconnected"):
        computers(bot, tmp_path, cancel=lambda: False)
    ledger = AllocationLedger(store, "owner")
    assert ledger.get(bot)["state"] == "sleeping" and ledger.capacity(provider.scope) == 0
    lease = MaintenanceLease(store)
    token = lease.acquire()
    assert token is not None
    lease.release(token)
    provider.mode = None
    computers(bot, tmp_path, cancel=lambda: False).close()


def test_legacy_sleeping_computer_keeps_its_separate_controls(tmp_path):
    provider = MemoryProvider()
    computers = factory(tmp_path, provider)
    first = computers("bot", tmp_path, cancel=lambda: False)
    first.suspend(uuid4().hex)
    record = json.loads(first._record.read_text())
    record.pop("unified_desktop")  # Allocation written before shared displays existed.
    first._record.write_text(json.dumps(record))
    computers = factory(tmp_path, provider)
    computers.browser_enabled = True
    resumed = computers("bot", tmp_path, cancel=lambda: False)
    assert resumed.ref == first.ref
    assert resumed.surfaces == ("desktop", "browser")
    assert not resumed._browser_started
    assert json.loads(resumed._record.read_text())["unified_desktop"] is False
    resumed.close()


def test_failed_memory_stop_remains_owned_and_cleanup_retries_sleep_not_deletion(tmp_path):
    provider = MemoryProvider()
    computers = factory(tmp_path, provider)
    first = computers("bot", tmp_path, cancel=lambda: False)
    provider.allocations[first.ref.resource_id] = (first.ref, "transitioning")
    with pytest.raises(DesktopError, match="unconfirmed"):
        first.suspend(uuid4().hex)
    assert json.loads(first._record.read_text())["state"] == "sleep_requested"
    assert not provider.deleted
    provider.allocations[first.ref.resource_id] = (first.ref, "stopped")
    first.close()
    assert json.loads(first._record.read_text())["state"] == "sleeping"
    assert not provider.deleted


@pytest.mark.parametrize("mode", ["wrong-uid", "wrong-session", "missing-memory"])
def test_invalid_image_readiness_cannot_start_memory_computer(tmp_path, mode):
    provider = MemoryProvider()
    provider.mode = mode
    with pytest.raises(DesktopError, match="readiness receipt"):
        factory(tmp_path, provider)("bot", tmp_path, cancel=lambda: False)
    assert provider.starts == 1
    assert all(state == "missing" for _, state in provider.allocations.values())


@pytest.mark.parametrize("bounded", [False, True])
def test_memory_policy_is_explicit_and_only_bounded_tests_auto_delete(bounded):
    import time

    wire = AzureWire()
    if bounded:
        wire.provider.expires_at = time.time() + 1800
    wire.provider.create(
        wire.identity, ComputerSpec(str(uuid4()), suspend_mode="Memory", idle_seconds=180)
    )
    policy = json.loads(wire.requests[-1].content)["lifecycle"]
    assert policy["autoSuspendPolicy"] == {"enabled": True, "interval": 180, "mode": "Memory"}
    assert policy["autoDeletePolicy"]["enabled"] is bounded
    wire.provider.close()


def test_unsupported_provider_cannot_silently_claim_memory_preservation(tmp_path):
    with pytest.raises(ValueError, match="does not support"):
        factory(tmp_path, Provider())


def test_older_workers_refuse_the_memory_allocation_database(tmp_path, monkeypatch):
    from alysis_code.bots import store as store_module

    path = tmp_path / "db"
    store_module.Store(path)
    monkeypatch.setattr(store_module, "SCHEMA_VERSION", 38)
    with pytest.raises(RuntimeError, match="compatible runtime"):
        store_module.Store(path)


def test_recovery_api_requires_authentication_owner_and_explicit_confirmation(tmp_path):
    from fastapi.testclient import TestClient

    from alysis_code.bots.app import Settings, create_app

    settings = Settings(
        tmp_path / "db", "t" * 40, "fixture", "https://example.invalid", "fixture", max_calls=0
    )
    app = create_app(settings, client_factory=lambda _: pytest.fail("No model call"))
    with TestClient(app) as client:
        assert (
            client.post(
                f"/v1/bots/{uuid4().hex}/computer/recover", json={"confirm": True}
            ).status_code
            == 401
        )
        client.headers["Authorization"] = "Bearer " + settings.token
        bot = client.post("/v1/bots", json={"name": "Test", "purpose": "Recovery"}).json()["id"]
        path = f"/v1/bots/{bot}/computer/recover"
        for body in ({}, {"confirm": False}):
            assert client.post(path, json=body).status_code == 422
        assert client.post(path, json={"confirm": True}).status_code == 409
        assert (
            client.post(
                f"/v1/bots/{uuid4().hex}/computer/recover", json={"confirm": True}
            ).status_code
            == 404
        )
        assert client.get(path).status_code == 405


def test_three_minute_idle_preserves_resource_and_active_operation_defers_sleep(tmp_path):
    from alysis_code.bots.computer import ComputerViews
    from alysis_code.bots.computer_control import ComputerControls
    from alysis_code.bots.desktop import DesktopComputers
    from alysis_code.bots.store import Store

    store = Store(tmp_path / "db")
    bot = store.save_bot("owner", BotInput(name="Viewer", purpose="Idle"))["id"]
    provider = MemoryProvider()
    views = ComputerViews()
    computers = factory(tmp_path, provider)
    manager = DesktopComputers("owner", views, factory=computers, store=store)
    controls = ComputerControls(store, "owner", views, idle_seconds=180, memory_sleep=True)
    controls.open(bot, manager, lambda: False)
    original = manager._computers[bot].executor.ref
    started = controls._row(bot)["updated_at"]
    controls.wall_clock = lambda: started + 179
    controls.expire_idle(manager.suspend)
    assert provider.status(original).state == "running"
    controls.wall_clock = lambda: started + 181
    with views.agent_operation("owner", bot):
        controls.expire_idle(manager.suspend)
        assert provider.status(original).state == "running"
    controls.expire_idle(manager.suspend)
    assert controls._row(bot)["state"] == "idle"
    assert provider.status(original).state == "stopped" and not provider.deleted


def shared_factory(tmp_path, provider, store, owner):
    bot = store.save_bot(owner, BotInput(name="Memory test", purpose="Sleep safely"))["id"]
    computers = CloudDesktopFactory(
        owner,
        provider,
        ComputerSpec("image", suspend_mode="Memory"),
        tmp_path / owner,
        store=store,
        max_computers=1,
    )
    return bot, computers


def test_shared_resume_reserves_capacity_and_keeps_sleeping_ownership(isolated, tmp_path):  # noqa: F811
    provider = MemoryProvider()
    first_store, second_store = isolated("first"), isolated("second")
    first_bot, first_factory = shared_factory(tmp_path, provider, first_store, "first")
    second_bot, second_factory = shared_factory(tmp_path, provider, second_store, "second")
    original = first_factory(first_bot, tmp_path, cancel=lambda: False)
    original.suspend(uuid4().hex)
    ledger = AllocationLedger(first_store, "first")
    assert ledger.capacity(provider.scope) == 0 and not ledger.pending(include_sleeping=False)
    first_factory.reconcile()
    assert not provider.deleted and ledger.get(first_bot)["state"] == "sleeping"
    other = second_factory(second_bot, tmp_path, cancel=lambda: False)
    with pytest.raises(DesktopError, match="busy"):
        first_factory(first_bot, tmp_path, cancel=lambda: False)
    assert ledger.get(first_bot)["state"] == "sleeping"
    other.close()
    restored = first_factory(first_bot, tmp_path, cancel=lambda: False)
    assert restored.ref == original.ref and ledger.capacity(provider.scope) == 1
    restored.close()


def test_maintenance_admission_cannot_resume_paid_compute(isolated, tmp_path):  # noqa: F811
    provider = MemoryProvider()
    store = isolated("owner")
    bot, computers = shared_factory(tmp_path, provider, store, "owner")
    computer = computers(bot, tmp_path, cancel=lambda: False)
    computer.suspend(uuid4().hex)
    lease = MaintenanceLease(store)
    token = lease.acquire()
    assert token is not None
    try:
        with pytest.raises(DesktopError, match="maintenance"):
            computers(bot, tmp_path, cancel=lambda: False)
        assert provider.resumes == 0 and not provider.deleted
    finally:
        lease.release(token)
    computers(bot, tmp_path, cancel=lambda: False).close()


def test_maintenance_blocks_recovery_before_provider_mutation(tmp_path):
    from alysis_code.bots.computer import ComputerViews
    from alysis_code.bots.computer_control import ComputerControls
    from alysis_code.bots.store import Conflict, Store

    store = Store(tmp_path / "db")
    bot = store.save_bot("owner", BotInput(name="Viewer", purpose="Recovery"))["id"]
    controls = ComputerControls(store, "owner", ComputerViews(), memory_sleep=True)

    class Factory:
        def recover(self, _bot):
            pytest.fail("Maintenance must block recovery before any provider call")

    lease = MaintenanceLease(store)
    token = lease.acquire()
    assert token is not None
    try:
        with pytest.raises(Conflict, match="maintenance"):
            controls.recover_saved(bot, Factory())
    finally:
        lease.release(token)


def test_recover_requires_backup_and_replaces_only_the_detached_owned_computer(isolated, tmp_path):  # noqa: F811
    provider = MemoryProvider()
    store = isolated("owner")
    bot, computers = shared_factory(tmp_path, provider, store, "owner")
    computer = computers(bot, tmp_path, cancel=lambda: False)
    with pytest.raises(DesktopError, match="active session"):
        computers.recover(bot)
    computer.suspend(uuid4().hex)
    with pytest.raises(DesktopError, match="no saved"):
        computers.recover(bot)
    assert not provider.deleted
    chat = store.create_chat("owner", bot, "Backup")
    store.enqueue("owner", chat["id"], TaskInput(message="Save", request_id=uuid4().hex))
    task = store.claim("owner")
    backups = WorkspaceObjects(store)
    backups.stage(
        "owner", bot, task["id"], [b"synthetic archive bytes"], len(b"synthetic archive bytes")
    )
    store.finish("owner", task["id"], "completed")
    before = backups.current("owner", bot)
    assert before is not None and computers.recovery_available(bot)
    computers.recover(bot)
    assert provider.deleted == [computer.ref.resource_id]
    assert AllocationLedger(store, "owner").get(bot)["state"] == "deleted"
    assert backups.current("owner", bot) == before


@pytest.mark.parametrize("viewer_adopted", [False, True])
def test_idle_releases_both_view_generations_of_one_memory_computer(tmp_path, viewer_adopted):
    from alysis_code.bots.browser import BrowserComputers, _Computer
    from alysis_code.bots.computer import ComputerViews
    from alysis_code.bots.desktop import DesktopComputers
    from alysis_code.bots.runtime import BotRuntime
    from alysis_code.bots.store import Conflict, Store

    store = Store(tmp_path / "db")
    bot = store.save_bot("owner", BotInput(name="Viewer first", purpose="Sleep"))["id"]
    other = store.save_bot("owner", BotInput(name="Unrelated viewer", purpose="Stay open"))["id"]
    provider = MemoryProvider()
    computers = factory(tmp_path, provider)
    views = ComputerViews()
    desktop = DesktopComputers("owner", views, factory=computers, store=store)
    browser = BrowserComputers("owner", views, lambda *_: None)
    runtime = BotRuntime(
        store, "owner", lambda _: None, desktop_computers=desktop, browser_computers=browser
    )
    controls = runtime.computer_controls
    try:
        controls.open(bot, desktop, lambda: False)
        controls.open(other, desktop, lambda: False)
        original = desktop._computers[bot].executor.ref
        unrelated = desktop._computers[other].executor.ref
        first_generation = desktop._computers[bot].generation
        chat = store.create_chat("owner", bot, "Chat")
        store.enqueue(
            "owner", chat["id"], TaskInput(message="Open browser", request_id="browser-idle")
        )
        task = store.claim("owner")
        if viewer_adopted:
            desktop.adopt(task)
        surface = computers._acquire(bot, "browser", lambda: False)
        generation = views.bind(
            "owner", bot, surface="browser", capture=lambda: b"", alive=surface.alive
        )
        browser._computers[bot] = _Computer(surface, generation, task["id"], browser.clock())
        views.claim("owner", bot, task["id"], "browser")
        views.activate("owner", bot, generation)
        assert generation != first_generation
        with store.connect(write=True) as db:
            db.execute("UPDATE tasks SET status='waiting' WHERE id=?", (task["id"],))
            db.execute(
                "UPDATE bot_computer_control SET task_id=?,session_id=?,state='paused' WHERE bot_id=?",
                (task["id"], generation, bot),
            )
        started = controls._row(bot)["updated_at"]
        with store.connect(write=True) as db:
            db.execute(
                "UPDATE bot_computer_control SET updated_at=? WHERE bot_id=?",
                (started + 100, other),
            )
        controls.wall_clock = lambda: started + 181
        # Stale admission must not revoke either view or stop unrelated work.
        with pytest.raises(Conflict):
            runtime._suspend_computer(task["id"], first_generation)
        with views.agent_operation("owner", bot):
            controls.expire_idle(runtime._suspend_computer)
        assert provider.status(original).state == "running"
        controls.expire_idle(runtime._suspend_computer)
        assert controls._row(bot)["state"] == "idle"
        assert bot not in desktop._computers and bot not in browser._computers
        assert views.current("owner", bot)[0] is None
        assert provider.status(original).state == "stopped"
        assert provider.status(unrelated).state == "running"
        assert other in desktop._computers and not provider.deleted
        assert store.task("owner", task["id"])["status"] == "waiting"
        controls.open(bot, desktop, lambda: False)
        assert desktop._computers[bot].executor.ref == original
        assert provider.status(original).state == "running" and provider.resumes == 1
    finally:
        browser.close()
        desktop.close()


def test_idle_without_a_task_is_scoped_to_one_bot_across_both_surfaces(tmp_path):
    from alysis_code.bots.browser import BrowserComputers, _Computer
    from alysis_code.bots.computer import ComputerViews
    from alysis_code.bots.desktop import DesktopComputers
    from alysis_code.bots.runtime import BotRuntime
    from alysis_code.bots.store import Store

    store = Store(tmp_path / "db")
    first, other = [
        store.save_bot("owner", BotInput(name=name, purpose="Viewer"))["id"]
        for name in ("First", "Other")
    ]
    provider = MemoryProvider()
    computers, views = factory(tmp_path, provider), ComputerViews()
    desktop = DesktopComputers("owner", views, factory=computers, store=store)
    browser = BrowserComputers("owner", views, lambda *_: None)
    runtime = BotRuntime(
        store, "owner", lambda _: None, desktop_computers=desktop, browser_computers=browser
    )
    try:
        for bot in (first, other):
            runtime.computer_controls.open(bot, desktop, lambda: False)
            surface = computers._acquire(bot, "browser", lambda: False)
            generation = views.bind(
                "owner", bot, surface="browser", capture=lambda: b"", alive=surface.alive
            )
            browser._computers[bot] = _Computer(surface, generation, None, browser.clock())
            views.activate("owner", bot, generation)
        original = desktop._computers[first].executor.ref
        unrelated = desktop._computers[other].executor.ref
        generation = browser._computers[first].generation
        with store.connect(write=True) as db:
            db.execute(
                "UPDATE bot_computer_control SET session_id=?,state='suspending' WHERE bot_id=?",
                (generation, first),
            )
        runtime._suspend_computer(None, generation)
        assert first not in desktop._computers and first not in browser._computers
        assert provider.status(original).state == "stopped"
        assert other in desktop._computers and other in browser._computers
        assert provider.status(unrelated).state == "running" and not provider.deleted
    finally:
        browser.close()
        desktop.close()


def deletion_app(tmp_path, provider):
    from fastapi.testclient import TestClient

    from alysis_code.bots.app import Settings, create_app
    from alysis_code.bots.browser import BrowserComputers
    from alysis_code.bots.computer import ComputerViews
    from alysis_code.bots.desktop import DesktopComputers
    from alysis_code.bots.store import Store

    settings = Settings(
        tmp_path / "db", "t" * 40, "fixture", "https://example.invalid", "fixture", owner="owner"
    )
    store = Store(settings.database)
    computers, views = factory(tmp_path, provider), ComputerViews()
    desktop = DesktopComputers("owner", views, factory=computers, store=store)
    browser = BrowserComputers("owner", views, lambda *_: None)
    app = create_app(
        settings,
        client_factory=lambda _: pytest.fail("No model call"),
        computer_views=views,
        browser_computers=browser,
        desktop_computers=desktop,
        task_store=store,
    )
    client = TestClient(app)
    client.headers["Authorization"] = "Bearer " + settings.token
    return client, computers, views, desktop, browser


def test_deleting_an_owl_ends_its_awake_computer_and_both_its_surfaces(tmp_path, monkeypatch):
    import time

    from alysis_code.bots.browser import _Computer

    provider = MemoryProvider()
    client, computers, views, desktop, browser = deletion_app(tmp_path, provider)
    discarded = []

    def recover(bot_id, *, deleting=False):
        # The computer service refuses to discard a computer a session still holds.
        with computers._condition:
            assert bot_id not in computers._instances and bot_id not in computers._starting
        discarded.append((bot_id, deleting))

    monkeypatch.setattr(computers, "recover", recover)
    with client:
        bot = client.post("/v1/bots", json={"name": "Κουκουβάγια", "purpose": "Delete"}).json()
        bot = bot["id"]
        assert client.post(f"/v1/bots/{bot}/computer/open").status_code == 202
        deadline = time.monotonic() + 10
        while client.get(f"/v1/bots/{bot}/computer/status").json()["state"] != "live":
            assert time.monotonic() < deadline
            time.sleep(0.05)
        # Its browser holds the same awake computer between turns.
        surface = computers._acquire(bot, "browser", lambda: False)
        generation = views.bind(
            "owner", bot, surface="browser", capture=lambda: b"", alive=surface.alive
        )
        browser._computers[bot] = _Computer(surface, generation, None, browser.clock())
        ref = desktop._computers[bot].executor.ref
        assert client.delete(f"/v1/bots/{bot}").status_code == 204
        assert discarded == [(bot, True)]
        assert provider.status(ref).state != "running"
        assert bot not in desktop._computers and bot not in browser._computers
        assert all(item["id"] != bot for item in client.get("/v1/bots").json())


def test_an_owl_whose_computer_is_still_settling_is_kept_with_a_clear_reason(tmp_path, monkeypatch):
    provider = MemoryProvider()
    client, computers, *_ = deletion_app(tmp_path, provider)

    def settling(bot_id, *, deleting=False):
        raise DesktopError("Computer recovery is waiting for its state to settle.")

    monkeypatch.setattr(computers, "recover", settling)
    with client:
        bot = client.post("/v1/bots", json={"name": "猫头鹰", "purpose": "Delete"}).json()["id"]
        refused = client.delete(f"/v1/bots/{bot}")
        assert refused.status_code == 409
        assert "still shutting down" in refused.json()["detail"]
        assert any(item["id"] == bot for item in client.get("/v1/bots").json())


class BrowsingProvider(MemoryProvider):
    """A computer whose image's browser says what it can do: when it starts, and with the same
    words when a host asks the image itself. ``declares`` None: an image from before browsers
    declared anything."""

    def __init__(self, declares):
        super().__init__()
        self.declares = declares
        self.browser_starts = 0
        self.asked = 0
        self.unanswered = None

    def run(self, ref, argv, *, timeout):
        if argv[1:] == ["-I", "-c", BROWSER_FEATURES]:
            self.asked += 1
            if self.unanswered == "lost":
                raise ComputeUncertain("Lost answer")
            if self.unanswered == "failed":
                return CommandReceipt(1, "", "private failure on the computer")
            if self.unanswered == "garbled":
                return CommandReceipt(0, "<html>not an answer</html>", "")
            return CommandReceipt(0, json.dumps({"browser_features": self.declares or []}), "")
        if argv[-2] != "start_memory":
            request = json.loads(base64.b64decode(argv[-1]))
            if request["operation"] == "browser_start":
                self.browser_starts += 1
                result = {"ready": True}
                if self.declares is not None:
                    result["features"] = self.declares
                reply = {"id": request["id"], "session": request["session"], "result": result}
                return CommandReceipt(0, json.dumps(reply), "")
        return super().run(ref, argv, timeout=timeout)


def browsing(tmp_path, provider):
    computers = factory(tmp_path, provider)
    computers.browser_enabled = True
    return computers


DECLARED = ["element_identity", "frame_snapshots", "site_data", "κάτι-νέο"]


@pytest.mark.parametrize("declares", [DECLARED, [], None])
def test_a_woken_computers_browser_can_do_what_it_could_before_it_slept(tmp_path, declares):
    provider = BrowsingProvider(declares)
    first = browsing(tmp_path, provider).browser("bot", lambda: False)
    assert first.browser_features == frozenset(declares or ())
    first.suspend(uuid4().hex)
    # Another host process wakes it: its browser kept running, so it is not started again, and
    # it is the same browser to this host.
    woken = browsing(tmp_path, provider).browser("bot", lambda: False)
    try:
        assert woken.browser_features == frozenset(declares or ())
        assert provider.browser_starts == 1 and provider.resumes == 1
        # What the record says needs no question to the computer.
        assert provider.asked == 0
    finally:
        woken.close()


def before_browsers_were_recorded(computer):
    """The computer's record as a host wrote it before it kept what the browser declared."""
    record = json.loads(computer._record.read_text())
    assert record.pop("browser_features") is not None and record["browser_started"] is True
    computer._record.write_text(json.dumps(record))


@pytest.mark.parametrize("declares", [DECLARED, None])
def test_a_computer_asleep_since_an_earlier_host_is_asked_what_its_browser_can_do(
    tmp_path, declares
):
    provider = BrowsingProvider(declares)
    first = browsing(tmp_path, provider).browser("bot", lambda: False)
    first.suspend(uuid4().hex)
    before_browsers_were_recorded(first._surface._computer)
    woken = browsing(tmp_path, provider).browser("bot", lambda: False)
    assert woken.browser_features == frozenset(declares or ())
    assert provider.asked == 1 and provider.browser_starts == 1
    # Asked once: the answer stays with the computer's record for the hosts after this one.
    woken.suspend(uuid4().hex)
    later = browsing(tmp_path, provider).browser("bot", lambda: False)
    try:
        assert later.browser_features == frozenset(declares or ())
        assert provider.asked == 1 and provider.browser_starts == 1
    finally:
        later.close()


@pytest.mark.parametrize("unanswered", ["lost", "failed", "garbled"])
def test_a_question_without_an_answer_keeps_the_browser_as_an_older_one_and_asks_again(
    tmp_path, unanswered
):
    provider = BrowsingProvider(DECLARED)
    first = browsing(tmp_path, provider).browser("bot", lambda: False)
    first.suspend(uuid4().hex)
    before_browsers_were_recorded(first._surface._computer)
    provider.unanswered = unanswered
    woken = browsing(tmp_path, provider).browser("bot", lambda: False)
    # The computer still opens; nothing is taken for granted about its browser.
    assert woken.alive() and woken.browser_features == frozenset()
    woken.suspend(uuid4().hex)
    assert "browser_features" not in json.loads(woken._surface._computer._record.read_text())
    provider.unanswered = None
    again = browsing(tmp_path, provider).browser("bot", lambda: False)
    try:
        assert again.browser_features == frozenset(DECLARED) and provider.asked == 2
    finally:
        again.close()


def test_the_question_reads_what_the_computers_own_image_declares():
    from alysis_code.bots.cloud_browser_worker import FEATURES
    from alysis_code.bots.cloud_desktop import SOURCE_ROOT

    def ask(source):
        script = BROWSER_FEATURES.replace(repr(SOURCE_ROOT), repr(str(source)))
        done = subprocess.run(
            [sys.executable, "-I", "-c", script], capture_output=True, timeout=120, check=False
        )
        assert done.returncode == 0, done.stderr.decode()
        return json.loads(done.stdout)

    # This version's image answers with what its browser declares when it starts.
    assert ask(Path(alysis_code.__file__).parents[1]) == {"browser_features": list(FEATURES)}
    # An image from before browsers declared anything has nothing to name. Its files are
    # readable by the user the question runs as (never root: it gives up root before it reads).
    base = Path(tempfile.mkdtemp(prefix="alysis-older-image-"))
    try:
        older = base / "alysis_code" / "bots"
        older.mkdir(parents=True)
        for package in (older.parent, older):
            (package / "__init__.py").write_text("")
        (older / "cloud_browser_worker.py").write_text("METHODS = ()\n")
        for path in (base, *base.rglob("*")):
            path.chmod(0o755 if path.is_dir() else 0o644)
        assert ask(base) == {"browser_features": []}
    finally:
        shutil.rmtree(base)


class FlakyProvider(MemoryProvider):
    """A provider that is briefly unreachable, as while the Cloud service restarts."""

    down = False

    def status(self, ref):
        if self.down:
            raise ComputeError("The Cloud service's answer was lost; its outcome is unknown.")
        return super().status(ref)


def test_a_computer_put_to_sleep_under_its_surfaces_opens_again(tmp_path):
    provider = MemoryProvider()
    computers = factory(tmp_path, provider)
    desktop = computers._acquire("bot", "desktop", lambda: False)
    browser = computers._acquire("bot", "browser", lambda: False)
    asleep = desktop._computer
    # Its credits or billing could not be confirmed: it sleeps while both surfaces hold it.
    asleep._billing_exhausted()
    assert not desktop.alive() and not browser.alive()
    assert provider.status(asleep.ref).state == "stopped"
    again = computers._acquire("bot", "desktop", lambda: False)
    assert again.alive() and again._computer is not asleep
    assert again.ref == asleep.ref and again._computer.memory_reopened
    assert provider.resumes == 1 and not provider.deleted
    # The old surfaces were left behind by the new session: releasing them changes nothing.
    desktop.close()
    browser.close()
    assert desktop._released and browser._released and again.alive()
    assert computers._acquire("bot", "browser", lambda: False).alive()
    again.close()


def test_a_sleep_cut_short_by_an_outage_finishes_before_the_computer_opens_again(tmp_path):
    provider = FlakyProvider()
    computers = factory(tmp_path, provider)
    desktop = computers._acquire("bot", "desktop", lambda: False)
    computers._acquire("bot", "browser", lambda: False)
    provider.down = True
    with pytest.raises(ComputeError):
        desktop._computer._billing_exhausted()
    record = json.loads(desktop._record.read_text())
    assert record["state"] == "sleep_requested"
    with pytest.raises(WorkspaceError, match="still going to sleep"):
        computers._acquire("bot", "desktop", lambda: False)
    provider.down = False
    again = computers._acquire("bot", "desktop", lambda: False)
    assert again.alive() and again.ref == desktop.ref and provider.resumes == 1
    assert not provider.deleted
    again.close()
