from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "alysis_code"
# Each of these builds a client that takes its route from HTTP(S)_PROXY / NO_PROXY.
_ENV_ROUTED = frozenset(
    "Client AsyncClient request stream get options head post put patch delete".split()
)


def _plain_env_routed_clients(path: Path) -> Iterator[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "httpx":
            for alias in node.names:
                if alias.name in _ENV_ROUTED:
                    yield node.lineno, f"from httpx import {alias.name}"
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "httpx"
            and func.attr in _ENV_ROUTED
        ):
            continue
        trust_env = next((kw.value for kw in node.keywords if kw.arg == "trust_env"), None)
        if isinstance(trust_env, ast.Constant) and trust_env.value is False:
            continue
        yield node.lineno, f"httpx.{func.attr}(...)"


def test_engine_http_clients_that_read_the_environment_use_the_shared_clients():
    found = [
        f"{path.relative_to(SRC.parent)}:{line}: {call}"
        for path in sorted(SRC.rglob("*.py"))
        for line, call in _plain_env_routed_clients(path)
    ]
    assert found == [], (
        "A plain HTTPX client fails before its first request when NO_PROXY holds a bracketed "
        "IPv6 entry such as [::1]. Use alysis_code.http_env.EnvProxyClient or "
        "EnvProxyAsyncClient, or pass trust_env=False:\n" + "\n".join(found)
    )


def test_the_check_finds_plain_clients(tmp_path):
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import httpx\n"
        "from httpx import AsyncClient\n"
        "a = httpx.Client(timeout=1)\n"
        "b = httpx.post('u', trust_env=True)\n"
        "c = httpx.Client(trust_env=False)\n"
        "d = httpx.Timeout(1)\n",
        encoding="utf-8",
    )
    assert [line for line, _ in _plain_env_routed_clients(sample)] == [2, 3, 4]
