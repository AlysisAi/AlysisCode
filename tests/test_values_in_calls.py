"""After a file with keys was read, a call runs as the model wrote it, or not at all.

The real bridge, session and file tools, with an in-process model.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from alysis_code.agent.named_values import keys_by_place
from alysis_code.agent.printed_secrets import key_files_named, printed_secrets, printed_text
from alysis_code.agent.sensitive_output import (
    SensitiveToolBoundary,
    sensitive_output_boundary,
    taints_of_text,
)
from alysis_code.agent.values_in_calls import ValuesInCalls
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_ide_interrupted_chats import CHAT, _Model
from tests.test_ide_interrupted_chats import engines as _engines_fixture

engines = _engines_fixture

_MARK = "[redacted: approved sensitive content]"
_TOKEN = "q7Rt2Lm9Xw4Kd8Vb"
_ENV = f"""SHOP_FILE=καταστήματα/läden-2026.toml
DB_NAME=app
WORKERS=12
STAGE=production
DB_PASSWORD=postgres
API_TOKEN={_TOKEN}
"""


def _run(engine: Any, *steps: tuple[str, dict[str, Any]], request: str, answer: str) -> list[str]:
    """Read .env, take the steps, answer; the results of the steps."""
    (engine.workspace / ".env").write_text(_ENV, encoding="utf-8")
    engine.call(
        "session.create",
        session_id=CHAT,
        workspace=os.fspath(engine.workspace),
        session_dir=os.fspath(engine.logs),
        mode="fullaccess",
        yes=True,
    )
    calls = [("fs_read", {"path": ".env"}), *steps]
    model = engine.model_for_test
    model.said = answer

    def during(**_kwargs: Any) -> LLMResponse | None:
        if not calls:
            return LLMResponse(content=answer, tool_calls=[], raw={})
        name, arguments = calls.pop(0)
        call = ToolCall(id=f"c{len(calls)}", name=name, arguments=arguments)
        return LLMResponse(content="", tool_calls=[call], raw={})

    model.during = during
    assert engine.settled(engine.send(request))["status"] == "completed"
    results = [str(m["content"]) for m in model.requests[-1] if m.get("role") == "tool"]
    return results[1:]


@pytest.fixture
def engine(engines):
    model = _Model("")
    engine = engines(model)
    engine.model_for_test = model
    return engine


def _saved(engine: Any) -> str:
    """Everything the chat left on the disk, as text."""
    lines = [
        line
        for path in engine.logs.rglob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    return "\n".join(json.dumps(json.loads(line), ensure_ascii=False) for line in lines if line)


def _replace(target: str, replacement: str) -> tuple[str, dict[str, Any]]:
    edit = {"op": "replace_exact", "target": target, "replacement": replacement}
    return "fs_edit", {"path": ".env", "edits": [edit]}


def test_a_file_that_the_settings_name_is_opened(engine) -> None:
    folder = engine.workspace / "καταστήματα"
    folder.mkdir()
    (folder / "läden-2026.toml").write_text("stadt = 'Köln'\n", encoding="utf-8")
    (result,) = _run(
        engine,
        ("fs_read", {"path": "καταστήματα/läden-2026.toml"}),
        request="Ποια πόλη είναι στο αρχείο;",
        answer="Στο καταστήματα/läden-2026.toml: Köln.",
    )
    assert "Köln" in result and _MARK not in result
    assert "Στο καταστήματα/läden-2026.toml: Köln." in _saved(engine)


def test_ordinary_settings_reach_the_tools_and_the_disk(engine) -> None:
    (engine.workspace / "app").mkdir()
    text = "FROM python\nENV STAGE=production WORKERS=12\nCOPY app /app\n"
    results = _run(
        engine,
        ("fs_write", {"path": "app/Dockerfile", "content": text}),
        _replace("WORKERS=12", "WORKERS=16"),
        request="Φτιάξε ένα Dockerfile",
        answer="Έτοιμο.",
    )
    assert (engine.workspace / "app/Dockerfile").read_text(encoding="utf-8") == text, results
    assert (engine.workspace / ".env").read_text(encoding="utf-8") == _ENV.replace("12", "16")


@pytest.mark.parametrize(
    "content", [f"token: {_TOKEN}", "url = 'db://admin:postgres@host'", "password postgres"]
)
def test_a_call_that_would_pass_on_a_key_does_not_run(engine, content: str) -> None:
    (result,) = _run(
        engine,
        ("fs_write", {"path": "σημειώσεις.txt", "content": content}),
        request="Αντίγραψέ το",
        answer="Δεν γίνεται.",
    )
    assert json.loads(result)["error_code"] == "key_in_call"
    assert not (engine.workspace / "σημειώσεις.txt").exists()
    assert _TOKEN not in _saved(engine)


def test_a_key_may_stand_in_its_own_file(engine) -> None:
    _run(
        engine,
        _replace(f"API_TOKEN={_TOKEN}", f"TOKEN={_TOKEN}"),
        request="Μετονόμασε το API_TOKEN",
        answer="Έτοιμο.",
    )
    changed = _ENV.replace("API_TOKEN", "TOKEN")
    assert (engine.workspace / ".env").read_text(encoding="utf-8") == changed
    assert _TOKEN not in _saved(engine)


@pytest.mark.parametrize("wrote_it", [True, False])
def test_a_number_the_person_wrote_stays_readable(engine, wrote_it: bool) -> None:
    pages = "12 σελίδες" if wrote_it else "δώδεκα σελίδες"
    _run(
        engine,
        request=f"Έχω {pages}. Ο κωδικός είναι postgres.",
        answer="100 επισκέπτες × 12 σελίδες, postgres",
    )
    number = "12" if wrote_it else _MARK
    # A password stays hidden, whoever wrote it.
    assert f"100 επισκέπτες × {number} σελίδες, {_MARK}" in _saved(engine)


def _known(
    text: str, category: str = "environment_file", root: Path = Path("/nowhere")
) -> ValuesInCalls:
    known = ValuesInCalls()
    boundary = SensitiveToolBoundary(sensitive=True, categories=(category,))
    known.learn(taints_of_text([text]), boundary, folders=[root], written="")
    return known


def _runs(
    known: ValuesInCalls,
    name: str,
    *,
    root: Path = Path("/nowhere"),
    folder: str = ".",
    kind: str = "builtin",
    written: str = "",
    **arguments: Any,
) -> bool | None:
    return known.runs_as_written(
        name,
        arguments,
        root=root,
        folder=root / folder,
        written=written,
        metadata={"tool_type": kind},
    )


@pytest.mark.parametrize(
    "line",
    [
        "HOST=localhost:5432",
        "IMAGE=python3.12-slim",
        "REGION=eu-west-1",
        "DATABASE=postgres14",
        "LANGUAGE=Ελληνικά",
        "URL=http://localhost:3000/api",
    ],
)
@pytest.mark.parametrize("numbered", [False, True])
def test_what_is_an_ordinary_setting(line: str, numbered: bool) -> None:
    text = f"1: {line}\n2: OTHER=1" if numbered else f"{line}\nOTHER=1"
    value = line.partition("=")[2]
    assert not _known(text).held_in({"command": f"echo {value}", "note": line})


@pytest.mark.parametrize(
    ("line", "key"),
    [
        ("WHATEVER=a3f9c2d17be0", "a3f9c2d17be0"),
        ("DATABASE_URL=postgres://anna:geheim@db.example/x", "geheim"),
        ("OPTIONS=Server=x;Password=Ήλιος;Encrypt=no", "Ήλιος"),
        ("secret: 'ab cd ef'", "ab cd ef"),
        ("PIN=4711", "4711"),
    ],
)
def test_what_is_a_key(line: str, key: str) -> None:
    known = _known(f"{line}\nOTHER=1")
    assert known.held_in({"text": f"password={key}"})
    assert known.held_in({"steps": [{"password": key}]})


def test_every_value_of_a_file_without_names_counts() -> None:
    text = "db.example:5432:shop:anna:pf3rd-stall"
    assert _known(text, "credential_file").held_in({"command": f"echo {text}"})


def test_what_a_tool_declared_private_stays_hidden_in_other_calls() -> None:
    known = ValuesInCalls()
    boundary = SensitiveToolBoundary(sensitive=True, categories=("x",), ephemeral_io=True)
    known.learn({"Σοφία"}, boundary, folders=[Path.cwd()], written="Σοφία")
    assert _runs(known, "fs_write", content="Σοφία") is None
    assert _runs(known, "fs_write", content="Άννα") is True


@pytest.mark.parametrize(
    "content",
    [
        json.dumps({"password": "ηλιοτρόπιο"}),
        json.dumps({"password": "ηλιοτρόπιο"}, ensure_ascii=False),
        json.dumps({"body": json.dumps({"password": "ηλιοτρόπιο"})}),
        'password: "ηλιοτρόπιο"',
        "mysql -p'ηλιοτρόπιο' shop",
        "sshpass -p ηλιοτρόπιο ssh host",
    ],
)
def test_an_everyday_password_counts_however_it_is_written(content: str) -> None:
    known = _known("DB_PASSWORD=ηλιοτρόπιο\nOTHER=1")
    assert _runs(known, "fs_write", path="a.json", content=content) is False
    assert _runs(known, "fs_write", path="a.txt", content="Ένα ηλιοτρόπιο στον κήπο") is True


def test_a_letter_that_json_writes_as_two_signs() -> None:
    known = _known("API_TOKEN=🔑Ab12Cd34Ef56\nOTHER=1")
    assert known.held_in({"content": json.dumps(["🔑Ab12Cd34Ef56"])})


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_a_key_goes_only_into_a_file_with_keys_that_holds_it(tmp_path: Path, encoding: str) -> None:
    (tmp_path / "δημόσιο").mkdir()
    (tmp_path / ".env").write_text(_ENV, encoding=encoding)
    (tmp_path / "δημόσιο/.env").write_text("OTHER=1\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text(_ENV, encoding="utf-8")
    known = _known(_ENV, root=tmp_path)

    def writes(path: str) -> bool | None:
        return _runs(known, "fs_write", root=tmp_path, path=path, content=f"TOKEN={_TOKEN}")

    def patches(*paths: str) -> bool | None:
        patch = "".join(f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n+{_TOKEN}\n" for path in paths)
        return _runs(known, "git_apply_patch", root=tmp_path, patch=patch)

    assert writes(".env") is True
    assert [writes(path) for path in ("δημόσιο/.env", "new/.env", "notes.txt")] == [False] * 3
    # Names count from the folder the session works in, but for a patch.
    content = {"content": f"TOKEN={_TOKEN}", "path": ".env"}
    there = {"root": tmp_path, "folder": "δημόσιο"}
    assert _runs(known, "fs_write", **there, **content) is False
    assert _runs(known, "fs_write", **there, **content, path_base="workspace_root") is True
    patch = f"--- a/.env\n+++ b/.env\n@@ -1 +1 @@\n+{_TOKEN}\n"
    assert _runs(known, "git_apply_patch", **there, patch=patch) is True
    assert patches(".env") is True
    assert patches(".env", "notes.txt") is patches(".env", "δημόσιο/.env") is False


@pytest.mark.parametrize(
    "name",
    ["SECRET_KEY_BASE", "SESSION_KEY", "JWT", "AUTH", "SALT", "DB_PASS_PROD", "PWD_ADMIN"]
    + ["PASSWORD_HASH", "signingKey", "#API_AUTH", "export TOKEN_2"],
)
def test_a_name_can_hold_the_word_anywhere(name: str) -> None:
    known = _known(f"{name}=Sonnenblume\nOTHER=1")
    assert _runs(known, "shell_run", command="login --password=Sonnenblume") is False


@pytest.mark.parametrize(
    "line",
    ["MAX_TOKENS=4096", "TOKEN_LIMIT=4096", "AUTH_TYPE=basic", "PASSWORD_MIN_LENGTH=12"]
    + ["SESSION_TOKEN_TTL_SECONDS=3600", "AUTHOR=Zoë", "KEYBOARD=qwertz", "# Auth: δες README"],
)
def test_a_name_can_tell_about_a_key(line: str) -> None:
    value = line.replace(":", "=").partition("=")[2].strip()
    assert _runs(_known(f"{line}\nOTHER=1"), "fs_write", content=f"x={value}") is True


def test_a_password_that_is_also_the_name_of_a_folder(tmp_path: Path) -> None:
    (tmp_path / "ήλιος").mkdir()
    (tmp_path / "κλειδιά").mkdir()
    (tmp_path / "κλειδιά/tls4Kx9Qm2Zp.pem").write_text("x", encoding="utf-8")
    text = "DB_PASSWORD=ήλιος\nTLS_KEY=κλειδιά/tls4Kx9Qm2Zp.pem\n"
    known = _known(text, root=tmp_path)
    assert _runs(known, "shell_run", command="login --password=ήλιος") is False
    assert _runs(known, "shell_run", command="ls κλειδιά/tls4Kx9Qm2Zp.pem") is True


_SITES_AND_APPS = [
    ("web_search", "builtin", "query"),
    ("web_fetch", "builtin", "url"),
    ("browser_type", "builtin", "text"),
    ("find_apps", "builtin", "query"),
    ("mcp__any__send", "mcp", "body"),
    ("anything", "connector", "text"),
    ("own_tool", "custom_tool", "text"),
]


@pytest.mark.parametrize(("name", "kind", "field"), _SITES_AND_APPS)
def test_what_leaves_this_computer_tells_no_key_and_little_else(name, kind, field) -> None:
    webhook = "https://hooks.example/services/T01/B02/abcDEFghiJKLmno"
    known = _known(
        f"DB_PASSWORD=ήλιος\nNOTE=correct horse battery staple\nLICENCE=ABCD-EFGH-IJKL-MNOP\n"
        f"KENNWORT=Sonnenblume!7\nWEBHOOK={webhook}\nSTAGE=παραγωγή\nWORKERS=12\n"
        "LANG=en_US.UTF-8\nREGION=eu-west-1\nAPP_URL=http://localhost:3000/api\n"
    )

    def goes(text: str, written: str = "") -> bool | None:
        return _runs(known, name, kind=kind, written=written, **{field: text})

    for told in (
        "https://e.example/ήλιος",
        "what is ήλιος",
        "correct horse battery staple",
        "ABCD-EFGH-IJKL-MNOP",
        "Sonnenblume!7",
        webhook,
    ):
        assert goes(f"x {told}") is False, told
    for ordinary in ("παραγωγή", "12", "en_US.UTF-8", "eu-west-1", "http://localhost:3000/api"):
        assert goes(f"x {ordinary}") is True, ordinary
    assert goes("ηλιοστάσιο") is True
    # What the person wrote is no news, but a password stays here.
    assert goes(webhook, written=f"Στείλε το στο {webhook}") is True
    assert goes("ήλιος", written="Ο κωδικός είναι ήλιος") is False


def test_a_call_that_stays_here_may_hold_what_is_no_key() -> None:
    known = _known("NOTE=correct horse battery staple\nOTHER=1")
    assert _runs(known, "fs_write", content="correct horse battery staple") is True


def test_a_search_with_a_password_does_not_go_out(engine) -> None:
    (result,) = _run(
        engine,
        ("web_search", {"query": "τι σημαίνει postgres"}),
        request="Ψάξε το",
        answer="Δεν γίνεται.",
    )
    assert json.loads(result)["error_code"] == "key_in_call"


_WITHOUT_ITS_OWN_NAME = [
    ("secret.txt", "Ήλιος2024\n"),
    ("secret.txt", "Παλιός κωδικός\nΉλιος2024\n"),
    ("secrets.json", '{"host":"db1.example","password":"Ήλιος2024"}'),
    ("secrets.json", '{"password":"Ήλιος2024","password":"x"}'),
    ("secrets.json", '{"passwords":{"Άννα":"Ήλιος2024"}}'),
    ("secrets.json", '[{"name":"password","value":"Ήλιος2024","stage":"x"}]'),
    ("secrets.json", '{"host":"db1.example","db":{"port":5432,"password":"Ήλιος2024","na'),
    ("secrets.json", '{"key":"DB_PASSWORD","value":"Ήλιος2024","stage":"x"}'),
    ("secrets.yml", "name: DB_PASSWORD\nvalue: Ήλιος2024\n"),
    ("secrets.yml", "env:\n  - name: DB_PASSWORD\n    value: Ήλιος2024\n  - name: STAGE\n"),
    ("secrets.yml", "passwords:\n- Ήλιος2024\n"),
    ("secrets.yml", "passwords:\n  Άννα:\n    Ήλιος2024\n"),
    ("secrets.yml", "password: |\n  Ήλιος2024\n"),
    ("secrets.yml", "db: {user: Άννα, password: Ήλιος2024}\n"),
    ("secrets.toml", 'passwords = [\n  "x",\n  "Ήλιος2024",\n]\n'),
    ("secrets.toml", 'db = { user = "Άννα", password = "Ήλιος2024" }\n'),
    ("secrets.toml", '[passwords]\nshop = "Ήλιος2024"\n'),
    ("secrets.csv", "user,password\nΆννα,Ήλιος2024\n"),
]


@pytest.mark.parametrize(("name", "text"), _WITHOUT_ITS_OWN_NAME)
def test_a_value_is_a_key_unless_a_name_of_its_own_says_otherwise(engine, name, text) -> None:
    (engine.workspace / name).write_text(text, encoding="utf-8")
    _read, searched, written = _run(
        engine,
        ("fs_read", {"path": name}),
        ("web_search", {"query": "τι είναι Ήλιος2024"}),
        ("fs_write", {"path": "σημειώσεις.txt", "content": "εδώ: Ήλιος2024"}),
        request="Ψάξε το",
        answer="Δεν γίνεται.",
    )
    assert json.loads(searched)["error_code"] == json.loads(written)["error_code"] == "key_in_call"
    assert not (engine.workspace / "σημειώσεις.txt").exists()
    assert "Ήλιος2024" not in _saved(engine)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('{"host":"db1.example","password":"Ήλιος2024"}', "db1.example"),
        ('{"auth":"token","host":"db1.example","port":5432}', "db1.example"),
        ('{"host":"db1.example","password":"secret"}', "db1.example"),
        ("hosts:\n  - db1.example\npassword: x9\n", "db1.example"),
        ("passwords:\n- x9\nhost: db1.example\n", "db1.example"),
        ('hosts = [\n  "db1.example",\n]\npassword = "x9"\n', "db1.example"),
        ("[default]\nhost = db1.example\npassword = x9\n", "db1.example"),
        ("AUTH_METHOD=client_secret_post\nHOST=db1.example\nSTAGE=x\n", "db1.example"),
        ("description: |\n  Το κατάστημα της Άννας\npassword: x9\n", "Το κατάστημα της Άννας"),
        ("DB_PASSWORD=\n# Ρυθμίσεις παραγωγής\nHOST=a\n", "DB_PASSWORD=\n# Ρυθμίσεις παραγωγής"),
    ],
)
def test_a_value_behind_a_name_of_its_own_is_no_key(text: str, value: str) -> None:
    assert _runs(_known(text, "secret_file"), "fs_write", content=f"x {value}") is True


def _known_from_a_command(command: str, printed: str, folder: Path) -> ValuesInCalls:
    known = ValuesInCalls()
    result = {"stdout": printed}
    boundary = sensitive_output_boundary(
        printed_secrets(result, key_files_named([command], [folder]))
    )
    known.learn(
        boundary.values, boundary, folders=[folder], written="", printed=printed_text(result)
    )
    return known


def test_a_value_that_a_command_printed_alone_is_a_key(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("KENNWORT=Ήλιος2024\nWORKERS=12\n", encoding="utf-8")
    alone = _known_from_a_command("cut -d= -f2 .env", "Ήλιος2024\n12\n", tmp_path)
    assert _runs(alone, "web_search", query="τι είναι Ήλιος2024") is False
    assert _runs(alone, "fs_write", content="εδώ: Ήλιος2024") is False
    assert _runs(alone, "fs_write", content="WORKERS=12") is True
    named = _known_from_a_command("cat .env", "KENNWORT=Ήλιος2024\nWORKERS=12\n", tmp_path)
    assert _runs(named, "fs_write", content="εδώ: Ήλιος2024") is True


def test_a_printed_value_is_a_key_by_the_name_beside_it(tmp_path: Path) -> None:
    text = "name: DB_PASSWORD\nvalue: Ήλιος2024\n"
    (tmp_path / "secrets.yml").write_text(text, encoding="utf-8")
    known = _known_from_a_command("cat secrets.yml", text, tmp_path)
    assert _runs(known, "web_search", query="τι είναι Ήλιος2024") is False


@pytest.mark.parametrize("line", ["κωδικός{}ήλιος", "'κωδικός'{}ήλιος", "Passwort für{}= Sonne"])
def test_a_long_run_of_spaces_in_a_line_takes_no_long_time(line: str) -> None:
    text = f"API_KEY=abc\n{line.format(' ' * 100_000)}\n"
    started = time.process_time()
    assert "abc" in set(keys_by_place(text))
    assert time.process_time() - started < 5


def test_a_long_file_of_settings_is_read_in_one_go() -> None:
    lines = {
        count: "\n".join(f"NAME_{n}=wert{n}x{n * 7}" for n in range(count)) for count in (600, 6000)
    }

    def seconds(count: int) -> float:
        started = time.process_time()
        _known(lines[count])
        return time.process_time() - started

    # Ten times the lines take about ten times as long, and no hundred times.
    assert seconds(6000) < 20 * max(seconds(600), 0.005)


@pytest.mark.parametrize(
    "content",
    [
        "**Password:** `ήλιος`",
        "- **DB password** (δοκιμή): ήλιος",
        "| `DB_PASSWORD` | `ήλιος` |",
        "| Name | Password |\n|---|---|\n| Άννα | ήλιος |",
        "user,password\nΆννα,ήλιος",
        "The password is ήλιος",
        "Password for the shop: ήλιος.",
        "password是ήλιος",
        "Password：ήλιος",
        "## Password\n\nήλιος\n",
        "Password:\n```\nήλιος\n```\n",
        "password:\n  ήλιος",
        "passwords:\n  - x\n  - ήλιος",
        "- name: DB_PASSWORD\n  value: ήλιος",
        'db = { user = "x", password = "ήλιος" }',
        '{"passwords": {"Άννα": "ήλιος"}}',
        'password: str = "ήλιος"',
        'process.env.DB_PASSWORD || "ήλιος"',
        "${DB_PASSWORD:-ήλιος}",
        'setPassword("ήλιος")',
        "<password>ήλιος</password>",
        "curl -u Άννα:ήλιος https://x.example",
        "https://x.example/?password=ήλιος&a=1",
    ],
)
def test_an_everyday_password_counts_wherever_it_stands_as_one(content: str) -> None:
    known = _known("DB_PASSWORD=ήλιος\nOTHER=1")
    assert _runs(known, "fs_write", path="a.md", content=content) is False


def test_an_everyday_password_counts_in_any_argument() -> None:
    known = _known("DB_PASSWORD=ήλιος\nOTHER=1")
    assert _runs(known, "shell_run", env=[{"name": "DB_PASSWORD", "value": "ήλιος"}]) is False
    # What a tool calls its arguments says nothing about the one beside it.
    assert _runs(known, "fs_grep", pattern="password", path="ήλιος") is True


@pytest.mark.parametrize(
    "content",
    [
        "image: postgres:16",
        "services:\n  db:\n    image: postgres\n    environment:\n"
        "      POSTGRES_PASSWORD: ${DB_PASSWORD}\n      POSTGRES_USER: postgres\n",
        '{"port": 3000, "cors": true, "auth": true, "retries": 12}',
        "docker run -e POSTGRES_PASSWORD=$DB_PASSWORD postgres",
        "PGPASSWORD=$DB_PASSWORD psql -U postgres",
        "mysql -upostgres",
        "postgres://postgres@localhost/shop",
        "Set DB_PASSWORD for the postgres user in .env.",
        "if user.password:\n    connect('postgres')\n",
        "interface X {\n  password: string;\n  db: 'postgres';\n}",
        "POSTGRES_PASSWORD_FILE=postgres",
    ],
)
def test_an_everyday_word_is_no_key_anywhere_else(content: str) -> None:
    known = _known("DB_PASSWORD=postgres\nUSE_AUTH=true\nOTHER_TOKEN=12\n")
    assert _runs(known, "fs_write", path="a.yml", content=content) is True


def test_what_is_saved_of_a_call_holds_no_value_of_the_file(engine) -> None:
    text = "FROM postgres:16\nENV STAGE=production\n"
    _run(
        engine,
        ("fs_write", {"path": "app/Dockerfile", "content": text}),
        ("fs_read", {"path": "app/Dockerfile"}),
        request="Φτιάξε ένα Dockerfile",
        answer="Έτοιμο.",
    )

    def called(messages: list[dict[str, Any]]) -> str:
        return json.dumps([m.get("tool_calls") for m in messages], ensure_ascii=False)

    # In the running chat a call stays as it was written: a message that changes later costs the
    # provider's cache and the thinking that it signed.
    right_after, later = map(called, engine.model_for_test.requests[-2:])
    assert "STAGE=production" in right_after and "STAGE=production" in later
    kept = [
        line
        for line in _saved(engine).splitlines()
        if json.loads(line)["type"] in {"tool_call", "assistant_message"}
    ]
    # "app" is a value too, but it is the folder that the file lies in.
    assert sum("app/Dockerfile" in line for line in kept) == 4
    assert not any("production" in line or "postgres" in line for line in kept)


def test_a_key_that_the_call_brings_may_go_into_every_file_with_keys(engine) -> None:
    results = _run(
        engine,
        _replace("WORKERS=99", "DB_PASSWORD=Ήλιος!2024"),
        _replace("DB_PASSWORD=postgres", "DB_PASSWORD=Ήλιος!2024"),
        ("fs_write", {"path": "server/.env", "content": "DB_PASSWORD=Ήλιος!2024\n"}),
        ("fs_write", {"path": "σημειώσεις.txt", "content": "Ήλιος!2024"}),
        ("web_search", {"query": "Ήλιος!2024"}),
        ("fs_write", {"path": "server/.env", "content": f"API_TOKEN={_TOKEN}\n"}),
        request="Ο νέος κωδικός είναι Ήλιος!2024",
        answer="Έτοιμο.",
    )
    refused = ["key_in_call" in result for result in results]
    assert refused == [False, False, False, True, True, True], results
    # The model is told why, also where the file is one with keys.
    assert "never passed on" in json.loads(results[-1])["error"]
    assert "Ήλιος!2024" not in _saved(engine).replace("Ο νέος κωδικός είναι Ήλιος!2024", "")


def test_a_key_that_was_read_is_not_one_that_a_call_brings(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(_ENV, encoding="utf-8")
    known = _known(_ENV, root=tmp_path)
    boundary = SensitiveToolBoundary(sensitive=True, categories=("environment_file",))
    given = taints_of_text([f"API_TOKEN={_TOKEN}"])
    known.learn(given, boundary, folders=[tmp_path], written="", given=True)
    content = f"API_TOKEN={_TOKEN}"
    assert _runs(known, "fs_write", root=tmp_path, path="new/.env", content=content) is False
