from __future__ import annotations

import base64
import hashlib
import io
import os
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import certifi
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from alysis_code.cancellation import InteractiveCancellationToken
from alysis_code.llm import cancellable_http, managed_gateway_tls, openai_compat
from alysis_code.llm.openai_responses import OpenAIResponsesClient

pytestmark = pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX runtime CA paths")

_MANAGED_URL = "https://cloud.alysisai.com/account/llm/v1"


@pytest.fixture
def ca(monkeypatch, tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic Cloud CA")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    path = tmp_path / "adc-egress-proxy-ca.crt"
    path.write_bytes(pem)
    digest = hashlib.sha256(pem).hexdigest()
    monkeypatch.setattr(managed_gateway_tls, "_MANAGED_CA_FILE", str(path))
    monkeypatch.setattr(managed_gateway_tls, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256", digest)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    return path, digest, cert.public_bytes(serialization.Encoding.DER)


@pytest.mark.parametrize(
    "url",
    [
        "http://cloud.alysisai.com/account/llm/v1/responses",
        "https://cloud.alysisai.com:444/account/llm/v1/responses",
        "https://cloud.alysisai.com.evil.example/account/llm/v1/responses",
        "https://cloud.alysisai.com@other.example/account/llm/v1/responses",
        "https://user@cloud.alysisai.com/account/llm/v1/responses",
        "https://cloud.alysisai.com/account/llm/v10/responses",
        "https://cloud.alysisai.com/healthz",
        "https://cloud.alysisai.com/account/llm/v1/../other",
        "https://cloud.alysisai.com/account/llm/v1/%2e%2e/other",
        "https://cloud.alysisai.com/account/llm/v1/messages/count_tokens",
        "https://cloud.alysisai.com/account/llm/v1/embeddings",
    ],
)
def test_managed_ca_not_consulted_outside_exact_gateway(monkeypatch, ca, url):
    def forbidden():
        pytest.fail("unrelated URL attempted to read managed gateway CA")

    monkeypatch.setattr(managed_gateway_tls, "_read_runtime_ca", forbidden)
    assert managed_gateway_tls.managed_gateway_trust(url) is None


def test_attested_ca_adds_one_root_and_keeps_verification(ca, monkeypatch):
    _, digest, der = ca
    # The managed route trusts certifi plus the attested root, not an arbitrary environment bundle.
    monkeypatch.setenv("SSL_CERT_FILE", "/not-an-operator-trusted-ca")
    ordinary = ssl.create_default_context(cafile=certifi.where())
    trusted = managed_gateway_tls.managed_gateway_trust(_MANAGED_URL + "/responses")
    assert trusted is not None and trusted.digest == digest
    assert trusted.context.check_hostname and trusted.context.verify_mode == ssl.CERT_REQUIRED
    assert set(trusted.context.get_ca_certs(binary_form=True)) - set(
        ordinary.get_ca_certs(binary_form=True)
    ) == {der}
    assert set(ordinary.get_ca_certs(binary_form=True)) < set(
        trusted.context.get_ca_certs(binary_form=True)
    )


def test_ca_must_be_attested_regular_protected_file(ca, monkeypatch, tmp_path):
    path, digest, _ = ca
    url = _MANAGED_URL + "/responses"
    monkeypatch.delenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256")
    assert managed_gateway_tls.managed_gateway_trust(url) is None
    monkeypatch.setenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256", "0" * 64)
    assert managed_gateway_tls.managed_gateway_trust(url) is None
    monkeypatch.setenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256", digest)
    path.chmod(0o666)
    assert managed_gateway_tls.managed_gateway_trust(url) is None
    path.chmod(0o644)
    link = tmp_path / "link.crt"
    link.symlink_to(path)
    monkeypatch.setattr(managed_gateway_tls, "_MANAGED_CA_FILE", str(link))
    assert managed_gateway_tls.managed_gateway_trust(url) is None
    monkeypatch.setattr(managed_gateway_tls, "_MANAGED_CA_FILE", str(path))
    monkeypatch.setattr(managed_gateway_tls, "sys", SimpleNamespace(platform="darwin"))
    assert managed_gateway_tls.managed_gateway_trust(url) is None


@pytest.mark.parametrize("asynchronous", [False, True])
def test_responses_selects_managed_tls_only_for_the_first_party_url(monkeypatch, ca, asynchronous):
    _, _, der = ca
    parent = (
        cancellable_http.EnvProxyAsyncClient if asynchronous else cancellable_http.EnvProxyClient
    )
    passed = []

    class Record(parent):
        def __init__(self, *args, **kwargs):
            passed.append(kwargs.get("verify"))
            kwargs["transport"] = httpx.MockTransport(
                lambda _: httpx.Response(200, json={"status": "completed", "output": []})
            )
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(
        cancellable_http, "EnvProxyAsyncClient" if asynchronous else "EnvProxyClient", Record
    )
    for base in (_MANAGED_URL, "https://not-managed.example/v1"):
        client = OpenAIResponsesClient(base_url=base, api_key="fixture", model="fixture")
        client.chat(
            messages=[{"role": "user", "content": "synthetic"}],
            cancellation_token=InteractiveCancellationToken() if asynchronous else None,
        )
    assert len(passed) == 2
    assert der in passed[0].get_ca_certs(binary_form=True)
    assert passed[1] is None


@pytest.mark.parametrize("asynchronous", [False, True])
def test_a_cloud_owl_on_a_claude_model_calls_it_through_the_attested_root(
    monkeypatch, ca, asynchronous
):
    # The account serves its Claude models on the Messages wire, at the gateway's own
    # ``/messages``. Behind the platform's TLS-inspecting proxy that call needs the attested root
    # as the other two wires do; without it an owl on a Claude model can't answer at all.
    from alysis_code.llm.anthropic_messages import AnthropicMessagesClient

    _, _, der = ca
    parent = (
        cancellable_http.EnvProxyAsyncClient if asynchronous else cancellable_http.EnvProxyClient
    )
    passed = []
    answer = {
        "id": "msg_fixture",
        "type": "message",
        "role": "assistant",
        "model": "fixture",
        "content": [{"type": "text", "text": "synthetic"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }

    class Record(parent):
        def __init__(self, *args, **kwargs):
            passed.append(kwargs.get("verify"))
            kwargs["transport"] = httpx.MockTransport(lambda _: httpx.Response(200, json=answer))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(
        cancellable_http, "EnvProxyAsyncClient" if asynchronous else "EnvProxyClient", Record
    )
    for base in (_MANAGED_URL, "https://not-managed.example/v1"):
        client = AnthropicMessagesClient(base_url=base, api_key="fixture", model="fixture")
        client.chat(
            messages=[{"role": "user", "content": "synthetic"}],
            cancellation_token=InteractiveCancellationToken() if asynchronous else None,
        )
    assert len(passed) == 2
    assert der in passed[0].get_ca_certs(binary_form=True)
    assert passed[1] is None


def test_openai_stream_pool_uses_scoped_context_without_reusing_it_for_other_requests(ca):
    _, _, der = ca
    client = openai_compat.OpenAICompatClient(
        base_url=_MANAGED_URL, model="fixture", api_key="fixture"
    )
    cloud_url = _MANAGED_URL + "/chat/completions"
    with client._http_client_context(url=cloud_url, headers={}) as pooled:
        assert der in pooled._transport._pool._ssl_context.get_ca_certs(binary_form=True)
    with client._http_client_context(url=cloud_url, headers={}) as reused:
        assert reused is pooled
    with client._http_client_context(url="https://not-managed.example/v1", headers={}) as other:
        assert other is not pooled
        assert der not in other._transport._pool._ssl_context.get_ca_certs(binary_form=True)
    client.close()


_COMPUTERS_SERVICE = "https://cloud.alysisai.com"
_SERVER_TOKEN = "server-token-" + "a" * 32


@pytest.mark.parametrize(
    "scope",
    [
        "https://cloud.alysisai.com/v1/computers/",
        "https://cloud.alysisai.com/v1/computers/allocation/start",
        "https://cloud.alysisai.com/v1/computer",
        "https://cloud.alysisai.com/v1",
        "http://cloud.alysisai.com/v1/computers",
        "https://cloud.alysisai.com:444/v1/computers",
        "https://cloud.alysisai.com.evil.example/v1/computers",
        "https://user@cloud.alysisai.com/v1/computers",
        "https://computers.example/v1/computers",
        _MANAGED_URL + "/responses",
    ],
)
def test_computers_trust_is_not_consulted_outside_the_exact_api(monkeypatch, ca, scope):
    def forbidden():
        pytest.fail("unrelated scope attempted to read the managed CA")

    monkeypatch.setattr(managed_gateway_tls, "_read_runtime_ca", forbidden)
    assert managed_gateway_tls.managed_computers_trust(scope) is None


def test_the_model_route_does_not_widen_to_the_computers_api(monkeypatch, ca):
    monkeypatch.setattr(
        managed_gateway_tls, "_read_runtime_ca", lambda: pytest.fail("read the managed CA")
    )
    assert managed_gateway_tls.managed_gateway_trust(_COMPUTERS_SERVICE + "/v1/computers") is None


def test_computers_trust_needs_the_same_attested_root(ca, monkeypatch):
    path, digest, der = ca
    scope = _COMPUTERS_SERVICE + "/v1/computers"
    trusted = managed_gateway_tls.managed_computers_trust(scope)
    assert trusted is not None and trusted.digest == digest
    assert trusted.context.check_hostname and trusted.context.verify_mode == ssl.CERT_REQUIRED
    assert der in trusted.context.get_ca_certs(binary_form=True)
    monkeypatch.setenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256", "0" * 64)
    assert managed_gateway_tls.managed_computers_trust(scope) is None
    monkeypatch.setenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256", digest)
    path.chmod(0o666)
    assert managed_gateway_tls.managed_computers_trust(scope) is None


def _pooled_roots(provider):
    return provider._client._transport._pool._ssl_context.get_ca_certs(binary_form=True)


def test_a_cloud_servers_computers_client_verifies_the_first_party_service_with_the_root(ca):
    from alysis_code.owl_computer.cloud import CloudComputers, CloudService

    _, _, der = ca
    first_party = CloudComputers(CloudService(_COMPUTERS_SERVICE, _SERVER_TOKEN))
    other = CloudComputers(CloudService("https://computers.example", _SERVER_TOKEN))
    try:
        assert der in _pooled_roots(first_party)
        assert der not in _pooled_roots(other)
    finally:
        first_party.close()
        other.close()


def test_a_cloud_servers_computers_client_keeps_public_roots_without_the_receipt(ca, monkeypatch):
    from alysis_code.owl_computer.cloud import CloudComputers, CloudService

    _, _, der = ca
    monkeypatch.delenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256")
    provider = CloudComputers(CloudService(_COMPUTERS_SERVICE, _SERVER_TOKEN))
    try:
        assert der not in _pooled_roots(provider)
    finally:
        provider.close()


def test_the_computers_screen_stream_verifies_with_the_same_root(ca, monkeypatch):
    import websockets.sync.client

    from alysis_code.bots.compute import ComputerIdentity, ComputerRef, ComputeUncertain
    from alysis_code.owl_computer.cloud import CloudComputers, CloudService

    _, _, der = ca
    opened = []

    def connect(url, **options):
        opened.append((url, options))
        raise OSError("synthetic: no service here")

    monkeypatch.setattr(websockets.sync.client, "connect", connect)
    for service in (_COMPUTERS_SERVICE, "https://computers.example"):
        provider = CloudComputers(CloudService(service, _SERVER_TOKEN))
        owl = ComputerIdentity("local", "owl", "a" * 32)
        ref = ComputerRef(provider.name, provider.scope, "computer-1", owl)
        with pytest.raises(ComputeUncertain):
            provider.open_stream(ref, ["true"], valid=lambda: True)
        provider.close()
    (first_url, first), (other_url, other) = opened
    assert first_url.startswith("wss://cloud.alysisai.com/v1/computers/")
    assert der in first["ssl"].get_ca_certs(binary_form=True)
    assert other_url.startswith("wss://computers.example/") and "ssl" not in other


def test_managed_search_requires_the_launcher_receipt(ca, monkeypatch):
    path, _, _ = ca
    assert managed_gateway_tls.managed_search_verify() == str(path)
    monkeypatch.setenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256", "0" * 64)
    assert managed_gateway_tls.managed_search_verify() is True


_ACCOUNT = "https://cloud.alysisai.com/account"


@pytest.mark.parametrize(
    "url",
    [
        _ACCOUNT + "/account-status/",
        _ACCOUNT + "/account-profile",
        _ACCOUNT + "/apps",
        _ACCOUNT + "/llm/v1/models/x",
        _ACCOUNT + "/images/v1/generations",
        "http://cloud.alysisai.com/account/account-status",
        "https://cloud.alysisai.com:444/account/account-status",
        "https://cloud.alysisai.com.evil.example/account/account-status",
        "https://user@cloud.alysisai.com/account/llm/v1/models",
        "https://external.example.invalid/functions/v1/account-status",
        _COMPUTERS_SERVICE + "/v1/computers",
    ],
)
def test_account_trust_is_not_consulted_outside_the_exact_account_reads(monkeypatch, ca, url):
    monkeypatch.setattr(
        managed_gateway_tls, "_read_runtime_ca", lambda: pytest.fail("read the managed CA")
    )
    assert managed_gateway_tls.managed_account_trust(url) is None
    _, _, der = ca
    assert _trusted_handlers(managed_gateway_tls.account_opener(url), der) == []


def test_the_account_reads_do_not_widen_the_model_route(monkeypatch, ca):
    monkeypatch.setattr(
        managed_gateway_tls, "_read_runtime_ca", lambda: pytest.fail("read the managed CA")
    )
    assert managed_gateway_tls.managed_gateway_trust(_ACCOUNT + "/account-status") is None
    assert managed_gateway_tls.managed_computers_trust(_ACCOUNT + "/llm/v1/models") is None


def _trusted_handlers(opener, der):
    return [
        handler
        for handler in opener.handlers
        if isinstance(handler, urllib.request.HTTPSHandler)
        and handler._context is not None
        and der in handler._context.get_ca_certs(binary_form=True)
    ]


@pytest.mark.parametrize("path", ["/account-status", "/llm/v1/models", "/images/v1/capabilities"])
def test_an_account_read_before_any_model_call_trusts_the_attested_root(ca, path):
    _, digest, der = ca
    trusted = managed_gateway_tls.managed_account_trust(_ACCOUNT + path)
    assert trusted is not None and trusted.digest == digest
    assert trusted.context.check_hostname and trusted.context.verify_mode == ssl.CERT_REQUIRED
    assert len(_trusted_handlers(managed_gateway_tls.account_opener(_ACCOUNT + path), der)) == 1


def test_a_cloud_owls_plan_list_reads_through_the_attested_root(monkeypatch, ca):
    # On a Cloud server the plan, the gateway's models and the picture capabilities all come from
    # the first-party account routes, behind the platform's TLS-inspecting proxy. Without the
    # attested root none of them can be read, and no owl turn can pick a model.
    from alysis_code import account_images, account_login
    from alysis_code import alysis_cloud as cloud
    from alysis_code.config import AppConfig

    _, _, der = ca
    monkeypatch.setattr(cloud, "account_status_url", lambda: _ACCOUNT + "/account-status")
    monkeypatch.setattr(cloud, "models_url", lambda: _ACCOUNT + "/llm/v1/models")
    monkeypatch.setattr(cloud, "images_base_url", lambda: _ACCOUNT + "/images/v1")
    opened: list[tuple[str, bool]] = []
    real = urllib.request.build_opener

    def record(*handlers):
        opener = real(*handlers)

        class Recorder:
            def open(self, request, timeout=None):
                opened.append((request.full_url, bool(_trusted_handlers(opener, der))))
                raise urllib.error.URLError("synthetic: nothing is sent")

        return Recorder()

    monkeypatch.setattr(urllib.request, "build_opener", record)
    account_login.fetch_trial_status(AppConfig(), key="slk_fixture")
    account_login.gateway_models("slk_fixture")
    account_images._fetch("slk_fixture")
    assert sorted(opened) == [
        (_ACCOUNT + "/account-status", True),
        (_ACCOUNT + "/images/v1/capabilities", True),
        (_ACCOUNT + "/llm/v1/models", True),
    ]


@pytest.mark.parametrize(
    "scope",
    [
        _ACCOUNT + "/apps/",
        _ACCOUNT + "/apps/catalog",
        _ACCOUNT + "/app",
        _ACCOUNT + "/account-status",
        "http://cloud.alysisai.com/account/apps",
        "https://cloud.alysisai.com:444/account/apps",
        "https://cloud.alysisai.com.evil.example/account/apps",
        "https://user@cloud.alysisai.com/account/apps",
        "https://external.example.invalid/functions/v1/apps",
        _COMPUTERS_SERVICE + "/v1/computers",
    ],
)
def test_apps_trust_is_not_consulted_outside_the_exact_api(monkeypatch, ca, scope):
    monkeypatch.setattr(
        managed_gateway_tls, "_read_runtime_ca", lambda: pytest.fail("read the managed CA")
    )
    assert managed_gateway_tls.managed_apps_trust(scope) is None
    _, _, der = ca
    assert _trusted_handlers(managed_gateway_tls.apps_opener(scope), der) == []


def test_the_connected_apps_do_not_widen_the_other_routes(monkeypatch, ca):
    monkeypatch.setattr(
        managed_gateway_tls, "_read_runtime_ca", lambda: pytest.fail("read the managed CA")
    )
    assert managed_gateway_tls.managed_gateway_trust(_ACCOUNT + "/apps") is None
    assert managed_gateway_tls.managed_computers_trust(_ACCOUNT + "/apps") is None
    assert managed_gateway_tls.managed_apps_trust(_ACCOUNT + "/llm/v1/responses") is None


def test_a_cloud_owls_connected_apps_are_reached_through_the_attested_root(monkeypatch, ca):
    # On a Cloud server the apps a person connected are reached at the first-party account's
    # apps API, behind the platform's TLS-inspecting proxy. Without the attested root the owl
    # sees none of them and every call to one fails as if the server were offline.
    from alysis_code import alysis_cloud as cloud
    from alysis_code import hub_apps

    _, digest, der = ca
    trusted = managed_gateway_tls.managed_apps_trust(_ACCOUNT + "/apps")
    assert trusted is not None and trusted.digest == digest
    assert trusted.context.check_hostname and trusted.context.verify_mode == ssl.CERT_REQUIRED

    monkeypatch.setattr(cloud, "apps_url", lambda: _ACCOUNT + "/apps")
    opened: list[tuple[str, bool]] = []
    real = urllib.request.build_opener

    def record(*handlers):
        opener = real(*handlers)

        class Recorder:
            def open(self, request, timeout=None):
                opened.append((request.full_url, bool(_trusted_handlers(opener, der))))
                raise urllib.error.URLError("synthetic: nothing is sent")

        return Recorder()

    monkeypatch.setattr(urllib.request, "build_opener", record)
    owl = "0123456789abcdef" * 2
    elsewhere = "https://relay.example.invalid/account/apps"
    for client in (
        hub_apps.HubAppsClient("slk_fixture"),
        hub_apps.HubAppsClient("slk_fixture", owl_id=owl),
        hub_apps.HubAppsClient("slk_fixture", url=elsewhere),
    ):
        with pytest.raises(hub_apps.HubAppsError) as refused:
            client.catalog()
        assert refused.value.reason == "offline"
    assert opened == [
        (_ACCOUNT + "/apps/catalog", True),
        (_ACCOUNT + f"/apps/owls/{owl}/catalog", True),
        (elsewhere + "/catalog", False),
    ]


_REGION = "cloud-service.quiethill-0a1b2c3d.eastus.azurecontainerapps.io"


@pytest.fixture
def region(ca, monkeypatch):
    """A server made by another region's service, whose launcher names that service."""
    digest = os.environ["ALYSIS_MANAGED_GATEWAY_CA_SHA256"]
    monkeypatch.setenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256", f"{digest}@{_REGION}")
    return digest


def test_another_regions_server_trusts_the_root_for_its_own_service_only(region):
    for host, trusted in ((_REGION, True), ("cloud.alysisai.com", False)):
        service = f"https://{host}"
        found = (
            managed_gateway_tls.managed_gateway_trust(f"{service}/account/llm/v1/responses"),
            managed_gateway_tls.managed_account_trust(f"{service}/account/account-status"),
            managed_gateway_tls.managed_computers_trust(f"{service}/v1/computers"),
            managed_gateway_tls.managed_pictures_trust(
                f"{service}/account/images/v1/images/generations"
            ),
        )
        assert [trust is not None for trust in found] == [trusted] * 4
        assert all(trust is None or trust.digest == region for trust in found)
    assert managed_gateway_tls.managed_gateway_trust(f"https://{_REGION}/healthz") is None
    assert managed_gateway_tls.managed_search_verify() is not True


@pytest.mark.parametrize(
    "host",
    [
        "",
        "other.example",
        f"{_REGION}.evil.example",
        "cloud-service.evil.example",
        "someone-elses.quiethill-0a1b2c3d.eastus.azurecontainerapps.io",
        f"{_REGION}:444",
        f"{_REGION}@other.example",
    ],
)
def test_a_receipt_that_names_any_other_host_trusts_nothing(region, monkeypatch, host):
    monkeypatch.setenv("ALYSIS_MANAGED_GATEWAY_CA_SHA256", f"{region}@{host}")
    name = host.partition(":")[0] or "cloud.alysisai.com"
    for service in (name, _REGION, "cloud.alysisai.com"):
        assert (
            managed_gateway_tls.managed_gateway_trust(f"https://{service}/account/llm/v1/responses")
            is None
        )
    assert managed_gateway_tls.managed_search_verify() is True


_PICTURES = _ACCOUNT + "/images/v1/images"


@pytest.mark.parametrize("path", ["/generations", "/edits"])
def test_a_picture_request_trusts_the_attested_root(ca, path):
    _, digest, der = ca
    trusted = managed_gateway_tls.managed_pictures_trust(_PICTURES + path)
    assert trusted is not None and trusted.digest == digest
    assert trusted.context.check_hostname and trusted.context.verify_mode == ssl.CERT_REQUIRED
    assert der in trusted.context.get_ca_certs(binary_form=True)


@pytest.mark.parametrize(
    "url",
    [
        _PICTURES,
        _PICTURES + "/generations/",
        _PICTURES + "/variations",
        _PICTURES + "/../capabilities",
        _ACCOUNT + "/images/v1/capabilities",
        _ACCOUNT + "/images/v1/generations",
        _MANAGED_URL + "/responses",
        _COMPUTERS_SERVICE + "/v1/computers",
        "http://cloud.alysisai.com/account/images/v1/images/generations",
        "https://cloud.alysisai.com:444/account/images/v1/images/generations",
        "https://cloud.alysisai.com.evil.example/account/images/v1/images/generations",
        "https://user@cloud.alysisai.com/account/images/v1/images/generations",
        "https://pictures.example/v1/images/generations",
    ],
)
def test_picture_trust_is_not_consulted_outside_the_two_picture_requests(monkeypatch, ca, url):
    monkeypatch.setattr(
        managed_gateway_tls, "_read_runtime_ca", lambda: pytest.fail("read the managed CA")
    )
    assert managed_gateway_tls.managed_pictures_trust(url) is None


def test_the_picture_requests_do_not_widen_the_other_routes(monkeypatch, ca):
    monkeypatch.setattr(
        managed_gateway_tls, "_read_runtime_ca", lambda: pytest.fail("read the managed CA")
    )
    for trust in (
        managed_gateway_tls.managed_gateway_trust,
        managed_gateway_tls.managed_account_trust,
        managed_gateway_tls.managed_computers_trust,
    ):
        assert trust(_PICTURES + "/generations") is None


@pytest.mark.parametrize("editing", [False, True])
def test_a_cloud_owls_picture_is_asked_for_through_the_attested_root(
    monkeypatch, ca, tmp_path, editing
):
    # What a Cloud owl's account may draw is read through the platform's TLS-inspecting proxy;
    # the picture itself has to be asked for the same way, or the request never leaves the server.
    from PIL import Image

    from alysis_code.config import AppConfig
    from alysis_code.tools import image_generation

    _, _, der = ca
    drawn = io.BytesIO()
    Image.new("RGB", (8, 8), "teal").save(drawn, "PNG")
    asked = []

    class Record(image_generation.EnvProxyClient):
        def __init__(self, **options):
            def answer(request):
                asked.append((str(request.url), options.get("verify")))
                return httpx.Response(
                    200, json={"data": [{"b64_json": base64.b64encode(drawn.getvalue()).decode()}]}
                )

            super().__init__(**{**options, "transport": httpx.MockTransport(answer)})

    monkeypatch.setattr(image_generation, "EnvProxyClient", Record)
    monkeypatch.setenv("ALYSIS_IMAGE_API_KEY", "fixture")
    for number, base in enumerate((_ACCOUNT + "/images/v1", "https://pictures.example/v1")):
        cfg = AppConfig()
        cfg.image_generation = cfg.image_generation.model_copy(
            update={"enabled": True, "base_url": base}
        )
        image_generation.generate_images(
            root=tmp_path,
            cfg=cfg,
            fallback_api_key=None,
            prompt="μια κουκουβάγια",
            output_path=f"owl-{number}.png",
            source_image=drawn.getvalue() if editing else None,
        )
    operation = "edits" if editing else "generations"
    (first_url, first), (other_url, other) = asked
    assert first_url == f"{_PICTURES}/{operation}"
    assert der in first.get_ca_certs(binary_form=True)
    assert other_url == f"https://pictures.example/v1/images/{operation}" and other is None
