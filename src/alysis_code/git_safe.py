from __future__ import annotations

import os
import subprocess
import sys
import unicodedata
from collections.abc import Iterable, Mapping
from pathlib import Path

from .branding import env_get_from
from .git_listing import git_listing_may_apply as git_listing_may_apply
from .host_programs import host_program

_TRUE_VALUES = {"1", "true", "yes", "on", "enable", "enabled"}
_NON_INTERACTIVE_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "",
    "SSH_ASKPASS": "",
    "GCM_INTERACTIVE": "never",
    "GIT_EDITOR": "true",
    "GIT_MERGE_AUTOEDIT": "no",
    "PAGER": "cat",
    # Reading a folder needs no network. In a partial clone a missing object is
    # fetched on the spot, by the transport programs the repository's own
    # configuration names.
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "none",
}


class GitSettingsError(OSError):
    """Git was not started: its settings here may name a program that can't be left out.

    ``stderr`` is what Git said when it could not read them.
    """

    def __init__(self, message: str, *, stderr: str = "") -> None:
        super().__init__(f"{message}: {stderr}" if stderr else message)
        self.stderr = stderr


def separate_git_directories(
    root: Path, *, name_rule: bool = True, enclosing: bool = False
) -> tuple[Path, ...]:
    """Git directories that ``root``'s ``.git`` file points to outside any ``.git`` folder.

    ``git init --separate-git-dir`` and some worktree layouts leave a ``.git``
    file in the folder and keep the repository somewhere else. Protecting the
    name ``.git`` does not cover that directory, yet Git run on ``root`` takes
    its configuration and hooks from there. The pointer is read as text; Git
    is not run. A directory already under a ``.git`` folder is left out,
    because a caller that protects the name ``.git`` wherever it appears
    already covers it. A caller that protects exact paths only has no such
    rule and passes ``name_rule=False`` to be given those directories too.

    A pointer that names ``root`` itself or a folder containing it is left out
    as well: it cannot be write-protected without stopping every write. A
    caller that needs to know such a pointer exists passes ``enclosing=True``.
    """

    def head(path: Path) -> str:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read(4096)

    pointer = root / ".git"
    try:
        if pointer.is_symlink() or not pointer.is_file():
            return ()
        first = (head(pointer).splitlines() or [""])[0]
        value = first[len("gitdir:") :].strip() if first.startswith("gitdir:") else ""
        if not value:
            return ()
        workspace = root.resolve()
        gitdir = (root / value).resolve()
        candidates = [gitdir]
        common = gitdir / "commondir"
        try:
            shared = head(common).strip() if common.is_file() else ""
        except OSError:
            if os.name != "nt":
                raise
            # On Windows a Git command that is running keeps this name from
            # being created: it is listed and cannot be opened. The Git
            # directory itself is still one to report.
            shared = ""
        if shared:
            candidates.append((gitdir / shared).resolve())
        return tuple(
            dict.fromkeys(
                candidate
                for candidate in candidates
                if candidate.is_dir()
                and not (name_rule and any(part.casefold() == ".git" for part in candidate.parts))
                # Not the workspace itself or a folder containing it, unless
                # asked: protecting that would stop every write.
                and (enclosing or not workspace.is_relative_to(candidate))
            )
        )
    except (OSError, RuntimeError, ValueError):
        return ()


def git_hooks_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = env if env is not None else os.environ
    raw = str(env_get_from(source, "ALYSIS_GIT_HOOKS") or "").strip().lower()
    return raw in _TRUE_VALUES


def resolve_disabled_hooks_dir(root: Path, env: Mapping[str, str] | None = None) -> Path:
    """The ``core.hooksPath`` that keeps a project's hooks from running on the host.

    Git runs whatever it finds there, so nobody else may be able to put a file in
    it, also before Alysis first uses it. A folder in a shared temporary directory
    fails that: another user can create it first and add a hook. On Linux and
    macOS this is ``/dev/null``, where Git looks for ``/dev/null/<hook>``, which
    can't exist; there is no folder to create. Windows has no such path, so it is
    a folder in Alysis's own data folder in the user's profile, which no other
    user can create. It is not created: Git finds no hook in a missing folder,
    and the file worker that applies patches inside the sandbox cannot write to
    the profile. ``ALYSIS_GIT_HOOKS_PATH`` replaces both and is created.
    ``root`` is kept for callers.
    """
    source = env if env is not None else os.environ
    override = str(env_get_from(source, "ALYSIS_GIT_HOOKS_PATH") or "").strip()
    if not override:
        if os.name != "nt":
            return Path(os.devnull)
        from .config import _data_dir

        return _data_dir() / "git-hooks-disabled"
    target = Path(override).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    return target


# Host-side Git inspects folders the agent can write, outside any sandbox, so it
# must not run what such a folder supplies. A directory that merely contains
# HEAD, objects and refs is a repository only when named explicitly, and a
# repository's filesystem-monitor program is never started, nor is the program
# that checks signatures, which ``log.showSignature`` runs for each commit shown.
_HOST_GIT_CONFIG = (
    ("safe.bareRepository", "explicit"),
    ("core.fsmonitor", "false"),
    ("log.showSignature", "false"),
)

_FILTER_KEYS = r"^filter\..*\.(clean|smudge|process)$"
_FILTER_KINDS = ("clean", "smudge", "process")
# Git 2.54 and later also run hooks that the configuration itself defines.
_PROGRAM_KEYS = r"^(filter\..*\.(clean|smudge|process)|hook\..*\.(command|event))$"
# Where the person's own settings are. Any other arrives with the folder.
_PERSONAL_SCOPES = frozenset({"system", "global", "command"})
# Commands that convert no file's content and write no index, so that neither a
# filter program nor a hook can start.
# Any other command is checked first.
_NO_CONVERSION = frozenset(
    {
        "check-attr",
        "check-ignore",
        "commit-tree",
        "config",
        "for-each-ref",
        "init",
        "ls-tree",
        "merge-base",
        "rev-list",
        "rev-parse",
        "symbolic-ref",
        "write-tree",
    }
)
# Commands that can start an external diff or a text conversion. ``blame`` converts too.
_SHOWS_DIFFS = frozenset({"blame", "diff", "diff-files", "diff-index", "diff-tree", "log", "show"})
_GLOBAL_OPTIONS_WITH_VALUE = frozenset(
    {"-C", "-c", "--config-env", "--exec-path", "--git-dir", "--namespace", "--work-tree"}
)


# Switches off the upkeep that Git starts by itself after a commit, merge or fetch. Newer Git
# leaves it to a process that outlives the command. In a sandbox that ends with its command, that
# process is killed and its lock stays, and Git then silently skips every later upkeep of the
# repository. The person's own Git still does it.
NO_GIT_UPKEEP = (("gc.auto", "0"), ("maintenance.auto", "false"))


def names_the_author(setting: str) -> bool:
    """Whether a ``-c`` setting only says whose name and address a commit carries."""
    return setting.partition("=")[0].lower() in {"user.name", "user.email"}


def _git_config_count(env: Mapping[str, str]) -> int:
    try:
        return max(0, int(env.get("GIT_CONFIG_COUNT") or 0))
    except ValueError:
        return 0


def with_git_config(env: Mapping[str, str], entries: Iterable[tuple[str, str]]) -> dict[str, str]:
    """``env`` with ``entries`` added as Git configuration. The last entry for a key wins."""
    result = dict(env)
    count = _git_config_count(result)
    for key, value in entries:
        result[f"GIT_CONFIG_KEY_{count}"] = key
        result[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    result["GIT_CONFIG_COUNT"] = str(count)
    return result


def build_git_process_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    source = dict(os.environ if env is None else env)
    source.update(_NON_INTERACTIVE_GIT_ENV)
    # Append only what isn't in effect already.
    effective = {
        source.get(f"GIT_CONFIG_KEY_{index}", "").lower(): source.get(f"GIT_CONFIG_VALUE_{index}")
        for index in range(_git_config_count(source))
    }
    return with_git_config(
        source,
        [(key, value) for key, value in _HOST_GIT_CONFIG if effective.get(key.lower()) != value],
    )


def git_spelling(path: str) -> str:
    """``path`` as Git itself writes it.

    A Mac's disk can store an accented letter as a letter and an accent. Git reads such a name
    from the disk and from its command line as one letter, and so its answers name it. Only what
    it reads from ``--stdin`` it takes as it is. Elsewhere the two are different names.
    """
    return unicodedata.normalize("NFC", path) if sys.platform == "darwin" else path


def check_ignore_input(paths: Iterable[str]) -> bytes:
    """What ``git check-ignore --stdin -z`` reads to judge these paths of a repository.

    A folder is asked for without a slash behind it: Git looks at what is there, so that "build/"
    still means folders alone. With the slash, an empty line of an ignore file with Windows line
    ends matches every folder, and "docs/*" matches the folder itself. "./" in front keeps a
    name such as ":!a" from being read as a pattern, for which Git answers nothing at all.
    """
    return b"".join(b"./" + os.fsencode(git_spelling(path.rstrip("/"))) + b"\0" for path in paths)


def check_ignore_output(output: bytes, paths: Iterable[str]) -> set[str]:
    """Those of ``paths`` that Git ignores, spelled as they are there, without a slash behind.

    Git gives them back as ``check_ignore_input`` wrote them.
    """
    ignored = {os.fsdecode(path).removeprefix("./") for path in output.split(b"\0") if path}
    return {name for path in paths if git_spelling(name := path.rstrip("/")) in ignored}


def build_git_cmd(
    root: Path,
    args: list[str],
    *,
    extra_config: dict[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    disable_filters: bool = False,
) -> list[str]:
    """The command for every Git the engine starts itself in a workspace folder.

    A folder can come from anywhere, with a ``.git`` that names programs of its
    own. None of them is started: hooks (unless ``ALYSIS_GIT_HOOKS`` is on), external
    diff and text conversion, and content filters set in the repository itself. Filters the person set up for
    their account or computer, such as Git LFS, keep working. A file that only a
    filter of the repository would convert is read as it is on disk, so it can
    count as changed. ``disable_filters`` refuses every filter, the person's too,
    and makes Git fail rather than read such a file unconverted.
    """
    config = dict(extra_config or {})
    if not git_hooks_enabled(env):
        config.setdefault("core.hooksPath", os.fspath(resolve_disabled_hooks_dir(root, env)))

    position = _subcommand_position(args)
    subcommand = args[position] if position < len(args) else ""
    if disable_filters:
        config.update(_disabled_filter_config(root, config=config, env=env))
    if _may_start_programs(subcommand, args[position + 1 :]):
        drivers, hooks = _configured_programs(root, env=env, seen=set())
        for driver in sorted(drivers):
            for kind in _FILTER_KINDS:
                config.setdefault(f"filter.{driver}.{kind}", "")
            config.setdefault(f"filter.{driver}.required", "false")
        if not git_hooks_enabled(env):
            config.update({f"hook.{hook}.enabled": "false" for hook in sorted(hooks)})
    if subcommand in _SHOWS_DIFFS:
        plain = [flag for flag in ("--no-ext-diff", "--no-textconv") if flag not in args]
        args = [*args[: position + 1], *plain, *args[position + 1 :]]
        # With "diff" here Git runs a second ``git diff`` inside a changed nested repository,
        # without these two options, and that one starts the programs named there.
        config["diff.submodule"] = "short"

    cmd: list[str] = [host_program("git"), "-C", os.fspath(root)]
    for key, value in config.items():
        cmd.extend(["-c", f"{key}={value}"])
    cmd.extend(args)
    return cmd


def _subcommand_position(args: list[str]) -> int:
    position = 0
    while position < len(args) and args[position].startswith("-"):
        position += 2 if args[position] in _GLOBAL_OPTIONS_WITH_VALUE else 1
    return position


def _may_start_programs(subcommand: str, options: list[str]) -> bool:
    if not subcommand or subcommand in _NO_CONVERSION:
        return False
    if subcommand == "ls-files":  # It compares files only when asked for the modified ones.
        return any(
            option == "--modified"
            or (option.startswith("-") and not option.startswith("--") and "m" in option)
            for option in options
        )
    if subcommand == "cat-file":
        return any(option.startswith("--filter") for option in options)
    return True


def _configured_programs(
    root: Path, *, env: Mapping[str, str] | None, seen: set[Path]
) -> tuple[set[str], set[str]]:
    """Content filters of the repository's own configuration, and hooks of any.

    Not only ``status`` and ``diff`` look for changes in repositories nested in this one:
    ``add`` does too. Git hands ``-c`` settings on to the commands it runs there, so
    the names those use belong in the same command. Raises ``GitSettingsError`` when Git
    can't tell: then the command must not run either.
    """
    question = ["config", "--show-scope", "--null", "--get-regexp", _PROGRAM_KEYS]
    result = _ask_configuration(root, question, env=env)
    if result.returncode == 129:
        # Git before 2.26 can't tell whose setting it is; then no filter is used.
        return set(configured_git_filter_drivers(root, env=env)), set()
    seen.add(root.resolve())
    drivers: set[str] = set()
    hooks: set[str] = set()
    if result.returncode == 0:
        fields = result.stdout.decode("utf-8", errors="surrogateescape").split("\0")
        if len(fields) % 2 != 1 or fields[-1]:
            raise GitSettingsError("Could not read Git filter configuration")
        for scope, entry in zip(fields[:-1:2], fields[1::2], strict=True):
            key = entry.partition("\n")[0]
            if key.startswith("hook."):
                hooks.add(_configured_name(key))
            elif scope not in _PERSONAL_SCOPES:
                drivers.add(_configured_name(key))
    elif result.returncode != 1:  # 1: no filter is configured.
        reason = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitSettingsError("Could not inspect Git filter configuration", stderr=reason)

    listed = _ask_configuration(root, ["ls-files", "--stage", "-z", "--", ":/"], env=env)
    for entry in listed.stdout.split(b"\0") if listed.returncode == 0 else ():
        if not entry.startswith(b"160000 "):
            continue
        folder = root / os.fsdecode(entry.partition(b"\t")[2])
        if not os.path.lexists(folder / ".git"):
            continue
        folder = folder.resolve()
        if folder not in seen:
            inner_drivers, inner_hooks = _configured_programs(folder, env=env, seen=seen)
            drivers |= inner_drivers
            hooks |= inner_hooks
    return drivers, hooks


def _configured_name(key: str) -> str:
    """The name between the first and the last dot, as in ``filter.<name>.clean``."""
    name = key.partition(".")[2].rpartition(".")[0]
    if "=" in name:
        # Git ends the name in ``-c name=value`` at the first "=", so this program
        # can't be turned off and nothing that might start it may run.
        raise GitSettingsError(f"The Git setting {key!r} is not supported: its name holds '='")
    return name


def _ask_configuration(
    root: Path, args: list[str], *, env: Mapping[str, str] | None
) -> subprocess.CompletedProcess[bytes]:
    """Run one of the questions that decide how another command is built."""
    from .bounded_capture import run_git_question

    command = [host_program("git"), "-C", os.fspath(root), *args]
    try:
        try:
            return run_git_question(command, env=build_git_process_env(env))
        except TimeoutError:
            raise
        except OSError:
            if os.name != "nt" or not _temporary_folder_unusable():
                raise
            # On Windows the answer is read through temporary files. A contained worker's
            # inherited TEMP can lie outside what it may write; then Git answers through
            # pipes, as every Git command of the worker does.
            return subprocess.run(
                command,
                check=False,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                env=build_git_process_env(env),
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
    except TimeoutError as exc:
        raise GitSettingsError(str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        raise GitSettingsError("Git did not answer in time") from exc


def _temporary_folder_unusable() -> bool:
    import tempfile

    try:
        with tempfile.TemporaryFile():
            return False
    except OSError:
        return True


def _disabled_filter_config(
    root: Path, *, config: dict[str, str], env: Mapping[str, str] | None
) -> dict[str, str]:
    """Refuse external conversions without silently substituting unfiltered bytes.

    Ask Git for its effective configuration, including includes, worktree settings
    and environment overrides. Git itself resolves attributes when it uses the
    returned command, so unused drivers do not prevent ordinary repositories from
    working. Re-read for every command: a child can introduce filter configuration.
    """
    drivers = configured_git_filter_drivers(root, extra_config=config, env=env)
    overrides: dict[str, str] = {}
    for driver in drivers:
        # Empty all three commands, including the long-running process protocol.
        # required=true makes an attempted conversion fail instead of passing
        # through bytes that might differ from the real filter's representation.
        overrides.update({f"filter.{driver}.{kind}": "" for kind in _FILTER_KINDS})
        overrides[f"filter.{driver}.required"] = "true"
    return overrides


def configured_git_filter_drivers(
    root: Path,
    *,
    extra_config: dict[str, str] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Read effective nonempty filter commands without invoking any driver."""
    result = subprocess.run(
        build_git_cmd(
            root,
            ["config", "--null", "--get-regexp", _FILTER_KEYS],
            extra_config=extra_config,
            env=env,
        ),
        env=build_git_process_env(env),
        capture_output=True,
        check=False,
        timeout=5,
    )
    if result.returncode == 1:  # No configured filter commands.
        return ()
    if result.returncode != 0:
        raise GitSettingsError("Could not inspect Git filter configuration")
    values: dict[str, str] = {}
    for entry in result.stdout.decode("utf-8", errors="surrogateescape").split("\0"):
        if entry:
            key, separator, value = entry.partition("\n")
            if not separator:
                raise GitSettingsError("Could not read Git filter configuration")
            values[key] = value
    return tuple(sorted({_configured_name(key) for key, value in values.items() if value}))
