"""Sign in to an Alysis Code account (`alysis login`).

On a computer with a browser, the CLI starts a session with the account backend,
opens the website's /connect page and listens on 127.0.0.1. The signed-in person
presses Continue; the website sends a one-time code to that loopback address,
and the CLI redeems it, with the PKCE verifier only it holds, for the user's
long-lived gateway key (``slk_…``). This is the OAuth pattern for native apps:
a loopback redirect (RFC 8252) with an S256 code challenge (RFC 7636). There is
no code to compare: a link someone else started gives them nothing, because the
one-time code only ever reaches the approving person's own computer.

Over SSH, inside WSL, on a Linux console, with ``--device``, or while the
backend does not offer it yet, the CLI uses the device flow instead: it shows a
short user code (``ABCD-EFGH``), opens the /activate page where the signed-in
user approves it, and polls until approval. That needs no listener, so it works
anywhere.

Either way the key is stored locally and the ``alysis`` provider profile is
activated, pointed at the Alysis Code LLM gateway (OpenAI-compatible; credits
are metered server-side). Secrets (the device_code, the verifier, the one-time
code's exchange and the gateway key) only ever travel in HTTPS request and
response bodies; the one-time code travels once in the loopback URL, on this
computer, and is worthless without the verifier.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import platform
import random
import re
import secrets
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from . import alysis_cloud as cloud
from .config import (
    AppConfig,
    clear_persisted_profile_key,
    config_transaction,
    load_config,
    load_persisted_profile_keys,
    recover_damaged_credentials,
    resolve_profile_api_key,
    save_persisted_profile_key,
)
from .device_identity import get_installation_id
from .host_browser import is_wsl, open_url
from .llm.managed_gateway_tls import account_opener
from .llm.rate_limit_metadata import retry_timing
from .profile_presets import canonical_model_alias_for_preset, get_preset, make_profile_from_preset
from .profiles import (
    DEFAULT_OPENAI_BASE_URL,
    STOCK_PROFILE_NAME,
    ProfileSpec,
    add_profile,
    get_profile,
    list_profiles,
    set_active_profile,
)

# Matches the server-side device-code expiry (15 min) so we poll until the code
# itself dies rather than giving up while the user is still signing in.
_DEFAULT_TIMEOUT_S = 900.0
_HTTP_TIMEOUT_S = 15.0
_DEFAULT_POLL_INTERVAL_S = 5.0
# Kept short: model discovery runs inline while rendering the interactive `/config`
# model picker, so an offline/slow gateway must not stall the menu for long.
_MODELS_TIMEOUT_S = 6.0
_MODELS_BUSY_S = 9.0

_FRESH_LOGIN_DEFAULT_MODEL = "gpt-6-luna"


class AlysisLoginError(Exception):
    """Raised when the device login handshake fails."""


class _LoginServiceUnavailable(AlysisLoginError):
    """No answer to this request (offline, busy, a server error): the same one may work later."""


@dataclass(frozen=True)
class LoginResult:
    email: str | None
    profile_name: str
    base_url: str
    model: str
    # Whether the account is what the agent thinks with now. Signing in leaves a source the
    # person chose as it is.
    active: bool = True


@dataclass(frozen=True)
class LoginStatus:
    logged_in: bool
    profile_name: str
    base_url: str
    active: bool
    key_preview: str | None


@dataclass(frozen=True)
class TrialStatus:
    """Account status snapshot (kept name-compatible with the old MiMo trial)."""

    plan: str | None
    email: str | None
    trial_ends_at: str | None
    tokens_total: int | None
    tokens_used: int | None
    tokens_remaining: int | None
    display_name: str | None = None
    # Credits are monetary ledger units, not model tokens. Preserve the website contract.
    billing: dict[str, Any] | None = None
    # The photo chosen in the desktop app, served from the account's avatars folder.
    avatar_url: str | None = None


@dataclass(frozen=True)
class AccountProfile:
    """The account's name and photo after `update_account_profile`."""

    display_name: str | None
    avatar_url: str | None


KEPT_SOURCE_NOTE = (
    "Your model stays as it is. To think with your Alysis plan instead, run "
    f"`alysis profile use {cloud.PROFILE_KEY}`."
)


class AccountProfileError(RuntimeError):
    """A profile change that did not happen; ``reason`` is a stable code for callers."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def login(
    cfg: AppConfig,
    *,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
    browser_opener: Callable[[str], bool] | None = None,
    output_write: Callable[[str], None] | None = None,
    use_code: bool = False,
    choose_source: bool = False,
    replace_account: bool = False,
    model_chosen: bool = True,
) -> LoginResult:
    """Sign in and persist the resulting gateway key.

    The browser sign-in is used when a browser on this computer can reach it; ``use_code``
    (``alysis login --device``) asks for the code page instead.

    Signing in never changes the model or the AI source the person chose: only where nothing
    was chosen yet does the account become the first source. ``choose_source`` is for the setup
    screens where picking Alysis as the AI to use is what the person just did.

    ``replace_account`` signs the account that was connected out once the new one is saved, never
    before: a sign-in that isn't finished leaves the person signed in as they were.

    ``model_chosen`` False: the usual first model saved on the account's profile was put there by
    a setup that asked nobody, so the account may still start on another one.
    """
    writer = output_write or (lambda _msg: None)

    # Fail fast on an insecure (non-https) cloud URL before starting, so
    # neither the device_code nor the gateway key could leave over http://.
    try:
        cloud.device_code_url()
        cloud.device_token_url()
        cloud.desktop_sign_in_url()
        cloud.gateway_base_url()
        cloud.site_url()
        cloud.account_site_url()
    except cloud.AlysisCloudConfigError as exc:
        raise AlysisLoginError(str(exc)) from exc

    # Every read below needs the file the sign-in is kept in, so a damaged one is replaced now,
    # not found out after the person has approved this computer.
    recover_damaged_credentials()

    def save_session(key: str) -> LoginResult:
        # Asked before the config is locked: it needs the network.
        chosen = _chosen_account_model(load_config(), model_chosen)
        starting = None if chosen else _starting_model(key)
        try:
            # A stored key must always point at a configured profile.
            if choose_source:
                result = _activate_alysis_profile(
                    cfg, email=None, starting_model=starting, model_chosen=model_chosen
                )
            else:
                result = _connect_alysis_profile(starting_model=starting)
            save_persisted_profile_key(cloud.PROFILE_KEY, key)
        except OSError as exc:
            raise AlysisLoginError("Alysis couldn't save your session locally.") from exc
        return result

    replaced = load_persisted_profile_keys().get(cloud.PROFILE_KEY) if replace_account else None
    opener = browser_opener or _open_browser
    result: LoginResult | None = None
    if not use_code and _browser_sign_in_possible():
        result = _browser_sign_in(
            opener=opener, writer=writer, timeout_s=timeout_s, save_session=save_session
        )
    if result is None:
        grant = _request_device_code()
        writer(f"Your one-time code: [bold]{grant.user_code}[/bold]")
        writer(f"Approve it in your browser:\n  {grant.verification_url}")
        if not _safe_open(opener, grant.verification_url):
            writer("Could not open a browser automatically. Open the URL above manually.")
        writer("Waiting for approval…")
        result = save_session(_poll_for_key(grant, timeout_s=timeout_s))
    if replaced and load_persisted_profile_keys().get(cloud.PROFILE_KEY) != replaced:
        _revoke_key(replaced)
    return result


@dataclass(frozen=True)
class SignOutResult:
    """What a sign-out did: whether a key was saved here, and whether the server ended it."""

    cleared: bool
    revoked: bool


# Said when the server couldn't be told: the key is gone here, but it isn't dead.
UNREVOKED_KEY_NOTE = (
    "The account service couldn't be reached, so this computer's access was not ended there. "
    "Remove this device on your account page: {url}"
)


def logout(cfg: AppConfig) -> bool:
    """Sign out (see ``sign_out``); True if a stored key was cleared."""
    return sign_out(cfg).cleared


def sign_out(cfg: AppConfig) -> SignOutResult:
    """Revoke the gateway key server-side and forget it locally.

    The server revocation is what actually ends access: any client still
    holding the key in memory (including the current chat session) gets a
    401 on its next request. Best-effort — offline logout still clears the
    local key, and the orphaned server key can be revoked from the website
    later, which the caller says when ``revoked`` is False.
    """
    stored = load_persisted_profile_keys().get(cloud.PROFILE_KEY)

    revoked = _revoke_key(stored) if stored else False
    return SignOutResult(cleared=clear_persisted_profile_key(cloud.PROFILE_KEY), revoked=revoked)


def _revoke_key(key: str) -> bool:
    """End a key's access on the server, best-effort; whether the server did."""
    try:
        request = urllib.request.Request(
            f"{cloud.gateway_base_url()}/logout",
            data=b"{}",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT_S).close()
    except Exception:  # noqa: BLE001 - revocation is best-effort
        return False
    return True


def login_status(cfg: AppConfig) -> LoginStatus:
    """Report whether an Alysis Code Pro session is connected."""
    stored = load_persisted_profile_keys().get(cloud.PROFILE_KEY)
    active = str((cfg.extra_fields or {}).get("active_profile") or "").strip()
    profile = get_profile(cfg, cloud.PROFILE_KEY)
    base_url = profile.base_url if profile is not None else cloud.gateway_base_url()
    preview = None
    if stored:
        preview = stored[:8] + "…" if len(stored) > 8 else stored
    return LoginStatus(
        logged_in=bool(stored),
        profile_name=cloud.PROFILE_KEY,
        base_url=base_url,
        active=active == cloud.PROFILE_KEY,
        key_preview=preview,
    )


class _AccountNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        # Never forward the saved device credential to a redirect target.
        return None


def _account_text(value: object) -> str | None:
    return value.strip()[:200] if isinstance(value, str) and value.strip() else None


_AVATAR_PATH = re.compile(r"[0-9a-f-]{36}/[0-9a-f-]{36}\.(?:webp|png|jpg)")


def _account_avatar(value: object) -> str | None:
    """A photo link into this deployment's avatars bucket; anything else is dropped."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    prefix = cloud.avatar_url_prefix()
    if not value.startswith(prefix) or not _AVATAR_PATH.fullmatch(value[len(prefix) :]):
        return None
    return value


def _account_number(value: object) -> int | float | None:
    """A finite JSON-safe number; bound integers before any float conversion."""
    if type(value) not in (int, float):
        return None
    if not -(2**53 - 1) <= value <= 2**53 - 1:
        return None
    return value if math.isfinite(value) else None


def _account_int(value: object, *, allow_none: bool = False) -> int | None | bool:
    """A finite whole number within JSON-safe range; False means invalid."""
    if value is None and allow_none:
        return None
    number = _account_number(value)
    if number is None or number != int(number):
        return False
    return int(number)  # type: ignore[arg-type]


def _account_paid(value: object) -> dict[str, Any] | None:
    """Validate the optional paid-plan section.

    An invalid section is dropped rather than failing the whole account status,
    so older and newer servers never make `whoami` lose the balance line.
    """
    if not isinstance(value, dict):
        return None
    plan = _account_text(value.get("plan"))
    name = _account_text(value.get("plan_name"))
    if plan is None or name is None:
        return None
    from .model_reasoning import hosted_model_capabilities
    from .profile_presets import model_display_name

    # The server names the plan, including a plan that is no longer sold: its subscribers keep it.
    result: dict[str, Any] = {"plan": plan, "plan_name": name}
    cloud_credits = value.get("cloud")
    if (
        isinstance(cloud_credits, dict)
        and type(cloud_credits.get("included_credits")) is int
        and 0 <= cloud_credits["included_credits"] <= 2**53 - 1
        and cloud_credits.get("separate_balance") is True
        and cloud_credits.get("charging_status") in ("pending", "active")
        and cloud_credits.get("max_bots") is None
    ):
        result["cloud"] = {
            "included_credits": cloud_credits["included_credits"],
            "separate_balance": True,
            "charging_status": cloud_credits["charging_status"],
            "max_bots": None,
        }
        # How often the credits come back, when the account says so (7: with the usage week).
        period = cloud_credits.get("period_days")
        if type(period) is int and 1 <= period <= 366:
            result["cloud"]["period_days"] = period
    base = _account_int(value.get("base_monthly_credits_microusd"), allow_none=True)
    unit = _account_int(value.get("ledger_microusd_per_base_credit"), allow_none=True)
    monthly = _account_int(value.get("monthly_credits_microusd"))
    if (
        value.get("credit_unit_version") == "paid-base-display-v1"
        and type(base) is int
        and base > 0
        and type(unit) is int
        and unit > 0
        and type(monthly) is int
        and base <= monthly
        and monthly * 10000 == base * unit
    ):
        result.update(
            credit_unit_version="paid-base-display-v1",
            base_monthly_credits_microusd=base,
            ledger_microusd_per_base_credit=unit,
        )
    maximum = _account_int(value.get("max_usage_value_microusd"), allow_none=True)
    if maximum is not False and maximum is not None and maximum >= 0:
        result["max_usage_value_microusd"] = maximum
    # Plans without a shared ceiling report the largest enabled route grant.
    output = _account_int(value.get("max_output_tokens"))
    if type(output) is not int or output <= 0:
        return None
    result["max_output_tokens"] = output
    for field in ("monthly_credits_microusd", "cap_5h_microusd", "burn_5h_microusd"):
        number = _account_int(value.get(field))
        if number is False or number is None or number < 0:
            return None
        result[field] = number
    # Current servers explicitly null both obsolete daily fields. A partial or
    # malformed window still invalidates only paid details, never the balance.
    for cap_field, burn_field in (
        ("cap_7d_microusd", "burn_7d_microusd"),
        ("cap_day_microusd", "burn_day_microusd"),
    ):
        if value.get(cap_field) is None and value.get(burn_field) is None:
            continue
        for field in (cap_field, burn_field):
            number = _account_int(value.get(field))
            if number is False or number is None or number < 0:
                return None
            result[field] = number
    if value.get("credit_period_days") is not None:
        days = _account_int(value["credit_period_days"])
        if type(days) is not int or days <= 0:
            return None
        result["credit_period_days"] = days
    for field in (
        "premium_month_limit_microusd",
        "premium_month_used_microusd",
        "premium_day_limit_microusd",
        "premium_day_used_microusd",
    ):
        number = _account_int(value.get(field), allow_none=True)
        if number is False or (number is not None and number < 0):
            return None
        result[field] = number
    for field in ("credits_reset_at", "period_start", "upgrade_to"):
        result[field] = _account_text(value.get(field))
    models = value.get("models")
    if not isinstance(models, list) or len(models) > 50:
        return None
    result["models"] = []
    seen: set[str] = set()
    for row in models:
        if not isinstance(row, dict) or not _account_text(row.get("model")):
            return None
        model_id = _account_text(row["model"])
        if model_id in seen:
            return None
        seen.add(model_id)
        rates = row.get("microusd_per_million")
        if not isinstance(rates, dict):
            return None
        parsed: dict[str, int] = {}
        for key in ("input", "cached_input", "cache_write", "output"):
            number = _account_int(rates.get(key))
            if number is False or number is None or number < 0:
                return None
            parsed[key] = number
        cap = _account_int(row.get("max_input_tokens"), allow_none=True)
        if cap is False or (cap is not None and cap < 0):
            return None
        route_output = _account_int(row.get("max_output_tokens"), allow_none=True)
        if route_output is False or (route_output is not None and route_output <= 0):
            return None
        result["models"].append(
            {
                "model": _account_text(row["model"]),
                "label": _account_text(row.get("label")) or model_display_name(str(row["model"])),
                "price_tier": _account_text(row.get("price_tier")),
                "max_input_tokens": cap,
                "microusd_per_million": parsed,
                **hosted_model_capabilities(
                    str(row["model"]),
                    plan_max_output_tokens=result["max_output_tokens"],
                    route_max_output_tokens=route_output,
                ),
            }
        )
        # Older servers omit conversion metadata. Preserve that distinction:
        # rates must never silently claim a 1x conversion for a premium model.
        multiplier = _account_number(row.get("credit_conversion_multiplier", row.get("multiplier")))
        if type(row.get("available")) is bool:
            result["models"][-1]["available"] = row["available"]
            result["models"][-1]["availability_reason"] = _account_text(
                row.get("availability_reason")
            )
        if multiplier is not None and multiplier > 0:
            result["models"][-1]["credit_conversion_multiplier"] = multiplier
        value_multiplier = _account_number(row.get("value_multiplier"))
        allowance = _account_int(row.get("usage_allowance_microusd"), allow_none=True)
        if (
            row.get("shared_allowance") is True
            and value_multiplier is not None
            and value_multiplier > 0
            and allowance is not False
            and allowance is not None
            and allowance >= 0
        ):
            result["models"][-1].update(
                value_multiplier=value_multiplier,
                usage_allowance_microusd=allowance,
                shared_allowance=True,
            )
    return result


def _account_week(value: object) -> dict[str, Any] | None:
    """The account's usage week: one budget, what is used of it, and when it ends.

    Servers that limit usage by the week alone send it; a malformed one is left
    out, so the rest of the account still shows.
    """
    if not isinstance(value, dict):
        return None
    budget = _account_int(value.get("budget_microusd"))
    used = _account_int(value.get("used_microusd"))
    resets_at = _account_text(value.get("resets_at"))
    if type(budget) is not int or budget <= 0 or type(used) is not int or used < 0:
        return None
    if _parse_iso(resets_at) is None:
        return None
    return {"budget_microusd": budget, "used_microusd": used, "resets_at": resets_at}


def _account_billing(value: object) -> dict[str, Any] | None:
    """Validate the website's numerical contract without inventing missing balances."""
    if not isinstance(value, dict):
        return None
    result: dict[str, Any] = {}
    for field in ("status", "tier"):
        result[field] = _account_text(value.get(field))
        if result[field] is None:
            return None
    for field in (
        "balance_microusd",
        "month_burn_microusd",
        "cycle_burn_microusd",
        "burn_5h_microusd",
        "burn_7d_microusd",
    ):
        number = _account_number(value.get(field))
        if number is None or number != int(number):
            return None
        if field != "balance_microusd" and number < 0:
            return None
        result[field] = int(number)
    for field in ("cap_5h_microusd", "cap_7d_microusd", "free_allowance_microusd"):
        if field not in value:
            return None
        number = value.get(field)
        if number is not None and (
            _account_number(number) is None
            or number < 0
            or number > 2**53 - 1
            or number != int(number)
        ):
            return None
        result[field] = number
    for field in ("unlimited_credits", "free_granted_period", "cancel_at_period_end"):
        if not isinstance(value.get(field), bool):
            return None
        result[field] = value[field]
    if result["free_allowance_microusd"] is None and not result["unlimited_credits"]:
        return None
    for field in ("free_next_refill_at", "current_period_end"):
        result[field] = _account_text(value.get(field))
    # Paid plans (server 2026-10-21+): keys appear only when the server sends them,
    # so the Free contract stays byte-for-byte what older clients and tests expect.
    if "credits_reset_at" in value:
        result["credits_reset_at"] = _account_text(value.get("credits_reset_at"))
    # Weekly usage budget (server 2026-12+): the plan's only usage limit when sent.
    week = _account_week(value.get("weekly"))
    if week is not None:
        result["weekly"] = week
    paid = _account_paid(value.get("paid"))
    if paid is not None:
        if "cap_7d_microusd" not in paid and type(result["cap_7d_microusd"]) is int:
            paid["cap_7d_microusd"] = result["cap_7d_microusd"]
            paid["burn_7d_microusd"] = result["burn_7d_microusd"]
        result["paid"] = paid
    promotions = value.get("model_promotions")
    if not isinstance(promotions, list) or len(promotions) > 100:
        return None
    result["model_promotions"] = []
    for row in promotions:
        if not isinstance(row, dict):
            return None
        multiplier = _account_number(row.get("multiplier"))
        if (
            not _account_text(row.get("model"))
            or not _account_text(row.get("label"))
            or multiplier is None
            or multiplier < 1
            or multiplier > 2**53 - 1
        ):
            return None
        result["model_promotions"].append(
            {
                "model": _account_text(row["model"]),
                "label": _account_text(row["label"]),
                "multiplier": multiplier,
            }
        )
    return result


# Keys the account service answered with "not valid" when they were last read, by digest.
_refused_keys: set[str] = set()


def sign_in_refused(key: str | None = None) -> bool:
    """Whether the account service refused the sign-in when ``fetch_trial_status`` last asked.
    ``key``: the saved account key by default.

    Offline or a server error is never a refusal. The saved key stays: only the person signs out.
    """
    key = key or load_persisted_profile_keys().get(cloud.PROFILE_KEY)
    return bool(key) and hashlib.sha256(key.encode("utf-8")).hexdigest() in _refused_keys


SIGN_IN_REFUSED_NOTE = "Your Alysis Code sign-in is no longer accepted. Sign in again."


def fetch_trial_status(cfg: AppConfig, *, key: str | None = None) -> TrialStatus | None:
    """Read live billing for the saved Alysis account, regardless of active provider.

    The historical name remains for CLI callers. Offline, revoked, undeployed and
    malformed responses return None; the stored sign-in itself is left untouched.
    ``key``: the account key to read it for; the saved account key by default.
    """
    key = key or load_persisted_profile_keys().get(cloud.PROFILE_KEY)
    if not key:
        return None
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    _refused_keys.discard(digest)
    try:
        request = urllib.request.Request(
            cloud.account_status_url(),
            method="GET",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        )
        with account_opener(request.full_url, _AccountNoRedirect()).open(
            request, timeout=8
        ) as response:
            raw = response.read(65_537)
        if len(raw) > 65_536:
            return None
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("schema_version") != 1:
            return None
        billing = _account_billing(payload.get("billing"))
        if billing is None:
            return None
        return TrialStatus(
            plan=billing["tier"],
            email=_account_text(payload.get("email")),
            trial_ends_at=None,
            tokens_total=None,
            tokens_used=None,
            tokens_remaining=None,
            display_name=_account_text(payload.get("display_name")),
            billing=billing,
            avatar_url=_account_avatar(payload.get("avatar_url")),
        )
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code == 401:
                _refused_keys.add(digest)
        return None
    except (
        cloud.AlysisCloudConfigError,
        urllib.error.URLError,
        HTTPException,
        TimeoutError,
        OSError,
        ValueError,
        UnicodeDecodeError,
    ):
        return None


PROFILE_NAME_MAX = 60
PROFILE_PHOTO_MAX = 262_144
_PROFILE_ERRORS = {
    400: ("invalid", "The name or photo can't be used. Check it and try again."),
    401: (
        "invalid_key",
        "Your Alysis Code sign-in has expired. Sign in again to save your profile.",
    ),
    # An account server without this endpoint yet: the caller keeps the change locally.
    404: ("unsupported", "Saving your profile to your account isn't available yet."),
    429: ("rate_limited", "Too many changes in a short time. Wait a minute and try again."),
}


def _profile_photo_type(photo: bytes) -> str | None:
    if len(photo) > 12 and photo[:4] == b"RIFF" and photo[8:12] == b"WEBP":
        return "image/webp"
    if len(photo) > 8 and photo[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(photo) > 3 and photo[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    return None


def update_account_profile(
    *,
    display_name: str | None = None,
    photo: bytes | None = None,
    remove_photo: bool = False,
    timeout_s: float = 20,
) -> AccountProfile:
    """Save the name and/or photo of the signed-in Alysis account.

    The saved device key authenticates the change, so it only ever applies to the
    account this computer is signed in to. ``photo`` is a small WebP, PNG or JPEG;
    ``remove_photo`` removes the current one. Raises AccountProfileError otherwise.
    """
    body: dict[str, Any] = {}
    if display_name is not None:
        name = display_name.strip()
        if (
            not name
            or len(name) > PROFILE_NAME_MAX
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
        ):
            raise AccountProfileError(
                "invalid", f"Use a name of 1 to {PROFILE_NAME_MAX} characters."
            )
        body["display_name"] = name
    if photo is not None and remove_photo:
        raise AccountProfileError("invalid", "Choose a new photo or remove the photo, not both.")
    if photo is not None:
        if not photo or len(photo) > PROFILE_PHOTO_MAX or _profile_photo_type(photo) is None:
            raise AccountProfileError(
                "invalid", "Use a WebP, PNG or JPEG picture of at most 256 KB."
            )
        body["photo"] = base64.b64encode(photo).decode("ascii")
    elif remove_photo:
        body["photo"] = None
    if not body:
        raise AccountProfileError(
            "invalid", "Nothing to change: give a name, a photo or remove the photo."
        )
    key = load_persisted_profile_keys().get(cloud.PROFILE_KEY)
    if not key:
        raise AccountProfileError("signed_out", "No Alysis Code account is connected.")
    try:
        request = urllib.request.Request(
            cloud.account_profile_url(),
            method="POST",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.build_opener(_AccountNoRedirect()).open(
            request, timeout=timeout_s
        ) as response:
            raw = response.read(16_385)
    except urllib.error.HTTPError as exc:
        reason, message = _PROFILE_ERRORS.get(
            exc.code, ("unavailable", "Your profile couldn't be saved right now. Try again later.")
        )
        raise AccountProfileError(reason, message) from None
    except cloud.AlysisCloudConfigError as exc:
        raise AccountProfileError("unavailable", str(exc)) from None
    except (urllib.error.URLError, HTTPException, TimeoutError, OSError):
        raise AccountProfileError(
            "offline",
            "Couldn't reach your Alysis Code account. Check your connection and try again.",
        ) from None
    try:
        payload = json.loads(raw) if len(raw) <= 16_384 else None
    except (ValueError, UnicodeDecodeError):
        payload = None
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise AccountProfileError(
            "unavailable", "Your profile couldn't be saved right now. Try again later."
        )
    return AccountProfile(
        display_name=_account_text(payload.get("display_name")),
        avatar_url=_account_avatar(payload.get("avatar_url")),
    )


# One kind today (AL, 2026-11-16): the weekly reset refills the weekly limit by starting a new week.
LIMIT_RESET_KINDS = ("weekly",)
_LIMIT_RESET_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_LIMIT_RESET_RESPONSE_MAX = 65_536


@dataclass(frozen=True)
class LimitReset:
    """A usage-limit reset the account was given: ``kind`` is "weekly"."""

    id: str
    kind: str
    label: str | None
    expires_at: str


@dataclass(frozen=True)
class LimitResetUse:
    """A reset that was just used, and the resets still left."""

    kind: str
    used_at: str
    resets: tuple[LimitReset, ...]


class LimitResetError(RuntimeError):
    """A reset that could not be listed or used; ``reason`` is a stable code for callers."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# The server's own refusals (error codes from functions/limit-reset); any other 404 means the
# account server has no reset endpoint yet.
_LIMIT_RESET_REFUSALS = {
    "reset_unavailable": ("unavailable", "This reset isn't available for your account."),
    "reset_already_used": ("already_used", "This reset was already used."),
    "reset_expired": ("expired", "This reset has expired."),
}
_LIMIT_RESET_ERRORS = {
    400: ("invalid", "This reset can't be used."),
    401: ("invalid_key", "Your Alysis Code sign-in has expired. Sign in again to use your resets."),
    404: ("unsupported", "Limit resets aren't available from your account yet."),
    429: ("rate_limited", "Too many tries in a short time. Wait a minute and try again."),
}


def _limit_reset(value: object) -> LimitReset | None:
    if not isinstance(value, dict):
        return None
    reset_id, kind, expires = value.get("id"), value.get("kind"), value.get("expires_at")
    label = value.get("label")
    if (
        not isinstance(reset_id, str)
        or not _LIMIT_RESET_ID.fullmatch(reset_id)
        or kind not in LIMIT_RESET_KINDS
        or not isinstance(expires, str)
        or len(expires) > 64
        or (label is not None and not isinstance(label, str))
    ):
        return None
    try:
        datetime.fromisoformat(expires)
    except ValueError:
        return None
    return LimitReset(id=reset_id, kind=kind, label=_account_text(label), expires_at=expires)


def _limit_resets(value: object) -> tuple[LimitReset, ...] | None:
    if not isinstance(value, list) or len(value) > 100:
        return None
    # A kind this engine doesn't know yet is left out rather than misnamed; anything else
    # malformed makes the whole answer unreadable.
    known = [
        item
        for item in value
        if not (isinstance(item, dict) and isinstance(item.get("kind"), str))
        or item["kind"] in LIMIT_RESET_KINDS
    ]
    resets = tuple(_limit_reset(item) for item in known)
    return None if any(reset is None for reset in resets) else resets  # type: ignore[return-value]


def _limit_reset_call(body: dict[str, Any] | None, timeout_s: float) -> dict[str, Any]:
    key = load_persisted_profile_keys().get(cloud.PROFILE_KEY)
    if not key:
        raise LimitResetError("signed_out", "No Alysis Code account is connected.")
    unavailable = "Your resets couldn't be read right now. Try again later."
    try:
        request = urllib.request.Request(
            cloud.limit_reset_url(),
            method="POST" if body is not None else "GET",
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
                **({"Content-Type": "application/json"} if body is not None else {}),
            },
        )
        with urllib.request.build_opener(_AccountNoRedirect()).open(
            request, timeout=timeout_s
        ) as response:
            raw = response.read(_LIMIT_RESET_RESPONSE_MAX + 1)
    except urllib.error.HTTPError as exc:
        try:
            code = json.loads(exc.read(4096)).get("error")
        except (ValueError, UnicodeDecodeError, AttributeError, OSError):
            code = None
        refusal = _LIMIT_RESET_REFUSALS.get(code) if isinstance(code, str) else None
        reason, message = refusal or _LIMIT_RESET_ERRORS.get(exc.code, ("unavailable", unavailable))
        raise LimitResetError(reason, message) from None
    except cloud.AlysisCloudConfigError as exc:
        raise LimitResetError("unavailable", str(exc)) from None
    except (urllib.error.URLError, HTTPException, TimeoutError, OSError):
        raise LimitResetError(
            "offline",
            "Couldn't reach your Alysis Code account. Check your connection and try again.",
        ) from None
    try:
        payload = json.loads(raw) if len(raw) <= _LIMIT_RESET_RESPONSE_MAX else None
    except (ValueError, UnicodeDecodeError):
        payload = None
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise LimitResetError("unavailable", unavailable)
    return payload


def list_limit_resets(*, timeout_s: float = 15) -> tuple[LimitReset, ...]:
    """The usage-limit resets the signed-in account can use now, soonest expiry first."""
    resets = _limit_resets(_limit_reset_call(None, timeout_s).get("resets"))
    if resets is None:
        raise LimitResetError(
            "unavailable", "Your resets couldn't be read right now. Try again later."
        )
    return resets


def use_limit_reset(reset_id: str, *, timeout_s: float = 20) -> LimitResetUse:
    """Use one reset now: the weekly limit goes back to full and a new week starts. It cannot be undone.

    The plan and its price do not change.
    """
    chosen = reset_id.strip().lower() if isinstance(reset_id, str) else ""
    if not _LIMIT_RESET_ID.fullmatch(chosen):
        raise LimitResetError("invalid", "This reset can't be used.")
    payload = _limit_reset_call({"reset_id": chosen}, timeout_s)
    kind, used_at = payload.get("kind"), payload.get("used_at")
    resets = _limit_resets(payload.get("resets"))
    if kind not in LIMIT_RESET_KINDS or not isinstance(used_at, str) or resets is None:
        raise LimitResetError(
            "unavailable", "The reset may not have been used. Check your usage before trying again."
        )
    return LimitResetUse(kind=kind, used_at=used_at, resets=resets)


PROJECT_AVATAR_NAME_MAX = 80
PROJECT_AVATAR_ABOUT_MAX = 500
PROJECT_AVATAR_RESPONSE_MAX = 65_536
# Which owl the accessory is designed for: a desktop project's Alysis owl, or an owl in Owls in
# the colour the person picked (the account server shows the model that owl's own drawing).
PROJECT_AVATAR_OWLS = ("project", "color")
_OWL_LAYER_SIZE = 32
_OWL_ROW = re.compile(r"[.kdgw1-4]{32}")
_OWL_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_PROJECT_AVATAR_ERRORS = {
    400: ("invalid", "This project name can't be used for an owl."),
    401: (
        "invalid_key",
        "Your Alysis Code sign-in has expired. Sign in again to get project owls.",
    ),
    # An account server without this endpoint yet: the app keeps the plain Alysis owl.
    404: ("unsupported", "Project owls aren't available from your account yet."),
    422: ("refused", "An owl couldn't be designed for this project name."),
    429: ("rate_limited", "Too many project owls in a short time. Try again later."),
}


class ProjectAvatarError(RuntimeError):
    """A project owl that was not designed; ``reason`` is a stable code for callers."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _project_avatar_text(value: str, limit: int) -> str:
    text = " ".join(unicodedata.normalize("NFC", value).split())
    if len(text) > limit or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ProjectAvatarError("invalid", f"Use at most {limit} characters on one line.")
    return text


def _owl_item(value: object) -> dict[str, list[str]] | None:
    """The accessory layer the desktop app draws over the Alysis owl, or None if it isn't one."""
    if not isinstance(value, dict) or set(value) != {"colors", "pixels"}:
        return None
    colors, pixels = value["colors"], value["pixels"]
    if (
        not isinstance(colors, list)
        or not 1 <= len(colors) <= 4
        or not all(isinstance(c, str) and _OWL_COLOR.fullmatch(c) for c in colors)
        or not isinstance(pixels, list)
        or len(pixels) != _OWL_LAYER_SIZE
        or not all(isinstance(row, str) and _OWL_ROW.fullmatch(row) for row in pixels)
    ):
        return None
    painted = "".join(pixels).replace(".", "")
    if not 6 <= len(painted) <= 320 or any(c.isdigit() and int(c) > len(colors) for c in painted):
        return None
    return {"colors": [c.lower() for c in colors], "pixels": list(pixels)}


def generate_project_avatar(
    *, name: str, about: str = "", owl: str = "project", timeout_s: float = 170
) -> dict[str, list[str]]:
    """Design the owl of a desktop project, or of an owl in Owls, from its name.

    One request to the account server, authenticated with the saved device key. Every project
    shows the Alysis owl itself; the server designs the one pixel accessory it gets (a 32 x 32
    layer of pixel letters and its colours) and keeps nothing. ``owl="color"`` designs it for an
    owl in Owls, in the colour the person picked. Raises ProjectAvatarError otherwise.
    """
    if owl not in PROJECT_AVATAR_OWLS:
        raise ProjectAvatarError("invalid", f"Choose one of: {', '.join(PROJECT_AVATAR_OWLS)}.")
    project_name = _project_avatar_text(name, PROJECT_AVATAR_NAME_MAX)
    if not project_name:
        raise ProjectAvatarError("invalid", "Give the project a name first.")
    body: dict[str, Any] = {"name": project_name}
    if owl != "project":
        # Only when it differs, so the request for a project stays the one every server accepts.
        body["owl"] = owl
    about_text = _project_avatar_text(about, PROJECT_AVATAR_ABOUT_MAX)
    if about_text:
        body["about"] = about_text
    key = load_persisted_profile_keys().get(cloud.PROFILE_KEY)
    if not key:
        raise ProjectAvatarError("signed_out", "No Alysis Code account is connected.")
    unavailable = ProjectAvatarError(
        "unavailable", "The project owl couldn't be designed right now. Try again later."
    )
    try:
        request = urllib.request.Request(
            cloud.project_avatar_url(),
            method="POST",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.build_opener(_AccountNoRedirect()).open(
            request, timeout=timeout_s
        ) as response:
            raw = response.read(PROJECT_AVATAR_RESPONSE_MAX + 1)
    except urllib.error.HTTPError as exc:
        reason, message = _PROJECT_AVATAR_ERRORS.get(
            exc.code, (unavailable.reason, str(unavailable))
        )
        raise ProjectAvatarError(reason, message) from None
    except cloud.AlysisCloudConfigError as exc:
        raise ProjectAvatarError("unavailable", str(exc)) from None
    except (urllib.error.URLError, HTTPException, TimeoutError, OSError):
        raise ProjectAvatarError(
            "offline", "Couldn't reach your Alysis Code account. Check your connection."
        ) from None
    try:
        payload = json.loads(raw) if len(raw) <= PROJECT_AVATAR_RESPONSE_MAX else None
    except (ValueError, UnicodeDecodeError):
        payload = None
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise unavailable
    item = _owl_item(payload.get("item"))
    if item is None:
        raise unavailable
    return item


def list_trial_models(cfg: AppConfig) -> list[str]:
    """List the model ids the gateway currently serves, via ``/v1/models``.

    The gateway exposes its allowlist as an OpenAI-shaped
    ``{"data": [{"id": …}]}``. Surfacing it lets `/config` show the live model
    list instead of pinning static ids. Best-effort: returns ``[]`` on any
    failure (offline, non-200, malformed) so callers fall back to the static
    preset models. The stored gateway key is sent when present (the gateway may
    require it) and never required for the call to be attempted.
    """
    try:
        url = cloud.models_url()
    except cloud.AlysisCloudConfigError:
        return []
    headers = {}
    access_key = load_persisted_profile_keys().get(cloud.PROFILE_KEY)
    if access_key:
        headers["Authorization"] = f"Bearer {access_key}"
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=_MODELS_TIMEOUT_S) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (
        urllib.error.URLError,
        HTTPException,
        TimeoutError,
        OSError,
        ValueError,
        UnicodeDecodeError,
    ):
        return []
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        return []
    models: list[str] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("id") or "").strip()
        if model_id and model_id not in models:
            models.append(model_id)
    return models


def billing_with_model_availability(
    cfg: AppConfig, billing: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Intersect a new paid account catalog with the authenticated gateway catalog.

    Membership, balances and rates remain unchanged. A failed availability read
    closes model selection until retry rather than advertising an unverified route.
    """
    if not billing or not isinstance(billing.get("paid"), dict):
        return billing
    paid = billing["paid"]
    if paid.get("credit_unit_version") != "paid-base-display-v1":
        return billing
    from concurrent.futures import ThreadPoolExecutor

    from .account_images import picture_models

    # The models the account makes pictures with are listed for billing, never to think with.
    key = load_persisted_profile_keys().get(cloud.PROFILE_KEY)
    # The app waits for this answer to show the account after sign-in and at launch. The two
    # lookups are independent and each has its own network deadline, so neither waits for the other.
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="alysis-plan")
    try:
        images = pool.submit(picture_models, key) if key else None
        served = gateway_models()
        pictures = images.result() if images is not None else frozenset()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    served = _served_for_plan(key, served, paid["models"], pictures)
    ids = set(served) if served is not None else None
    models = []
    for model in paid["models"]:
        if model["model"] in pictures:
            continue
        current = dict(model)
        if current.get("available") is not False:
            current["available"] = ids is not None and current["model"] in ids
            current["availability_reason"] = (
                None
                if current["available"]
                else (
                    "Model availability could not be checked. Retry shortly."
                    if ids is None
                    else "Hosted access is not available yet."
                )
            )
        models.append(current)
    return {**billing, "paid": {**paid, "models": models}}


def _served_for_plan(
    key: str | None,
    served: list[str] | None,
    plan_models: list[dict[str, Any]],
    pictures: Collection[str],
) -> list[str] | None:
    """``served``, asked for again when it is older than a change of the plan."""
    if not served:
        return served
    expected = {
        row["model"]
        for row in plan_models
        if row.get("available") is not False and row["model"] not in pictures
    }
    if expected <= set(served):
        return served
    newer = gateway_models(key, expected=expected)
    return served if newer is None else newer


class ModelListRateLimited(Exception):
    """The listing was throttled. Only an explicit gateway code identifies a plan limit.
    ``retry_after``: the seconds the gateway asked to wait, 0 when it didn't say."""

    def __init__(self, *, plan_limit: bool, retry_after: int = 0) -> None:
        super().__init__("Model listing rate limited")
        self.plan_limit = plan_limit
        self.retry_after = retry_after


class ModelListSignInRefused(Exception):
    """The account no longer accepts the sign-in the models were asked for with."""


def _plan_limit(error: urllib.error.HTTPError) -> bool:
    try:
        raw = error.read(4097)
        if len(raw) > 4096:
            return False
        body = json.loads(raw)
    except (OSError, ValueError, RecursionError, HTTPException):
        return False
    detail = body.get("error") if isinstance(body, dict) else None
    return isinstance(detail, dict) and detail.get("code") == "plan_limit_reached"


def gateway_models(
    key: str | None = None, *, report_refusals: bool = False, expected: Collection[str] = ()
) -> list[str] | None:
    """The model ids the account gateway serves ``key``, in its order, from its authenticated
    listing; None when they couldn't be read. Owl discovery opts into typed refusals on 401 and 429.
    ``key``: the saved account key by default. One answer serves everyone who asks within a few
    minutes; ``expected`` are models that must have been asked about (account_model_list.py)."""
    from .account_model_list import shared_model_list

    key = key or load_persisted_profile_keys().get(cloud.PROFILE_KEY)
    if not key:
        return None
    return shared_model_list(
        (cloud.gateway_base_url(), key),
        lambda: _read_gateway_models(key, report_refusals),
        expected=expected,
    )


def _read_gateway_models(key: str, report_refusals: bool) -> list[str] | None:
    try:
        request = urllib.request.Request(
            cloud.models_url(),
            method="GET",
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        )
        with account_opener(request.full_url, _AccountNoRedirect()).open(
            request, timeout=_MODELS_TIMEOUT_S
        ) as response:
            raw = response.read(65_537)
        if len(raw) > 65_536:
            return None
        body = json.loads(raw)
    except urllib.error.HTTPError as error:
        # A rejected credential grants no routes. A service failure is inconclusive.
        with error:
            if report_refusals and error.code == 401:
                raise ModelListSignInRefused from None
            if report_refusals and error.code == 429:
                asked = error.headers.get("Retry-After") or ""
                wait, _ = retry_timing(429, {}, headers={"retry-after": asked})
                raise ModelListRateLimited(
                    plan_limit=_plan_limit(error), retry_after=wait
                ) from None
            return [] if error.code in {401, 403} else None
    except (
        cloud.AlysisCloudConfigError,
        urllib.error.URLError,
        HTTPException,
        TimeoutError,
        OSError,
        ValueError,
        UnicodeDecodeError,
    ):
        return None
    rows = body.get("data") if isinstance(body, dict) else None
    if (
        not isinstance(rows, list)
        or len(rows) > 100
        or not all(isinstance(row, dict) and _account_text(row.get("id")) for row in rows)
    ):
        return None
    return list(dict.fromkeys(str(row["id"]).strip() for row in rows))


def _owl_gateway_models(key: str) -> list[str] | None:
    """The gateway's listing for ``key``, asked again while it says to come back in a moment.

    Every chat's engine lists the models before its first answer. When a group or a few owls
    start together the gateway turns some away for a second, which says nothing about the
    models. The extra wait differs, so that they don't all come back at the same moment."""
    until = time.monotonic() + _MODELS_BUSY_S
    while True:
        try:
            return gateway_models(key, report_refusals=True)
        except ModelListRateLimited as limit:
            wait = limit.retry_after * random.uniform(1.0, 2.0)
            if limit.plan_limit or not wait or time.monotonic() + wait > until:
                raise
        time.sleep(wait)


def account_model_catalog(key: str) -> list[dict[str, Any]] | None:
    """The models the account behind ``key`` can think with through the gateway, in its
    catalog's order: each ``model``, its ``label`` and ``unavailable``: None when the account can
    use it now, "pending" when its plan lists it but it isn't open to this account yet, and
    "unchecked" when that couldn't be checked just now.

    A paid plan's catalog names the models, each open when the gateway serves it to this key
    (the rule of billing_with_model_availability). Without one (Free, or the plan couldn't be
    read) the gateway's own listing for this key is the catalog. None when neither was read.
    """
    rows = account_model_rows(key, allow_gateway_only=True)
    if rows is None:
        return None
    return [{name: value for name, value in row.items() if name != "plan"} for row in rows]


def account_model_rows(
    key: str, *, allow_gateway_only: bool = False
) -> list[dict[str, Any]] | None:
    """Read model access and plan capabilities together. An Owl needs both to pick a route."""
    from concurrent.futures import ThreadPoolExecutor

    from .account_images import picture_models
    from .profile_presets import model_display_name

    # A refused listing is conclusive on its own. Don't let unrelated reads turn it into
    # a discovery timeout. Each of the two independent lookups has its own network deadline.
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="alysis-plan")
    try:
        billing = pool.submit(fetch_trial_status, AppConfig(), key=key)
        images = pool.submit(picture_models, key)
        served = gateway_models(key) if allow_gateway_only else _owl_gateway_models(key)
        if not allow_gateway_only and served == []:
            return []
        status, pictures = billing.result(), images.result()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if not allow_gateway_only and status is None:
        if sign_in_refused(key):
            raise ModelListSignInRefused
        return None
    paid = (status.billing or {}).get("paid") if status is not None else None
    if isinstance(paid, dict) and isinstance(paid.get("models"), list):
        # Older plan catalogs predate the gateway check: their models are open unless they say.
        checked = paid.get("credit_unit_version") == "paid-base-display-v1"
        if checked:
            served = _served_for_plan(key, served, paid["models"], pictures)
        # The plan also lists the models its pictures are made with; nobody thinks with those.
        rows = []
        for row in paid["models"]:
            if row["model"] in pictures:
                continue
            if row.get("available") is False:
                unavailable = "pending"
            elif not checked:
                unavailable = None
            elif served is None:
                unavailable = "unchecked"
            else:
                unavailable = None if row["model"] in served else "pending"
            rows.append(
                {
                    "model": row["model"],
                    "label": row.get("label") or model_display_name(row["model"]),
                    "unavailable": unavailable,
                    "plan": {
                        **row,
                        "plan_id": paid.get("plan"),
                        "plan_max_output_tokens": paid.get("max_output_tokens"),
                    },
                }
            )
        return rows
    if served is None:
        return None
    return [
        {"model": model, "label": model_display_name(model), "unavailable": None, "plan": None}
        for model in served
        if model not in pictures
    ]


def _week_reset_text(week: dict[str, Any]) -> str:
    """When the usage week ends, in the person's own time zone."""
    ends = _parse_iso(week["resets_at"])
    return ends.astimezone().strftime("%Y-%m-%d %H:%M") if ends is not None else ""


def _week_used_percent(week: dict[str, Any]) -> int:
    """Whole percent of the weekly budget used; never 0 once something is used, never 100 before the limit."""
    used, budget = week["used_microusd"], week["budget_microusd"]
    if used >= budget:
        return 100
    return min(99, max(1, used * 100 // budget)) if used > 0 else 0


def format_week_usage(week: dict[str, Any]) -> str:
    """One line for the weekly usage budget: how much is used and when it resets."""
    percent = _week_used_percent(week)
    reset = _week_reset_text(week)
    if percent >= 100:
        return f"weekly usage limit reached · resets {reset}"
    return f"{percent}% of this week's usage used · resets {reset}"


def _cloud_credits_line(cloud: dict[str, Any]) -> str:
    """One `whoami` line for the plan's Cloud credits, as the account states them."""
    amount = f"{cloud['included_credits']:,}"
    if cloud.get("charging_status") != "active":
        return f"{amount} cloud credits included in a separate balance. Cloud charging and bot limits are pending."
    period = cloud.get("period_days")
    every = " each week" if period == 7 else f" every {period} days" if period else ""
    return f"{amount} Cloud credits{every} for Cloud owls. Cloud time past them counts against your plan's usage."


def _weekly_plan_details(paid: dict[str, Any], *, detailed: bool) -> list[str]:
    """`whoami` lines for a plan limited by one weekly usage budget (stated on the status line)."""
    from .model_reasoning import hosted_model_capabilities
    from .profile_presets import model_display_name

    models = sorted(paid["models"], key=lambda row: row.get("available") is False)
    available = sum(row.get("available") is not False for row in models)
    lines = [
        f"{len(models)} models · {available} available",
        "Every model draws on the same weekly usage, at its listed price.",
    ]
    if paid.get("cloud", {}).get("included_credits"):
        lines.append(_cloud_credits_line(paid["cloud"]))
    lines.append("")
    names = [row.get("label") or model_display_name(row["model"]) for row in models]
    width = max([5, *(len(name) for name in names)])
    lines.append(f"  {'Model':<{width}}  Status")
    for row, name in zip(models, names, strict=True):
        state = "Unavailable" if row.get("available") is False else "Available"
        lines.append(f"  {name:<{width}}  {state}")
        if detailed:
            rates = row["microusd_per_million"]
            lines.append(f"    ID: {row['model']}")
            lines.append(
                "    USD per 1M tokens (input / cached / output): "
                f"{rates['input'] / 1_000_000:g} / {rates['cached_input'] / 1_000_000:g}"
                f" / {rates['output'] / 1_000_000:g}"
            )
            capabilities = hosted_model_capabilities(
                row["model"],
                plan_max_output_tokens=paid.get("max_output_tokens"),
                route_max_output_tokens=row.get("max_output_tokens"),
            )
            if capabilities.get("context_window_tokens"):
                lines.append(f"    Context: {capabilities['context_window_tokens']:,} tokens")
            if capabilities.get("max_output_tokens"):
                lines.append(f"    Max output: {capabilities['max_output_tokens']:,} tokens")
            choices = ", ".join(item["label"] for item in capabilities["reasoning_efforts"])
            lines.append(f"    Effort: Auto{', ' + choices if choices else ' (provider default)'}")
            default = capabilities["default_reasoning_effort"]
            if default:
                label = next(
                    item["label"]
                    for item in capabilities["reasoning_efforts"]
                    if item["id"] == default
                )
                lines.append(f"    Default: {label}")
            if row.get("max_input_tokens"):
                lines.append(f"    Up to {row['max_input_tokens']:,} input tokens")
            if row.get("available") is False and row.get("availability_reason"):
                lines.append(f"    {row['availability_reason']}")
    if not detailed:
        lines.append(
            "Run `alysis whoami --details` for model IDs, token prices and reasoning options."
        )
    if paid.get("upgrade_to"):
        lines.append("Need more? Run `alysis upgrade` to review available plans.")
    return lines


def format_paid_plan_details(status: TrialStatus, *, detailed: bool = False) -> list[str]:
    """Extra `whoami` lines for a paid plan: windows, Premium use and model rates."""
    from .model_reasoning import hosted_model_capabilities

    billing = status.billing or {}
    paid = billing.get("paid")
    if not paid:
        return []

    credit_unit = paid.get("ledger_microusd_per_base_credit", 10_000)

    def credits(microusd: int | None) -> str:
        value = (microusd or 0) / credit_unit
        return f"{value:,.1f}".removesuffix(".0") if credit_unit != 10_000 else f"{value:,.0f}"

    def usage_credits(microusd: int) -> str:
        return f"{microusd / 10_000:,.0f}"

    if billing.get("weekly"):
        # One weekly budget is the plan's whole usage limit: no 5-hour window, no
        # credit cycle and no per-model allowance to list.
        return _weekly_plan_details(paid, detailed=detailed)
    window_line = f"Last 5 hours: {credits(paid['burn_5h_microusd'])} of {credits(paid['cap_5h_microusd'])} credits"
    if "cap_7d_microusd" in paid:
        window_line += f" · last 7 days: {credits(paid['burn_7d_microusd'])} of {credits(paid['cap_7d_microusd'])}"
    elif "cap_day_microusd" in paid:
        window_line += f" · last 24 hours: {credits(paid['burn_day_microusd'])} of {credits(paid['cap_day_microusd'])}"
    lines = [window_line]
    if paid.get("credit_period_days"):
        from .profile_presets import model_display_name

        models = sorted(paid["models"], key=lambda row: row.get("available") is False)
        available = sum(row.get("available") is not False for row in models)
        lines.extend(
            [
                f"{credits(paid['monthly_credits_microusd'])} shared credits every {paid['credit_period_days']} days",
                f"{len(models)} models · {available} available",
                "Switching models uses the same credit balance.",
                "Usage values share one allowance. They are not separate model balances.",
                "",
            ]
        )
        if paid.get("cloud", {}).get("included_credits"):
            lines.insert(-1, _cloud_credits_line(paid["cloud"]))
        names = [row.get("label") or model_display_name(row["model"]) for row in models]
        width = max([5, *(len(name) for name in names)])
        lines.append(f"  {'Model':<{width}}  {'Usage credits':>15}  Status")
        for row, name in zip(models, names, strict=True):
            allowance = row.get("usage_allowance_microusd")
            value = f"up to {usage_credits(allowance)}" if allowance is not None else "—"
            state = "Unavailable" if row.get("available") is False else "Available"
            lines.append(f"  {name:<{width}}  {value:>15}  {state}")
            if detailed:
                rates = row["microusd_per_million"]
                lines.append(f"    ID: {row['model']}")
                lines.append(
                    f"    Credits per 1M tokens (input / cached / output): "
                    f"{rates['input'] / credit_unit:g} / {rates['cached_input'] / credit_unit:g} / {rates['output'] / credit_unit:g}"
                )
                capabilities = hosted_model_capabilities(
                    row["model"],
                    plan_max_output_tokens=paid.get("max_output_tokens"),
                    route_max_output_tokens=row.get("max_output_tokens"),
                )
                if capabilities.get("context_window_tokens"):
                    lines.append(f"    Context: {capabilities['context_window_tokens']:,} tokens")
                if capabilities.get("max_output_tokens"):
                    lines.append(f"    Max output: {capabilities['max_output_tokens']:,} tokens")
                choices = ", ".join(item["label"] for item in capabilities["reasoning_efforts"])
                lines.append(
                    f"    Effort: Auto{', ' + choices if choices else ' (provider default)'}"
                )
                default = capabilities["default_reasoning_effort"]
                if default:
                    label = next(
                        item["label"]
                        for item in capabilities["reasoning_efforts"]
                        if item["id"] == default
                    )
                    lines.append(f"    Default: {label}")
                if row.get("max_input_tokens"):
                    lines.append(f"    Up to {row['max_input_tokens']:,} input tokens")
                if row.get("available") is False and row.get("availability_reason"):
                    lines.append(f"    {row['availability_reason']}")
        if not detailed:
            lines.append(
                "Run `alysis whoami --details` for model IDs, token rates and reasoning options."
            )
        if paid.get("upgrade_to"):
            lines.append("Need more? Run `alysis upgrade` to review available plans.")
        return lines
    if paid.get("premium_month_limit_microusd"):
        lines.append(
            f"Premium models this month: {credits(paid.get('premium_month_used_microusd'))}"
            f" of {credits(paid['premium_month_limit_microusd'])} credits"
            + (
                f" · last 24 hours: {credits(paid.get('premium_day_used_microusd'))}"
                f" of {credits(paid['premium_day_limit_microusd'])}"
                if paid.get("premium_day_limit_microusd")
                else ""
            )
        )
    lines.extend(
        [
            f"{credits(paid['monthly_credits_microusd'])} monthly shared credits"
            f" · {len(paid['models'])} included models",
            "Switching models uses the same credit balance.",
        ]
    )
    if (
        paid.get("max_usage_value_microusd", 0) / 10_000
        > paid["monthly_credits_microusd"] / credit_unit
    ):
        lines.append(
            f"Up to {usage_credits(paid['max_usage_value_microusd'])} usage credits, depending on the model."
        )
    lines.append("Rates, credits per 1M tokens (input / cached / output):")
    for row in paid["models"]:
        rates = row["microusd_per_million"]
        lines.append(
            f"  {row['model']}: {rates['input'] / credit_unit:g} / {rates['cached_input'] / credit_unit:g}"
            f" / {rates['output'] / credit_unit:g}"
            + (
                f" · up to {row['max_input_tokens']:,} input tokens"
                if row.get("max_input_tokens")
                else ""
            )
        )
        capabilities = hosted_model_capabilities(
            row["model"],
            plan_max_output_tokens=paid.get("max_output_tokens"),
            route_max_output_tokens=row.get("max_output_tokens"),
        )
        efforts = capabilities["reasoning_efforts"]
        choices = ", ".join(item["label"] for item in efforts)
        lines.append(f"    Effort: Auto{', ' + choices if choices else ' (provider default)'}")
        default = capabilities["default_reasoning_effort"]
        metadata = []
        if capabilities.get("context_window_tokens"):
            metadata.append(f"Context: {capabilities['context_window_tokens']:,} tokens")
        if capabilities.get("max_output_tokens"):
            metadata.append(f"Max output: {capabilities['max_output_tokens']:,} tokens")
        if row.get("available") is False:
            metadata.append(
                "Unavailable"
                + (f": {row['availability_reason']}" if row.get("availability_reason") else "")
            )
        if default:
            label = next(item["label"] for item in efforts if item["id"] == default)
            metadata.append(f"Default: {label}")
        multiplier = row.get("credit_conversion_multiplier")
        if multiplier is not None:
            metadata.append(f"Credit rate: {multiplier:.3g}×")
        if row.get("shared_allowance") is True:
            metadata.append(
                f"Model value: {row['value_multiplier']:.3g}×"
                f" · up to {usage_credits(row['usage_allowance_microusd'])} usage credits"
            )
        if metadata:
            lines.append("    " + " · ".join(metadata))
    if paid.get("upgrade_to"):
        lines.append("Need more? Run `alysis upgrade` to review available plans.")
    return lines


def format_trial_status_line(status: TrialStatus) -> str | None:
    """A one-line account summary for `whoami`, or None if there's nothing to show."""
    if status.billing is not None:
        billing = status.billing
        paid = billing.get("paid")
        week = billing.get("weekly")
        if week is not None and not billing["unlimited_credits"]:
            # The weekly budget is the account's limit on every plan, Free included.
            name = paid["plan_name"] if paid is not None else (status.plan or "Account")
            return f"{name}: {format_week_usage(week)}"
        if paid is not None and not billing["unlimited_credits"]:
            unit = paid.get("ledger_microusd_per_base_credit", 10_000)
            line = f"{paid['plan_name']}: {max(0, billing['balance_microusd']) / unit:,.1f} credits left"
            reset = _format_date(paid.get("credits_reset_at"))
            return line + (f" · resets {reset}" if reset else "")
        if billing["unlimited_credits"]:
            return f"{status.plan or 'Account'}: unlimited credits"
        balance = billing["balance_microusd"]
        if billing["tier"] == "free" and not billing["free_granted_period"]:
            balance = billing["free_allowance_microusd"]
        return f"{status.plan or 'Account'}: {max(0, balance) / 10_000:,.1f} credits left"
    parts: list[str] = []
    days = _days_left(status.trial_ends_at)
    if days is not None:
        parts.append("expired" if days <= 0 else f"{days} day{'s' if days != 1 else ''} left")
    ends = _format_date(status.trial_ends_at)
    if ends:
        parts.append(f"ends {ends}")
    tokens = _format_token_usage(status.tokens_used, status.tokens_total)
    if tokens:
        parts.append(tokens)
    if not parts:
        return None
    label = (status.plan or "Account").capitalize()
    return f"{label}: " + " · ".join(parts)


# ---------------------------------------------------------------------------
# Browser sign-in internals (loopback redirect + PKCE)
# ---------------------------------------------------------------------------
_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_ONE_TIME_CODE = re.compile(r"[0-9a-f]{64}")
# The backend keeps a session ten minutes; the browser gets that long to finish.
_BROWSER_SESSION_S = 600.0
# How long the browser tab waits on the loopback page while the CLI redeems the code.
_REDEEM_WAIT_S = 20.0


def _browser_sign_in_possible() -> bool:
    """Whether a browser on this computer can reach 127.0.0.1 here.

    Not over SSH (the browser is on another computer), not inside WSL (its browser runs on
    Windows, which need not reach WSL's loopback), and on Linux only in a desktop session.
    """
    if any(os.environ.get(name) for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")):
        return False
    if is_wsl():
        return False
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        return False
    return True


def _s256(verifier: str) -> str:
    """BASE64URL(SHA256(verifier)) without padding (RFC 7636 section 4.2)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


class _LoopbackCallback:
    """The one page on 127.0.0.1 the website sends the browser to: ``/callback?code=…&state=…``.

    It takes the code of the first request whose state matches, keeps the tab waiting while the
    CLI redeems the code, then sends the tab to the website's /connect/done page with the
    outcome. Anything else gets a 404; a request with another state (an old tab) is sent to
    the outcome page as not finished, and the CLI keeps waiting.
    """

    def __init__(self, *, state: str, done_url: str) -> None:
        self._state = state
        self._done_url = done_url
        self._received = threading.Event()
        self._finished = threading.Event()
        self._responded = threading.Event()
        self._lock = threading.Lock()
        self.code: str | None = None
        self.ok = False
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:  # noqa: A002 - silence stderr
                return

            def _send(self, status: int, location: str | None = None) -> None:
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                if parts.path != "/callback":
                    self._send(404)
                    return
                query = parse_qs(parts.query)
                code = (query.get("code") or [""])[0]
                state = (query.get("state") or [""])[0]
                if not (
                    _ONE_TIME_CODE.fullmatch(code)
                    and hmac.compare_digest(state.encode(), outer._state.encode())
                ):
                    self._send(302, outer._outcome_url(False))
                    return
                with outer._lock:
                    if outer.code is None:
                        outer.code = code
                # A reload or a second visit waits for the same outcome: until the code is
                # redeemed, there is none to show.
                outer._received.set()
                outer._finished.wait(_REDEEM_WAIT_S)
                try:
                    self._send(302, outer._outcome_url(outer.ok))
                finally:
                    outer._responded.set()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def _outcome_url(self, ok: bool) -> str:
        return self._done_url if ok else f"{self._done_url}?{urlencode({'status': 'failed'})}"

    def wait(self, timeout: float) -> str | None:
        return self.code if self._received.wait(max(timeout, 0.0)) else None

    def finish(self, ok: bool) -> None:
        self.ok = ok
        self._finished.set()

    def close(self) -> None:
        self._finished.set()
        # Let the waiting tab get its outcome page before the CLI exits.
        if self.code is not None:
            self._responded.wait(2.0)
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


def _browser_sign_in(
    *,
    opener: Callable[[str], bool],
    writer: Callable[[str], None],
    timeout_s: float,
    save_session: Callable[[str], LoginResult],
) -> LoginResult | None:
    """Sign in through /connect and report success only after saving the session.

    Returns None when this computer or the backend cannot offer it (no loopback port, an
    older backend without the desktop-sign-in function), so the caller uses the code page.
    Failures the person needs to hear about raise AlysisLoginError.
    """
    client_name, installation_id = _client_identity()
    verifier = secrets.token_urlsafe(48)  # 64 unreserved characters (RFC 7636 section 4.1)
    state = secrets.token_urlsafe(24)
    try:
        callback = _LoopbackCallback(
            state=state, done_url=f"{cloud.account_site_url()}/connect/done"
        )
    except OSError:
        return None
    try:
        try:
            started = _post_json(
                cloud.desktop_sign_in_url(),
                {
                    "action": "start",
                    "code_challenge": _s256(verifier),
                    "redirect_port": callback.port,
                    "state": state,
                    "client_name": client_name,
                    "installation_id": installation_id,
                },
            )
        except AlysisLoginError:
            return None
        session_id = str(started.get("session_id") or "")
        if not _SESSION_ID.fullmatch(session_id):
            return None
        # The page is always on the site this client trusts, whatever the response says.
        url = f"{cloud.account_site_url()}/connect?{urlencode({'session': session_id})}"

        writer(f"Continue in your browser:\n  {url}")
        if not _safe_open(opener, url):
            writer(
                "Could not open a browser automatically. Open the link above in a browser on this computer."
            )
        writer("Waiting for you to continue in the browser…")

        wait_s = max(1.0, min(timeout_s, _BROWSER_SESSION_S))
        code = callback.wait(wait_s)
        if code is None:
            raise AlysisLoginError(
                f"Timed out after {int(wait_s)}s waiting for the browser. Run `alysis login` again."
            )
        body = _post_json(
            cloud.desktop_sign_in_url(),
            {"action": "token", "code": code, "code_verifier": verifier},
        )
        status = str(body.get("status") or "").strip().lower()
        key = str(body.get("key") or "").strip() if status == "approved" else ""
        if status == "approved" and not key:
            raise AlysisLoginError("Login service did not return a key.")
        if not key:
            raise AlysisLoginError("This sign-in expired. Run `alysis login` again.")
        # close() releases the browser with a failure if exchange or storage raises.
        result = save_session(key)
        callback.finish(True)
        return result
    finally:
        callback.close()


# ---------------------------------------------------------------------------
# Device flow internals
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _DeviceGrant:
    device_code: str
    user_code: str
    verification_url: str
    interval_s: float
    expires_in_s: float


def _function_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    public_key = cloud.public_client_key()
    if public_key:
        headers["apikey"] = public_key
        headers["Authorization"] = f"Bearer {public_key}"
    return headers


def _post_json(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=_function_headers(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT_S) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        retryable = exc.code >= 500 or exc.code in {408, 425, 429}
        error = _LoginServiceUnavailable if retryable else AlysisLoginError
        raise error(_http_error_message(exc)) from exc
    except urllib.error.URLError as exc:
        raise _LoginServiceUnavailable(
            f"Could not reach the Alysis Code login service: {exc.reason}"
        ) from exc
    except HTTPException as exc:  # An answer cut short, or from something that isn't the service.
        raise _LoginServiceUnavailable(
            "The connection to the Alysis Code login service was interrupted."
        ) from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise AlysisLoginError("Login service returned an invalid response.") from exc
    except (TimeoutError, OSError) as exc:
        raise _LoginServiceUnavailable(f"Login request failed: {exc}") from exc
    if not isinstance(body, dict):
        raise AlysisLoginError("Login service returned an invalid response.")
    return body


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    try:
        detail = json.loads(exc.read().decode("utf-8"))
        message = detail.get("error")
        if isinstance(message, dict):
            message = message.get("message")
        if message:
            return str(message)
    except Exception:  # noqa: BLE001 - best-effort error extraction
        pass
    return f"Login request failed (HTTP {exc.code})."


def _approval_url(server_url: str, *, user_code: str) -> str:
    """Build the /activate URL to open, pinning the host to the configured site.

    The device endpoint returns its own ``verification_url`` /
    ``verification_url_complete``. Opening that verbatim lets the *server*
    decide which website the CLI sends the user to — which is how a deployment
    still carrying the retired product host kept
    launching the retired site long after the client had been rebranded, and
    which would equally let a compromised or misconfigured backend point
    sign-in anywhere. Only the path and query are taken from the response; the
    origin always comes from ``alysis_cloud.account_site_url()`` (env-overridable
    via ALYSIS_ACCOUNT_SITE_URL or ALYSIS_SITE_URL for staging/local stubs), so
    the host the user lands on is the one this client trusts.
    """
    base = cloud.account_site_url()
    path = "/activate"
    query = f"code={user_code}" if user_code else ""

    if server_url:
        try:
            parts = urlsplit(server_url)
        except ValueError:
            parts = None
        if parts is not None:
            if parts.path:
                path = parts.path if parts.path.startswith("/") else f"/{parts.path}"
            if parts.query:
                query = parts.query

    return f"{base}{path}?{query}" if query else f"{base}{path}"


def _client_identity() -> tuple[str, str]:
    """The name the account's Devices page shows, and this installation's persistent ID."""
    client_name = f"alysis-cli @ {platform.node() or 'unknown-host'}"[:80]
    try:
        installation_id = get_installation_id()
    except (OSError, ValueError) as exc:
        raise AlysisLoginError(
            "Could not read or save the CLI installation identity. Check your Alysis data directory."
        ) from exc
    return client_name, installation_id


def _request_device_code() -> _DeviceGrant:
    client_name, installation_id = _client_identity()
    body = _post_json(
        cloud.device_code_url(),
        {"client_name": client_name, "installation_id": installation_id},
    )

    device_code = str(body.get("device_code") or "").strip()
    user_code = str(body.get("user_code") or "").strip()
    if not device_code or not user_code:
        raise AlysisLoginError("Login service did not return a device code.")

    verification_url = _approval_url(
        str(body.get("verification_url_complete") or body.get("verification_url") or "").strip(),
        user_code=user_code,
    )

    try:
        interval_s = max(float(body.get("interval", _DEFAULT_POLL_INTERVAL_S)), 0.0)
    except (TypeError, ValueError):
        interval_s = _DEFAULT_POLL_INTERVAL_S
    try:
        expires_in_s = max(float(body.get("expires_in", _DEFAULT_TIMEOUT_S)), 1.0)
    except (TypeError, ValueError):
        expires_in_s = _DEFAULT_TIMEOUT_S

    return _DeviceGrant(
        device_code=device_code,
        user_code=user_code,
        verification_url=verification_url,
        interval_s=interval_s,
        expires_in_s=expires_in_s,
    )


def _poll_for_key(grant: _DeviceGrant, *, timeout_s: float) -> str:
    deadline = time.monotonic() + max(1.0, min(timeout_s, grant.expires_in_s))
    unavailable: _LoginServiceUnavailable | None = None
    while True:
        # The person may be approving right now: one lost answer must not end the sign-in
        # (RFC 8628 section 3.5). Waiting goes on for as long as the code lives.
        try:
            body = _post_json(cloud.device_token_url(), {"device_code": grant.device_code})
            unavailable = None
        except _LoginServiceUnavailable as exc:
            body, unavailable = {}, exc
        status = str(body.get("status") or "").strip().lower()

        if status == "approved":
            key = str(body.get("key") or "").strip()
            if not key:
                raise AlysisLoginError("Login service did not return a key.")
            return key
        if status == "denied":
            raise AlysisLoginError("Login was rejected on the website.")
        if status in {"expired", "not_found", "already_claimed"}:
            raise AlysisLoginError("This login code expired. Run `alysis login` again.")
        # status == "pending" (or anything unknown): keep waiting.

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if unavailable is not None:
                raise unavailable
            raise AlysisLoginError(
                f"Timed out after {int(timeout_s)}s waiting for approval. Run `alysis login` again."
            )
        time.sleep(min(grant.interval_s, max(remaining, 0.0)) if grant.interval_s else 0.0)


# ---------------------------------------------------------------------------
# Profile + formatting internals
# ---------------------------------------------------------------------------


def _int_or_none(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _days_left(ends_at: str | None) -> int | None:
    ends = _parse_iso(ends_at)
    if ends is None:
        return None
    seconds = (ends - datetime.now(UTC)).total_seconds()
    return 0 if seconds <= 0 else math.ceil(seconds / 86400)


def _format_date(value: str | None) -> str | None:
    dt = _parse_iso(value)
    return dt.date().isoformat() if dt is not None else None


def _format_token_usage(used: int | None, total: int | None) -> str | None:
    if used is None and total is None:
        return None
    if total:
        return f"{used or 0:,} / {total:,} tokens used"
    return f"{used or 0:,} tokens used"


def _activate_alysis_profile(
    cfg: AppConfig,
    *,
    email: str | None,
    starting_model: str | None = None,
    model_chosen: bool = True,
) -> LoginResult:
    """Create + activate the `alysis` profile, keeping any model the user chose.

    Fresh logins default to GPT-6 Luna (``gpt-6-luna``, free credits) so
    connect → login → chat works with zero extra steps, or to ``starting_model``
    where the account can't use Luna (``_starting_model``). Re-logins preserve
    whatever model the user selected since, so logging in again never undoes
    supported choices. Retired Free DeepSeek ids are remapped to
    `glm-5.3-flash` via the preset's model_aliases, including on re-login.

    ``cfg`` is the caller's copy, read before the sign-in: it follows along, but only the
    account is written to the saved config, as in ``_connect_alysis_profile``.
    """
    with config_transaction() as saved:
        profile = _alysis_profile(saved, starting_model, model_chosen)
        for config in (saved, cfg):
            add_profile(config, profile)
            _make_active(config, profile)

    return LoginResult(
        email=email,
        profile_name=profile.name,
        base_url=profile.base_url,
        model=profile.default_model,
    )


def prepare_cloud_plan_profile() -> None:
    """Register the supported plan for a managed Cloud host before it saves its own key.

    This is not sign-in: there is no key input, network access or active-model change.
    A restored host can already have a plan or another primary model; leave both intact.
    """
    if get_profile(load_config(), cloud.PROFILE_KEY) is not None:
        return
    with config_transaction() as saved:
        if get_profile(saved, cloud.PROFILE_KEY) is None:
            add_profile(saved, _alysis_profile(saved))


def _connect_alysis_profile(*, starting_model: str | None = None) -> LoginResult:
    """Save the account's profile beside the others, leaving the chosen source as it is.

    A browser sign-in can stay open for minutes while a setting changes elsewhere, so the saved
    config is read again and changed in one locked step, never written from the copy the sign-in
    started with.
    """
    with config_transaction() as saved:
        profile = _alysis_profile(saved, starting_model)
        add_profile(saved, profile)
        if not ai_source_chosen(saved):
            _make_active(saved, profile)
        active = str((saved.extra_fields or {}).get("active_profile") or "").strip()
    return LoginResult(
        email=None,
        profile_name=profile.name,
        base_url=profile.base_url,
        model=profile.default_model,
        active=active == profile.name,
    )


def ai_source_chosen(cfg: AppConfig) -> bool:
    """Whether the person already chose what the agent thinks with, working right now or not.

    Nothing is chosen only in a config nobody has set up: the one profile every config starts
    with, on its stock address, with no model, no key of its own and no outside agent. A chosen
    source whose key is missing today (an environment variable another shell sets, a sign-in
    that ran out) is still the person's choice.
    """
    if cfg.execution.backend != "native" or cfg.execution.runtime:
        return True
    profiles = list_profiles(cfg)
    active = str((cfg.extra_fields or {}).get("active_profile") or "").strip()
    stock = [profile for profile in profiles if profile.name == STOCK_PROFILE_NAME]
    if active != STOCK_PROFILE_NAME or not stock:
        return any(profile.name == active for profile in profiles)
    others = [p for p in profiles if p.name not in {STOCK_PROFILE_NAME, cloud.PROFILE_KEY}]
    profile = stock[0]
    return bool(
        others
        or profile.base_url.rstrip("/") != DEFAULT_OPENAI_BASE_URL.rstrip("/")
        or profile.default_model
        or str(getattr(cfg, "model", "") or "").strip()
        or resolve_profile_api_key(cfg, profile.name).key
    )


def _make_active(cfg: AppConfig, profile: ProfileSpec) -> None:
    set_active_profile(cfg, profile.name)
    # Hosted account access uses the native agent loop. Keep configured
    # delegated runtimes available, but stop routing this session through one.
    cfg.execution.backend = "native"
    cfg.execution.runtime = None


def _chosen_account_model(cfg: AppConfig, model_chosen: bool = True) -> str:
    """The model already saved on the account's profile here, or "" before its first sign-in and
    where setup saved the usual first model unasked (``model_chosen`` False)."""
    existing = get_profile(cfg, cloud.PROFILE_KEY)
    model = str(getattr(existing, "default_model", "") or "").strip() if existing else ""
    return "" if model == _FRESH_LOGIN_DEFAULT_MODEL and not model_chosen else model


def _starting_model(key: str) -> str:
    """The model a first sign-in starts with: GPT-6 Luna, unless the account can't use it there.

    A provider decides in which countries its models may be used, and the account's service leaves
    out of the account's list the models it can't offer where the request comes from (Luna in
    China, for one). Then it is the first model the plan lists that the account can use. Luna
    whenever that isn't known for sure: every request is still checked, and the answer says what
    to do.
    """
    try:
        rows = account_model_catalog(key)
    except Exception:  # noqa: BLE001 - a sign-in never fails over the model it starts with
        return _FRESH_LOGIN_DEFAULT_MODEL
    if not rows or any(row["unavailable"] == "unchecked" for row in rows):
        return _FRESH_LOGIN_DEFAULT_MODEL
    usable = [row["model"] for row in rows if row["unavailable"] is None]
    if not usable or _FRESH_LOGIN_DEFAULT_MODEL in usable:
        return _FRESH_LOGIN_DEFAULT_MODEL
    return usable[0]


def _alysis_profile(
    cfg: AppConfig, starting_model: str | None = None, model_chosen: bool = True
) -> ProfileSpec:
    """The account's profile as a sign-in saves it, with the model the person chose on it.

    ``starting_model``: the model a first sign-in starts with, where it isn't Luna."""
    preset = get_preset(cloud.PROFILE_KEY)
    if preset is not None:
        profile = make_profile_from_preset(preset, name=cloud.PROFILE_KEY)
    else:  # pragma: no cover - preset is always present
        profile = ProfileSpec(name=cloud.PROFILE_KEY, protocol="openai_compat")

    existing = get_profile(cfg, cloud.PROFILE_KEY)
    existing_model = _chosen_account_model(cfg, model_chosen)
    chosen_model = existing_model or starting_model or _FRESH_LOGIN_DEFAULT_MODEL
    if preset is not None:
        chosen_model = canonical_model_alias_for_preset(preset, chosen_model)

    # Always pin to the live gateway URL (env-overridable for tests); keep the
    # user's chosen model.
    return ProfileSpec(
        name=profile.name,
        protocol=profile.protocol,
        base_url=cloud.gateway_base_url(),
        api_key_env=None,
        extra_headers=dict(profile.extra_headers),
        default_model=chosen_model,
        reasoning_effort=(existing.reasoning_effort if existing is not None else None),
        reasoning_trace_adapter=(
            existing.reasoning_trace_adapter
            if existing is not None
            else profile.reasoning_trace_adapter
        ),
        web_search_adapter=profile.web_search_adapter,
        web_search_model=profile.web_search_model,
        notes=profile.notes,
    )


def _open_browser(url: str) -> bool:
    return open_url(url)


def _safe_open(opener: Callable[[str], bool], url: str) -> bool:
    try:
        return bool(opener(url))
    except Exception:  # noqa: BLE001 - browser launch is best-effort
        return False
