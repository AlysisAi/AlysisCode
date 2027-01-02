"""Controller-only Cloud compute metering. Account credentials never enter a VM.

The billing database owns time, plan conversion, balances and idempotency. Five
second heartbeats bound unfunded work; uncertain intervals and cleanup are
operator costs, never reconstructed from a task's lifetime or a UI screenshot.
Billing that answers "no" stops a computer at once. A heartbeat that cannot ask
(the provider or billing is briefly unreachable, as while a service restarts)
lets the computer run on for a bounded grace period, unbilled; once both answer
again, metering goes on in a new session that checks the credits first.

Rollout: apply the Cloud billing migration and update the cloud-bots entitlement
function first. Supply billing_url and billing_key through the hosted controller's
private bootstrap, then deploy the controller and desktop. Never put the billing
credential in an account response, desktop configuration or guest environment.
"""

from __future__ import annotations

import math
import threading
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

from ..http_env import EnvProxyClient
from .desktop_linux import DesktopError


class BillingUnavailable(DesktopError):
    pass


class CloudCreditsExhausted(BillingUnavailable):
    """The account has no Cloud computer credits left until its next reset.

    `refusal` is closed, structured data for the app (a code and the reset time the
    billing service gave), so it can say when credits return without reading this text.
    """

    def __init__(self, message, resets_at=None):
        super().__init__(message)
        reset = resets_at if isinstance(resets_at, str) and len(resets_at) <= 64 else None
        self.refusal = {"code": "cloud_credits_exhausted", "resets_at": reset}


class CloudBilling:
    def __init__(self, url, key, *, client=None, function="/rest/v1/rpc/cloud_computer_billing"):
        """``key`` is None where ``client`` signs in by itself."""
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Use an HTTPS Cloud billing service URL.")
        if not (isinstance(key, str) and key or key is None and client is not None):
            raise ValueError("Cloud billing requires a controller credential.")
        self._url = url.rstrip("/") + function
        self._headers = {"apikey": key, "Authorization": "Bearer " + key} if key else {}
        self._client = client or EnvProxyClient(timeout=5, follow_redirects=False)

    def close(self):
        self._client.close()

    def account(self, owner, store):
        return AccountBilling(self, owner, store)

    def request(self, owner, operation, *, session=None, bot=None):
        try:
            if not owner.startswith("account:"):
                raise ValueError()
            user = str(UUID(owner[8:]))
            body = {"p_user": user, "p_operation": operation}
            if operation != "status":
                body.update(p_session=session, p_event=str(uuid4()), p_bot=bot)
            # Retry the identical event after an ambiguous transport failure.
            # The database returns its original receipt, without another debit.
            for attempt in range(2):
                try:
                    response = self._client.post(self._url, json=body, headers=self._headers)
                    response.raise_for_status()
                    value = response.json()
                    if value.get("schema_version") != 1 or type(value.get("can_run")) is not bool:
                        raise ValueError()
                    for field in (
                        "free_credits",
                        "free_credits_remaining",
                        "shared_credits_remaining",
                        "storage_limit_bytes",
                    ):
                        if (
                            type(value.get(field)) not in (int, float)
                            or not math.isfinite(value[field])
                            or value[field] < 0
                        ):
                            raise ValueError()
                    return value
                except (httpx.TransportError, httpx.HTTPStatusError):
                    if attempt:
                        raise
        except Exception:
            raise BillingUnavailable(
                "Cloud computer billing could not be confirmed. Your saved work is retained."
            ) from None


class AccountBilling:
    def __init__(self, service, owner, store):
        self.service, self.owner, self.store = service, owner, store
        self._limit = None

    def request(self, operation, **kwargs):
        value = self.service.request(self.owner, operation, **kwargs)
        limit = int(value["storage_limit_bytes"])
        if limit != self._limit:
            try:
                self.store.set_library_limit(self.owner, limit)
            except Exception:
                raise BillingUnavailable(
                    "Cloud storage allowance could not be confirmed."
                ) from None
            self._limit = limit
        return value

    def status(self):
        return self.request("status")

    def admit(self):
        status = self.status()
        if not status["can_run"]:
            raise CloudCreditsExhausted(
                "No Cloud computer credits are available. Check your plan allowance or wait for its next reset.",
                status.get("resets_at"),
            )

    def start(self, bot, on_exhausted, *, running):
        session = BillingSession(self, bot, on_exhausted, running=running)
        session.start()
        return session


class BillingSession:
    HEARTBEAT_SECONDS = 5
    # How long a computer runs on while its meter cannot ask whether it may (a restart of the
    # service, a network blip). That time is never billed, so this bounds the operator's cost.
    GRACE_SECONDS = 120

    def __init__(self, account, bot, on_exhausted, *, running, grace=None, clock=time.monotonic):
        self.account, self.bot, self.on_exhausted = account, bot, on_exhausted
        self.id = str(uuid4())
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._ended = False
        self.running = running
        self.grace = self.GRACE_SECONDS if grace is None else grace
        self._clock = clock
        # Since when heartbeats could not ask; None while each one was answered.
        self._unconfirmed_since = None

    @property
    def active(self):
        """Whether this computer's time is being metered now."""
        return not (self._stop.is_set() or self._ended)

    def _confirmed_running(self):
        try:
            return self.running() is True
        except Exception:
            return False

    def start(self):
        begun = self.account.request("begin", session=self.id, bot=self.bot)
        if not begun["can_run"]:
            raise CloudCreditsExhausted(
                "No Cloud computer credits are available.", begun.get("resets_at")
            )
        self.thread = threading.Thread(target=self._run, name="alysis-cloud-meter", daemon=True)
        self.thread.start()

    def _run(self):
        while not self._stop.wait(self.HEARTBEAT_SECONDS):
            outcome = self._beat()
            if outcome == "ended":
                return
            if outcome == "unconfirmed" and self._clock() - self._unconfirmed_since < self.grace:
                continue
            if outcome != "allowed":
                self._stop.set()
                # No billing lock is held while the provider is stopped.
                self.on_exhausted()
                return

    def _beat(self):
        """One heartbeat: "allowed", "denied" (billing said no), "stopped" (the provider says
        the computer no longer runs) or "unconfirmed" (the provider or the billing could not
        be asked); "ended" once the session is closed, or another one meters the computer."""
        with self._lock:
            if self._ended:
                return "ended"
            try:
                running = self.running()
            except Exception:
                return self._unconfirmed()
            if running is not True:
                try:
                    self.account.request("abort", session=self.id)
                except Exception:
                    pass
                return "stopped"
            try:
                if self._unconfirmed_since is None:
                    answer = self.account.request("tick", session=self.id)
                    if answer.get("reason") == "ended":
                        # A newer session of the same computer ended this one: the process that
                        # began it looks after the computer now. That is no word on its credits.
                        self._ended = True
                        return "ended"
                    allowed = answer["can_run"]
                else:
                    allowed = self._resume()
            except Exception:
                return self._unconfirmed()
            self._unconfirmed_since = None
            return "allowed" if allowed is True else "denied"

    def _unconfirmed(self):
        if self._unconfirmed_since is None:
            self._unconfirmed_since = self._clock()
        return "unconfirmed"

    def _resume(self):
        """Metering again after heartbeats it could not confirm. The billing database ends a
        session whose heartbeats stopped for long, and never bills that gap, so the old session
        closes unbilled and the computer is admitted again in a new one, which checks its
        credits like any start."""
        try:
            self.account.request("abort", session=self.id)
        except Exception:
            pass
        session = str(uuid4())
        begun = self.account.request("begin", session=session, bot=self.bot)
        self.id = session
        return begun["can_run"]

    def close(self):
        self._stop.set()
        with self._lock:
            if self._ended:
                return
            try:
                self.account.request(
                    "end" if self._confirmed_running() else "abort", session=self.id
                )
            except BillingUnavailable:
                # Never delay provider cleanup for a billing outage. The durable
                # receipt retains the last confirmed point; the gap is unbilled.
                pass
            self._ended = True
