from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import ssl
import urllib.request
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import certifi
import httpx

from ..http_env import EnvProxyAsyncClient


class SafeHttpError(Exception):
    """``recoverable=True`` marks failures specific to the requested URL or host
    (a different target can succeed: oversized body, redirect problems, blocked
    or invalid host). The default ``False`` marks environment-level failures
    (network/DNS outage, invalid caller arguments)."""

    def __init__(self, message: str, *, recoverable: bool = False) -> None:
        super().__init__(message)
        self.recoverable = recoverable


_ALLOWED_SCHEMES = {"http", "https"}
# Set by the host that started this process when its HTTP(S) proxy resolves names itself and
# connects only to public addresses: the gate of a network-isolated sandbox.
ADDRESS_CHECKING_PROXY_ENV = "ALYSIS_PROXY_CHECKS_ADDRESSES"
_TRUE_WORDS = frozenset({"1", "true", "yes", "on"})
_REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
_DEFAULT_ACCEPT_ENCODING = "identity"
Resolver = Callable[[str, int], list[str]]
AddressRule = Callable[[ipaddress._BaseAddress], str | None]
_DENIED_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "127.0.0.0/8",
        "::1/128",
        "169.254.0.0/16",
        "fe80::/10",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
        "0.0.0.0/32",
        "::/128",
        "224.0.0.0/4",
        "ff00::/8",
    )
)


# IPv6 addresses that a network translates to the IPv4 address in their last 32 bits (RFC 6052).
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
# What a request may still say when a redirect takes it to another site. Everything else a caller
# sets, a key above all, was meant for the site it named.
_HEADERS_FOR_ANY_SITE = frozenset(
    {"accept", "accept-encoding", "accept-language", "content-type", "user-agent"}
)


@dataclass(frozen=True)
class _SafeTarget:
    request_url: str
    connect_url: str
    host_header: str
    # The address-checking proxy that carries this request and resolves its name, if any.
    proxy: str | None = None
    # The same request at the name's further addresses, for when the first one can't be reached.
    further_connect_urls: tuple[str, ...] = ()


def public_web_tls() -> ssl.SSLContext:
    """Certificate checks for public web pages: the public roots, and the roots this computer's
    operating system trusts, as browsers, curl and git on it do. A network that inspects TLS
    (a company proxy, a cloud platform's egress gate) re-signs every site with a root installed
    in that store, so the public roots alone refuse every page there. ``SSL_CERT_FILE`` and
    ``SSL_CERT_DIR`` still add theirs. Verification of the site's name and chain stays required."""
    key = (os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR"))
    context = _PUBLIC_WEB_TLS.get(key)
    if context is None:
        context = ssl.create_default_context(cafile=certifi.where())
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
        for bundle in _system_ca_bundles():
            try:
                context.load_verify_locations(cafile=bundle)
            except OSError:  # unreadable, or no certificate in it (ssl.SSLError): try the next
                continue
            break
        _PUBLIC_WEB_TLS[key] = context
    return context


_PUBLIC_WEB_TLS: dict[tuple[str | None, str | None], ssl.SSLContext] = {}

# Where operating systems keep their certificate bundle, as Go's crypto/x509 looks for it.
_SYSTEM_CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch, Gentoo
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, RHEL
    "/etc/ssl/ca-bundle.pem",  # openSUSE
    "/etc/pki/tls/cacert.pem",  # OpenELEC
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",  # CentOS, RHEL 7
    "/etc/ssl/cert.pem",  # Alpine, macOS
)


def _system_ca_bundles() -> list[str]:
    """The operating system's certificate bundle files, in the order to try them, when OpenSSL's
    own default file is missing.

    A Python built apart from the operating system (a standalone or relocatable build) carries an
    OpenSSL whose default file isn't where this system keeps its bundle, and the store directory
    beside it may hold a root added as a plain file that OpenSSL's directory lookup can't find.
    Its default certificates then lack the roots this computer trusts. Empty when
    ``SSL_CERT_FILE`` or ``SSL_CERT_DIR`` says what to trust, or OpenSSL already reads a file."""
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return []
    if ssl.get_default_verify_paths().cafile is not None:
        return []
    return [path for path in _SYSTEM_CA_BUNDLES if os.path.isfile(path)]


def address_checking_proxy(url: str) -> str | None:
    """The proxy that carries ``url`` when this process's host declares
    (``ALYSIS_PROXY_CHECKS_ADDRESSES``) that its HTTP(S) proxy resolves names itself and
    connects only to public addresses. That is a network-isolated sandbox's gate: this process
    cannot resolve names there, and the gate is where the address is checked. None when nothing
    is declared, no proxy carries ``url``'s scheme, or NO_PROXY exempts its host; the name is
    then resolved and its addresses checked here."""
    if os.environ.get(ADDRESS_CHECKING_PROXY_ENV, "").strip().casefold() not in _TRUE_WORDS:
        return None
    try:
        split = urlsplit(str(url or "").strip())
        host = split.hostname
    except ValueError:
        return None
    scheme = split.scheme.lower()
    if not host or scheme not in _ALLOWED_SCHEMES:
        return None
    proxies = urllib.request.getproxies_environment()
    if urllib.request.proxy_bypass_environment(host, proxies):
        return None
    proxy = str(proxies.get(scheme) or proxies.get("all") or "").strip()
    try:
        proxy_scheme = urlsplit(proxy).scheme.lower()
    except ValueError:
        return None
    return proxy if proxy_scheme in _ALLOWED_SCHEMES else None


async def safe_http_request(
    method: str,
    url: str,
    *,
    timeout: float = 30.0,
    max_bytes: int = 10 * 1024 * 1024,
    allow_redirects: bool = True,
    max_redirects: int = 5,
    headers: dict[str, str] | None = None,
    json: Any = None,
    content: bytes | None = None,
    _transport: httpx.AsyncBaseTransport | None = None,
    _resolver: Resolver | None = None,
    truncate: bool = False,
    total_timeout: float | None = None,
    blocked_reason: AddressRule | None = None,
) -> httpx.Response:
    """``truncate`` keeps the first ``max_bytes`` of a longer body instead of failing;
    the response's extensions then hold ``alysis_truncated: True``.

    ``timeout`` bounds each wait for the server, so a server that keeps sending a little never
    reaches it. ``total_timeout`` bounds the whole request, redirects included: past it the
    request fails with ``httpx.ReadTimeout``, or keeps what has arrived under ``truncate``; the
    extensions then also hold ``alysis_timed_out: True``.

    ``blocked_reason`` says why an address must not be reached, or None. It adds a caller's rule to
    the one here, for the first address and for every redirect. A redirect to another site gets the
    request without the caller's own headers, and none that would repeat its content, so a key never
    goes on to a site it wasn't for."""
    deadline = None if total_timeout is None else asyncio.get_running_loop().time() + total_timeout
    if max_bytes < 0:
        raise SafeHttpError("max_bytes must be non-negative.")
    if max_redirects < 0:
        raise SafeHttpError("max_redirects must be non-negative.")

    current_url = str(url or "").strip()
    if not current_url:
        raise SafeHttpError("url must be a non-empty string.")
    current_method = str(method or "").strip().upper() or "GET"
    request_headers = _headers_with_default_accept_encoding(headers)
    redirects_seen = 0
    request_json = json
    request_content = content

    async with AsyncExitStack() as clients:
        # One client per route, opened when a request first takes it: the environment's own
        # route (key None), or a declared address-checking proxy, used explicitly so that a name
        # left to it is never resolved and connected to directly.
        opened: dict[str | None, httpx.AsyncClient] = {}

        async def client_for(proxy: str | None) -> httpx.AsyncClient:
            client = opened.get(proxy)
            if client is None:
                route: dict[str, Any] = (
                    {"proxy": proxy} if proxy is not None else {"transport": _transport}
                )
                if _transport is None:
                    route["verify"] = public_web_tls()
                client = await clients.enter_async_context(
                    EnvProxyAsyncClient(
                        follow_redirects=False, timeout=httpx.Timeout(timeout), **route
                    )
                )
                opened[proxy] = client
            return client

        while True:
            target = _validate_and_resolve_target(
                current_url,
                resolver=_resolver or _resolve_host_addresses,
                use_resolved_connect_url=_transport is None,
                # A caller's own transport decides the route itself, so names stay checked here.
                proxy_may_resolve=_transport is None,
                blocked_reason=blocked_reason,
            )
            connect_urls = [target.connect_url, *target.further_connect_urls]
            connect_until = asyncio.get_running_loop().time() + timeout
            try:
                while True:
                    # The addresses share the time that one connection may take, so a site that is
                    # gone fails as soon with many as with one.
                    connect_timeout = max(
                        0.0, connect_until - asyncio.get_running_loop().time()
                    ) / len(connect_urls)
                    try:
                        response = await _single_request(
                            client=await client_for(target.proxy),
                            method=current_method,
                            target=target,
                            connect_url=connect_urls.pop(0),
                            headers=request_headers,
                            json=request_json,
                            content=request_content,
                            max_bytes=max_bytes,
                            truncate=truncate,
                            deadline=deadline,
                            timeout=httpx.Timeout(timeout, connect=connect_timeout),
                        )
                        break
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        if not connect_urls:
                            raise
            except httpx.DecodingError as exc:
                raise SafeHttpError(
                    "Response decompression failed: the compressed body the server or a proxy "
                    "sent could not be decoded.",
                    recoverable=True,
                ) from exc
            if not allow_redirects or response.status_code not in _REDIRECT_STATUS_CODES:
                return response

            location = str(response.headers.get("location") or "").strip()
            if not location:
                raise SafeHttpError(
                    f"Redirect response {response.status_code} missing Location header.",
                    recoverable=True,
                )
            if redirects_seen >= max_redirects:
                raise SafeHttpError(f"Too many redirects (>{max_redirects}).", recoverable=True)
            redirects_seen += 1
            next_url = urljoin(current_url, location)
            if response.status_code == 303 or (
                response.status_code in {301, 302} and current_method not in {"GET", "HEAD"}
            ):
                current_method = "GET"
                request_json = None
                request_content = None
            if not _keeps_to_site(current_url, next_url):
                if request_json is not None or request_content is not None:
                    raise SafeHttpError(
                        f"'{urlsplit(current_url).hostname}' sends this request on to another "
                        "site. It was not repeated there: what it holds, such as a key, was meant "
                        "for the first site only.",
                        recoverable=True,
                    )
                request_headers = {
                    name: value
                    for name, value in request_headers.items()
                    if name.lower() in _HEADERS_FOR_ANY_SITE
                }
            current_url = next_url


def _keeps_to_site(url: str, next_url: str) -> bool:
    """Whether a redirect stays on its site, or only moves it from http to https."""
    try:
        before, after = httpx.URL(url), httpx.URL(next_url)
    except httpx.InvalidURL:
        return False
    if before.host != after.host:
        return False
    ports = [url.port or {"http": 80, "https": 443}.get(url.scheme) for url in (before, after)]
    return (before.scheme == after.scheme and ports[0] == ports[1]) or (
        (before.scheme, after.scheme) == ("http", "https") and ports == [80, 443]
    )


def _headers_with_default_accept_encoding(headers: dict[str, str] | None) -> dict[str, str]:
    request_headers = dict(headers or {})
    if not any(key.lower() == "accept-encoding" for key in request_headers):
        request_headers["Accept-Encoding"] = _DEFAULT_ACCEPT_ENCODING
    return request_headers


async def _single_request(
    *,
    client: httpx.AsyncClient,
    method: str,
    target: _SafeTarget,
    connect_url: str,
    headers: dict[str, str],
    json: Any,
    content: bytes | None,
    max_bytes: int,
    timeout: httpx.Timeout,
    truncate: bool = False,
    deadline: float | None = None,
) -> httpx.Response:
    outbound_headers = dict(headers)
    outbound_headers["Host"] = target.host_header
    request = httpx.Request(method, target.request_url, headers=outbound_headers)
    body = bytearray()
    response_headers: httpx.Headers | None = None
    status_code = 0
    extensions: dict[str, Any] = {}
    try:
        async with asyncio.timeout_at(deadline):
            async with client.stream(
                method,
                connect_url,
                headers=outbound_headers,
                json=json,
                content=content,
                timeout=timeout,
            ) as response:
                status_code = int(response.status_code)
                response_headers = httpx.Headers(response.headers)
                if "content-encoding" in response_headers:
                    # aiter_bytes hands over the body already decoded, so the response built from it
                    # below holds plain bytes: kept, the header would have them decoded a second time.
                    # A server may compress although it was asked not to (Accept-Encoding: identity).
                    del response_headers["content-encoding"]
                    response_headers.pop("content-length", None)
                extensions = dict(response.extensions)
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    if len(body) + len(chunk) > max_bytes:
                        if not truncate:
                            raise SafeHttpError(
                                f"Response body exceeded max_bytes={max_bytes}.", recoverable=True
                            )
                        body.extend(chunk[: max_bytes - len(body)])
                        extensions["alysis_truncated"] = True
                        break
                    body.extend(chunk)
    except TimeoutError as exc:
        # Raised only by the deadline: the client's own time limits are httpx.TimeoutException.
        if not (truncate and body):
            raise httpx.ReadTimeout(
                "The server kept the connection open without finishing its response.",
                request=request,
            ) from exc
        extensions["alysis_truncated"] = extensions["alysis_timed_out"] = True
    return httpx.Response(
        status_code=status_code,
        headers=response_headers,
        content=bytes(body),
        request=request,
        extensions=extensions,
    )


def _validate_and_resolve_target(
    url: str,
    *,
    resolver: Resolver,
    use_resolved_connect_url: bool,
    proxy_may_resolve: bool = False,
    blocked_reason: AddressRule | None = None,
) -> _SafeTarget:
    def refusal(address: ipaddress._BaseAddress) -> str | None:
        return _blocked_ip_reason(address) or (blocked_reason and blocked_reason(address)) or None

    split = urlsplit(str(url or "").strip())
    scheme = split.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise SafeHttpError(
            f"Unsupported URL scheme: {split.scheme or '(missing)'}", recoverable=True
        )
    if split.hostname is None:
        raise SafeHttpError("URL must include a hostname.", recoverable=True)
    if split.username is not None or split.password is not None:
        raise SafeHttpError("Embedded URL credentials are not allowed.", recoverable=True)
    try:
        port = split.port
    except ValueError as exc:
        raise SafeHttpError("URL has an invalid port value.", recoverable=True) from exc
    if port is None:
        port = 443 if scheme == "https" else 80

    host = split.hostname
    if not host.isascii():
        # Use the same IDNA spelling for DNS checks and the Host header as
        # the HTTP client uses for its connection and certificate check.
        try:
            host = httpx.URL(url).raw_host.decode("ascii")
        except httpx.InvalidURL as exc:
            raise SafeHttpError("Invalid international host name.", recoverable=True) from exc
    try:
        literal_address = ipaddress.ip_address(host)
    except ValueError:
        literal_address = None
    if literal_address is not None:
        reason = refusal(literal_address)
        if reason is not None:
            raise SafeHttpError(
                f"Blocked URL host '{host}': resolved to denied address(es): "
                f"{literal_address.compressed} ({reason}).",
                recoverable=True,
            )

    host_header = _host_header(host=host, port=split.port, scheme=scheme)
    request_url = urlunsplit((split.scheme, split.netloc, split.path, split.query, ""))
    proxy = address_checking_proxy(request_url) if proxy_may_resolve else None
    if proxy is not None:
        # The proxy resolves the name and refuses local, private and reserved addresses, so it
        # gets the name as it is (a literal address was already checked above).
        if _names_this_computer(host):
            raise SafeHttpError(
                f"Blocked URL host '{host}': this computer is not allowed.", recoverable=True
            )
        return _SafeTarget(
            request_url=request_url,
            connect_url=request_url,
            host_header=host_header,
            proxy=proxy,
        )

    addresses = resolver(host, port)
    parsed_addresses = [_parse_ip_address(address, host=host) for address in addresses]
    blocked = [
        f"{address.compressed} ({reason})"
        for address in parsed_addresses
        if (reason := refusal(address)) is not None
    ]
    if blocked:
        raise SafeHttpError(
            f"Blocked URL host '{host}': resolved to denied address(es): {', '.join(blocked)}.",
            recoverable=True,
        )

    if use_resolved_connect_url and scheme != "https":
        connect_urls = []
        for address in dict.fromkeys(parsed_addresses):
            connect_ip = address.compressed
            connect_host = f"[{connect_ip}]" if ":" in connect_ip else connect_ip
            connect_netloc = _host_header(
                host=connect_host, port=port, scheme=scheme, force_port=True
            )
            connect_urls.append(
                urlunsplit((split.scheme, connect_netloc, split.path, split.query, ""))
            )
    else:
        # HTTPS must keep the original hostname for SNI and certificate validation.
        # The DNS result is still preflight-validated above for SSRF-denied ranges.
        connect_urls = [request_url]
    return _SafeTarget(
        request_url=request_url,
        connect_url=connect_urls[0],
        host_header=host_header,
        further_connect_urls=tuple(connect_urls[1:]),
    )


def _resolve_host_addresses(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SafeHttpError(f"Failed to resolve host '{host}': {exc}") from exc
    addresses: list[str] = []
    seen: set[str] = set()
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        if not sockaddr:
            continue
        address = str(sockaddr[0] or "").strip()
        if address and address not in seen:
            seen.add(address)
            addresses.append(address)
    if not addresses:
        raise SafeHttpError(f"Host '{host}' did not resolve to any address.", recoverable=True)
    return addresses


def _names_this_computer(host: str) -> bool:
    name = host.rstrip(".").casefold()
    return name == "localhost" or name.endswith(".localhost")


def _parse_ip_address(value: str, *, host: str) -> ipaddress._BaseAddress:
    try:
        return ipaddress.ip_address(value)
    except ValueError as exc:
        raise SafeHttpError(
            f"Resolver returned a non-IP address for host '{host}': {value!r}",
            recoverable=True,
        ) from exc


def reached_address(address: ipaddress._BaseAddress) -> ipaddress._BaseAddress:
    """The IPv4 address that an IPv6 spelling of it, or a NAT64 network, leads to."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
        if address in _NAT64:
            return ipaddress.IPv4Address(address.packed[-4:])
    return address


def _blocked_ip_reason(address: ipaddress._BaseAddress) -> str | None:
    address = reached_address(address)
    for network in _DENIED_NETWORKS:
        if address.version == network.version and address in network:
            return str(network)
    return None


def _host_header(
    *,
    host: str,
    port: int | None,
    scheme: str,
    force_port: bool = False,
) -> str:
    bracketed_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    default_port = 443 if scheme == "https" else 80
    if port is None or (port == default_port and not force_port):
        return bracketed_host
    return f"{bracketed_host}:{port}"
