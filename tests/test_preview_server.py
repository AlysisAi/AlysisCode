from __future__ import annotations

import errno
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from urllib.parse import quote

import pytest

import alysis_code.preview_server as preview_server


def test_runtime_environment_detects_wsl_from_interop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(preview_server.platform, "system", lambda: "Linux")
    monkeypatch.setattr(preview_server.platform, "release", lambda: "generic-linux")
    monkeypatch.setenv("WSL_INTEROP", "/run/WSL/1_interop")

    assert preview_server._runtime_environment() == "wsl"


def test_darwin_lan_discovery_uses_default_route_interface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(preview_server.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        preview_server.shutil,
        "which",
        lambda command: f"/runtime/{command}" if command in {"route", "ipconfig"} else None,
    )

    def fake_run(argv: list[str]) -> str:
        if argv[0].endswith("route"):
            return "route to: default\ninterface: runtime0\n"
        if argv[0].endswith("ipconfig") and argv[-1] == "runtime0":
            return "192.0.2.44\n"
        return ""

    monkeypatch.setattr(preview_server, "_run_discovery_command", fake_run)

    assert preview_server._discover_platform_lan_hosts(socket.AF_INET) == ["192.0.2.44"]


def test_bounded_address_discovery_returns_without_waiting_for_slow_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = threading.Event()

    def slow_getaddrinfo(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        gate.wait(1)
        return []

    monkeypatch.setattr(preview_server.socket, "getaddrinfo", slow_getaddrinfo)

    try:
        assert (
            preview_server._bounded_getaddrinfo(
                "runtime-host",
                None,
                family=socket.AF_INET,
                type=socket.SOCK_STREAM,
                timeout_s=0.01,
            )
            == []
        )
    finally:
        gate.set()


def _start_preview_program(tmp_path: Path, *arguments: str, **env: str) -> subprocess.Popen[str]:
    package_root = Path(preview_server.__file__).resolve().parents[1]
    return subprocess.Popen(
        [
            *(sys.executable, "-m", "alysis_code.preview_server", "--root", str(tmp_path)),
            *("--access", "local", "--ready-file", str(tmp_path / "ready.json"), *arguments),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(package_root), **env},
        stderr=subprocess.PIPE,
        text=True,
    )


def test_a_preview_ends_with_the_desktop_app_that_started_it(tmp_path: Path) -> None:
    host = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    preview = _start_preview_program(tmp_path, ALYSIS_PARENT_PID=str(host.pid))
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "ready.json").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (tmp_path / "ready.json").exists() and preview.poll() is None
        host.communicate(b"\n", timeout=30)
        preview.communicate(timeout=30)
    finally:
        for process in (host, preview):
            process.kill()
            process.communicate()


def test_a_taken_port_is_named_without_a_traceback(tmp_path: Path) -> None:
    # The preview tries every address of localhost, and which one comes first differs.
    port, taken = 0, []
    try:
        for family, kind, proto, _, address in socket.getaddrinfo(
            "localhost", 0, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        ):
            listener = socket.socket(family, kind, proto)
            taken.append(listener)
            try:
                listener.bind((address[0], port, *address[2:]))
            except OSError as exc:
                # Listed twice, or IPv6 is listed though the computer has it switched off.
                if exc.errno in {errno.EADDRINUSE, errno.EADDRNOTAVAIL}:
                    continue
                raise
            listener.listen()
            port = listener.getsockname()[1]
        assert port
        preview = _start_preview_program(tmp_path, "--port", str(port))
        try:
            _, said = preview.communicate(timeout=30)
        finally:
            preview.kill()
    finally:
        for listener in taken:
            listener.close()
    assert preview.returncode == 1
    assert said.startswith("Unable to bind the local preview server: ")
    assert "Traceback" not in said


def _two_addresses_of_localhost(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    """localhost with two addresses, as Windows and macOS have it, on every computer."""
    try:
        with socket.create_server(("::1", 0), family=socket.AF_INET6):
            first = (socket.AF_INET6, "::1")
    except OSError:
        first = (socket.AF_INET, "127.0.0.2")
    addresses = [first, (socket.AF_INET, "127.0.0.1")]
    real = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        if host != "localhost":
            return real(host, port, *args, **kwargs)
        return [found for _, address in addresses for found in real(address, port, *args, **kwargs)]

    monkeypatch.setattr(preview_server.socket, "getaddrinfo", getaddrinfo)
    return addresses


def _preview_at(tmp_path: Path, port: int) -> preview_server.WorkspacePreviewHTTPServer:
    server, _ = preview_server._create_preview_server(
        access="local",
        port=port,
        handler=partial(preview_server.WorkspacePreviewHandler, directory=str(tmp_path)),
        runtime="linux",
    )
    return server


@pytest.mark.parametrize("shares", [False, True], ids=["plain", "shares-its-address"])
@pytest.mark.parametrize("everywhere", [False, True], ids=["one-address", "all-addresses"])
@pytest.mark.parametrize("which", [0, 1], ids=["first", "second"])
def test_a_port_another_program_uses_on_any_address_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: int, everywhere: bool, shares: bool
) -> None:
    # "localhost" is one name for both addresses: with the preview on the free one, the name
    # still leads to the other program.
    family, address = _two_addresses_of_localhost(monkeypatch)[which]
    if everywhere:
        address = "::" if family == socket.AF_INET6 else "0.0.0.0"
    with socket.socket(family) as other:
        if shares:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        other.bind((address, 0))
        other.listen()
        port = other.getsockname()[1]
        with pytest.raises(OSError, match=f"another program already uses port {port}"):
            _preview_at(tmp_path, port).server_close()


def test_a_port_that_is_held_but_not_answered_is_taken_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    family, address = _two_addresses_of_localhost(monkeypatch)[0]
    with socket.socket(family) as other:
        other.bind((address, 0))
        with pytest.raises(OSError, match="Unable to bind the local preview server"):
            _preview_at(tmp_path, other.getsockname()[1]).server_close()


def test_a_free_port_that_is_asked_for_is_used(tmp_path: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    with _preview_at(tmp_path, port) as server:
        assert server.server_address[1] == port


@pytest.fixture
def load(tmp_path: Path) -> Iterator[Callable[..., bytes]]:
    """Loads an address of a preview of tmp_path, for the purpose a browser names."""
    handler = partial(
        preview_server.WorkspacePreviewHandler,
        directory=str(tmp_path),
        files=preview_server.PreviewedFiles(),
    )
    with preview_server.WorkspacePreviewHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}).start()

        def get(path: str, purpose: str | None = "document") -> bytes:
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}{path}")
            if purpose:
                request.add_header("Sec-Fetch-Dest", purpose)
            with urllib.request.urlopen(request, timeout=10) as answer:
                return answer.read()

        try:
            yield get
        finally:
            server.shutdown()


def _revision_in(page: bytes) -> str:
    return page.decode().rpartition("?since=")[2].partition('"')[0]


def test_a_previewed_page_learns_that_a_file_it_shows_has_changed(
    tmp_path: Path, load: Callable[..., bytes]
) -> None:
    folder = tmp_path / "σελίδες"
    folder.mkdir()
    page = "<!doctype html><meta charset=utf-8><h1>Καλημέρα</h1>".encode()
    (folder / "index.html").write_bytes(page)
    (folder / "style.css").write_text("h1 { color: green }", encoding="utf-8")
    (folder / "notes.txt").write_text("not on the page", encoding="utf-8")
    address = "/%CF%83%CE%B5%CE%BB%CE%AF%CE%B4%CE%B5%CF%82"

    shown = load(f"{address}/")
    assert shown.startswith(page)
    # The folder's own address leads to the same page.
    assert load(address).startswith(page)
    load(f"{address}/style.css", "style")
    assert b"location.reload" in load("/.alysis-preview/follow.js", "script")

    def revision() -> str:
        return load("/.alysis-preview/revision", "empty").decode()

    assert revision() == _revision_in(shown)
    (folder / "notes.txt").write_text("changed", encoding="utf-8")
    assert revision() == _revision_in(shown)

    # Reported once it has stopped changing, and not again after the page was loaded again.
    (folder / "style.css").write_text("h1 { color: darkgreen }", encoding="utf-8")
    assert revision() == _revision_in(shown)
    assert revision() != _revision_in(shown)
    shown = load(f"{address}/")
    assert revision() == revision() == _revision_in(shown)

    # A file that is missing for a moment, as when it is replaced, doesn't take the page away.
    (folder / "index.html").unlink()
    assert revision() == revision() == _revision_in(shown)


@pytest.mark.parametrize("purpose", [None, "empty"])
def test_a_program_that_reads_a_previewed_page_gets_the_file_as_it_is(
    tmp_path: Path, load: Callable[..., bytes], purpose: str | None
) -> None:
    (tmp_path / "index.html").write_bytes(b"<p>exact</p>")
    assert load("/", purpose) == load("/index.html", purpose) == b"<p>exact</p>"


def test_only_pages_get_the_part_that_follows_their_files(
    tmp_path: Path, load: Callable[..., bytes]
) -> None:
    wide = "<p>你好</p>".encode("utf-16")
    (tmp_path / "wide.html").write_bytes(wide)
    (tmp_path / "data.json").write_bytes(b"{}")
    assert load("/wide.html") == wide
    assert load("/data.json") == b"{}"


def test_the_only_page_of_a_folder_is_shown_at_the_folders_address(
    tmp_path: Path, load: Callable[..., bytes]
) -> None:
    folder = tmp_path / "έργο"
    folder.mkdir()
    (folder / "υπολογιστής #1.html").write_bytes(b"<p>7 + 5</p>")
    (folder / ".hidden.html").write_bytes(b"<p>hidden</p>")
    (folder / "style.css").write_bytes(b"")
    address = f"/{quote('έργο')}"
    assert load(f"{address}/").startswith(b"<p>7 + 5</p>")
    assert load(address).startswith(b"<p>7 + 5</p>")

    # With a second page nobody knows which one is meant.
    (folder / "home.htm").write_bytes(b"<p>home</p>")
    with pytest.raises(urllib.error.HTTPError, match="403"):
        load(f"{address}/")
