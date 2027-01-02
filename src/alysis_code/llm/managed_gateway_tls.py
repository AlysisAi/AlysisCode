"""Use the attested Azure runtime CA only on the managed first-party Cloud routes.

A Cloud server on Azure reaches the internet through the platform's egress proxy, which inspects
TLS with its own root. The privileged launcher attests that root by digest, together with the
address of the Cloud service that made this server: each region has a service of its own. The root
is trusted, in addition to the public roots, only for that one service's exact routes: the model
gateway, the account reads an owl's session makes before it can pick a model (the plan, the
models the gateway serves, what pictures it may make), the picture requests themselves, the
account's connected apps, and the owl computers API that a Cloud server's computer host asks for
its owls' computers. Other clients
that carry Alysis credentials keep the public roots alone. Public web pages, which carry none, use
the platform's own store (``safety.safe_http.public_web_tls``).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import ssl
import stat
import sys
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import certifi

_MANAGED_CA_DIGEST = "ALYSIS_MANAGED_GATEWAY_CA_SHA256"
_MANAGED_CA_FILE = "/etc/ssl/certs/adc-egress-proxy-ca.crt"
# The service a receipt means when it names none: the first region's.
_GATEWAY_HOST = "cloud.alysisai.com"
# The receipt: the root's digest, and the service's host where it is another region's. Azure gives
# each region's service its host; no other host can be attested.
_RECEIPT = re.compile(
    r"(?P<digest>[a-f0-9]{64})"
    r"(?:@(?P<host>cloud-service\.[a-z0-9-]{1,63}\.[a-z0-9]{1,32}\.azurecontainerapps\.io))?"
)
# The gateway's model calls: one route per wire the account's models are served on.
_GATEWAY_PATHS = frozenset(
    "/account/llm/v1/" + route
    for route in ("responses", "responses/input_tokens", "chat/completions", "messages")
)
# The account reads, with the same plan key, that come before any model call: without them a
# Cloud owl can't tell which models its plan offers and no turn starts (account_login.py,
# account_images.py).
_ACCOUNT_PATHS = frozenset(
    {"/account/account-status", "/account/llm/v1/models", "/account/images/v1/capabilities"}
)
# The account's picture requests (tools/image_generation.py): a new picture, and a changed one.
_PICTURE_PATHS = frozenset(
    {"/account/images/v1/images/generations", "/account/images/v1/images/edits"}
)
# The account's connected apps (hub_apps.py): one client per account, or per owl of it, whose
# every request goes under this one path.
_APPS_PATHS = frozenset({"/account/apps"})
# The Cloud service's owl computers API (owl_computer/cloud.py): one client per Cloud server, whose
# every request, its screen's WebSocket included, goes under this one path.
_COMPUTERS_PATHS = frozenset({"/v1/computers"})
_MAX_PEM_BYTES = 16_384


@dataclass(frozen=True)
class ManagedGatewayTrust:
    context: ssl.SSLContext
    digest: str


def _receipt() -> tuple[str, str] | None:
    """The attested root's digest and the host of the one service it is trusted for."""
    receipt = _RECEIPT.fullmatch(os.environ.get(_MANAGED_CA_DIGEST, ""))
    return receipt and (receipt["digest"], receipt["host"] or _GATEWAY_HOST)


def _is_first_party(url: str, paths: frozenset[str]) -> bool:
    receipt = _receipt()
    try:
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and parts.hostname == (receipt[1] if receipt else _GATEWAY_HOST)
            and parts.port in (None, 443)
            and parts.username is None
            and parts.password is None
            and parts.path in paths
        )
    except ValueError:
        return False


def _is_managed_gateway(url: str) -> bool:
    return _is_first_party(url, _GATEWAY_PATHS)


def _read_runtime_ca() -> bytes:
    # The privileged Cloud launcher attests the host view. Inside the box the
    # same protected /etc file is read-only and the host UID may be unmapped.
    fd = os.open(_MANAGED_CA_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o022:
            return b""
        return source.read(_MAX_PEM_BYTES + 1)


def managed_gateway_trust(url: str) -> ManagedGatewayTrust | None:
    if sys.platform != "linux" or not _is_managed_gateway(url):
        return None
    return _attested_trust()


def managed_account_trust(url: str) -> ManagedGatewayTrust | None:
    """The attested root for one of the account reads before a model call; None anywhere else."""
    if sys.platform != "linux" or not _is_first_party(url, _ACCOUNT_PATHS):
        return None
    return _attested_trust()


def _opener(trust: ManagedGatewayTrust | None, handlers: tuple[Any, ...]) -> Any:
    if trust is None:
        return urllib.request.build_opener(*handlers)
    return urllib.request.build_opener(
        *handlers, urllib.request.HTTPSHandler(context=trust.context)
    )


def account_opener(url: str, *handlers: Any) -> urllib.request.OpenerDirector:
    """A urllib opener for ``url`` with ``handlers``: on one of the account routes of a Cloud
    server, it also trusts the attested root; everywhere else it is urllib's own."""
    return _opener(managed_account_trust(url), handlers)


def managed_apps_trust(scope: str) -> ManagedGatewayTrust | None:
    """The attested root for a client of the account's connected apps, given the apps API's own
    address (``alysis_cloud.apps_url()``); None anywhere else."""
    if sys.platform != "linux" or not _is_first_party(scope, _APPS_PATHS):
        return None
    return _attested_trust()


def apps_opener(scope: str, *handlers: Any) -> urllib.request.OpenerDirector:
    """A urllib opener, with ``handlers``, for a client of the connected apps API at ``scope``:
    on a Cloud server it also trusts the attested root; everywhere else it is urllib's own."""
    return _opener(managed_apps_trust(scope), handlers)


def managed_pictures_trust(url: str) -> ManagedGatewayTrust | None:
    """The attested root for one of the account's picture requests; None anywhere else."""
    if sys.platform != "linux" or not _is_first_party(url, _PICTURE_PATHS):
        return None
    return _attested_trust()


def managed_computers_trust(scope: str) -> ManagedGatewayTrust | None:
    """The attested root for a client of the first-party owl computers API, given the API's own
    address (``CloudComputers.scope``); None anywhere else."""
    if sys.platform != "linux" or not _is_first_party(scope, _COMPUTERS_PATHS):
        return None
    return _attested_trust()


def managed_search_verify() -> bool | str:
    # ddgs accepts a PEM path, not an SSLContext. This is the same read-only
    # file checked against the launcher's receipt, never a caller-supplied path.
    return _MANAGED_CA_FILE if sys.platform == "linux" and _attested_trust() is not None else True


def _attested_trust() -> ManagedGatewayTrust | None:
    receipt = _receipt()
    if receipt is None:
        return None
    digest = receipt[0]
    try:
        pem = _read_runtime_ca()
        if (
            not 0 < len(pem) <= _MAX_PEM_BYTES
            or pem.count(b"-----BEGIN CERTIFICATE-----") != 1
            or pem.count(b"-----END CERTIFICATE-----") != 1
            or not hmac.compare_digest(hashlib.sha256(pem).hexdigest(), digest)
        ):
            return None
        context = ssl.create_default_context(cafile=certifi.where())
        context.load_verify_locations(cadata=pem.decode("ascii"))
        return ManagedGatewayTrust(context=context, digest=digest)
    except (OSError, UnicodeError, ValueError):
        # Never accept an unverified peer: use normal trust when platform
        # material is missing or unexpected. Verification remains required.
        return None
