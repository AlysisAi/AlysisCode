"""A process in a network-isolated sandbox reaches the web only through its host's gate, an HTTP
proxy that resolves names itself and connects only to public addresses. Name lookups fail there,
so when the host declares such a gate, the gate gets the name and checks the address."""

from __future__ import annotations

import asyncio
import datetime
import ipaddress
import json
import select
import socket
import ssl
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import alysis_code.tools.web as web_mod
from alysis_code.mcp.client import MCP_HTTP_PREFERRED_PROTOCOL_VERSION, McpHttpClient
from alysis_code.mcp.config import load_resolved_mcp_config, user_mcp_config_path
from alysis_code.mcp.transport_http import McpHttpTransportError
from alysis_code.safety import SafeHttpError, safe_http_request
from alysis_code.safety import safe_http as safe_http_mod
from alysis_code.tools.web_search_ddgs import _default_text_search

_PAGE = (
    "<html><head><title>Ακρόπολη Αθηνών</title></head><body>"
    "<p>Η Ακρόπολη είναι ένας βράχος πάνω από την Αθήνα. 卫城位于雅典。</p></body></html>"
)
# What the sandbox's host sets when its proxy resolves names and refuses non-public addresses.
_DECLARATION = "ALYSIS_PROXY_CHECKS_ADDRESSES"
_PROXY_VARIABLES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "REQUEST_METHOD",
)


class _Gate(BaseHTTPRequestHandler):
    """Answers absolute-URI requests, and tunnels CONNECT to ``tunnel_to`` (else refuses it),
    recording what it was asked: the gate resolves names, so the client never does."""

    seen: list[str]
    location: str | None = None
    tunnel_to: int | None = None

    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        self.seen.append(f"GET {self.path} host={self.headers.get('host')}")
        if self.location is not None:
            self.send_response(302)
            self.send_header("Location", self.location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = _PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_CONNECT(self) -> None:  # noqa: N802
        self.seen.append(f"CONNECT {self.path}")
        if self.tunnel_to is None:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        upstream = socket.create_connection(("127.0.0.1", self.tunnel_to))
        self.send_response(200, "Connection Established")
        self.end_headers()
        peers = {self.connection: upstream, upstream: self.connection}
        try:
            while True:
                ready, _, _ = select.select(list(peers), [], [], 10)
                if not ready:
                    return
                for side in ready:
                    data = side.recv(65536)
                    if not data:
                        return
                    peers[side].sendall(data)
        finally:
            upstream.close()

    def log_message(self, *_args: object) -> None:
        return


@pytest.fixture
def gate() -> Iterator[tuple[str, type[_Gate]]]:
    handler = type("Gate", (_Gate,), {"seen": [], "location": None, "tunnel_to": None})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", handler
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """No name resolves here, as inside a sandbox without its own network; addresses still do."""
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(_DECLARATION, raising=False)
    looked_up: list[str] = []
    real = socket.getaddrinfo

    def getaddrinfo(host: object, *args: object, **kwargs: object) -> object:
        try:
            ipaddress.ip_address(str(host))
        except ValueError:
            looked_up.append(str(host))
            raise socket.gaierror(
                socket.EAI_AGAIN, "Temporary failure in name resolution"
            ) from None
        return real(host, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return looked_up


def _behind(monkeypatch: pytest.MonkeyPatch, proxy: str, *, declared: bool = True) -> None:
    monkeypatch.setenv("HTTP_PROXY", proxy)
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1,[::1]")
    if declared:
        monkeypatch.setenv(_DECLARATION, "1")


def _get(url: str) -> httpx.Response:
    return asyncio.run(safe_http_request("GET", url, timeout=10))


def test_a_declared_gate_resolves_the_name_the_sandbox_cannot(
    monkeypatch: pytest.MonkeyPatch, isolated: list[str], gate: tuple[str, type[_Gate]]
) -> None:
    proxy, handler = gate
    _behind(monkeypatch, proxy)

    response = _get("http://www.example.test/wiki/Ακρόπολη?lang=el")

    assert response.status_code == 200
    assert "Ακρόπολη" in response.text
    assert handler.seen == [
        "GET http://www.example.test/wiki/%CE%91%CE%BA%CF%81%CF%8C%CF%80%CE%BF%CE%BB%CE%B7"
        "?lang=el host=www.example.test"
    ]
    assert isolated == []


def test_a_secure_page_reaches_the_gate_by_its_name(
    monkeypatch: pytest.MonkeyPatch, isolated: list[str], gate: tuple[str, type[_Gate]]
) -> None:
    proxy, handler = gate
    _behind(monkeypatch, proxy)

    with pytest.raises(httpx.ProxyError):
        _get("https://www.example.test/")

    # The tunnel is asked for by name, so the certificate is checked against that name.
    assert handler.seen == ["CONNECT www.example.test:443"]
    assert isolated == []


def test_web_fetch_reads_a_page_through_the_declared_gate(
    monkeypatch: pytest.MonkeyPatch, isolated: list[str], gate: tuple[str, type[_Gate]]
) -> None:
    proxy, handler = gate
    _behind(monkeypatch, proxy)

    out = web_mod.web_fetch(url="http://www.example.test/")

    assert out["status_code"] == 200
    assert out["title"] == "Ακρόπολη Αθηνών"
    assert "卫城位于雅典" in out["content"]
    assert handler.seen == ["GET http://www.example.test/ host=www.example.test"]
    assert isolated == []


def test_without_the_declaration_a_failed_lookup_still_stops_the_fetch(
    monkeypatch: pytest.MonkeyPatch, isolated: list[str], gate: tuple[str, type[_Gate]]
) -> None:
    proxy, handler = gate
    _behind(monkeypatch, proxy, declared=False)

    with pytest.raises(SafeHttpError, match="Failed to resolve host") as caught:
        _get("http://www.example.test/")

    assert caught.value.recoverable is False
    assert handler.seen == []
    with pytest.raises(web_mod.WebFetchError, match="Failed to resolve host"):
        web_mod.web_fetch(url="http://www.example.test/")


def test_a_host_the_gate_does_not_carry_is_still_resolved_and_checked_here(
    monkeypatch: pytest.MonkeyPatch, isolated: list[str], gate: tuple[str, type[_Gate]]
) -> None:
    proxy, handler = gate
    _behind(monkeypatch, proxy)
    monkeypatch.setenv("NO_PROXY", "intranet.test")

    with pytest.raises(SafeHttpError, match="Failed to resolve host"):
        _get("http://wiki.intranet.test/")

    assert isolated == ["wiki.intranet.test"]
    assert handler.seen == []


@pytest.mark.parametrize(
    ("url", "refusal"),
    [
        ("http://169.254.169.254/latest/meta-data", "denied address"),
        ("http://[fd00::1]/", "denied address"),
        ("http://localhost:8080/", "this computer"),
        ("http://Printer.LOCALHOST./", "this computer"),
    ],
)
def test_the_gate_is_never_handed_this_computer_or_a_private_address(
    monkeypatch: pytest.MonkeyPatch,
    isolated: list[str],
    gate: tuple[str, type[_Gate]],
    url: str,
    refusal: str,
) -> None:
    proxy, handler = gate
    _behind(monkeypatch, proxy)
    monkeypatch.setenv("NO_PROXY", "")

    with pytest.raises(SafeHttpError, match=refusal) as caught:
        _get(url)

    assert caught.value.recoverable is True
    assert handler.seen == []


def test_a_redirect_through_the_gate_is_checked_like_the_first_address(
    monkeypatch: pytest.MonkeyPatch, isolated: list[str], gate: tuple[str, type[_Gate]]
) -> None:
    proxy, handler = gate
    _behind(monkeypatch, proxy)
    handler.location = "http://10.1.2.3/admin"

    with pytest.raises(SafeHttpError, match="denied address"):
        _get("http://www.example.test/go")

    assert handler.seen == ["GET http://www.example.test/go host=www.example.test"]


def _inspection_root_and_site(tmp_path: Path, site: str) -> tuple[Path, Path, Path]:
    """A TLS-inspecting network's own root, and the certificate it shows for ``site``."""
    now = datetime.datetime.now(datetime.UTC)
    root_key = ec.generate_private_key(ec.SECP256R1())
    root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Egress Inspection Root")])
    root = (
        x509.CertificateBuilder()
        .subject_name(root_name)
        .issuer_name(root_name)
        .public_key(root_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(root_key.public_key()), critical=False
        )
        .sign(root_key, hashes.SHA256())
    )
    site_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, site)]))
        .issuer_name(root_name)
        .public_key(site_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(site)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()),
            critical=False,
        )
        .sign(root_key, hashes.SHA256())
    )
    root_file = tmp_path / "inspection-root.pem"
    root_file.write_bytes(root.public_bytes(serialization.Encoding.PEM))
    chain_file = tmp_path / "site.pem"
    chain_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file = tmp_path / "site.key"
    key_file.write_bytes(
        site_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return root_file, chain_file, key_file


@pytest.fixture
def inspected_site(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[tuple[int, Path]]:
    """A site as a TLS-inspecting network shows it: signed by the network's own root."""
    root_file, chain_file, key_file = _inspection_root_and_site(tmp_path, "www.example.test")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(chain_file, key_file)

    class Site(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = getattr(request, "param", _PAGE).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            """The same site as a tool server (MCP): one tool, which answers with its input."""
            asked = json.loads(self.rfile.read(int(self.headers["content-length"])))
            results: dict[str, object] = {
                "initialize": {
                    "protocolVersion": MCP_HTTP_PREFERRED_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "Αποθήκη", "version": "1"},
                },
                "tools/list": {
                    "tools": [{"name": "stock", "inputSchema": {"type": "object"}}],
                },
                "tools/call": {
                    "content": [
                        {"type": "text", "text": str(asked.get("params", {}).get("arguments"))}
                    ],
                },
            }
            result = results.get(asked["method"])
            body = b""
            if result is not None:
                body = json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": result}).encode()
            self.send_response(200 if body else 202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], root_file
    finally:
        server.shutdown()
        server.server_close()


def _platform_store_holds(monkeypatch: pytest.MonkeyPatch, root_file: Path) -> None:
    """The operating system's certificate store holds the inspecting network's root, as the
    Cloud server's /etc/ssl/certs does; the public roots (certifi) do not."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(safe_http_mod, "_PUBLIC_WEB_TLS", {}, raising=False)
    real = ssl.SSLContext.load_default_certs

    def load_default_certs(self: ssl.SSLContext, purpose: object = ssl.Purpose.SERVER_AUTH):
        real(self, purpose)  # type: ignore[arg-type]
        self.load_verify_locations(cafile=str(root_file))

    monkeypatch.setattr(ssl.SSLContext, "load_default_certs", load_default_certs)


def test_a_page_re_signed_by_the_networks_own_root_reads_through_the_gate(
    monkeypatch: pytest.MonkeyPatch,
    isolated: list[str],
    gate: tuple[str, type[_Gate]],
    inspected_site: tuple[int, Path],
) -> None:
    proxy, handler = gate
    port, root_file = inspected_site
    handler.tunnel_to = port
    _behind(monkeypatch, proxy)
    _platform_store_holds(monkeypatch, root_file)

    out = web_mod.web_fetch(url="https://www.example.test/wiki/Ακρόπολη")

    assert out["status_code"] == 200
    assert out["title"] == "Ακρόπολη Αθηνών"
    assert handler.seen == ["CONNECT www.example.test:443"]
    assert isolated == []


def _openssl_default_file_missing(monkeypatch: pytest.MonkeyPatch, bundle: Path) -> None:
    """A Python built apart from the operating system: its OpenSSL's default file isn't where this
    system keeps its bundle, so its default certificates come only from the store directory, where
    a root added as a plain file (no hash link) isn't found. The bundle file holds it, as the
    Cloud server's /etc/ssl/certs/ca-certificates.crt does."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(safe_http_mod, "_PUBLIC_WEB_TLS", {}, raising=False)
    real = ssl.get_default_verify_paths()
    monkeypatch.setattr(
        ssl, "get_default_verify_paths", lambda: real._replace(cafile=None, openssl_cafile="")
    )
    monkeypatch.setattr(safe_http_mod, "_SYSTEM_CA_BUNDLES", (str(bundle),), raising=False)


def test_a_root_in_the_systems_bundle_file_alone_still_reads_the_page(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated: list[str],
    gate: tuple[str, type[_Gate]],
    inspected_site: tuple[int, Path],
) -> None:
    proxy, handler = gate
    port, root_file = inspected_site
    handler.tunnel_to = port
    _behind(monkeypatch, proxy)
    bundle = tmp_path / "ca-certificates.crt"
    bundle.write_bytes(root_file.read_bytes())
    _openssl_default_file_missing(monkeypatch, bundle)

    out = web_mod.web_fetch(url="https://www.example.test/wiki/Ακρόπολη")

    assert out["status_code"] == 200
    assert out["title"] == "Ακρόπολη Αθηνών"
    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED|match"):
        _get("https://other.example.test/")  # the site's name is still checked


def _tool_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str) -> McpHttpClient:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    path = user_mcp_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"servers": {"warehouse": {"transport": "http", "url": url}}}), encoding="utf-8"
    )
    (server,) = load_resolved_mcp_config(workspace_root=tmp_path).servers
    return McpHttpClient(server=server, workspace_root=tmp_path)


def test_a_tool_server_the_person_added_answers_through_the_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated: list[str],
    gate: tuple[str, type[_Gate]],
    inspected_site: tuple[int, Path],
) -> None:
    proxy, handler = gate
    port, root_file = inspected_site
    handler.tunnel_to = port
    _behind(monkeypatch, proxy)
    _openssl_default_file_missing(monkeypatch, root_file)

    client = _tool_server(tmp_path, monkeypatch, "https://www.example.test/mcp")
    try:
        assert [tool.name for tool in client.list_tools()] == ["stock"]
        assert "βίδες 螺丝" in str(
            client.call_tool(tool_name="stock", arguments={"item": "βίδες 螺丝"})
        )
    finally:
        client.close()

    # The certificate is still checked: another server's name on it is refused.
    other = _tool_server(tmp_path, monkeypatch, "https://other.example.test/mcp")
    try:
        with pytest.raises(McpHttpTransportError, match="CERTIFICATE_VERIFY_FAILED"):
            other.list_tools()
    finally:
        other.close()
    assert isolated == []


def test_the_systems_bundle_files_are_read_only_where_nothing_else_says_what_to_trust(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bundle = tmp_path / "ca-certificates.crt"
    bundle.write_text("")
    _openssl_default_file_missing(monkeypatch, bundle)
    monkeypatch.setattr(
        safe_http_mod, "_SYSTEM_CA_BUNDLES", (str(tmp_path / "absent.crt"), str(bundle))
    )
    assert safe_http_mod._system_ca_bundles() == [str(bundle)]

    for override in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        with monkeypatch.context() as scoped:
            scoped.setenv(override, str(tmp_path))
            assert safe_http_mod._system_ca_bundles() == []

    found = ssl.get_default_verify_paths()._replace(cafile=str(bundle))
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: found)
    assert safe_http_mod._system_ca_bundles() == []


def test_an_explicit_certificate_folder_is_trusted_instead_of_the_systems_bundle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated: list[str],
    gate: tuple[str, type[_Gate]],
    inspected_site: tuple[int, Path],
) -> None:
    proxy, handler = gate
    port, root_file = inspected_site
    handler.tunnel_to = port
    _behind(monkeypatch, proxy)
    bundle = tmp_path / "ca-certificates.crt"
    bundle.write_bytes(root_file.read_bytes())
    _openssl_default_file_missing(monkeypatch, bundle)
    chosen = tmp_path / "chosen-certificates"
    chosen.mkdir()
    monkeypatch.setenv("SSL_CERT_DIR", str(chosen))

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        _get("https://www.example.test/")


def test_a_broken_bundle_file_is_passed_over_for_the_next(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolated: list[str],
    gate: tuple[str, type[_Gate]],
    inspected_site: tuple[int, Path],
) -> None:
    proxy, handler = gate
    port, root_file = inspected_site
    handler.tunnel_to = port
    _behind(monkeypatch, proxy)
    malformed = tmp_path / "malformed.crt"
    malformed.write_text(
        "-----BEGIN CERTIFICATE-----\nnot a certificate\n-----END CERTIFICATE-----\n"
    )
    unreadable = tmp_path / "unreadable.crt"
    unreadable.write_text("not a certificate either")
    unreadable.chmod(0)
    bundle = tmp_path / "ca-certificates.crt"
    bundle.write_bytes(root_file.read_bytes())
    _openssl_default_file_missing(monkeypatch, bundle)
    monkeypatch.setattr(
        safe_http_mod, "_SYSTEM_CA_BUNDLES", (str(malformed), str(unreadable), str(bundle))
    )
    try:
        out = web_mod.web_fetch(url="https://www.example.test/wiki/Ακρόπολη")
    finally:
        unreadable.chmod(0o600)

    assert out["status_code"] == 200
    assert out["title"] == "Ακρόπολη Αθηνών"


def test_a_certificate_for_another_name_is_still_refused(
    monkeypatch: pytest.MonkeyPatch,
    isolated: list[str],
    gate: tuple[str, type[_Gate]],
    inspected_site: tuple[int, Path],
) -> None:
    proxy, handler = gate
    port, root_file = inspected_site
    handler.tunnel_to = port
    _behind(monkeypatch, proxy)
    _platform_store_holds(monkeypatch, root_file)

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED|match"):
        _get("https://other.example.test/")


def test_without_the_root_in_any_store_the_page_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    isolated: list[str],
    gate: tuple[str, type[_Gate]],
    inspected_site: tuple[int, Path],
) -> None:
    proxy, handler = gate
    port, _root_file = inspected_site
    handler.tunnel_to = port
    _behind(monkeypatch, proxy)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setattr(safe_http_mod, "_PUBLIC_WEB_TLS", {}, raising=False)

    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        _get("https://www.example.test/")


@pytest.mark.parametrize(
    "inspected_site",
    [
        '<ul class="results"><li><h2><a href="https://source.example/page">Public news</a></h2>'
        '<p class="s">Public news today</p></li></ul>'
    ],
    indirect=True,
)
def test_ddgs_uses_the_isolated_gate_and_verifies_the_site(
    monkeypatch, isolated, gate, inspected_site
):
    from ddgs.engines import ENGINES

    from alysis_code.llm import managed_gateway_tls
    from alysis_code.tools import web_search_ddgs

    proxy, handler = gate
    port, root_file = inspected_site
    handler.tunnel_to = port
    _behind(monkeypatch, proxy)
    monkeypatch.setattr(web_search_ddgs, "_BACKENDS", ("mojeek",))
    monkeypatch.setattr(ENGINES["text"]["mojeek"], "search_url", "https://www.example.test/")
    monkeypatch.setattr(managed_gateway_tls, "managed_search_verify", lambda: str(root_file))
    rows = _default_text_search("Public news", max_results=3, timeout_s=6)
    assert [r["href"] for r in rows] == ["https://source.example/page"]
    assert handler.seen == ["CONNECT www.example.test:443"]
    assert isolated == []

    monkeypatch.setattr(ENGINES["text"]["mojeek"], "search_url", "https://other.example.test/")
    with pytest.raises(web_search_ddgs.DdgsUnreachableError):
        _default_text_search("Public news", max_results=3, timeout_s=6)
    assert handler.seen[-1] == "CONNECT other.example.test:443"
