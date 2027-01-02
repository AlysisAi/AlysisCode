"""Tell a check that failed on its project from one that the sandbox kept from a local port.

The sandboxes of macOS and Windows open no port on this computer to a command unless
permissions.local_preview grants it (docs/shell_sandbox.md). verify_run never has that grant, so
a test that starts a server fails there however good the project is.
"""

from __future__ import annotations

import re
import socket

from .sandbox_settings import ShellSandboxSettings

# How each sandbox refuses, in the names systems and language runtimes give a refused network call.
# They stay the same in every language of the system: error names, POSIX's own words for them, and
# Winsock's number, beside which Windows writes its words in the person's language. Seatbelt says
# EPERM. EACCES there means that the program lacks the rights to a low port, with or without a
# sandbox. The Windows sandbox lets a program listen and refuses it the connection.
_SAID_BY = {
    "seatbelt": (
        r"(?:\bEPERM\b|operation not permitted)",
        r"\b(?:listen\w*|bind|connect\w*|dial)\b",
    ),
    "windows-mxc": (
        r"(?:\bEACCES\b|\bWSAEACCES\b|\b(?:WinError|os error) 10013\b)",
        r"\b(?:connect\w*|dial)\b",
    ),
}
# "Local (0.0.0.0:0)" is how Node names its own end of a connection to anywhere.
_THIS_COMPUTER = (
    r"(?<!Local \()(?:\b127\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\blocalhost\b|\b0\.0\.0\.0\b"
    r"|(?<![\w:])::1?(?![\w.])|\btcp[46]? :\d)"
)
_ON_ONE_LINE = {
    backend: tuple(re.compile(part, re.IGNORECASE) for part in (*said, _THIS_COMPUTER))
    for backend, said in _SAID_BY.items()
}
# A Python traceback names the call in a line above the error.
_PYTHON_ERROR = re.compile(r"^\W*(?:E\s+)?PermissionError: \[Errno 1\] ")
_PYTHON_CALL = re.compile(r"\.(?:server_)?bind\(")
_LINES_ABOVE = 8

# The Windows sandbox also drops a connection to a program that runs outside it, so that it only
# times out. A server that hangs can look the same, which is why this alone says nothing.
_TIMED_OUT_BY = {
    "windows-mxc": re.compile(
        r"(?:\bETIMEDOUT\b|\bWSAETIMEDOUT\b|\b(?:WinError|os error) 10060\b)", re.IGNORECASE
    )
}
_LOCAL_ADDRESS = re.compile(
    r"(?<!Local \()(?P<host>\b127\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\blocalhost\b|(?<![\w:])::1)"
    r"(?:\]?:|['\"]?,?\s*port[=:\s]\s*)(?P<port>\d{1,5})\b",
    re.IGNORECASE,
)
_ADDRESSES_TRIED = 3
_SECONDS_PER_ADDRESS = 0.5


def closes_local_ports(settings: ShellSandboxSettings, backend: str | None) -> bool:
    """Whether commands under these settings are kept from every port of this computer."""
    return backend in _SAID_BY and settings.preview_access != "local"


def names_a_refused_local_port(output: str, backend: str | None) -> bool:
    """Whether a program says that this sandbox refused it a port of this computer.

    It doesn't say that nothing else went wrong: other tests of the same run can have failed.
    """
    parts = _ON_ONE_LINE.get(backend or "")
    if parts is None:
        return False
    lines = output.splitlines()
    for index, line in enumerate(lines):
        if all(part.search(line) for part in parts):
            return True
        if (
            backend == "seatbelt"
            and _PYTHON_ERROR.match(line)
            and any(
                _PYTHON_CALL.search(above) for above in lines[max(0, index - _LINES_ABOVE) : index]
            )
        ):
            return True
    return False


def times_out_where_a_program_listens(output: str, backend: str | None) -> bool:
    """Whether a program got no connection to a port of this computer that is open outside.

    Alysis runs outside the sandbox. When it is connected at once where the program timed out, the
    server is there and takes connections, and the closed sandbox can be why. A server that is
    missing, or too busy to take a connection, stays the failure it is.
    """
    timed_out = _TIMED_OUT_BY.get(backend or "")
    if timed_out is None:
        return False
    addresses = dict.fromkeys(
        (found["host"].casefold(), int(found["port"]))
        for line in output.splitlines()
        if timed_out.search(line)
        for found in _LOCAL_ADDRESS.finditer(line)
    )
    return any(_takes_connections(*address) for address in list(addresses)[:_ADDRESSES_TRIED])


def _takes_connections(host: str, port: int) -> bool:
    """Whether a program on this computer takes a connection there. Nothing is sent to it."""
    if not 0 < port < 65536:
        return False
    for address in ("127.0.0.1", "::1") if host == "localhost" else (host,):
        try:
            with socket.create_connection((address, port), timeout=_SECONDS_PER_ADDRESS):
                return True
        except OSError:
            continue
    return False
