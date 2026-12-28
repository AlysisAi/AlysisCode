"""Whether a request failed because this computer has no network, not because of its address.

A wrong address stays wrong, so it is reported soon. A network that is missing comes back: Wi-Fi
that connects after the computer woke up, a cable, a router that restarts.
"""

from __future__ import annotations

import errno
import socket
import threading
from urllib.parse import urlsplit

from ..alysis_cloud import PRODUCT_SITE_URL
from ..provider_url import is_loopback_endpoint
from ..transport_retry import iter_exception_chain

_NO_NETWORK_ERRNOS = frozenset(
    value
    for value in (
        # The names of all addresses are out of reach; an unknown name is another error.
        getattr(socket, "EAI_AGAIN", None),
        errno.ENETDOWN,
        errno.ENETUNREACH,
        getattr(errno, "WSAENETDOWN", None),
        getattr(errno, "WSAENETUNREACH", None),
    )
    if value is not None
)
# Addresses reserved for documentation: no one has them, and nothing is sent to them here.
_FAR_ADDRESSES = ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1"))

_LOOKUP_SECONDS = 3.0


def network_is_missing(error: BaseException, base_url: str | None) -> bool:
    """Whether the connection that ended in ``error`` had no network to go through."""
    if is_loopback_endpoint(base_url):
        return False
    causes = [item for item in iter_exception_chain(error) if isinstance(item, OSError)]
    if any(isinstance(item, ConnectionRefusedError) for item in causes):
        return False
    if any(item.errno in _NO_NETWORK_ERRNOS for item in causes) or not _has_route():
        return True
    # Some systems call every name unknown while the Wi-Fi has no internet behind it.
    return any(isinstance(item, socket.gaierror) for item in causes) and not _names_resolve()


def _has_route() -> bool:
    """Whether the system knows a way out of this computer, for any kind of address."""
    for family, address in _FAR_ADDRESSES:
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as probe:
                # For a datagram socket this only looks up the route.
                probe.connect((address, 9))
        except OSError:
            continue
        return True
    return False


def _names_resolve() -> bool:
    """Whether a name that exists can be looked up, soon enough to be of use."""
    found = threading.Event()
    done = threading.Event()

    def look_up() -> None:
        try:
            socket.getaddrinfo(urlsplit(PRODUCT_SITE_URL).hostname, 443)
            found.set()
        except OSError:
            pass
        finally:
            done.set()

    # A lookup can't be stopped, and one without an answer lasts longer than anyone should wait.
    threading.Thread(target=look_up, name="name-lookup-check", daemon=True).start()
    done.wait(_LOOKUP_SECONDS)
    return found.is_set()
