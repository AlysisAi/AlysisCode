"""A password that a command prints is hidden like one that a file tool read."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from alysis_code.agent.printed_secrets import key_files_named, printed_secrets
from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.surface import ApprovalDecision
from alysis_code.surface.noop_surface import NoopSurface

_KEY = "mond-8842-ente"
_WORD = "sömmerlich"
_SETTINGS = f"MODUS=production\nDB_PASSWORD={_KEY}\nPASSWORT={_WORD}\nPORT=8080\n"


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "laden"
    (root / "unter").mkdir(parents=True)
    (root / ".env").write_text(_SETTINGS, "utf-8")
    (root / "unter" / ".env.local").write_text(_SETTINGS, "utf-8")
    return root


def _secrets(command: str, printed: str, root: Path) -> set[str]:
    return printed_secrets({"cmd": command, "stdout": printed}, key_files_named([command], [root]))


@pytest.mark.parametrize(
    ("command", "printed"),
    [
        ("cat .env", _SETTINGS),
        ("type .\\.env" if os.name == "nt" else "cat ./.env", _SETTINGS),
        ("cat .e*", _SETTINGS),
        ("cd unter && cat .env.local", _SETTINGS),
        ("cat -n '.env'", f"     3\tPASSWORT={_WORD}\n"),
        ("grep -n PASS .env", f"3:PASSWORT={_WORD}\n"),
        ("grep -rn PASS .", f"./.env:3:PASSWORT={_WORD}\n"),
        ("findstr /s PASS *", f"unter\\.env.local:PASSWORT={_WORD}\r\n"),
        ("Get-ChildItem -Recurse | Select-String PASS", f"C:\\laden\\.env:3:PASSWORT={_WORD}\r\n"),
        ("cat .{env,npmrc}", _SETTINGS),
        ("cat $PWD/.env", _SETTINGS),
        ("type %CD%/.env", _SETTINGS),
        ("cut -d= -f2 .env", f"production\n{_KEY}\n{_WORD}\n"),
        ("python -c \"print(open('.env').read())\"", _SETTINGS),
    ],
)
def test_what_a_command_prints_of_a_file_with_keys_is_known(
    project: Path, command: str, printed: str
) -> None:
    assert _WORD in _secrets(command, printed, project)


@pytest.mark.parametrize(
    "command", ["cat unter/'.env'", 'cat "unter"/.env', 'cat unter/.e"n"v', "cat 'unter'/'.e'*"]
)
def test_a_name_that_stands_partly_in_quotes_is_one_word(project: Path, command: str) -> None:
    (project / "unter" / ".env").write_text("DB_PASSWORD=wintermond\n", "utf-8")
    assert "wintermond" in _secrets(command, "DB_PASSWORD=wintermond\n", project)


def test_a_key_counts_in_the_middle_of_an_output_too(project: Path) -> None:
    command = "docker compose --env-file .env up"
    assert _KEY in _secrets(command, f"Verbinde als anna mit {_KEY} ...\n", project)


def test_everyday_words_in_the_output_of_a_command_that_names_the_file_stay(project: Path) -> None:
    (project / ".env").write_text("NODE_ENV=test\nDB_PASSWORD=postgres\nPORT=8080\n", "utf-8")
    printed = (
        "12 test files, all passed on 8080\ntest\npostgres started\n.env: 3 lines\nladen/.env:12\n"
    )
    assert _secrets("test -f .env && npm test", printed, project) == set()


def test_a_number_of_lines_is_no_secret(project: Path) -> None:
    (project / ".env").write_text("LIMIT=12\nPORT=808\n", "utf-8")
    assert _secrets("grep -c . .env", "12\n", project) == set()


def test_a_password_that_is_an_everyday_word_counts_where_a_value_stands(project: Path) -> None:
    (project / ".env").write_text("DB_PASSWORD=postgres\n", "utf-8")
    printed = "url: postgres://anna:postgres@db\n"
    assert _secrets("docker compose --env-file .env config", printed, project) == {"postgres"}


@pytest.mark.parametrize(
    "command", ['. ./.env; echo "pw $MAIL_PASS"', '. ./.env; echo "pw ${MAIL_PASS}!"']
)
def test_a_password_loaded_from_the_file_counts_wherever_it_is_printed(
    project: Path, command: str
) -> None:
    (project / ".env").write_text("MAIL_PASS=sommer\nNODE_ENV=test\n", "utf-8")
    assert _secrets(command, "pw sommer!\n12 test files\n", project) == {"sommer"}


@pytest.mark.parametrize(
    "printed",
    [
        '{\n  "DB_PASSWORD": "sommer"\n}\n',
        '{"DB_PASSWORD":"sommer"}\n',
        "OrderedDict({'DB_PASSWORD': 'sommer'})\n",
        "{\n  DB_PASSWORD: 'sommer'\n}\n",
        "array('DB_PASSWORD' => 'sommer')\n",
        "DB_PASSWORD   =   sommer\n",
        '{"text": "{\\"DB_PASSWORD\\": \\"sommer\\"}"}\n',
    ],
)
def test_a_password_in_another_notation_counts(project: Path, printed: str) -> None:
    (project / ".env").write_text("DB_PASSWORD=sommer\nMODUS=test\n", "utf-8")
    printed += "test\nder sommer: heiß\n"
    assert _secrets("docker compose --env-file .env config", printed, project) == {"sommer"}


@pytest.mark.parametrize(
    "command",
    [
        "find . -name .env -exec cat {} \\;",
        "find . -type f -name '.env*' | xargs cat",
        'find . -iname ".ENV" | xargs grep -h PASS',
        "grep -rh PASS . --include=.env",
        "rg --hidden --no-filename -g .env PASS",
        "cat **/.env",
        "Get-ChildItem -Recurse -Force -Filter .env | Get-Content",
    ],
)
def test_every_file_that_a_command_finds_by_its_name_is_looked_at(
    project: Path, command: str
) -> None:
    folder = project / "läden" / "nord" / "kasse"
    folder.mkdir(parents=True)
    (folder / ".env").write_text("DB_PASSWORD=wintermond\nMODUS=test\n", "utf-8")
    printed = "DB_PASSWORD=wintermond\nPORT=8080\n12 test files\n"
    known = _secrets(command, printed, project)
    assert "wintermond" in known
    assert "test" not in known


@pytest.mark.parametrize("name", [".env", "unter/.env", "läden/alt/.env.local"])
@pytest.mark.parametrize("command", ["git diff {}", "git log -p -- {}", "diff -u {} neu.txt"])
def test_a_patch_shows_what_stood_in_a_file_before(project: Path, command: str, name: str) -> None:
    git_name = f'"a/{name}"' if not name.isascii() else f"a/{name}"
    printed = (
        "commit 1f2e3d\nAuthor: anna\n\n    Neue Angaben\n\n"
        f"diff --git {git_name} {git_name}\nindex 1..2 100644\n--- {git_name}\n+++ /dev/null\n"
        "@@ -1,4 +1,3 @@ MAIL_PASSWORD=herbstlaub\n-PASSWORT=wintermond\n-KEY=ab12cd34ef\n"
        " API_TOKEN=frühling\n+LISTE=\n\\ No newline at end of file\n"
        "diff --git a/liste2.txt b/liste2.txt\n--- a/liste2.txt\n+++ b/liste2.txt\n"
        "@@ -1 +1 @@\n-wert=liste2-alt\n+wert=liste2-neu\n\ncommit 9a8b7c\n"
    )
    known = _secrets(command.format(name), printed, project)
    assert {"herbstlaub", "wintermond", "ab12cd34ef", "frühling"} <= known
    assert not [value for value in known if "liste2" in value or "commit" in value]


def test_a_search_goes_through_no_link(project: Path) -> None:
    outside = project.parent / "woanders"
    outside.mkdir()
    (outside / ".env.fremd").write_text(_SETTINGS, "utf-8")
    try:
        (project / "verweis").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this account can't make links")
    assert key_files_named(["find . -name .env.fremd | xargs cat"], [project]).found == set()


def test_a_file_that_is_gone_or_lies_in_a_container_is_known_by_its_lines(project: Path) -> None:
    printed = f"PASSWORT={_WORD}\nfertig\n"
    assert _WORD in _secrets("docker exec laden cat /app/.env", printed, project)
    assert "fertig" not in _secrets("docker exec laden cat /app/.env", printed, project)


@pytest.fixture()
def repository(tmp_path: Path) -> Path:
    """A project under git without a file with keys. Its names hold digits, as keys do."""
    root = tmp_path / "werkstatt"
    (root / "src" / "v2").mkdir(parents=True)
    (root / "src" / "v2" / "oauth2_client.py").write_text("x = 1\n", "utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", "utf-8")
    subject = "Neu: oauth2_client.py und src/v2/oauth2_client.py"
    (root / ".git" / "COMMIT_EDITMSG").write_text(f"{subject}\n", "utf-8")
    return root


@pytest.mark.parametrize(
    "command",
    [
        "find . -path ./.git -prune -o -name '*.py' -print",
        "find . -not -path '*/.git/*'",
        "find . -not -path './.git/*'",
        "find . -not -path './.git*'",
        "grep -rln x . --exclude-dir=.git",
        "tree -I '.git|node_modules'",
        "rm -f .git/index.lock && git add -A && git commit -m 'Erste Fassung'",
        "git commit -m 'Remove secret from log'",
        "pytest -k secrets",
        "[ -f .env ] && . ./.env; pytest",
        "docker exec laden cat /app/.env",
    ],
)
def test_paths_and_words_of_a_command_without_a_file_with_keys_stay(
    repository: Path, command: str
) -> None:
    printed = (
        "./src/v2/oauth2_client.py\noauth2_client.py\n create mode 100644 src/v2/oauth2_client.py\n"
        "src/v2/oauth2_client.py::test_login2 PASSED\nE   assert user == 'anna2024'\n"
        "[main 8d42610] Remove secret from log\n"
    )
    assert _secrets(command, printed, repository) == set()


def test_a_setting_of_a_missing_file_hides_no_path_and_no_short_word(repository: Path) -> None:
    lines = [
        "MODUS=test",
        "ZIEL=src",
        "START=src/v2/oauth2_client.py",
        "ZIEL2=./src/v2/neu2.py",
        'AUFRUF=start --name "main"',
    ]
    known = _secrets("[ -f .env ] && . ./.env; pytest", "\n".join(lines), repository)
    assert set(lines) <= known
    assert {"test", "src", "main"}.isdisjoint(known)
    assert not [value for value in known - set(lines) if "src/v2" in value]


def test_what_a_missing_file_holds_is_known_by_name_or_length(repository: Path) -> None:
    printed = (
        f"DB_PASSWORD=kater\nPASSWORT='{_WORD}'\nSCHLUESSEL=ab/cd+12345=\nZEICHEN=/9jAb+12345=\n"
    )
    known = _secrets("docker exec laden cat /app/.env", printed, repository)
    assert {"kater", _WORD, "ab/cd+12345=", "/9jAb+12345="} <= known


def test_an_older_version_of_a_file_with_keys_is_known_by_every_line(repository: Path) -> None:
    (repository / "secrets.yml").write_text("zugang: neu\n", "utf-8")
    printed = f"zugang:\n  schluessel: {_KEY}\n  password: {_WORD}\n"
    for command in ("git show HEAD:secrets.yml", "git show HEAD~2:config/secrets.yml | head"):
        assert {_KEY, _WORD} <= _secrets(command, printed, repository)


def test_the_lines_of_a_folder_with_keys_are_known(repository: Path) -> None:
    url = "https://anna:mond8842ente@git.example/laden.git"
    (repository / ".git" / "config").write_text(f'[remote "origin"]\n\turl = {url}\n', "utf-8")
    for printed in (f"\turl = {url}\n", f"origin\t{url} (fetch)\n"):
        assert "mond8842ente" in _secrets("cat .git/*; git remote -v", printed, repository)


def test_a_file_that_is_named_in_a_folder_with_keys_counts_with_all_of_them(
    repository: Path,
) -> None:
    (repository / ".git" / "config").write_text("[http]\n\tvorsatz = ab12cd34ef\n", "utf-8")
    for command in ("cat .git/config", "cat ./.gi?/config"):
        assert "ab12cd34ef" in _secrets(command, "Vorsatz: x ab12cd34ef\n", repository)


class _Entries:
    """What "os.scandir" gives, noting when an entry is asked for what lies behind its link."""

    def __init__(self, entries: Any, looked: list[str]) -> None:
        self.entries, self.looked = entries, looked

    def __enter__(self) -> _Entries:
        return self

    def __exit__(self, *_: object) -> None:
        self.entries.close()

    def __iter__(self) -> Any:
        for entry in self.entries:

            def follows(*, follow_symlinks: bool = True, _path: str = entry.path) -> bool:
                self.looked.append(f"{_path}{os.sep}" if follow_symlinks else _path)
                return True

            yield SimpleNamespace(
                name=entry.name, path=entry.path, is_dir=follows, is_file=follows, stat=follows
            )


@pytest.mark.parametrize(
    "command",
    [
        "cat /net/fremd.example/$GEHEIM/.env",
        "cat /net/fremd.example/.env",
        "cat //fremd.example/x/.env",
        r"type \\fremd.example\%GEHEIM%\.env",
        r"type \\?\UNC\fremd.example\x\.env",
        "cd //fremd.example/x && cat .env",
        "cat $GEHEIM/.env",
        "cat verweis/.env",
        "cat */.env",
        "cat */.env*",
        "cat verweis/*",
        "cat ver*/unter/.env",
        "cat /dev/fd/../../net/fremd.example/.env",
        "cat /de[v]/.env",
        "cat /de[v]/*",
    ],
)
def test_nothing_outside_this_computer_is_looked_at(
    project: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    monkeypatch.setenv("GEHEIM", "tok123")
    (project / ".env").unlink()
    if "verweis" in command or "*" in command:
        (project / "unter" / ".env.local").unlink()
        try:
            (project / "verweis").symlink_to("/net/fremd.example", target_is_directory=True)
        except OSError:
            pytest.skip("this account can't make links")
    looked: list[str] = []
    for name in ("stat", "lstat", "open", "scandir", "listdir"):
        real = getattr(os, name)

        def seen(path: Any, *args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:
            looked.append(str(path))
            # Only "lstat" looks at the link itself.
            if _name != "lstat" and kwargs.get("follow_symlinks", True):
                looked.append(f"{path}{os.sep}")
            found = _real(path, *args, **kwargs)
            return _Entries(found, looked) if _name == "scandir" else found

        monkeypatch.setattr(os, name, seen)

    assert key_files_named([command], [project]).found == set()

    monkeypatch.undo()
    through = f"verweis{os.sep}"
    assert not [
        path
        for path in looked
        if any(sign in path for sign in ("fremd.example", "tok123", through))
        or path.startswith(("/net/", "/dev/", "/proc/", "/sys/"))
    ]


def test_a_pattern_finds_the_files_in_ordinary_folders(project: Path) -> None:
    (project / "größe [1]").mkdir()
    (project / "größe [1]" / ".env").write_text(f"PASSWORT={_WORD}\n", "utf-8")
    assert _WORD in _secrets("cat */.env", f"PASSWORT={_WORD}\n", project)
    assert _WORD in _secrets("cat .e*", f"PASSWORT={_WORD}\n", project / "größe [1]")


@pytest.mark.parametrize(
    "command",
    ["cat config/*", "cat config/*.yml", "head -n 9 config/sec*", "cat *fig/s*", "cat c*/*"],
)
def test_a_pattern_for_a_folder_finds_the_file_with_keys_in_it(project: Path, command: str) -> None:
    (project / "config").mkdir()
    for number in range(250):
        (project / "config" / f"a{number}.txt").write_text("x\n", "utf-8")
    (project / "config" / "secrets.yml").write_text("password: wintermond\nmodus: test\n", "utf-8")
    known = _secrets(command, "password: wintermond\n12 test files\n", project)
    assert "wintermond" in known
    assert "test" not in known


@pytest.mark.parametrize("above", ["projekte", ".alysis"])
def test_a_pattern_for_a_folder_takes_no_source_for_a_file_with_keys(
    project: Path, above: str
) -> None:
    folder = project / above / "laden2"
    folder.mkdir(parents=True)
    source = "def lies(name: str) -> str:\n    from .oauth2_client import x\n"
    for name in ("secrets.py", "secret.test.ts", "secrets.md", "haupt.py"):
        (folder / name).write_text(source, "utf-8")
    (project / ".env").write_text("MODUS=test\nLISTE=anna2024\n", "utf-8")
    for command in ("cat *", "cat *.*", "grep -c 'a.*b' *.py", "wc -l ./*"):
        known = printed_secrets(
            {"stdout": f"{source}anna2024"}, key_files_named([command], [folder])
        )
        assert known == set()
    if os.name != "nt":  # Only there "type *" prints a hidden file too.
        assert _secrets("cat *", "MODUS=test\nanna2024\n", project) == set()


def test_a_file_the_file_tools_may_not_read_stays_closed(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALYSIS_DESKTOP_CONTROL_PATHS", json.dumps([str(project / "unter")]))
    assert key_files_named(["cat unter/.env.local"], [project]).found == set()
    assert key_files_named(["cat .env"], [project]).found == {".env"}


@pytest.mark.parametrize("command", ["cat notizen.txt", "cat .env.example", "ls -la", "echo hallo"])
def test_a_command_that_names_no_file_with_keys_hides_nothing(project: Path, command: str) -> None:
    assert _secrets(command, _SETTINGS, project) == set()


def test_a_file_saved_as_utf_16_is_known(project: Path) -> None:
    (project / ".env").write_text(_SETTINGS, "utf-16")
    assert _WORD in _secrets("Get-Content .env", _SETTINGS, project)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_pipe_with_the_name_of_such_a_file_is_not_waited_for(project: Path) -> None:
    (project / ".env").unlink()
    os.mkfifo(project / ".env")
    assert _secrets("cat .env", "hallo\n", project) == set()


def test_a_long_output_and_a_hostile_command_take_no_long_time(project: Path) -> None:
    (project / ".env").write_text(
        "".join(f"NAME_{n}=wert-{n}-{'ä' * 20}\n" for n in range(5_000)), "utf-8"
    )
    started = time.perf_counter()
    _secrets("cat .env " + "*/" * 5_000 + ".env " + "a: " * 20_000, "x: y=z " * 20_000, project)
    _secrets("cat .env", "a:" * 50_000 + "\n" + "9" * 50_000 + "\n" + ":\n" * 20_000, project)
    assert time.perf_counter() - started < 15


def test_a_long_document_with_many_folders_and_names_is_looked_at_in_part(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = project
    for name in "abcdefghij":
        folder = folder / name
        folder.mkdir()
    command = "cat > hilfe.md <<'EOF'\n" + "".join(
        [f"cd {name}\n" for name in "abcdefghij"]
        + [f"siehe dienste/d{number}/.env und dienste/d{number}/.e?v\n" for number in range(900)]
    )
    looked: list[str] = []
    is_link = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda path: looked.append(str(path)) or is_link(path))

    files = key_files_named([command + "EOF\ncat .env"], [project])

    monkeypatch.undo()
    assert ".env" in files.found  # The folder of the command itself comes first.
    assert len(looked) < 300_000


class _Surface(NoopSurface):
    def request_approval(self, request: Any) -> ApprovalDecision:
        return ApprovalDecision(True)


class _Client:
    """Runs the given calls, then repeats what the last results showed."""

    model = "test-model"
    temperature = 0.0

    def __init__(self, calls: list[tuple[str, dict[str, Any]]]) -> None:
        self.calls = list(calls)
        self.results: list[list[str]] = []

    def chat(self, *, messages: list[dict[str, Any]], **_kwargs: Any) -> LLMResponse:
        shown = [str(m.get("content")) for m in messages if m.get("role") == "tool"]
        self.results.append(shown)
        if self.calls:
            name, arguments = self.calls.pop(0)
            if arguments.get("process_id") == "":
                arguments = {**arguments, "process_id": json.loads(shown[-1])["process_id"]}
            call = ToolCall(id=f"call-{len(self.results)}", name=name, arguments=arguments)
            return LLMResponse(content="", tool_calls=[call], raw={})
        said = [word for word in (_KEY, _WORD) if any(word in text for text in self.results[1])]
        return LLMResponse(content=f"Gefunden: {', '.join(said)}.", tool_calls=[], raw={})


def _run(project: Path, calls: list[tuple[str, dict[str, Any]]]) -> tuple[_Client, Any, str]:
    logs = project.parent / "logs"
    session = create_session(
        cfg=AppConfig(model="test-model"),
        root=project,
        mode="fullaccess",
        yes=True,
        max_steps=6,
        no_log=False,
        session_log_dir_override=logs,
        api_key_override="override-key",
        surface=_Surface(),
    )
    client = _Client(calls)
    session.client = client  # type: ignore[assignment]
    try:
        session.run_turn("Was steht in .env?")
        messages = list(session.messages)
    finally:
        session.close()
    saved = "".join(p.read_text("utf-8", "replace") for p in logs.rglob("*") if p.is_file())
    return client, messages, saved


_PRINT = (
    f"\"{sys.executable}\" -c \"print(open('.env', encoding='utf-8').read()); print('fertig')\""
)


def test_the_model_sees_it_once_and_neither_chat_nor_answer_keep_it(project: Path) -> None:
    client, messages, saved = _run(
        project, [("shell_run", {"cmd": _PRINT}), ("fs_list", {"root_path": "."})]
    )

    assert _KEY in client.results[1][0]
    assert _KEY not in client.results[2][0]
    assert "fertig" in client.results[2][0]  # The rest of the output stays.
    assert json.loads(client.results[2][0])["exit_code"] == 0
    kept = json.dumps(messages, ensure_ascii=False) + saved
    assert _KEY not in kept
    assert _WORD not in kept and json.dumps(_WORD)[1:-1] not in kept
    assert str(messages[-1]["content"]).startswith("Gefunden: [redacted")
    assert "open('.env'" in json.dumps(messages, ensure_ascii=False)  # The command stays readable.


def test_a_path_that_a_command_printed_can_still_be_read(repository: Path) -> None:
    path = "src/v2/oauth2_client.py"
    skips = f"\"{sys.executable}\" -c \"print('{path}')\" ./.git '*/.git/*' .env secrets"

    client, messages, _ = _run(
        repository, [("shell_run", {"cmd": skips}), ("fs_read", {"path": path})]
    )

    assert "x = 1" in client.results[2][1]
    assert "[redacted" not in json.dumps(messages, ensure_ascii=False)


@pytest.mark.parametrize("tool", ["shell_run", "shell_background"])
def test_a_file_that_the_command_removes_after_printing_it(project: Path, tool: str) -> None:
    removes = _PRINT.replace("print('fertig')", "__import__('os').remove('.env')")
    then = {"process_id": "", "until": "process_exited", "wait_seconds": 30}
    calls = [(tool, {"cmd": removes})] + [("shell_wait", then)] * (tool == "shell_background")

    client, messages, saved = _run(project, calls)

    assert not (project / ".env").exists()
    assert any(_KEY in text for shown in client.results for text in shown)
    kept = json.dumps(messages, ensure_ascii=False) + saved
    assert not [word for word in (_KEY, _WORD, json.dumps(_WORD)[1:-1]) if word in kept]


def test_the_output_of_a_command_in_the_background_is_no_exception(project: Path) -> None:
    client, messages, saved = _run(
        project,
        [
            ("shell_background", {"cmd": _PRINT}),
            ("shell_wait", {"process_id": "", "until": "process_exited", "wait_seconds": 30}),
        ],
    )

    assert any(_KEY in text for shown in client.results for text in shown)
    assert _KEY not in json.dumps(messages, ensure_ascii=False) + saved


def test_a_long_output_is_kept_without_it_too(project: Path) -> None:
    (project / ".env").write_text(f"PASSWORT={_WORD}\n", "utf-8")
    long = _PRINT.replace("print('fertig')", "print('Zeile\\n' * 9_000)")

    client, messages, saved = _run(project, [("shell_run", {"cmd": long})])

    assert '"offloaded":true' in client.results[1][0]
    kept = json.dumps(messages, ensure_ascii=False) + saved
    assert _WORD not in kept and json.dumps(_WORD)[1:-1] not in kept


def test_the_output_of_a_check_counts_too(project: Path) -> None:
    result = {"command_results": [{"command": "make check", "output": f"PASSWORT={_WORD}\n"}]}
    assert _WORD in printed_secrets(result, key_files_named(["make check ENV=.env"], [project]))


@pytest.mark.parametrize(
    ("command", "printed", "hidden"),
    [
        (
            "docker exec laden cat config/secrets.yml",
            "datenbank:\n  password: sommerfest\n  host: db1",
            "sommerfest",
        ),
        (
            "ssh laden cat .aws/credentials",
            "[default]\naws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        ),
        ("ssh laden cat .env.json", '{\n  "password": "sommerfest",\n  "n": 30\n}', "sommerfest"),
        (
            "docker exec laden cat .npmrc",
            "//registry.example.org/:_authToken=npm_a1B2c3D4e5F6g7H8",
            "npm_a1B2c3D4e5F6g7H8",
        ),
        (
            "docker exec laden cat /root/.ssh/id_rsa",
            "-----BEGIN \u0050RIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEA\n",
            "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEA",
        ),
    ],
)
def test_keys_of_a_missing_file_of_any_kind_are_known(
    project: Path, command: str, printed: str, hidden: str
) -> None:
    files = key_files_named([command], [project])
    assert hidden in printed_secrets({"stdout": printed}, files)


@pytest.mark.parametrize(
    ("command", "printed"),
    [
        (
            "grep -rn password --exclude=.env src",
            "src/form.ts:3:  password: string;\nsrc/form.ts:9:password = form.password;",
        ),
        ("cat .env; cat src/form.ts", "  password: string;\n  const password = form.password;"),
        (
            "cat .env; cat src/form.py",
            "password = form.password\ntoken = getToken()\n"
            "password: str | None = None\npassword = form.password or default",
        ),
        (
            "cat .env; npm test",
            "✕ password: must be at least 8 characters\n"
            'Expected: "Password: must be at least 8 characters"\n'
            "ValidationError: password: too short\n"
            '{"error": "password: too short"}',
        ),
    ],
)
def test_a_name_in_a_sentence_or_a_program_tells_of_no_key(
    project: Path, command: str, printed: str
) -> None:
    (project / ".env").unlink(missing_ok=True)
    files = key_files_named([command], [project])
    assert files.missing and not printed_secrets({"stdout": printed}, files)


@pytest.mark.parametrize(
    "line",
    [
        "- password: sommerfest # neu",
        "password: 'sommerfest'",
        '{"user":"anna","password":"sommerfest"}',
        "//registry.example.org/:_password=sommerfest",
        "'password' => 'sommerfest',",
        "<password>sommerfest</password>",
        "Datenbank unter postgres://anna:sommerfest@db/shop",
    ],
)
def test_a_whole_setting_of_a_missing_file_is_still_known(project: Path, line: str) -> None:
    files = key_files_named(["docker exec laden cat config/secrets.yml"], [project])
    assert "sommerfest" in printed_secrets({"stdout": line}, files)


@pytest.mark.parametrize(
    "line",
    [
        "password: {}",
        "  - password: {}  # neu",
        "password = {}",
        "DB_PASSWORD: {}",
    ],
)
@pytest.mark.parametrize("phrase", ["correct horse battery staple", "ο κήπος, μια γάτα κι εγώ"])
def test_a_password_of_several_words_of_a_missing_file_is_known(
    project: Path, line: str, phrase: str
) -> None:
    files = key_files_named(["docker exec laden cat config/secrets.yml"], [project])
    printed = printed_secrets({"stdout": f"host: db\n{line.format(phrase)}\n"}, files)
    assert phrase in printed
    # The words themselves stay readable elsewhere.
    assert not {"correct", "horse", "κήπος", "db"} & printed
