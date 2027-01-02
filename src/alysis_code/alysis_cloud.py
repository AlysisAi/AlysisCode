"""Endpoints and identifiers for the hosted Alysis Code Pro service.

`alysis login` signs in through the browser: on a computer with one, the
website's /connect page hands the sign-in back to 127.0.0.1 (`desktop-sign-in`);
otherwise an RFC 8628-style device flow (`device-code` / `device-token`) has
the user approve a code on the website's /activate page. The CLI receives a gateway key (``slk_…``)
and talks to the Alysis Code LLM gateway — an OpenAI-compatible proxy that meters
the subscription's credits server-side. The CLI never holds upstream provider
keys for Pro; BYOK profiles are configured separately and take precedence.

Values can be overridden via environment variables to point at a different
deployment (e.g. a staging project or local stubs) during testing.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from .branding import env_get

# Product site: docs and the /.well-known client configuration.
#
# Account site: the browser sign-in page (/connect, /connect/done), the
# device-approval page (/activate) and /account.
#
# ---------------------------------------------------------------------------
# Everything user-visible that names a site derives from these two constants —
# help text, proxy error messages, the /connect, /activate and /account links,
# and the tests asserting on them. test_branding.py checks that site overrides
# reach account links in proxy errors.
#
# Sign-in depends on the account site actually serving /connect and /activate
# against the configured hosted API, and on that API accepting the site's
# origin (DEVICE_APPROVAL_ORIGINS for desktop-sign-in and device-approve). The
# two must move together — a client pointed at a host that does not serve the
# pages, or that the API refuses, breaks sign-in with no client-side
# workaround.
#
# ---------------------------------------------------------------------------
PRODUCT_SITE_URL = "https://alysiscode.com"
_DEFAULT_SITE_URL = PRODUCT_SITE_URL
ACCOUNT_SITE_URL = "https://alysisai.com"

# Public device-login and gateway API. This address is not a credential; the
# service authenticates device keys server-side. No project keys are bundled.
DEFAULT_CLOUD_API_URL = "https://vzigujbcjjmpntxhmyvr.supabase.co/functions/v1"

# The profile/preset key used for the hosted Pro provider.
PROFILE_KEY = "alysis"

# Loopback hosts may use http:// (local stubs / tests); every other host must
# be https so device codes and the gateway key never travel in cleartext.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class AlysisCloudConfigError(ValueError):
    """Raised when a configured Alysis Code cloud URL is unsafe (e.g. cleartext http)."""


def _clean(url: str | None) -> str:
    return str(url or "").strip().rstrip("/")


def _checked(url: str) -> str:
    """Clean a URL and reject cleartext http:// for non-loopback hosts.

    Device codes and the long-lived gateway key travel to these endpoints, so a
    downgraded (http://) origin from an env override would leak them. https is
    required unless the host is loopback (local stubs / tests) or
    ALYSIS_ALLOW_INSECURE_URLS is explicitly set.
    """
    cleaned = _clean(url)
    if not cleaned:
        return cleaned
    parts = urlsplit(cleaned)
    if parts.scheme.lower() == "https":
        return cleaned
    host = (parts.hostname or "").lower()
    if host in _LOOPBACK_HOSTS or env_get("ALYSIS_ALLOW_INSECURE_URLS"):
        return cleaned
    raise AlysisCloudConfigError(
        f"Refusing to use insecure Alysis Code URL {cleaned!r}: https is required "
        "(set ALYSIS_ALLOW_INSECURE_URLS=1 only for trusted local testing)."
    )


def cloud_api_url() -> str:
    """Hosted API by default, with explicit overrides for custom deployments."""
    override = _clean(env_get("ALYSIS_CLOUD_API_URL"))
    if override:
        return _checked(override)
    # Preserve existing explicitly configured installations.
    legacy = _clean(env_get("ALYSIS_SUPABASE_URL"))
    if legacy:
        return f"{_checked(legacy)}/functions/v1"
    return _checked(DEFAULT_CLOUD_API_URL)


def public_client_key() -> str:
    """Optional public routing key; never a server/service-role credential."""
    return (env_get("ALYSIS_CLOUD_PUBLIC_KEY") or "").strip()


def _function_url(name: str) -> str:
    base = cloud_api_url()
    if not base:
        raise AlysisCloudConfigError(
            "Alysis hosted services are not configured in this build. "
            "Set ALYSIS_CLOUD_API_URL to your deployment's API base URL. "
            "Other configured providers remain available."
        )
    return f"{base}/{name}"


def _project_url() -> str:
    """The hosted project's base address; its storage sits beside the functions."""
    base = cloud_api_url()
    suffix = "/functions/v1"
    return base[: -len(suffix)] if base.endswith(suffix) else base


def site_url() -> str:
    return _checked(_clean(env_get("ALYSIS_SITE_URL")) or _DEFAULT_SITE_URL)


def site_host() -> str:
    """Bare hostname of the product site, for prose that reads better without a scheme."""
    return urlsplit(site_url()).netloc


def account_site_url() -> str:
    """Where browser sign-in, device approval and the account pages open.

    ALYSIS_ACCOUNT_SITE_URL moves only these pages (for example back to the
    product site); ALYSIS_SITE_URL, the staging override, still moves both.
    """
    return _checked(
        _clean(env_get("ALYSIS_ACCOUNT_SITE_URL"))
        or _clean(env_get("ALYSIS_SITE_URL"))
        or ACCOUNT_SITE_URL
    )


def account_site_host() -> str:
    """Bare hostname of the account site, for prose that reads better without a scheme."""
    return urlsplit(account_site_url()).netloc


def account_url() -> str:
    """Where a Pro user manages their plan and credits.

    Everything user-visible that names the account page goes through here, so
    moving the site is the single constant above and not a search-and-replace
    across help text, error messages, and docs.
    """
    return f"{account_site_url()}/account"


def gateway_base_url() -> str:
    """OpenAI-compatible base URL; the LLM client appends ``/chat/completions``.

    The hosted service holds upstream provider credentials and meters account credits.
    Device login validates the API configuration before sending any requests.
    """
    override = env_get("ALYSIS_GATEWAY_URL")
    if override:
        return _checked(override)
    base = cloud_api_url()
    return f"{base}/llm/v1" if base else ""


def device_code_url() -> str:
    """POST here to start a device login (returns user_code + device_code)."""
    return _function_url("device-code")


def device_token_url() -> str:
    """POST device_code here until the user approves (returns the slk_ key)."""
    return _function_url("device-token")


def desktop_sign_in_url() -> str:
    """POST here for the browser sign-in that hands the key back to 127.0.0.1 (no code to compare)."""
    return _function_url("desktop-sign-in")


def feedback_url() -> str:
    """Private feedback intake, authenticated with the saved Alysis device key."""
    return _function_url("feedback")


def account_status_url() -> str:
    """Read the website billing summary with the saved Alysis device key."""
    return _function_url("account-status")


def account_profile_url() -> str:
    """Change the account's name and photo with the saved Alysis device key."""
    return _function_url("account-profile")


def limit_reset_url() -> str:
    """List or use the account's usage-limit resets with the saved Alysis device key."""
    return _function_url("limit-reset")


def project_avatar_url() -> str:
    """Draw a project's owl icon for the desktop sidebar with the saved Alysis device key."""
    return _function_url("project-avatar")


def avatar_url_prefix() -> str:
    """Where account photos chosen in the app are served from (public, unguessable paths)."""
    return f"{_project_url()}/storage/v1/object/public/avatars/"


def apps_url() -> str:
    """Apps of the brokered catalog (hub plugins), with the saved Alysis device key."""
    return _function_url("apps")


def cloud_bots_url() -> str:
    """Account-scoped Cloud Bots access and service discovery."""
    return _function_url("cloud-bots")


def owl_share_recipients_url() -> str:
    return _function_url("owl-share-recipients")


def activate_url() -> str:
    """The website page where a signed-in user approves a device code."""
    return f"{account_site_url()}/activate"


def images_base_url() -> str:
    """The account's image service, beside the model gateway: OpenAI-shaped
    ``/images/generations`` and ``/images/edits`` under it, and ``/capabilities``, which says
    what the account may use (account_images.py). A gateway at ``.../llm/v1`` has it at
    ``.../images/v1``; otherwise it is the deployment's ``images`` function."""
    gateway = gateway_base_url().rstrip("/")
    if gateway.endswith("/llm/v1"):
        return f"{gateway[: -len('/llm/v1')]}/images/v1"
    return f"{_function_url('images')}/v1"


def live_base_url() -> str:
    """The account's Live voice service for owl calls, beside the model gateway: GPT-Live's
    ``/live/sessions`` and their sideband under it. A gateway at ``.../llm/v1`` has it at
    ``.../live/v1``; otherwise it is the deployment's ``live`` function."""
    gateway = gateway_base_url().rstrip("/")
    if gateway.endswith("/llm/v1"):
        return f"{gateway[: -len('/llm/v1')]}/live/v1"
    return f"{_function_url('live')}/v1"


# Owl mail: each owl's own address and mailbox, a service of the Alysis account.
DEFAULT_OWL_MAIL_URL = "https://mail.owls.alysis.ai/v1"


def owl_mail_url() -> str:
    """The owls' mail service. A Cloud server is told its own (the Cloud service's relay, which signs its requests
    with the account's key); anywhere else it is Alysis's, unless ALYSIS_OWL_MAIL_URL names another."""
    return _checked(_clean(env_get("ALYSIS_OWL_MAIL_URL")) or DEFAULT_OWL_MAIL_URL)


# Owl files: a file an owl made as a link anyone can open, a service of the Alysis account.
DEFAULT_OWL_FILES_URL = "https://files.owls.alysis.ai/v1"


def owl_files_url() -> str:
    """The service that turns an owl's file into a link. Named like the mail service: a Cloud server is told its own,
    and ALYSIS_OWL_FILES_URL names another anywhere else."""
    return _checked(_clean(env_get("ALYSIS_OWL_FILES_URL")) or DEFAULT_OWL_FILES_URL)


def models_url() -> str:
    """The gateway's OpenAI-shaped model listing."""
    base = gateway_base_url()
    if not base:
        raise AlysisCloudConfigError("Alysis hosted gateway is not configured.")
    return f"{base}/models"
