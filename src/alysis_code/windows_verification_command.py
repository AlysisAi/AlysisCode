"""Recognize literal Windows verifier invocations without POSIX path escaping."""

from __future__ import annotations

import re
import shlex
import subprocess

from .shell_command_lexer import ShellDialect, split_simple_commands

_EXECUTABLE = re.compile(
    r"""^\s*(?:&\s*)?(?:"[^"\r\n]+\.(?:exe|cmd)"|'[^'\r\n]+\.(?:exe|cmd)'|[^\s'"&|;<>]+\.(?:exe|cmd))(?=\s|$)""",
    re.IGNORECASE,
)
_SETTING = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)


def is_windows_verifier_command(command: str) -> bool:
    # Do not reinterpret ordinary POSIX commands or shell wrappers.
    return _EXECUTABLE.match(command) is not None


def split_windows_verifier_command(command: str) -> list[str] | None:
    """Accept one literal executable plus arguments; never evaluate shell syntax.

    PowerShell's initial call operator invokes a quoted executable. It is not
    a background operator. All other separators, redirects, substitutions and
    dynamic arguments remain unsupported, even with trusted command provenance.
    """
    return split_literal_windows_command(command, dialect="powershell")


def split_literal_windows_command(command: str, *, dialect: ShellDialect) -> list[str] | None:
    """The words of one program call, read as that shell reads them; ``None`` for all else."""
    text = command.strip()
    if dialect == "cmd" and any(char in text for char in "%!^"):
        return None
    if any(char in text for char in ("\n", "\r", "$", "`", "#")):
        return None
    if dialect == "powershell" and text.startswith("&"):
        text = text[1:].lstrip()
    # The shared lexer records separators before commands, not trailing ones.
    if not text or text[-1] in "&|;<>":
        return None
    commands = split_simple_commands(text, dialect=dialect, strict=True)
    if not commands or len(commands) != 1:
        return None
    parsed = commands[0]
    if parsed.separator_before or parsed.redirects:
        return None
    return list(parsed.words)


_PLAIN_WORD = re.compile(r"[\w./\\:=+@,-]+")
_PARAMETER = re.compile(r"-[A-Za-z][A-Za-z0-9]*")


def quote_windows_verifier_parts(parts: list[str]) -> str:
    from .windows_sandbox import powershell_literal

    # In quotes `-Path` is a value to PowerShell's own commands, no parameter.
    return "& " + " ".join(
        part if index and _PARAMETER.fullmatch(part) else "'" + powershell_literal(part) + "'"
        for index, part in enumerate(parts)
    )


def _quote_for_cmd(part: str) -> str:
    """``part`` as one word for cmd.exe too, which reads the line before the program does."""
    quoted = subprocess.list2cmdline([part])
    if quoted.startswith('"') or not any(char in part for char in "&|<>();,="):
        return quoted
    return '"' + part + "\\" * (len(part) - len(part.rstrip("\\"))) + '"'


def _words_after_settings(command: str) -> tuple[list[tuple[str, str]], list[str]]:
    """``NAME=value program words``, a form of POSIX shells only, taken apart."""
    if any(char in command for char in "\r\n$`;|&<>%^!"):
        return [], []
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split, lexer.commenters, lexer.escape = True, "", ""
    try:
        words = list(lexer)
    except ValueError:
        return [], []
    settings = []
    while words and (match := _SETTING.match(words[0])):
        settings.append((match[1], match[2]))
        words.pop(0)
    return settings, words


def _taken_apart(command: str, *, dialect: ShellDialect) -> tuple[list[tuple[str, str]], list[str]]:
    """The settings and words of a check that this Windows shell only takes in another spelling.

    Only for a program that is known by its name to check something: a script or a program at some
    path can be anything. Any other command stays the one that was written, so a text that no
    Windows shell runs doesn't become one that does.
    """
    from .verification_command_analysis import CUSTOM_CHECKER, analyze_verification_command

    if dialect == "posix":
        return [], []
    settings, words = _words_after_settings(command)
    if not (settings and words):
        settings = []
        quoted = command.lstrip()[:1] in {"&", "'", '"'} and is_windows_verifier_command(command)
        words = (split_windows_verifier_command(command) if quoted else None) or []
    if not words:
        return [], []
    # Of the words that would run: a POSIX reading of the text loses the backslashes of a path.
    analysis = analyze_verification_command(shlex.join(words), trusted=True)
    if analysis.command_family in {None, CUSTOM_CHECKER} or analysis.rejection_reason:
        return [], []
    return settings, words


def spelled_for_windows(command: str, *, dialect: ShellDialect) -> str:
    """The engine's own check in a form the running shell takes; all else as it is.

    Projects are looked through for their checks in one way on every system, which gives two forms
    that no Windows shell runs: a setting in front of the program, and in PowerShell a quoted
    program without its call operator (in cmd.exe one with it, or in single quotes).
    """
    settings, words = _taken_apart(command, dialect=dialect)
    program = join_command(words, dialect=dialect) if words else None
    if program is None:
        return command
    if dialect == "cmd":
        if any(char in value for _, value in settings for char in _UNSAFE_IN_CMD):
            return command
        return " & ".join([*(f'set "{name}={value}"' for name, value in settings), program])
    from .windows_sandbox import powershell_literal

    return "; ".join(
        [*(f"$env:{name}='{powershell_literal(value)}'" for name, value in settings), program]
    )


def readings_for_rules(command: str, *, dialect: ShellDialect) -> tuple[str, ...]:
    """Every text that rules about a check must judge: as written, as it runs, and its program."""
    spelled = spelled_for_windows(command, dialect=dialect)
    if spelled == command:
        return (command,)
    _settings, words = _taken_apart(command, dialect=dialect)
    # The rules know a command best by its plain words, without a quote that isn't needed.
    program = " ".join(word if _PLAIN_WORD.fullmatch(word) else shlex.quote(word) for word in words)
    return command, spelled, program


# Inside quotes as well, cmd.exe or the program reads something of its own from these.
_UNSAFE_IN_CMD = '%!^"\r\n'


def join_command(parts: list[str], *, dialect: ShellDialect) -> str | None:
    """``parts`` as the one line with which that shell starts the program with these words.

    ``None`` where a word can't be written so that it surely stays the word it is.
    """
    if dialect == "posix":
        return shlex.join(parts)
    # Windows PowerShell 5.1 hands a quote to a program without marking it.
    unsafe = _UNSAFE_IN_CMD if dialect == "cmd" else '"\r\n'
    if any(char in part for part in parts for char in unsafe):
        return None
    if dialect == "powershell":
        return quote_windows_verifier_parts(parts)
    return " ".join(_quote_for_cmd(part) for part in parts)
