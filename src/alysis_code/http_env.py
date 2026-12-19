"""HTTPX clients that read the environment's proxy settings.

Every client in the engine that takes its route from HTTP(S)_PROXY / NO_PROXY is
one of these, so a bracketed IPv6 NO_PROXY entry such as "[::1]" stays a bypass
for that address instead of making the client fail before its first request.
"""

import re
from ipaddress import IPv6Address

import httpx

# HTTPX 0.28.1's environment loader emits "all://*[::1]" for an already
# bracketed IPv6 literal. URLPattern cannot parse the wildcard-prefixed
# bracket, and the whole client fails before it can make a request.
_BAD_IPV6_MOUNT = re.compile(r"all://\*\[([a-fA-F0-9:.]+)\](?::([0-9]{1,5}))?")


def _literal_pattern(pattern: str) -> str:
    match = _BAD_IPV6_MOUNT.fullmatch(pattern)
    if match is None:
        return pattern
    host, port = match.groups()
    try:
        IPv6Address(host)
    except ValueError:
        return pattern
    if port is not None and not 1 <= int(port) <= 65535:
        return pattern
    # Preserve the port in the URLPattern. HTTPX normalizes away a request's
    # scheme-default port; its literal port matching thus stays conservative
    # for those URLs rather than silently making the whole host direct.
    return pattern.replace("all://*", "all://", 1)


def _fix_environment_mounts(mounts: dict[str, httpx.Proxy | None]) -> dict[str, httpx.Proxy | None]:
    return {
        _literal_pattern(pattern) if proxy is None else pattern: proxy
        for pattern, proxy in mounts.items()
    }


class EnvProxyClient(httpx.Client):
    def _get_proxy_map(self, proxy, allow_env_proxies):
        mounts = super()._get_proxy_map(proxy, allow_env_proxies)
        return _fix_environment_mounts(mounts) if proxy is None and allow_env_proxies else mounts


class EnvProxyAsyncClient(httpx.AsyncClient):
    def _get_proxy_map(self, proxy, allow_env_proxies):
        mounts = super()._get_proxy_map(proxy, allow_env_proxies)
        return _fix_environment_mounts(mounts) if proxy is None and allow_env_proxies else mounts
