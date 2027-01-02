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


@pytest.mark.parametrize("dialect", ["posix", "powershell", "cmd"])
@pytest.mark.parametrize(
    "name",
    [
        "HEAD:.env",
        ":.env",
        "HEAD~2:ρυθμίσεις/id_rsa",
        "main:id_rsa",
        "θέμα:.aws/credentials",
        ":0:.env",
        ":2:id_rsa",
        '"HEAD@{1 day ago}:.env"',
        '"HEAD^{/fix: it}:.env"',
        '":/fix it:secrets"',
    ],
)
def test_a_secret_file_of_a_commit_asks_like_the_file_itself(name, dialect):
    for command in (f"git show {name}", f"git cat-file -p {name}"):
        assert not is_read_only_command(command, dialect=dialect)


@pytest.mark.parametrize("dialect", ["posix", "powershell", "cmd"])
@pytest.mark.parametrize(
    "command",
    [
        "git log -L1,3:.env",
        "git log -L :κλειδί:.env",
        "git log -p -- id_rsa",
        "git show HEAD -- credentials",
        'git diff HEAD -- ":(literal).env"',
        'git diff HEAD -- ":(top,icase)id_rsa"',
        "git grep . HEAD:.env",
        "git grep . HEAD~1:id_rsa",
        "git grep -e . HEAD -- id_rsa",
        'git grep . -- ":(literal).env"',
    ],
)
def test_a_secret_file_named_in_gits_own_way_asks_too(command, dialect):
    assert not is_read_only_command(command, dialect=dialect)


@pytest.mark.parametrize("dialect", ["posix", "powershell", "cmd"])
def test_a_wildcard_that_git_fills_in_itself_asks_too(dialect):
    for path in (".en*", ":(top).en?", ":(top,icase)id_r[s]a", "ρυθμίσεις/.en*", ":/.en*"):
        for command in ("git diff HEAD --", "git log -p --", "git grep . --"):
            assert not is_read_only_command(f'{command} "{path}"', dialect=dialect), path
    for path in ("*.py", ":(glob)src/**", ":(top)s*", ":(exclude).en*"):
        assert is_read_only_command(f'git diff HEAD -- "{path}"', dialect="posix"), path


@pytest.mark.parametrize(
    "command",
    [
        "git show HEAD:app.py",
        "git show :0:app.py",
        "git log -L1,3:app.py",
        "git log -p -- app.py src",
        "git diff HEAD -- ':(literal)app.py'",
        "git diff HEAD -- . ':(exclude).env'",
        "git log --since '2026-01-01 10:00:00'",
        "git log --grep 'secrets: say which'",
        "git show HEAD:.env.example",
        "git show main:docs/εγχειρίδιο.md",
        "git log --format=%h:%s",
        "git log -L :main:app.py",
        "git log --grep 'fix: .env is read twice'",
        "git show 'HEAD:docs/secret plans.md'",
        "git diff -- . ':(exclude).env'",
        "git grep id_rsa",
        "git grep -n 'url: .env' -- src",
        "git grep id_rsa HEAD:src",
    ],
)
def test_other_files_of_a_commit_and_texts_with_a_colon_do_not_ask(command):
    assert is_read_only_command(command, dialect="posix")
