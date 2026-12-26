"""A wildcard may not get round the rule that using a secrets file asks first.

Nor may that rule ask about everyday wildcards and search patterns, which are after no secret.
"""

from __future__ import annotations

import time

import pytest

from alysis_code.policy import evaluate_shell_command
from alysis_code.read_only_commands import is_read_only_command, names_credential_file

AIMED_AT_A_SECRET = [
    "cat .en?",
    "cat .env*",
    "cat .e*",
    "cat .*",
    "cat .???",
    "head -5 .[e]nv",
    "cat .[!a]nv",
    "cat ./.en?",
    "cat sub/.env.l*",
    "cat ~/.ss*/id_r*",
    "cat ~/.s?h/config",
    "ls ~/.ss*",
    "cat ~/.[a]ws/config",
    "cat ~/.aws/cred*",
    "cat ~/keys/id_r*",
    "cat ~/keys/id_?sa",
    "cat conf/secret?",
    "cat conf/secrets.*",
    "cat certs/*.pem",
    "cat certs/server.p?m",
    "cat certs/server.pe*",
    "cat keys/service-account-*",
    "cat ~/.net*",
    "cat ~/.git*",
    "cat .gi?/config",
    "grep -r token ~/.kub*",
    # Sets of signs, in every way that shells write them.
    "cat .e[^a]v",
    "cat .[[:lower:]]nv",
    "cat .[^[:digit:]_]nv",
    "cat ./secret[!]a].json",
    "cat ~/.ss[[=h=]]/config",
    "cat certs/server.[k][[.e.]]y",
]

ONLY_LOOKS = [
    "ls src/s* src/c* src/a*",
    "ls src/auth* src/service* src/*config*",
    "cat src/service*.ts",
    "cat docs/s*.txt",
    "cat config/*.y*ml",
    "cat package*.json",
    "ls *.js* ./*.p* src/*.k*",
    "wc -l src/**/*.ts*",
    "ls .git*",
    "git log --oneline -- 'src/a*'",
    'grep -rn "api/.*" src',
    'grep -rnE "https?://.*" src',
    "grep -rn 'process\\.env\\.[A-Z_]*' src",
    'grep -n "src/.*\\.ts" tsconfig.json',
    "grep -n 'error.*' app.log",
    "rg -g '!.git*' foo src",
    "find . -name '*.git*' -prune -o -type f -print",
    "find . -regex '.*/test_.*'",
    "ls *.[ch] *.p[ly] log[0-9].txt src/[!_]*.py",
    "cat app/[slug]/page.tsx",
    "grep -rnE '\\.env[[:space:]]' src",
    "grep -rnE 'process\\.env\\[[^]]*\\]' src",
]

CHANGES_ORDINARY_FILES = [
    "zip -r build.zip . -x '*.git*' -x 'node_modules/*'",
    "tar czf app.tgz --exclude=./.git* .",
    "rsync -a --exclude='.git*' src/ dst/",
    "git add src/s* src/*.ts*",
    "cp src/s* /tmp/x/",
    "rm -f dist/*.js*",
    "npx prettier --write src/s*",
    "python -c 'print([1, 2])'",
]


@pytest.mark.parametrize("command", AIMED_AT_A_SECRET)
def test_a_wildcard_aimed_at_a_secret_file_asks_first(command: str) -> None:
    assert not is_read_only_command(command, dialect="posix")
    decision = evaluate_shell_command(command, dialect="posix")
    assert decision.needs_confirm and "credential file" in decision.reason


@pytest.mark.parametrize("command", ONLY_LOOKS)
def test_everyday_wildcards_and_search_patterns_stay_unasked(command: str) -> None:
    assert is_read_only_command(command, dialect="posix")
    assert not evaluate_shell_command(command, dialect="posix").needs_confirm


@pytest.mark.parametrize("command", CHANGES_ORDINARY_FILES)
def test_an_everyday_wildcard_is_no_reason_for_a_check(command: str) -> None:
    assert not evaluate_shell_command(command, dialect="posix").needs_confirm


@pytest.mark.parametrize(
    ("command", "asks"),
    [
        ("Get-Content .en?", True),
        # PowerShell's commands fill in a quoted wildcard too.
        ("Get-Content '.en?'", True),
        ("Get-Content ~\\.ss?\\id_rs?", True),
        ("Get-Content certs\\*.pem", True),
        ("Get-Content src\\s*.ts", False),
        ("Get-ChildItem .\\*config*", False),
        ("Select-String -Path src\\*.ts -Pattern 'api/.*'", False),
        ("Select-String -Path src\\*.js -Pattern 'process\\.env\\.[A-Z_]*'", False),
    ],
)
def test_powershell_is_judged_the_same(command: str, asks: bool) -> None:
    assert is_read_only_command(command, dialect="powershell") is not asks
    assert evaluate_shell_command(command, dialect="powershell").needs_confirm is asks


def test_a_wildcard_in_a_file_that_is_read_in_asks_too() -> None:
    assert not is_read_only_command("cat < .en?", dialect="posix")
    assert is_read_only_command("cat < notes*", dialect="posix")


@pytest.mark.parametrize(
    "word",
    [
        "./" + "*a" * 20_000,
        "./" + "[" * 4_000 + "*",
        "/".join(f"a{index}*" for index in range(20_000)),
        "/".join(f"a{index}*" for index in range(700)),
        "./" + "/".join("*a" * 100 for _ in range(20)),
        "./" + "*.p" * 80,
        "./" + "/".join("]" + "[[:" * 80 for _ in range(16)),
    ],
    ids=["one part", "brackets", "20000 parts", "700 parts", "long parts", "dots", "sets"],
)
def test_a_very_long_wildcard_is_judged_at_once(word: str) -> None:
    started = time.process_time()
    names_credential_file(word)
    assert time.process_time() - started < 0.5


def test_a_wildcard_too_long_to_search_asks_if_the_shell_fills_it_in() -> None:
    assert names_credential_file("./" + "*a" * 20_000)
    assert not evaluate_shell_command("python -c '" + "x = [1] * 2; " * 500 + "'").needs_confirm
