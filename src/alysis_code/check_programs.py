"""Which test runners and code checkers of the common languages a command starts.

Each program here ends with a failure code when a test fails or the code is wrong. The table
only says what a command is. Whether it may run, and whether its tests really ran, is decided
where the command runs.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import PurePosixPath

# Programs that only run tests: the command alone says so.
_TEST_PROGRAMS = {
    "ava": "ava",
    "bats": "bats",
    "behat": "behat",
    "codecept": "codeception",
    "ctest": "ctest",
    "cucumber": "cucumber",
    "jasmine": "jasmine",
    "jest": "jest",
    "mocha": "mocha",
    "nox": "nox",
    "pest": "pest",
    "phpunit": "phpunit",
    "prove": "prove",
    "rspec": "rspec",
    "tox": "tox",
    "vitest": "vitest",
}
# Programs that read the code and fail on a fault in it, without running it.
_CODE_CHECKERS = {
    "basedpyright": "basedpyright",
    "eslint": "eslint",
    "flake8": "flake8",
    "mypy": "mypy",
    "phpstan": "phpstan",
    "psalm": "psalm",
    "pylint": "pylint",
    "pyright": "pyright",
    "shellcheck": "shellcheck",
    "stylelint": "stylelint",
    "tsc": "tsc",
    "vue-tsc": "vue-tsc",
}
# Programs that do many things: their first word says which.
_TEST_WORDS = {
    "artisan": {"test"},
    "bazel": {"test"},
    "bun": {"test"},
    "composer": {"test"},
    "crystal": {"spec"},
    "cypress": {"run"},
    "dart": {"test"},
    "deno": {"test"},
    "django-admin": {"test"},
    "flutter": {"test"},
    "gleam": {"test"},
    "hatch": {"test"},
    "lein": {"test"},
    "manage.py": {"test"},
    "meson": {"test"},
    "playwright": {"test"},
    "rails": {"test", "test:all", "test:system"},
    "rake": {"check", "spec", "test"},
    "stack": {"test"},
    "swift": {"test"},
    "zig": {"test"},
}
_CHECK_WORDS = {
    "biome": {"check", "ci", "lint"},
    "cargo": {"clippy"},
    "dart": {"analyze"},
    "deno": {"check", "lint"},
    "flutter": {"analyze"},
    "go": {"vet"},
    "terraform": {"validate"},
    "ty": {"check"},
}
# Build programs take several goals in one command ("clean test").
_BUILD_GOALS = {
    "cabal": {"test": "cabal:test"},
    "gradle": {"check": "gradle:test", "test": "gradle:test"},
    "gradlew": {"check": "gradle:test", "test": "gradle:test"},
    "mvn": {"test": "maven:test", "verify": "maven:verify"},
    "mvnw": {"test": "maven:test", "verify": "maven:verify"},
    "ninja": {"check": "ninja:test", "test": "ninja:test"},
    "sbt": {"test": "sbt:test"},
    "xcodebuild": {"test": "xcodebuild:test"},
}
_STARTERS = {
    ("bundle", "exec"),
    ("composer", "exec"),
    ("npm", "exec"),
    ("pnpm", "exec"),
    ("yarn", "exec"),
}
# These run a program of the project named right after them.
_SHORT_STARTERS = {"bunx", "node", "npx", "php", "pnpm", "ruby", "yarn"}
_PYTHON = re.compile(r"py(?:thon(?:\d+(?:\.\d+)*)?)?")
_PROGRAM_SUFFIX = re.compile(r"\.(?:bat|cmd|exe|phar|ps1)$")
# The program lists, prints or repairs something, watches for changes or is told to leave tests out.
_NO_VERDICT = re.compile(
    r"--(?:collect-only|dry-run|fix|init|list|list-?tests|show-?config|showconfig|watch|watchall)"
    r"(?:=(?!false$).*)?"
    r"|-d(?:skiptests|maven\.test\.skip)(?:=(?!false$).*)?"
)

STATIC_CHECK_FAMILIES = frozenset(
    {*_CODE_CHECKERS.values()}
    | {f"{program}:{word}" for program, words in _CHECK_WORDS.items() for word in words}
)
NODE_FAMILIES = frozenset(
    {"ava", "biome:check", "biome:ci", "biome:lint", "bun:test", "cypress:run", "deno:check"}
    | {"deno:lint", "deno:test", "eslint", "jasmine", "jest", "mocha", "playwright:test"}
    | {"stylelint", "tsc", "vitest", "vue-tsc"}
)
_TEST_FAMILIES = frozenset(
    {*_TEST_PROGRAMS.values()}
    | {f"{program}:{word}" for program, words in _TEST_WORDS.items() for word in words}
    | {family for goals in _BUILD_GOALS.values() for family in goals.values()}
)

_NO_TESTS = re.compile(
    r"^\W*(?:"
    r"no tests? (?:files? |suites? )?(?:(?:were|was) )?(?:found|executed|ran|run)\b"
    r"|no (?:specs?|examples?) found\b"
    r"|executed 0 tests\b"
    r"|0 (?:examples|runs|specs|tests|passed|passing)\b"
    r"|tests:? +0(?: total)?\s*$"
    r"|.*\bresult: notests\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)
_SOME_TESTS = re.compile(
    r"\b[1-9]\d* (?:pass(?:ed|ing)?|examples?|runs|specs?|tests?)\b"
    r"|\bOK \([1-9]\d* tests?\b"
    r"|\btests[:=] ?[1-9]",
    re.IGNORECASE,
)


def _program(token: str) -> str:
    name = PurePosixPath(token.replace("\\", "/")).name.casefold()
    return _PROGRAM_SUFFIX.sub("", name)


def _started(parts: Sequence[str]) -> list[str]:
    """The command without what only starts it (``npx``, ``bundle exec``, ``php``)."""
    rest = list(parts)
    while len(rest) > 1:
        head, following = _program(rest[0]), rest[1].casefold()
        if (head, following) in _STARTERS:
            rest = rest[2:]
        elif head in _SHORT_STARTERS or _PYTHON.fullmatch(head):
            if following == "-m":
                rest = rest[1:]
            rest = rest[1:]
        else:
            break
        while rest and rest[0] in {"--", "--no", "--no-install", "--yes", "-y"}:
            rest = rest[1:]
    return rest


def check_program_family(parts: Sequence[str]) -> str | None:
    """The kind of check ``parts`` starts, or ``None`` when it is none of the known ones."""
    command = _started(parts)
    if not command:
        return None
    head = _program(command[0])
    arguments = [argument.casefold() for argument in command[1:]]
    if any(_NO_VERDICT.fullmatch(argument) for argument in arguments):
        return None
    words = [
        argument
        for before, argument in zip(["", *arguments], arguments, strict=False)
        # What follows -x is a goal the build leaves out.
        if not argument.startswith(("-", "+")) and before not in {"-x", "--exclude-task"}
    ]
    first = words[0] if words else ""
    if head in _TEST_PROGRAMS:
        # "vitest watch", "nox list": a word that is no path asks for something else.
        return (
            None
            if first in {"bench", "init", "list", "related", "watch"}
            else (_TEST_PROGRAMS[head])
        )
    if head in _CODE_CHECKERS:
        return _CODE_CHECKERS[head]
    if head == "cargo" and words[:2] == ["nextest", "run"]:
        return "cargo:test"
    if head == "zig" and words[:2] == ["build", "test"]:
        return "zig:test"
    if first in _TEST_WORDS.get(head, ()) or first in _CHECK_WORDS.get(head, ()):
        return f"{head}:{first}"
    goals = _BUILD_GOALS.get(head, {})
    # A goal can name its part of the project first: ":app:test".
    return next((goals[goal] for word in words if (goal := word.rsplit(":", 1)[-1]) in goals), None)


def no_test_ran(output: str) -> bool:
    """Whether a test runner's own summary says that it had nothing to run."""
    return bool(_NO_TESTS.search(output)) and not _SOME_TESTS.search(output)


def is_test_program_family(family: str | None) -> bool:
    return family in _TEST_FAMILIES
