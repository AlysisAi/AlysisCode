"""Keep the lifecycle pack independent of network access and tokenizer downloads."""

import socket

import pytest


@pytest.fixture(autouse=True)
def lifecycle_offline(monkeypatch):
    monkeypatch.setattr("alysis_code.token_budget._token_encoder", lambda: None)
    attempted = []
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def local_only(method):
        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                attempted.append(address)
                raise AssertionError(
                    "Unexpected network connection during scripted lifecycle replay"
                )
            return method(sock, address)

        return connect

    monkeypatch.setattr(socket.socket, "connect", local_only(original_connect))
    monkeypatch.setattr(socket.socket, "connect_ex", local_only(original_connect_ex))
    yield
    assert not attempted, f"Lifecycle cases attempted network connections to {attempted!r}"
