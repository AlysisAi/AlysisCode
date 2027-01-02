"""Shell commands that only look: the set no permission mode needs to ask about.

"Ask for approval" (``review``) runs these without asking and "Approve for me" (``auto``)
runs them without a review: a command that only reads changes nothing a person would need to
approve. Everything else keeps the mode's normal gate.

A command counts as read-only only when *every* part of it is provably read-only:

* it lexes cleanly (``shell_command_lexer``, strict): no ``$(…)``, backticks, script blocks,
  here-docs or grouping, whose contents this check would not see;
* every simple command in it (``a && b | c``) is on the list below, called by its bare name
  (``ls``, not ``./ls`` or ``C:\\tools\\ls.exe``), without an ``X=1`` environment prefix,
  and with arguments that keep it read-only (``find`` without ``-exec``/``-delete``,
  ``git branch`` without ``-D``, ``sed -n 5,20p`` but no other ``sed``);
* output goes to the terminal or a null device only (``2>&1``, ``>/dev/null``, ``2>nul``);
* no argument names a credential file (``.env``, ``~/.ssh/…``), which needs its own approval;
* no Git command in it takes plain files in some folder for a repository (see ``_GitFolders``).

Shell wrappers (``cmd /c …``, ``powershell -Command …``, ``bash -c …``) are judged by what they
run. The list is deliberately short: a missing command only means the mode's usual gate
applies, while a wrong entry would let a write run unasked.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from .command_deletes import _above_links, _absolute
from .sensitive_paths import git_names_secret_file, wildcard_can_name_sensitive_path
from .shell_command_lexer import (
    Redirect,
    ShellDialect,
    SimpleCommand,
    host_dialect,
    split_simple_commands,
    unwrap_shell_payload,
)
from .tools.fs import classify_sensitive_path

_MAX_DEPTH = 3
_NULL_SINKS = {"/dev/null", "nul", "nul:", "$null"}

# Read-only with any arguments (the universal checks still apply).
_ANY_ARGUMENTS = frozenset(
    {
        # POSIX tools
        "basename",
        "cat",
        "cksum",
        "cmp",
        "column",
        "comm",
        "cut",
        "df",
        "diff",
        "dirname",
        "du",
        "echo",
        "egrep",
        "expand",
        "false",
        "fgrep",
        "fold",
        "grep",
        "groups",
        "head",
        "id",
        "ls",
        "md5sum",
        "nl",
        "nproc",
        "od",
        "pgrep",
        "printenv",
        "printf",
        "ps",
        "pwd",
        "readlink",
        "realpath",
        "rev",
        "sha1sum",
        "sha224sum",
        "sha256sum",
        "sha384sum",
        "sha512sum",
        "shasum",
        "stat",
        "strings",
        "tac",
        "tail",
        "test",
        "tr",
        "true",
        "type",
        "uname",
        "unexpand",
        "uptime",
        "wc",
        "whereis",
        "which",
        "whoami",
        "[",
        # cmd.exe built-ins and Windows tools
        "cd",
        "chdir",
        "dir",
        "findstr",
        "systeminfo",
        "tasklist",
        "ver",
        "vol",
        "where",
        # PowerShell cmdlets and their default aliases
        "compare-object",
        "convertfrom-json",
        "convertto-json",
        "format-list",
        "fl",
        "format-table",
        "ft",
        "format-wide",
        "fw",
        "gal",
        "gc",
        "gci",
        "gcm",
        "gdr",
        "get-alias",
        "get-childitem",
        "get-command",
        "get-computerinfo",
        "get-content",
        "get-culture",
        "get-date",
        "get-filehash",
        "get-help",
        "get-host",
        "get-item",
        "get-itemproperty",
        "get-location",
        "get-member",
        "get-module",
        "get-process",
        "get-psdrive",
        "get-service",
        "get-unique",
        "gi",
        "gl",
        "gp",
        "gps",
        "group-object",
        "gsv",
        "join-path",
        "measure",
        "measure-object",
        "out-string",
        "resolve-path",
        "rvpa",
        "select",
        "select-object",
        "select-string",
        "sls",
        "sort-object",
        "split-path",
        "test-path",
        "where-object",
        "write-host",
        "write-output",
    }
)

# Tools whose version or environment report is read-only: ``node --version``, ``go version``.
_VERSION_PROBE_TOOLS = frozenset(
    {
        "bun",
        "cargo",
        "clang",
        "clang++",
        "cmake",
        "conda",
        "deno",
        "docker",
        "dotnet",
        "g++",
        "gcc",
        "gem",
        "git",
        "go",
        "gradle",
        "java",
        "javac",
        "kubectl",
        "make",
        "mvn",
        "node",
        "npm",
        "npx",
        "perl",
        "php",
        "pip",
        "pip3",
        "pnpm",
        "poetry",
        "pwsh",
        "py",
        "python",
        "python3",
        "ruby",
        "rustc",
        "rustup",
        "terraform",
        "tsc",
        "uv",
        "yarn",
    }
)
_VERSION_PROBE_ARGUMENTS = frozenset(
    {"--version", "-version", "-v", "-V", "--info", "--list-sdks", "--list-runtimes"}
)
# Tools whose bare ``version`` subcommand only prints (elsewhere it can run a build target,
# a script named "version", or bump a package version).
_VERSION_SUBCOMMAND_TOOLS = frozenset({"cargo", "docker", "go", "kubectl", "terraform"})

_FIND_ACTIONS = frozenset(
    {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
)
_SED_PRINT_SCRIPT = re.compile(r"^(?:\d+|\$)(?:,(?:\d+|\$))?p$")
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_GIT_ANY_ARGUMENTS = frozenset(
    {
        "annotate",
        "blame",
        "cat-file",
        "check-attr",
        "check-ignore",
        "count-objects",
        "describe",
        "diff",
        "diff-files",
        "diff-index",
        "diff-tree",
        "for-each-ref",
        "grep",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge-base",
        "name-rev",
        "rev-list",
        "rev-parse",
        "shortlog",
        "show",
        "show-ref",
        "status",
        "var",
        "whatchanged",
    }
)
# Options that make an otherwise read-only git command write a file or run a program.
_GIT_WRITING_OPTION_PREFIXES = (
    "--output",
    "--open-files-in-pager",
    "-O",
    "--upload-pack",  # ls-remote starts the program named here, also as --exec
    "--exec",
)
_GIT_BRANCH_CHANGES = frozenset(
    {
        "-d",
        "-D",
        "--delete",
        "-m",
        "-M",
        "--move",
        "-c",
        "-C",
        "--copy",
        "-f",
        "--force",
        "-u",
        "--set-upstream-to",
        "--unset-upstream",
        "--edit-description",
        "-t",
        "--track",
        "--no-track",
        "--create-reflog",
    }
)
_GIT_LIST_FILTERS = frozenset(
    {"-l", "--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
)
_GIT_TAG_CHANGES = frozenset(
    {
        "-a",
        "-s",
        "-u",
        "-f",
        "--force",
        "-d",
        "--delete",
        "-m",
        "-F",
        "-e",
        "--edit",
        "--annotate",
        "--sign",
        "--local-user",
        "--message",
        "--file",
        "--create-reflog",
    }
)
_GIT_CONFIG_READS = frozenset(
    {
        "--get",
        "--get-all",
        "--get-regexp",
        "--get-urlmatch",
        "--list",
        "-l",
        "--get-color",
        "--get-colorbool",
    }
)
_GIT_CONFIG_WRITES = frozenset(
    {
        "--unset",
        "--unset-all",
        "--add",
        "--replace-all",
        "--rename-section",
        "--remove-section",
        "-e",
        "--edit",
    }
)
_GIT_GLOBAL_OPTIONS_WITH_VALUE = frozenset({"-C", "--namespace"})
# Global options that point Git at another repository store. Git obeys that store's settings,
# and a setting can name a program for Git to start, so such a command does more than look.
_GIT_OTHER_STORE_OPTIONS = frozenset({"--git-dir", "--work-tree", "--bare"})
_GIT_GLOBAL_FLAGS = frozenset(
    {
        "--no-pager",
        "-P",
        "--no-replace-objects",
        "--literal-pathspecs",
        "--no-optional-locks",
        "--exec-path",
        "--html-path",
        "--man-path",
        "--info-path",
    }
)


def is_read_only_command(
    command: str,
    *,
    dialect: ShellDialect | None = None,
    project: Path | None = None,
    cwd: str | None = None,
) -> bool:
    """True when every part of ``command`` only reads (see the module docstring).

    ``project`` is the folder the person opened and ``cwd`` where in it the command starts.
    Without them the text alone decides, and it doesn't say which repository Git will find.
    """

    text = str(command or "")
    dialect = dialect or host_dialect()
    if not _command_line_is_read_only(text, dialect, depth=0):
        return False
    return project is None or not _GitFolders(project, cwd).meet_a_store(text, dialect)


def _command_line_is_read_only(command: str, dialect: ShellDialect, *, depth: int) -> bool:
    if depth > _MAX_DEPTH or not command.strip():
        return False
    commands = split_simple_commands(command, dialect=dialect, strict=True)
    if not commands:
        return False
    return all(_simple_command_is_read_only(item, dialect, depth=depth) for item in commands)


def _simple_command_is_read_only(item: SimpleCommand, dialect: ShellDialect, *, depth: int) -> bool:
    words = list(item.words)
    if not words or not all(_redirect_is_harmless(r) for r in item.redirects):
        return False
    if _ENV_ASSIGNMENT.match(words[0]):
        return False
    unwrapped = unwrap_shell_payload(words)
    if unwrapped is False:
        return False
    if unwrapped is not None:
        payload, payload_dialect = unwrapped
        return _command_line_is_read_only(payload, payload_dialect, depth=depth + 1)
    if credential_argument(item, dialect) is not None:
        return False
    name = _bare_command_name(words[0], dialect)
    if name is None or _could_send_out(name, words[1:], dialect):
        return False
    return _arguments_keep_it_read_only(name, words[1:], dialect)


def _bare_command_name(word: str, dialect: ShellDialect) -> str | None:
    """The command's name if it is called by bare name; ``None`` for a path or a variable."""

    if not word or any(sep in word for sep in "/\\") or word.startswith(("$", "%", "-", ".")):
        return None
    name = word.lower()
    if dialect != "posix":
        for suffix in (".exe", ".com"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
    return name


# What makes a command reach another computer, so that it no longer "only looks": the shell's
# own network files, and an option that names the server a command asks instead of its usual one.
_NETWORK_DEVICE = re.compile(r"/dev/(?:tcp|udp)(?:/|$)", re.IGNORECASE)
_OTHER_SERVER_OPTIONS = (
    "--index-url",
    "--extra-index-url",
    "--find-links",
    "--proxy",
    "--registry",
    "--trusted-host",
)
# They look at packages on this computer, never at an address.
_ADDRESS_FREE_COMMANDS = frozenset({"pip", "pip3"})


def _could_send_out(name: str, arguments: Sequence[str], dialect: ShellDialect) -> bool:
    """Whether a command that reads could also carry what it read to another computer.

    Judged by the shape of each argument, whatever the command: a network file of the shell
    (``/dev/tcp/host/port``), a network address that the shell fills in (``https://host/$KEY``:
    the value would travel inside the address), an address handed to an option
    (``--index-url=http://host/``), or an option that names another server to ask.
    """

    filled_in = "$`" if dialect == "posix" else "$`%"
    # ``git ls-remote`` takes the address of the server it asks, also written ``host:path``.
    asks_a_server = name == "git" and "ls-remote" in arguments
    for argument in arguments:
        if _NETWORK_DEVICE.search(argument):
            return True
        if asks_a_server and any(mark in argument for mark in filled_in):
            return True
        if "://" in argument and (
            any(mark in argument for mark in filled_in)
            or argument.startswith("-")
            or name in _ADDRESS_FREE_COMMANDS
        ):
            return True
        option = argument.split("=", 1)[0].lower()
        if len(option) > 4 and any(
            option.startswith(known) or known.startswith(option) for known in _OTHER_SERVER_OPTIONS
        ):
            return True
    return False


def _redirect_is_harmless(redirect: Redirect) -> bool:
    if _NETWORK_DEVICE.search(redirect.target):
        return False  # the shell opens a connection for /dev/tcp/host/port
    if redirect.target.startswith("&"):
        return redirect.target in {"&1", "&2"}
    if redirect.operator == "<":
        return not names_credential_file(redirect.target)
    return redirect.target.lower() in _NULL_SINKS


# Git's commands that print what is in a file. Their other words name commits, folders and files.
_GIT_SHOWS_FILES = frozenset(
    {
        "annotate",
        "blame",
        "cat-file",
        "diff",
        "diff-files",
        "diff-index",
        "diff-tree",
        "difftool",
        "log",
        "show",
        "whatchanged",
    }
)


def credential_argument(item: SimpleCommand, dialect: ShellDialect) -> str | None:
    """The first argument of ``item`` that names a credential file."""

    git_shows = git_searches = False
    is_git = bool(item.words) and _bare_command_name(item.words[0], dialect) == "git"
    for index, word in enumerate(item.words):
        by_shell = index in item.bare_wildcards
        # A POSIX shell leaves a quoted wildcard as it is, and most often it is a search pattern.
        # On Windows the commands fill them in themselves, quoted or not.
        wildcards = by_shell or dialect != "posix"
        if index and names_credential_file(word, wildcards=wildcards, by_shell=by_shell):
            return word
        # A word of ``git grep`` can be the text to look for, unless it is in a commit or after "--".
        if (git_shows or git_searches and ":" in word) and git_names_secret_file(word):
            return word
        git_shows |= is_git and word in _GIT_SHOWS_FILES or git_searches and word == "--"
        git_searches |= is_git and word == "grep"
    return None


def git_shows_named_secret(command: str, *, dialect: ShellDialect | None = None) -> bool:
    """Whether ``command`` has Git show a credential file that it names, so that it asked first."""

    dialect = dialect or host_dialect()
    for _ in range(_MAX_DEPTH + 1):
        items = split_simple_commands(command, dialect=dialect) or []
        for item in items:
            if _bare_command_name(item.words[0] if item.words else "", dialect) == "git" and (
                credential_argument(item, dialect) is not None
            ):
                return True
        payload = unwrap_shell_payload(items[0].words) if len(items) == 1 else None
        if not payload:
            return False
        command, dialect = payload
    return False


def names_credential_file(word: str, *, wildcards: bool = True, by_shell: bool = True) -> bool:
    candidate = word.split("=", 1)[1] if word.startswith("--") and "=" in word else word
    if not candidate or candidate.startswith("-") and len(candidate) < 3:
        return False
    looks_like_path = (
        any(sep in candidate for sep in "/\\")
        or candidate.startswith((".", "~"))
        or "." in candidate
    )
    if not looks_like_path:
        return False
    path = candidate.lstrip("~")
    return classify_sensitive_path(path).sensitive or (
        wildcards and wildcard_can_name_sensitive_path(path, by_shell=by_shell)
    )


def _positionals(arguments: Sequence[str]) -> list[str]:
    """The operands: a lone ``-`` is one (standard input), and so is all that follows ``--``."""
    end = arguments.index("--") if "--" in arguments else len(arguments)
    return [a for a in arguments[:end] if a == "-" or not a.startswith("-")] + list(
        arguments[end + 1 :]
    )


def _arguments_keep_it_read_only(name: str, arguments: list[str], dialect: ShellDialect) -> bool:
    special = _SPECIAL_RULES.get(name)
    if special is not None:
        return special(arguments, dialect)
    if name in _ANY_ARGUMENTS:
        return True
    if name in _VERSION_PROBE_TOOLS:
        return _is_version_probe(name, arguments)
    return False


def _is_version_probe(name: str, arguments: list[str]) -> bool:
    if len(arguments) != 1:
        return False
    return arguments[0] in _VERSION_PROBE_ARGUMENTS or (
        arguments[0] == "version" and name in _VERSION_SUBCOMMAND_TOOLS
    )


def _find(arguments: list[str], dialect: ShellDialect) -> bool:
    return not any(a.lower() in _FIND_ACTIONS for a in arguments)


def _rg(arguments: list[str], dialect: ShellDialect) -> bool:
    for argument in arguments:
        if argument.startswith(("--pre", "--search-zip", "--hostname-bin")):
            return False
        if re.fullmatch(r"-[A-Za-z]*z[A-Za-z]*", argument):
            return False
    return True


def _sed(arguments: list[str], dialect: ShellDialect) -> bool:
    quiet = {"-n", "--quiet", "--silent"}
    if not any(a in quiet for a in arguments):
        return False
    scripts = [a for a in arguments if a not in quiet and not a.startswith("-")]
    flags = [a for a in arguments if a.startswith("-") and a not in quiet]
    return not flags and bool(scripts) and bool(_SED_PRINT_SCRIPT.match(scripts[0]))


def _sort(arguments: list[str], dialect: ShellDialect) -> bool:
    return not any(
        _long_option(a, "--output", "--compress-program")
        or _short_option(a, "o")
        or a.lower() == "/o"
        or (dialect != "posix" and a.lower().startswith("/o"))  # Windows' own: /O[UTPUT]
        for a in arguments
    )


def _tree(arguments: list[str], dialect: ShellDialect) -> bool:
    # -o writes the listing to a file, -R one into each folder it goes down to.
    return not any(_short_option(a, "o") or _short_option(a, "R") for a in arguments)


def _short_option(argument: str, letter: str) -> bool:
    """Whether ``-letter`` is given, also joined to others or to its value (``-uoout.txt``)."""
    return re.match(rf"-[A-Za-z0-9]*{letter}", argument) is not None


def _long_option(argument: str, *names: str) -> bool:
    """Whether ``argument`` is one of these long options: any beginning of one counts as it."""
    name = argument.split("=", 1)[0].lower()
    return any(name.startswith(n) or len(name) > 2 and n.startswith(name) for n in names)


def _uniq(arguments: list[str], dialect: ShellDialect) -> bool:
    return len(_positionals(arguments)) <= 1  # a second operand is an output file


def _date(arguments: list[str], dialect: ShellDialect) -> bool:
    if dialect != "posix":
        # cmd's bare ``date`` prompts for a new system date; ``date /t`` only prints it.
        return [a.lower() for a in arguments] == ["/t"]
    return not any(
        re.match(r"-[uR]*s", a) or _long_option(a, "--set") or not a.startswith(("-", "+"))
        for a in arguments
    )


def _file(arguments: list[str], dialect: ShellDialect) -> bool:
    # -C writes a magic file
    return not any(_short_option(a, "C") or _long_option(a, "--compile") for a in arguments)


def _fc(arguments: list[str], dialect: ShellDialect) -> bool:
    # cmd's file compare; in a POSIX shell ``fc`` edits and re-runs history.
    return dialect != "posix"


def _env(arguments: list[str], dialect: ShellDialect) -> bool:
    # Everything else sets a variable or runs a command, also inside one word (``-S'rm x'``).
    return all(a in {"-0", "--null", "--version", "--help"} for a in arguments)


def _hostname(arguments: list[str], dialect: ShellDialect) -> bool:
    # A name, -F with a file and -b set the computer's name.
    return not _positionals(arguments) and not any(
        _short_option(a, "F") or _short_option(a, "b") or _long_option(a, "--file", "--boot")
        for a in arguments
    )


def _no_positionals(arguments: list[str], dialect: ShellDialect) -> bool:
    return not _positionals(arguments)


def _pip_option_writes(option: str) -> bool:
    """``--log``, also spelled ``--log-file`` and ``--local-log``, writes a file. pip accepts any
    unique abbreviation of them too (``--loca``). ``--local`` itself only narrows a list."""
    name = option.split("=", 1)[0]
    return (
        name.startswith("--")
        and len(name) > 2
        and name != "--local"
        and any(full.startswith(name) for full in ("--log-file", "--local-log"))
    )


def _pip(arguments: list[str], dialect: ShellDialect) -> bool:
    return _first_argument_in({"list", "show", "freeze"})(arguments, dialect) and not any(
        _pip_option_writes(a) for a in arguments
    )


def _cmd_set(arguments: list[str], dialect: ShellDialect) -> bool:
    return len(arguments) <= 1 and not any("=" in a for a in arguments)


def _attrib(arguments: list[str], dialect: ShellDialect) -> bool:
    return not any(a.startswith(("+", "-")) for a in arguments)


def _first_argument_in(names: set[str]) -> Callable[[list[str], ShellDialect], bool]:
    def check(arguments: list[str], dialect: ShellDialect) -> bool:
        if len(arguments) == 1 and arguments[0] in _VERSION_PROBE_ARGUMENTS:
            return True
        return bool(arguments) and arguments[0].lower() in names

    return check


def _git(arguments: list[str], dialect: ShellDialect) -> bool:
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        option = argument.split("=", 1)[0]
        if option in _GIT_OTHER_STORE_OPTIONS:
            return False
        if option == "-C" and _git_folder_may_be_a_store(arguments[index + 1 : index + 2]):
            return False
        if option in _GIT_GLOBAL_OPTIONS_WITH_VALUE:
            index += 1 if "=" in argument else 2
            continue
        if argument in _GIT_GLOBAL_FLAGS or argument in {"--version", "--help"}:
            index += 1
            continue
        break
    rest = arguments[index:]
    if not rest:
        return index > 0 and arguments[-1] in {"--version", "--exec-path"}
    subcommand, options = rest[0], rest[1:]
    if any(_git_option_writes(o) for o in options):
        return False
    if subcommand in _GIT_ANY_ARGUMENTS:
        return True
    if subcommand == "branch":
        if any(_git_names(o, _GIT_BRANCH_CHANGES) for o in options):
            return False
        return not _positionals(options) or any(
            o.split("=", 1)[0] in _GIT_LIST_FILTERS for o in options
        )
    if subcommand == "tag":
        if any(_git_names(o, _GIT_TAG_CHANGES) for o in options):
            return False
        return not _positionals(options) or any(o in {"-l", "--list"} for o in options)
    if subcommand == "remote":
        return (
            not options or options in (["-v"], ["--verbose"]) or (options[0] in {"show", "get-url"})
        )
    if subcommand in {"stash", "worktree", "notes"}:
        return bool(options) and options[0] in {"list", "show"}
    if subcommand == "reflog":
        return not options or options[0] == "show" or options[0].startswith("-")
    if subcommand == "config":
        if any(_git_names(o, _GIT_CONFIG_WRITES) for o in options):
            return False
        if options and options[0] in {"list", "get"}:
            return True
        return any(o in _GIT_CONFIG_READS for o in options)
    return False


class _GitFolders:
    """The folders a command line may be in when it comes to a Git command.

    Git takes a folder for a repository when it holds ``.git``, and also when the folder itself
    holds what a repository's store holds. A project can carry such a folder as plain files,
    under any name, and its settings can name a program for Git to start.

    What a ``cd`` did is only known when the command runs, so all folders it may be in count.
    ``None`` is a folder that can't be told.
    """

    _MAX_MOVES = 500  # in one command line; after them, no folder can be told

    def __init__(self, project: Path, cwd: str | None) -> None:
        self.project = os.path.realpath(project)
        self.moves = 0
        self.stores: dict[str, bool] = {}
        self.start = self._moved({self.project}, cwd or ".") or {None}

    def meet_a_store(
        self, command: str, dialect: ShellDialect, start: set[str | None] | None = None
    ) -> bool:
        here = reached = self.start if start is None else start
        only_and = True
        for item in split_simple_commands(command, dialect=dialect, strict=True) or []:
            # In ``a && b``, b runs only where a led. After any other sign b may be wherever the
            # line has been, and after ``|`` or ``||`` so may the rest of that ``&&`` chain.
            if item.separator_before != "&&":
                only_and = item.separator_before not in {"|", "||"}
            if item.separator_before != "&&" or not only_and:
                here = reached
            words = list(item.words)
            unwrapped = unwrap_shell_payload(words)
            if unwrapped:
                if self.meet_a_store(*unwrapped, here):
                    return True
                continue
            name = _bare_command_name(words[0], dialect)
            if name in {"cd", "chdir"}:
                here = self._moved(here, _cd_folder(words[1:], dialect))
                reached = reached | here
            elif name == "git":
                folders = here
                for folder in _git_moves(words[1:], dialect):
                    folders = self._moved(folders, folder)
                if any(folder is None or self._is_in_a_store(folder) for folder in folders):
                    return True
        return False

    def _moved(self, folders: Iterable[str | None], name: str | None) -> set[str | None]:
        """Where going to ``name`` may end. When there is no such folder, it ends nowhere.

        An end keeps the name it was reached by: that is what a shell goes back from.
        """

        ends: set[str | None] = set()
        for folder in folders:
            self.moves += 1
            if folder is None or name is None or self.moves > self._MAX_MOVES:
                return {None}
            named = os.path.join(folder, name)
            in_sandbox = re.match(r"(?:[A-Za-z]:)?/workspace(?=/|$)", named)
            if in_sandbox and not os.path.isdir(named):
                named = self.project + named[in_sandbox.end() :]  # a sandbox calls it that
            if _absolute(named, None) is None:
                return {None}
            # ``link/..`` is where the link is, or above its target: programs and systems differ.
            for path in {_above_links(named), os.path.normpath(named)}:
                if os.path.isdir(path):
                    ends.add(path)
                elif not self._is_plainly_in_the_project(path):
                    ends.add(None)
        return ends

    def _is_plainly_in_the_project(self, path: str) -> bool:
        """What isn't there now isn't there for the command either. A sandbox has other files
        than this computer around the project, and a link can lead to them."""

        return Path(path).is_relative_to(self.project) and os.path.realpath(path) == path

    def _is_in_a_store(self, folder: str) -> bool:
        folder = os.path.realpath(folder)
        if folder not in self.stores:
            self.stores[folder] = self._finds_a_store(folder)
        return self.stores[folder]

    def _finds_a_store(self, start: str) -> bool:
        """Whether Git, looking from ``start`` upwards, comes to a store before a ``.git``.

        The project itself and what is around it are the person's own choice.
        """

        def holds(folder: str, *names: str) -> bool:
            return all(os.path.lexists(os.path.join(folder, name)) for name in names)

        for folder in (start, *map(str, Path(start).parents)):
            own = os.path.join(folder, ".git")
            if folder == self.project or os.path.isfile(own):
                return False
            if holds(own, "HEAD", "objects", "refs"):
                return False
            if holds(folder, "HEAD") and (holds(folder, "refs") or holds(folder, "commondir")):
                return True
        return False


def _cd_folder(arguments: Sequence[str], dialect: ShellDialect) -> str | None:
    """The folder that ``cd`` names; ``None`` when only the shell knows it."""

    if dialect == "cmd" and not arguments:
        return "."  # it only says where it is
    switches = {"posix": {"-P", "-L", "--"}, "cmd": {"/d", "/D"}}.get(dialect, set())
    names = [word for word in arguments if word not in switches]
    if len(names) != 1 or names[0].startswith("-"):
        return None
    return _literal_folder(names[0], dialect)


def _git_moves(arguments: Sequence[str], dialect: ShellDialect) -> list[str | None]:
    """The folders that ``-C`` moves Git into, one after the other."""

    moves: list[str | None] = []
    index = 0
    while index < len(arguments) and arguments[index].startswith("-"):
        if arguments[index] == "-C":
            moves += [_literal_folder(name, dialect) for name in arguments[index + 1 : index + 2]]
        index += 2 if arguments[index] in _GIT_GLOBAL_OPTIONS_WITH_VALUE else 1
    return moves


def _literal_folder(name: str, dialect: ShellDialect) -> str | None:
    """``name`` if it is made of signs that no shell changes, otherwise ``None``."""

    signs = r"[\w ./@+-]*" if dialect == "posix" else r"(?:[A-Za-z]:(?=[\\/]))?[\w .\\/@+-]*"
    return name if re.fullmatch(signs, name) else None


def _git_folder_may_be_a_store(value: Sequence[str]) -> bool:
    """Whether the folder ``-C`` moves Git into is, by its name, a repository's own store
    (``.git``, ``name.git``), or a name the shell fills in, which says nothing."""
    if not value or re.search(r"[$`*?\[{~]", value[0]):
        return True
    return any(part.lower().endswith(".git") for part in re.split(r"[\\/]+", value[0]))


def _git_option_writes(option: str) -> bool:
    """Options that make an inspecting Git command write a file or start a program.

    Git accepts any unique abbreviation of a long option, down to one letter, and
    lets short options be combined, so ``--open-files-in-pa=cat``, ``--u=cat`` and
    ``-lOcat`` name the same things as the full spellings.
    """
    name = option.split("=", 1)[0]
    if name.startswith("--"):
        return len(name) > 2 and any(
            name.startswith(full) or full.startswith(name)
            for full in _GIT_WRITING_OPTION_PREFIXES
            if full.startswith("--")
        )
    return name.startswith("-") and "O" in name


def _git_names(option: str, known: frozenset[str]) -> bool:
    """Whether ``option`` is one of ``known``, as Git reads it: a long one also abbreviated, a
    short one also joined to others or to its value (``-uorigin/main``)."""
    name = option.split("=", 1)[0]
    if name.startswith("--"):
        return name in known or (
            len(name) > 2 and any(full.startswith(name) for full in known if full.startswith("--"))
        )
    return name.startswith("-") and any(f"-{letter}" in known for letter in name[1:])


_SPECIAL_RULES: dict[str, Callable[[list[str], ShellDialect], bool]] = {
    "file": _file,
    "fc": _fc,
    "find": _find,
    "rg": _rg,
    "sed": _sed,
    "sort": _sort,
    "tree": _tree,
    "uniq": _uniq,
    "date": _date,
    "hostname": _hostname,
    "env": _env,
    "set": _cmd_set,
    "path": _no_positionals,
    "attrib": _attrib,
    "git": _git,
    "pip": _pip,
    "pip3": _pip,
    "npm": _first_argument_in({"ls", "list"}),
    "pnpm": _first_argument_in({"ls", "list"}),
}
