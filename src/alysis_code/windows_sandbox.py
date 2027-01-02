"""Experimental native Windows shell backend shared by CLI and desktop.

The helper is pinned by digest, owns the execution lease and native jobs, and
fails closed. It is deliberately opt-in until installed-host qualification.
Host file tools, hooks, MCP servers and computer use are separate authorities.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import stat
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from .branding import env_get
from .command_text import decode_command_output
from .config import ConfigError
from .kept_output import keep_output_bounded
from .patient_wait import PatientLimit, stop_requested, stopping_with
from .process_reaping import (
    CommandCancelledError,
    CommandCleanupError,
    Preparation,
    communicate_until_cancelled,
    run_patiently,
)
from .sandbox_bookkeeping import PROTECTED_INSTRUCTION_FILES
from .sandbox_settings import ShellSandboxSettings
from .skills.discovery import project_skill_root_relative_paths

_ASSETS = Path(__file__).parent / "assets" / "windows-sandbox"
PROTOCOL_VERSION = 3
SECURITY_REVISION = 6
CONTAINMENT = "lpac-write-restricted"
_PROTECTED_DIRS = (".git", ".alysis", ".sylliptor", ".codex", ".claude", ".agents")
_PROTECTED_FILES = PROTECTED_INSTRUCTION_FILES
_NEVER_FREED = (".git", ".alysis")


def protected_project_names() -> list[tuple[str, ...]]:
    """Every name a command may not make in a project, below the project's folder."""
    return [
        *((name,) for name in (*_PROTECTED_DIRS, *_PROTECTED_FILES)),
        *project_skill_root_relative_paths(),
    ]


# Fixed trusted compatibility flags, never inherited from the host or caller.
# Node's default realpath walks C:\\ and private ancestors while resolving
# scripts/dependencies. These flags retain the granted workspace paths. Windows
# ACLs still enforce access, and pre-existing workspace aliases remain rejected.
_NODE_OPTIONS = "--preserve-symlinks --preserve-symlinks-main"
_EXECUTION_POLICIES = frozenset(
    {"Restricted", "AllSigned", "RemoteSigned", "Unrestricted", "Bypass"}
)
_EXECUTION_POLICY_QUERY = (
    "$ErrorActionPreference='Stop'; [Console]::Out.Write(("
    r"Microsoft.PowerShell.Security\Get-ExecutionPolicy).ToString())"
)
# Two programs that only answer a question. They need well under a second, and on a
# computer whose processor is taken by others they may need all of this.
_EXECUTION_POLICY_LIMIT = PatientLimit(quiet_s=10, longest_s=120)
_HELPER_LIMIT = PatientLimit(quiet_s=15, longest_s=120)
# The command changes its console (_UTF8_CONSOLE). In a terminal that would be the
# person's, and would stay changed there.
_OWN_CONSOLE: dict[str, Any] = (
    {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
)
_SAFE_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "LANG",
        "CI",
        "NO_COLOR",
        "TERM",
        "PORT",
        "HOST",
        "GIT_TERMINAL_PROMPT",
    }
)


def _powershell_execution_policy(shell: Path) -> str:
    """Read the trusted host policy; never evaluate workspace commands here.

    AppContainer cannot read the host's CurrentUser policy key. Snapshot the
    effective host policy for this request and give it to the isolated process.
    PowerShell still evaluates MachinePolicy/UserPolicy before Process scope.
    No registry settings or ACLs are changed, and a failed query has no fallback.
    """
    system_root = shell.parents[3]
    environment = {
        "SYSTEMROOT": str(system_root),
        "WINDIR": str(system_root),
        "PATH": os.pathsep.join((str(shell.parent), str(system_root / "System32"))),
        "PSModulePath": str(shell.parent / "Modules"),
    }
    # This is the trusted engine's process preference, not request env_overrides.
    # Dropping a caller's AllSigned/Restricted setting could weaken its policy.
    process_policy = os.environ.get("PSExecutionPolicyPreference")
    if process_policy is not None:
        if process_policy not in _EXECUTION_POLICIES | {"Undefined"}:
            raise ConfigError(
                "Invalid host Windows PowerShell process policy; no sandbox command was launched."
            )
        environment["PSExecutionPolicyPreference"] = process_policy
    try:
        result = run_patiently(
            [
                str(shell),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _EXECUTION_POLICY_QUERY,
            ],
            limit=_EXECUTION_POLICY_LIMIT,
            cwd=shell.parent,
            env=environment,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except CommandCancelledError:
        raise
    except subprocess.TimeoutExpired as exc:
        reason = f"query timed out after {exc.timeout:g} seconds"
    except OSError as exc:
        # Numeric codes identify startup failures without exposing paths or the
        # OS exception message. Captured output is never part of diagnostics.
        winerror = getattr(exc, "winerror", None)
        if type(winerror) is int:
            reason = f"query process could not start (winerror={winerror})"
        elif type(exc.errno) is int:
            reason = f"query process could not start (errno={exc.errno})"
        else:
            reason = "query process could not start (OS error code unavailable)"
    except ValueError:
        reason = "query process could not start (invalid arguments)"
    except subprocess.SubprocessError:
        reason = "query process failed"
    else:
        if result.returncode:
            reason = f"query exited with returncode={result.returncode}"
        elif result.stderr.strip():
            reason = "query produced stderr"
        else:
            try:
                policy = result.stdout.decode("ascii").strip()
            except UnicodeError:
                reason = "query returned an invalid response"
            else:
                if policy in _EXECUTION_POLICIES:
                    return policy
                reason = "query returned an invalid response"
    raise ConfigError(
        f"Cannot read the host Windows PowerShell execution policy ({reason}); "
        "no sandbox command was launched."
    ) from None


# Where Windows PowerShell reads its policy from, strongest first.
_POLICY_VALUES = tuple(
    (hive, key, value)
    for key, values in (
        (r"Software\Policies\Microsoft\Windows\PowerShell", ("EnableScripts", "ExecutionPolicy")),
        (r"Software\Microsoft\PowerShell\1\ShellIds\Microsoft.PowerShell", ("ExecutionPolicy",)),
    )
    for hive in ("HKEY_LOCAL_MACHINE", "HKEY_CURRENT_USER")
    for value in values
)
_policy_query = threading.Lock()
_known_policies: dict[tuple, str] = {}


def _execution_policy_sources(shell: Path) -> tuple | None:
    """Everything the answer of the policy query depends on, or None if that can't be read."""
    if os.name != "nt":
        return None
    import winreg

    try:
        program = shell.stat()
    except OSError:
        return None
    found: list[Any] = [
        str(shell),
        program.st_size,
        program.st_mtime_ns,
        os.environ.get("PSExecutionPolicyPreference"),
    ]
    for hive, key, value in _POLICY_VALUES:
        try:
            with winreg.OpenKey(
                getattr(winreg, hive), key, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY
            ) as opened:
                found.append(winreg.QueryValueEx(opened, value))
        except FileNotFoundError:
            found.append(None)
        except OSError:
            return None
    return tuple(map(repr, found))


def host_execution_policy(shell: Path) -> str:
    """The host's policy, asked again only once something it depends on has changed.

    Starting PowerShell for the question takes seconds on a busy computer, for
    every command. The settings behind the answer are read each time, so a policy
    that somebody tightens counts from the next command on. A failed query is
    never remembered.
    """
    sources = _execution_policy_sources(shell)
    if sources is None:
        return _powershell_execution_policy(shell)
    if known := _known_policies.get(sources):
        return known
    # Commands that start together share one query.
    while not _policy_query.acquire(timeout=0.1):
        if stop_requested():
            raise CommandCancelledError("Windows PowerShell execution policy query")
    try:
        if known := _known_policies.get(sources):
            return known
        policy = _powershell_execution_policy(shell)
        if _execution_policy_sources(shell) == sources:
            _known_policies.clear()
            _known_policies[sources] = policy
        return policy
    finally:
        _policy_query.release()


def engine_capabilities() -> dict[str, Any]:
    """Static compatibility contract; never evidence of installation or readiness."""
    return {
        "contract": "alysis.windows-sandbox.capabilities",
        "schema_version": 1,
        "protocol": PROTOCOL_VERSION,
        "security_revision": SECURITY_REVISION,
        "platforms": ["win32-x64"],
        "containment": CONTAINMENT,
        "network_modes": ["off", "on"],
        "filesystem_modes": ["read-only", "workspace-write"],
        "qualification": "experimental-unqualified",
        "features": {
            "foreground": True,
            "session_background": True,
            "durable_services": False,
            "interactive_pty": False,
            "destination_allowlist": False,
        },
    }


def _helper_json(helper: Path, operation: str) -> dict[str, Any]:
    try:
        result = run_patiently([str(helper), operation], limit=_HELPER_LIMIT)
        # This is a strict UTF-8 machine protocol, rather than terminal output
        # eligible for the engine's legacy-code-page decoding fallback.
        stdout = (
            result.stdout.decode("utf-8") if isinstance(result.stdout, bytes) else result.stdout
        )
        stderr = (
            result.stderr.decode("utf-8") if isinstance(result.stderr, bytes) else result.stderr
        )
        if result.returncode:
            raise ConfigError(f"Native sandbox {operation} failed: {stderr.strip()}")
        value = json.loads(stdout)
        if not isinstance(value, dict):
            raise ValueError("expected an object")
        return value
    except CommandCancelledError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ConfigError(f"Invalid or unavailable native sandbox {operation} response") from exc


def _verify_helper_protocol(helper: Path) -> dict[str, Any]:
    metadata = _helper_json(helper, "protocol")
    if (
        type(metadata.get("protocol")) is not int
        or metadata["protocol"] != PROTOCOL_VERSION
        or type(metadata.get("security_revision")) is not int
        or metadata["security_revision"] != SECURITY_REVISION
        or metadata.get("implementation") != "alysis-windows-sandbox"
        or metadata.get("containment") != CONTAINMENT
        or metadata.get("network_modes") != ["off", "on"]
    ):
        raise ConfigError(
            "Native sandbox helper is incompatible with this engine. Update the engine and helper together; no command was launched."
        )
    return metadata


def resolve_helper() -> Path:
    if platform.system() != "Windows":
        raise ConfigError(
            "windows-native requires native Windows. In WSL2 use the Linux bwrap backend."
        )
    override = env_get("ALYSIS_WINDOWS_SANDBOX_HELPER")
    if override:
        candidate = Path(override)
        digest = env_get("ALYSIS_WINDOWS_SANDBOX_SHA256")
        if not candidate.is_absolute() or not digest:
            raise ConfigError(
                "A development helper requires an absolute ALYSIS_WINDOWS_SANDBOX_HELPER and ALYSIS_WINDOWS_SANDBOX_SHA256."
            )
    else:
        candidate = _ASSETS / "alysis-sandbox.exe"
        try:
            manifest = json.loads((_ASSETS / "manifest.json").read_text(encoding="utf-8"))
            if type(manifest["protocol"]) is not int or manifest["protocol"] != PROTOCOL_VERSION:
                raise ValueError("unsupported protocol")
            digest = manifest["sha256"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ConfigError(
                "Native Windows sandbox helper is not packaged. Build scripts/build_windows_sandbox.py or install a Windows sandbox-enabled release."
            ) from exc
    try:
        with candidate.open("rb") as binary:
            actual = hashlib.file_digest(binary, "sha256").hexdigest()
    except OSError as exc:
        raise ConfigError(f"Cannot read Windows sandbox helper: {candidate}") from exc
    if not isinstance(digest, str) or actual != digest.lower():
        raise ConfigError(
            "Windows sandbox helper integrity check failed. Reinstall the helper; no command was launched."
        )
    # A digest establishes the selected bytes, not their protocol. Development
    # pins can point at older helpers; fail before setup or execution mutates ACLs.
    _verify_helper_protocol(candidate)
    return candidate.resolve()


def _local_path(path: Path, *, directory: bool = True) -> Path:
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
        raise ConfigError(
            "Native sandbox paths must be absolute paths on a local NTFS drive; UNC paths are unsupported."
        )
    # Inspect before resolve so a junction cannot silently broaden the requested root.
    for item in (path, *path.parents):
        try:
            attrs = item.lstat().st_file_attributes
        except AttributeError:  # Pure policy tests on non-Windows hosts.
            attrs = 0
        except OSError as exc:
            raise ConfigError(f"Sandbox path is unavailable: {item}") from exc
        if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ConfigError(
                f"Sandbox roots and working directories cannot traverse reparse points: {item}"
            )
    if directory and not path.is_dir():
        raise ConfigError(f"Sandbox directory does not exist: {path}")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        kernel.GetVolumeInformationW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        fs = ctypes.create_unicode_buffer(32)
        if (
            kernel.GetDriveTypeW(path.anchor) != 3
            or not kernel.GetVolumeInformationW(path.anchor, None, 0, None, None, None, fs, len(fs))
            or fs.value != "NTFS"
        ):
            raise ConfigError("The native sandbox preview supports fixed local NTFS volumes only.")
    return path.resolve()


def powershell_literal(text: str) -> str:
    """``text`` as the inside of a PowerShell single-quoted string.

    PowerShell ends such a string at any of five quote characters, the
    typographic ones included, and reads a doubled one as itself. Doubling
    only the ASCII quote would let a folder or file name close the string
    and add statements to the command that was judged.
    """
    return "".join(char * 2 if char in "'‘’‚‛" else char for char in text)


def pointed_git_directories(roots: list[Path]) -> tuple[list[Path], list[Path]]:
    """Git directories behind the folders' ``.git`` files that a command could write.

    Returns those to write-protect, and those that cannot be protected because
    they are an approved folder or contain one: a write-protected folder cannot
    hold a writable one. That includes a Git directory outside the project when
    a folder inside it (its hooks, say) was approved, and a pointer that names
    the project folder itself. A directory with no approved folder in or around
    it is already unwritable and is left out.
    """
    from .git_safe import separate_git_directories

    protect: list[Path] = []
    unprotected: list[Path] = []
    for workspace in roots:
        for directory in separate_git_directories(workspace, name_rule=False, enclosing=True):
            if any(writable.is_relative_to(directory) for writable in roots):
                target = unprotected
            elif any(directory.is_relative_to(writable) for writable in roots):
                target = protect
            else:
                continue
            if directory not in target:
                target.append(directory)
    return protect, unprotected


def repository_directories(roots: list[Path]) -> list[Path]:
    """The folders' Git directories that hold a repository.

    ``.git`` where it is a folder, and what a ``.git`` file points to inside
    the folders. An empty ``.git`` that only reserves the name is not one:
    nothing but this engine has a reason to write into it.
    """

    def holds_repository(path: Path) -> bool:
        try:
            return (
                not path.is_symlink() and (path / "HEAD").is_file() and (path / "objects").is_dir()
            )
        except OSError:
            return False

    candidates = [workspace / ".git" for workspace in roots]
    candidates += pointed_git_directories(roots)[0]
    return [path for path in dict.fromkeys(candidates) if holds_repository(path)]


def git_directory_left_writable(root: Path, settings: ShellSandboxSettings) -> bool:
    """Whether a ``.git`` file names a Git directory this sandbox cannot write-protect.

    Asked by the command guard with the folders ``build_request`` will grant.
    Anything that prevents an answer counts as yes.
    """
    from .project_folders import allowed_roots

    try:
        roots = list(
            dict.fromkeys(
                [
                    root.resolve(),
                    *(Path(p).resolve() for p in settings.additional_workspace_roots),
                    *(p.resolve() for p in allowed_roots(root)[1:]),
                ]
            )
        )
        return bool(pointed_git_directories(roots)[1])
    except (OSError, RuntimeError, ValueError, ConfigError):
        return True


@dataclass(frozen=True)
class FileWorkerCommand:
    """A bounded request for the built-in worker. Only the engine selects the program."""

    arguments: tuple[str, ...] = field(repr=False)
    tool: str | None = None
    # What the allowed step changes, as the tool names it: relative to the project or absolute.
    changes: tuple[str, ...] = ()

    def uses_only_filesystem(self) -> bool:
        from .host_read_worker import FILESYSTEM_ONLY_TOOLS

        return self.tool in FILESYSTEM_ONLY_TOOLS

    def argv(self) -> list[str]:
        from .contained_read_tools import _worker_argv

        prefix = _worker_argv()
        if not Path(prefix[0]).is_absolute():
            raise ConfigError("Cannot identify the contained file worker executable.")
        return [*prefix, *self.arguments]

    def frees(self, protected: Path, *, root: Path, workspaces: list[Path]) -> bool:
        """Whether the step changes ``protected`` itself, something in it or a folder around it.

        The person or the approval rules allowed exactly this change, so an instruction file or a
        skill is an ordinary file for it. Every other protected name stays closed to the worker,
        and all of them to commands. The repository's and Alysis' own folders are never freed.
        """
        if any(protected == folder / name for folder in workspaces for name in _NEVER_FREED):
            return False
        for value in self.changes:
            changed = Path(os.path.normpath(root / value))
            if protected == changed or protected in changed.parents:
                return True
            if changed in protected.parents and not any(
                folder.is_relative_to(changed) for folder in workspaces
            ):
                return True
        return False

    def __str__(self) -> str:
        return "contained file worker"


def _filesystem_worker_tools(
    workspaces: list[Path], configured: list[Path]
) -> tuple[dict[str, tuple[Path, Path]], list[Path]]:
    from .windows_toolchain import installed_tools, tool_installation_roots

    required: set[str] = set()
    excluded: list[Path] = []
    for name, path in tool_installation_roots().items():
        # A grant for a tool (or a project containing it) still needs live admission.
        if any(
            root.is_relative_to(path) or path.is_relative_to(root) for root in workspaces
        ) or any(root.is_relative_to(path) for root in configured):
            required.add(name)
        elif not path.exists():
            # A native denial needs an existing object. Preserve ordinary admission
            # whenever a broader read would cover a slot we cannot explicitly deny.
            if any(path.is_relative_to(root) for root in configured):
                return installed_tools(), []
        else:
            # An interpreter grant often contains the bundled Git installation. An
            # explicit read denial keeps its bytes out of this worker's grants.
            excluded.append(_local_path(path))
    return installed_tools(only=required) if required else {}, excluded


# A console starts with the code page of the computer's language, and a program there
# writes "?" for every letter that page lacks. Nothing can bring those letters back, so
# the console is switched to UTF-8 before the command runs. It is the console's setting,
# so cmd and the programs the command starts follow it too. PowerShell keeps a setting
# of its own for what it pipes into a program. A console that can't be switched leaves
# at least PowerShell's own output. No cmdlet is used: see windows_mxc on its first lines.
_UTF8_CONSOLE = (
    "& { try { $e = [Text.UTF8Encoding]::new($false); $global:OutputEncoding = $e; "
    "try { [Console]::OutputEncoding = $e } catch { "
    "$o = [IO.StreamWriter]::new([Console]::OpenStandardOutput(), $e); $o.AutoFlush = $true; "
    "[Console]::SetOut($o); "
    "$o = [IO.StreamWriter]::new([Console]::OpenStandardError(), $e); $o.AutoFlush = $true; "
    "[Console]::SetError($o); $global:Error.Clear() }; "
    "try { [Console]::InputEncoding = $e } catch { $global:Error.Clear() } "
    "} catch { $global:Error.Clear() } }; "
)


# Before it deletes, moves or renames something on the current drive, PowerShell looks at every
# folder above it, and where those are hidden from the command it stops with "Access is denied",
# although the command may write there. It doesn't look when the path names its provider instead of
# a drive. So these three commands get their path that way and are the same commands otherwise:
# PowerShell writes the wrapper itself, with the parameters its version has. If that isn't
# possible, they stay as they are. All on one line: the command starts on the next one.
#
# A location on the drive is "Alysis:\\...", which only PowerShell knows: .NET and every program
# refuse it. So Get-Location, Resolve-Path and $PWD give the folder's real path there, a text
# that still has Path, ProviderPath, Drive and Provider. PowerShell can't stand in the real
# folder, so a real path given to Set-Location or Push-Location leads to the same place on the
# drive. It is the same folder either way; what the command may reach is decided outside of it.
_ITEM_COMMANDS = r"""& { try {
function global:Get-AlysisItemPath([object[]] $Path, [bool] $Literal) {
  $session = $ExecutionContext.SessionState.Path
  foreach ($item in $Path) {
    $provider = $drive = $null
    try { $full = $session.GetUnresolvedProviderPathFromPSPath($item, [ref] $provider, [ref] $drive) } catch { $global:Error.RemoveAt(0); $item; continue }
    if ($provider.Name -ne 'FileSystem') { $item; continue }
    $here = $session.CurrentFileSystemLocation.ProviderPath
    if (-not $Literal) {
      $escape = [Management.Automation.WildcardPattern]
      if ("$item".IndexOfAny('*?[]`'.ToCharArray()) -lt 0) { $full = $escape::Escape($full) } elseif ($full.StartsWith($here, 'OrdinalIgnoreCase')) { $full = $escape::Escape($here) + $full.Substring($here.Length) } elseif ($here -ne $escape::Escape($here)) { $item; continue }
    }
    "Microsoft.PowerShell.Core\FileSystem::$full"
  }
}
function global:Get-AlysisPlace([object[]] $Path) {
  $session = $ExecutionContext.SessionState
  $separator = [IO.Path]::DirectorySeparatorChar
  $root = $session.Drive.Get('Alysis').Root.TrimEnd($separator)
  foreach ($item in $Path) {
    $provider = $drive = $null
    try { $full = $session.Path.GetUnresolvedProviderPathFromPSPath($item, [ref] $provider, [ref] $drive) } catch { $global:Error.RemoveAt(0); $item; continue }
    if ($provider.Name -eq 'FileSystem' -and $drive.Name -ne 'Alysis' -and "$full$separator".StartsWith("$root$separator", 'OrdinalIgnoreCase')) { "Alysis:$separator" + $full.Substring($root.Length).Trim($separator) } else { $item }
  }
}
filter global:ConvertTo-AlysisRealPath {
  if ($_ -isnot [Management.Automation.PathInfo] -or $_.Drive.Name -ne 'Alysis') { Microsoft.PowerShell.Utility\Write-Output -InputObject $_ -NoEnumerate; return }
  $real = $_.ProviderPath.TrimEnd([IO.Path]::DirectorySeparatorChar)
  Microsoft.PowerShell.Utility\Add-Member -InputObject $real -NotePropertyMembers @{ Path = $real; ProviderPath = $real; Drive = $_.Drive; Provider = $_.Provider } -PassThru
}
$begin = '$scriptCmd = {& $wrappedCmd @PSBoundParameters }'
$each = '$steppablePipeline.Process($_)'
$end = '$steppablePipeline.End()'
$made = [ordered] @{}
foreach ($name in 'Remove-Item', 'Move-Item', 'Rename-Item', 'Set-Location', 'Push-Location', 'Pop-Location', 'Get-Location', 'Resolve-Path') {
  $cmdlet = $ExecutionContext.InvokeCommand.GetCmdlet("Microsoft.PowerShell.Management\$name")
  $text = [Management.Automation.ProxyCommand]::Create([Management.Automation.CommandMetadata]::new($cmdlet))
  if (-not $text.Contains($begin) -or -not $text.Contains($each) -or -not $text.Contains($end)) { continue }
  $moves = $name -like '*-Location' -and $name -ne 'Get-Location'
  if ($moves -or $name -eq 'Get-Location' -or $name -eq 'Resolve-Path') { $text = $text.Replace($begin, '$scriptCmd = {& $wrappedCmd @PSBoundParameters | ConvertTo-AlysisRealPath }') }
  if ($moves) { $text = $text.Replace($end, $end + '; $global:PWD = $ExecutionContext.SessionState.Path.CurrentLocation | ConvertTo-AlysisRealPath') }
  if ($name -like '*-Item') { $one = 'Get-AlysisItemPath $PSBoundParameters[$key] ($key -eq ''LiteralPath'')'; $piped = 'Get-AlysisItemPath $_ $false' } elseif ($name -in 'Set-Location', 'Push-Location') { $one = 'Get-AlysisPlace $PSBoundParameters[$key]'; $piped = 'Get-AlysisPlace $_' } else { $one = $null }
  if ($one) {
    $text = $text.Replace('$scriptCmd = {', 'foreach ($key in ''Path'', ''LiteralPath'') { if ($PSBoundParameters.ContainsKey($key)) { $PSBoundParameters[$key] = ' + $one + ' } }; $scriptCmd = {')
    $text = $text.Replace($each, '$steppablePipeline.Process($(if ($_ -is [string]) { ' + $piped + ' } else { $_ }))')
  }
  $made[$name] = [scriptblock]::Create($text)
}
foreach ($name in $made.Keys) { $null = $ExecutionContext.InvokeProvider.Item.Set("function:global:$name", $made[$name]) }
$global:PWD = $ExecutionContext.SessionState.Path.CurrentLocation | ConvertTo-AlysisRealPath
} catch { $global:Error.Clear() } };""".replace("\n", "; ")


# After "-Command", PowerShell ends with 1 when the last command failed, whatever code the program
# in it gave. This passes the program's own code on. "exit" would end the script before PowerShell
# has printed what it still holds back, a table for one. In constrained language mode the host can't
# be told a code, and the end stays the failure it was. The empty line and the semicolon keep it
# apart from a comment, a backtick or an unfinished statement at the end of the command.
_PROGRAM_EXIT_CODE = (
    "\n\n;if (-not $?) { try { "
    "$Host.SetShouldExit($(if ($LASTEXITCODE) { $LASTEXITCODE } else { 1 })) } "
    "catch { Microsoft.PowerShell.Utility\\Write-Error 'failed' -ErrorAction SilentlyContinue } }"
)


def _powershell_workload(
    shell: Path, cwd_root: Path, cwd: Path, cmd: str, real_location: bool
) -> dict[str, Any]:
    # PowerShell source is a single argv element. The host never evaluates it.
    # PowerShell's default C: drive tries to enumerate ancestors that an
    # AppContainer cannot read. A process-local drive starts at the granted
    # workspace, preserving relative commands without granting ancestor listing.
    ps_root = powershell_literal(str(cwd_root))
    relative_cwd = str(cwd.relative_to(cwd_root)).replace("/", "\\")
    ps_cwd = powershell_literal("Alysis:\\" + ("" if relative_cwd == "." else relative_cwd))
    # Unqualified command discovery scans every installed module before
    # finding these built-ins on a fresh, isolated profile. Import only our
    # bootstrap dependencies by their trusted installation paths first.
    bootstrap = _UTF8_CONSOLE + (
        r"Microsoft.PowerShell.Core\Import-Module -Name "
        r'"$PSHOME\Modules\Microsoft.PowerShell.Management\Microsoft.PowerShell.Management.psd1", '
        r'"$PSHOME\Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1", '
        r'"$PSHOME\Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1" '
        "-ErrorAction Stop; "
    )
    # The command starts on a line of its own. PowerShell quotes the line an
    # error is on: with everything on one line a mistake in the command was
    # reported with this preparation in front of it and a column counted from
    # the start of it, which nobody who wrote the command could read.
    on_the_drive = (
        "$null = Microsoft.PowerShell.Management\\New-PSDrive -Name Alysis "
        f"-PSProvider FileSystem -Root '{ps_root}' -Scope Global -ErrorAction Stop; "
        f"Microsoft.PowerShell.Management\\Set-Location -LiteralPath '{ps_cwd}' "
        "-ErrorAction Stop; " + _ITEM_COMMANDS + "\n"
    )
    # "$PWD" is then a path every program takes. On the drive it was
    # "Alysis:\", which .NET refuses ("The given path's format is not
    # supported"), and the folder above it was the folder itself.
    in_the_folder = (
        "Microsoft.PowerShell.Management\\Set-Location -LiteralPath "
        f"'{powershell_literal(str(cwd))}' -ErrorAction Stop;\n"
    )
    source = bootstrap + (in_the_folder if real_location else on_the_drive) + cmd
    source += _PROGRAM_EXIT_CODE
    argv = [
        str(shell),
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        host_execution_policy(shell),
        "-Command",
        source,
    ]
    if real_location:
        # For the caller, which learns only later whether PowerShell can stand
        # in the folder; it must take this entry out before the request is sent.
        location = {"location": [in_the_folder, on_the_drive]}
    else:
        location = {}
    return {"argv": argv, **location}


def build_request(
    settings: ShellSandboxSettings,
    *,
    root: Path,
    cwd: Path,
    cmd: str | FileWorkerCommand,
    helper: Path,
    env_overrides: dict[str, str] | None = None,
    include_helper_read: bool = True,
    validate_trees: bool = True,
    real_location: bool = False,
) -> dict[str, Any]:
    """The request for one command.

    ``validate_trees`` refuses a folder that holds a hard-linked file or a
    link anywhere inside. The legacy helper needs that: it grants access by
    changing permissions, and a hard-linked file has one set of permissions
    for all its names. ``real_location`` makes the granted folder itself the
    command's location instead of a drive that stands for it; that needs a
    sandbox in which PowerShell can see the folders above.
    """
    if settings.network not in {"off", "on"}:
        raise ConfigError("Native Windows network policy must be explicitly off or on.")
    if settings.filesystem_access not in {"workspace-write", "read-only"}:
        raise ConfigError("Unsupported native sandbox filesystem policy")
    if not settings.clear_env or not settings.protect_repo_meta:
        raise ConfigError("Native Windows sandbox requires clear_env and protect_repo_meta.")
    root = _local_path(root)
    cwd = _local_path(cwd)
    from .project_folders import allowed_roots

    roots = list(
        dict.fromkeys(
            [
                root,
                *(_local_path(Path(p)) for p in settings.additional_workspace_roots),
                *(_local_path(p) for p in allowed_roots(root)[1:]),
            ]
        )
    )
    if any(path == Path(path.anchor) or path == Path.home().resolve() for path in roots):
        raise ConfigError("A drive root or the entire user profile cannot be a sandbox workspace.")
    cwd_root = next((path for path in roots if cwd.is_relative_to(path)), None)
    if cwd_root is None:
        raise ConfigError("Sandbox cwd must be inside an approved workspace.")
    # A venv continues importing the standard library and native modules from its
    # base installation. Protect both installations, including the inverse overlap
    # where the selected project is a descendant of a trusted Python directory.
    runtime_roots: list[Path] = []
    for prefix in dict.fromkeys(
        (sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix)
    ):
        runtime = Path(prefix).resolve()
        if not any(runtime.is_relative_to(path) or path.is_relative_to(runtime) for path in roots):
            continue
        runtime = _local_path(Path(prefix))
        if settings.filesystem_access == "workspace-write" and cwd.is_relative_to(runtime):
            raise ConfigError(
                "A trusted host Python runtime cannot be a writable sandbox working directory. "
                "Choose a project folder outside the engine's Python installations."
            )
        runtime_roots.append(runtime)
    from .host_runtime_policy import desktop_runtime_roots

    if os.name == "nt":
        from .windows_mxc_bundle import runtime_cache_root

        try:
            cache = runtime_cache_root()
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        if any(cache.is_relative_to(path) or path.is_relative_to(cache) for path in roots):
            if not cache.exists():
                raise ConfigError(
                    "A writable sandbox cannot contain an uninitialized helper cache. Choose a narrower project."
                )
            runtime_roots.append(_local_path(cache))

    for runtime in desktop_runtime_roots():
        if cwd.is_relative_to(runtime):
            raise ConfigError("A trusted Desktop runtime cannot be a sandbox working directory.")
        if any(runtime.is_relative_to(path) or path.is_relative_to(runtime) for path in roots):
            # A missing future runtime cannot be reserved through a broad writable
            # grant: refuse before the child can plant an installer destination.
            runtime_roots.append(_local_path(runtime))
    from .windows_toolchain import installed_tools, search_directories

    configured = [_local_path(Path(p)) for p in settings.windows_read_roots]
    excluded_tools: list[Path] = []
    if (
        isinstance(cmd, FileWorkerCommand)
        and cmd.uses_only_filesystem()
        and not settings.additional_read_files
    ):
        tools, excluded_tools = _filesystem_worker_tools(roots, configured)
    else:
        tools = installed_tools()
    tool_roots = list(
        dict.fromkeys(
            [
                *configured,
                *[directory for _, directory in tools.values()],
            ]
        )
    )
    if any(
        workspace != path and workspace.is_relative_to(path)
        for path in tool_roots
        for workspace in roots
    ):
        raise ConfigError(
            "A tool read root cannot contain the workspace; choose a narrower tool directory."
        )
    helper_root = _local_path(helper.parent)
    reads = list(
        dict.fromkeys([*roots, *([helper_root] if include_helper_read else []), *tool_roots])
    )
    # Every positive recursive grant can expose another name of a hardlinked
    # file. Read-only tool/helper roots need the same checks as the workspace.
    if validate_trees:
        for path in reads:
            _validate_workspace_tree(path)
    # PowerShell resolves ancestor metadata even with SeChangeNotifyPrivilege.
    # Grant only object traversal/attributes on private profile ancestors, never
    # directory listing or inherited read access to sibling projects/secrets.
    profile = Path.home().resolve()
    traverse = list(
        dict.fromkeys(
            str(parent)
            for path in reads
            for parent in path.parents
            if parent.is_relative_to(profile) and parent not in reads
        )
    )
    # Never propagate API tokens, profile paths, Python startup hooks or proxy credentials.
    env = {k.upper(): v for k, v in os.environ.items() if k.upper() in _SAFE_ENV}
    env.update({"CI": "1", "GIT_TERMINAL_PROMPT": "0"})
    for key, value in (env_overrides or {}).items():
        if key.upper() not in _SAFE_ENV:
            raise ConfigError(
                f"Environment variable {key!r} is not allowed in the native sandbox preview."
            )
        env[key.upper()] = value
    env["NODE_OPTIONS"] = _NODE_OPTIONS
    # Python asks the computer's language, not the console, how to write into a pipe.
    env["PYTHONIOENCODING"] = "utf-8"
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    shell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    # The isolated profile cannot discover host-user modules. Resolve built-in
    # cmdlets from this Windows PowerShell installation, just as the trusted
    # policy query does; never inherit a caller's module search path.
    env["PSMODULEPATH"] = str(shell.parent / "Modules")
    # Executable discovery and filesystem access must agree. Never inherit an
    # arbitrary host/project executable merely because it appears on PATH.
    configured_paths = [Path(p) for p in env.get("PATH", "").split(os.pathsep) if p]
    permitted_paths = [
        p
        for p in configured_paths
        if p.is_absolute()
        and any(p.is_relative_to(r) for r in tool_roots)
        and not any(p.is_relative_to(r) for r in excluded_tools)
    ]
    env["PATH"] = os.pathsep.join(
        map(
            str,
            dict.fromkeys(
                [
                    *search_directories(tools),
                    shell.parent,
                    system_root / "System32",
                    *permitted_paths,
                ]
            ),
        )
    )
    if isinstance(cmd, FileWorkerCommand):
        workload = {"argv": cmd.argv()}
    else:
        workload = _powershell_workload(shell, cwd_root, cwd, cmd, real_location)
    # A folder the command was let write for one operation is not a project:
    # the agent takes no instructions from it and no Git job runs there. What
    # exists of these names in it stays read-only; nothing is reserved. With
    # the reserved entries a copy of such a folder stopped at names that
    # "already exist", a zip reported a file in use, and robocopy left eleven
    # empty entries in the person's backup for good.
    plain = set()
    for value in settings.windows_plain_write_roots:
        try:
            plain.add(_local_path(Path(value)))
        except ConfigError:
            continue

    def protect(path: Path) -> bool:
        return path.exists() or not any(path.is_relative_to(folder) for folder in plain)

    protected_dirs = [
        workspace / name
        for workspace in roots
        for name in _PROTECTED_DIRS
        if protect(workspace / name)
    ]
    # A .git file can keep the repository somewhere else. Only exact paths are
    # protected here, so that folder is named explicitly. Git run later on the
    # host takes its configuration and hooks from there.
    repositories = pointed_git_directories(roots)[0]
    for directory in repositories:
        if not any(directory.is_relative_to(existing) for existing in protected_dirs):
            protected_dirs.append(directory)
    for workspace in roots:
        for parts in project_skill_root_relative_paths():
            path = workspace.joinpath(*parts)
            if protect(path) and not any(
                path.is_relative_to(existing) for existing in protected_dirs
            ):
                protected_dirs.append(path)
    # Reserve absent instruction files too: otherwise a command could plant
    # trusted-looking instructions for the host agent's next turn. The helper
    # materializes empty, protected file placeholders before granting writes.
    protected_files = [
        workspace / name
        for workspace in roots
        for name in _PROTECTED_FILES
        if protect(workspace / name)
    ]
    trusted_paths = [
        *protected_dirs,
        *protected_files,
        helper_root,
        Path(__file__).parent.resolve(),
        *(directory for _, directory in tools.values()),
        *runtime_roots,
    ]
    if getattr(sys, "frozen", False):
        trusted_paths.append(_local_path(Path(sys.executable), directory=False))
    if settings.filesystem_access == "workspace-write" and any(
        workspace.is_relative_to(path) for workspace in roots for path in trusted_paths
    ):
        raise ConfigError(
            "A writable workspace cannot be inside protected metadata or a trusted host runtime."
        )

    def closed(path: Path) -> bool:
        return (
            not isinstance(cmd, FileWorkerCommand)
            or path in repositories
            or not cmd.frees(path, root=root, workspaces=roots)
        )

    closed_dirs = [path for path in protected_dirs if closed(path)]
    # A repository can lie inside a folder that the step frees, and stays closed on its own.
    closed_dirs += [
        path
        for path in repositories
        if not any(path.is_relative_to(existing) for existing in closed_dirs)
    ]
    deny_write = [str(path) + (os.sep if not path.exists() else "") for path in closed_dirs]
    deny_write += [str(path) for path in protected_files if closed(path)]
    for path in [*protected_dirs, *protected_files]:
        if path.exists():
            _local_path(path, directory=False)
    if not validate_trees:
        # Without the search for hard links one case still has to be refused:
        # an instruction file with a second name. The command could change
        # the file through the name that is not protected.
        for path in protected_files:
            try:
                names = os.stat(path, follow_symlinks=False).st_nlink
            except OSError:
                continue
            if names > 1:
                raise ConfigError(
                    f"{path} has another name in the file system (a hard link); "
                    "a sandboxed command could change it through that name. "
                    "Replace it with a copy."
                )
    deny_write += [str(path) for path in tool_roots if path not in roots]
    deny_write.extend(map(str, excluded_tools))
    # Protect the trusted engine and helper even when developing their own repository.
    deny_write += [str(helper_root), str(Path(__file__).parent)]
    # The sandbox must not replace dependencies later imported by its host.
    deny_write += [str(runtime) for runtime in runtime_roots]
    if getattr(sys, "frozen", False):
        deny_write.append(str(Path(sys.executable)))
    if settings.filesystem_access == "read-only":
        deny_write.extend(map(str, roots))
    deny_read = [
        str(Path.home() / name)
        for name in (".ssh", ".aws", ".azure", ".gnupg", ".alysis", ".sylliptor")
        if (Path.home() / name).exists()
    ]
    deny_read.extend(map(str, excluded_tools))
    return {
        **workload,
        "protocol": PROTOCOL_VERSION,
        "cwd": str(cwd),
        "read": list(dict.fromkeys(map(str, reads))),
        "traverse": traverse,
        "write": list(map(str, roots)) if settings.filesystem_access == "workspace-write" else [],
        "deny_read": deny_read,
        "deny_write": list(dict.fromkeys(deny_write)),
        "env": sorted(env.items()),
        "network": settings.network,
    }


def _validate_workspace_tree(root: Path) -> None:
    """Reject existing aliases before any inheritable read/write grant is changed.

    Windows hardlinks share a security descriptor and file content. Granting
    one name can expose another name outside the granted tree. Reparse points
    are also unsupported in this preview. This snapshot does not close
    concurrent host-side replacement races during native ACL propagation.
    """
    pending = [root]
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    # DirEntry.stat on Windows reports st_nlink as zero. A
                    # fresh path stat opens the object and reads its link count.
                    info = os.stat(entry.path, follow_symlinks=False)
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & (
                        stat.FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        raise ConfigError(
                            f"Native sandbox preview cannot grant a tree containing reparse points: {entry.path}"
                        )
                    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                        raise ConfigError(
                            f"Native sandbox preview cannot grant a tree containing hardlinked files: {entry.path}"
                        )
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
    except OSError as exc:
        raise ConfigError(f"Cannot inspect sandbox grant tree safely: {exc}") from exc


def _parent_identity() -> dict[str, int]:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(kernel.GetCurrentProcess(), *(ctypes.byref(t) for t in times)):
        raise ConfigError("Cannot identify the engine process for sandbox lifecycle ownership")
    return {
        "parent_pid": os.getpid(),
        "parent_created": times[0].dwHighDateTime << 32 | times[0].dwLowDateTime,
    }


def helper_status() -> dict[str, Any]:
    helper = resolve_helper()
    return _helper_json(helper, "status")


# How long the helper and the shell may take before the command itself begins. The first
# time after a start, on a busy computer, that is longer than a short command's own limit.
_SANDBOX_SETUP_S = 120


class _FileWorkerTimeout(subprocess.TimeoutExpired):
    def __init__(self, expired: subprocess.TimeoutExpired, counts: tuple[int, int] | None):
        super().__init__(expired.cmd, expired.timeout, output=expired.stdout, stderr=expired.stderr)
        self.job_counts = counts
        self.why = getattr(expired, "why", None) or f"it took longer than {self.timeout:g} seconds"

    def __str__(self) -> str:
        message = f"Contained file worker was stopped: {self.why}."
        if self.job_counts is not None:
            total, active = self.job_counts
            message += (
                f" Of the {total} processes this worker had started, "
                f"{active} were running before cleanup."
            )
        output = "present" if self.stdout else "empty"
        return (
            f"{message} Worker stdout was {output} after cleanup. File operation outcome unknown."
        )


@dataclass(frozen=True)
class WindowsNativeRunner:
    settings: ShellSandboxSettings
    close_stdin: bool = True

    def _prepare(
        self,
        *,
        root: Path,
        cwd: Path,
        cmd: str | FileWorkerCommand,
        env_overrides: dict[str, str] | None = None,
    ) -> tuple[list[str], bytes]:
        if isinstance(cmd, FileWorkerCommand):
            raise ConfigError("Direct file workers require the Windows MXC backend.")
        helper = resolve_helper()
        request = build_request(
            self.settings, root=root, cwd=cwd, cmd=cmd, helper=helper, env_overrides=env_overrides
        )
        from .windows_private_state import protect_private_state

        previous_denials = set(request["deny_read"])
        protect_private_state(request)
        if set(request["deny_read"]) - previous_denials:
            # The legacy backend has no MXC lifetime pins for control-state
            # ancestors. Refuse intersecting scope rather than rely on ACLs
            # attached only to a replaceable child path.
            raise ConfigError("Legacy sandbox folders cannot overlap private application state.")
        from .host_runtime_policy import desktop_runtime_roots

        if any(
            runtime.is_relative_to(Path(grant)) or Path(grant).is_relative_to(runtime)
            for runtime in desktop_runtime_roots()
            for grant in request["write"]
        ):
            raise ConfigError(
                "Legacy sandbox writable folders cannot overlap trusted Desktop runtimes."
            )
        from ._windows_sandbox_bookkeeping import prepare_instruction_files

        # This runs only for an approved actual native execution, after policy
        # validation. Empty reservations persist; the helper still protects them.
        for workspace in request["write"]:
            if Path(workspace) == root.resolve():
                prepare_instruction_files(Path(workspace))
            else:
                from .sandbox_bookkeeping import capture_instruction_creations

                with capture_instruction_creations(Path(workspace)):
                    prepare_instruction_files(Path(workspace))
        request.update(_parent_identity())
        return [str(helper), "run-request"], json.dumps(request, ensure_ascii=False).encode("utf-8")

    def _execution_context(self, argv: list[str], request: bytes) -> str | None:
        return None

    def _uses_native_lifecycle(self) -> bool:
        return True

    def _begun_file(self) -> Path | None:
        """The file that is there once the shell has reached the command, if there is one."""
        return None

    def run(
        self,
        *,
        root: Path,
        cwd: Path,
        cmd: str | FileWorkerCommand,
        timeout_s: int,
        cancel_check: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        description = str(cmd)
        if cancel_check is not None and cancel_check():
            raise CommandCancelledError(description)
        with stopping_with(cancel_check):
            argv, request = self._prepare(root=root, cwd=cwd, cmd=cmd)
        execution_context = self._execution_context(argv, request)
        if cancel_check is not None and cancel_check():
            raise CommandCancelledError(description)
        # The native broker owns UI-restricted jobs that cannot be nested under
        # an engine observer job. Its private completion event proves that the
        # native process guards unwound; exit alone is never cancellation proof.
        with subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            **_OWN_CONSOLE,
        ) as child:
            keep_output_bounded(child)
            job = None
            lifecycle = None
            request_may_have_started = False

            def check_cancelled() -> bool:
                nonlocal request_may_have_started
                cancelled = cancel_check is not None and cancel_check()
                if not cancelled:
                    # The sliced wait sends input immediately after this check.
                    # Conservatively require native proof from this point on.
                    request_may_have_started = True
                return cancelled

            try:
                if os.name == "nt" and self._uses_native_lifecycle():
                    from ._windows_native_lifecycle import WindowsNativeLifecycle

                    lifecycle = WindowsNativeLifecycle(child, request)
                    request = lifecycle.request
                elif os.name == "nt":
                    from ._windows_sandbox_job import WindowsSandboxJob

                    job = WindowsSandboxJob(child)
                try:
                    preparation = None
                    begun = self._begun_file()
                    if begun is not None and isinstance(cmd, str):
                        preparation = Preparation(
                            started=partial(os.path.exists, begun),
                            longest_s=max(_SANDBOX_SETUP_S, timeout_s),
                        )
                    if cancel_check is None and preparation is None:
                        request_may_have_started = True
                        stdout, stderr = child.communicate(request, timeout=timeout_s)
                    else:
                        stdout, stderr = communicate_until_cancelled(
                            child,
                            input=request,
                            timeout=timeout_s,
                            cancel_check=check_cancelled,
                            measure=job.work_done if job is not None else None,
                            preparation=preparation,
                        )
                except BaseException as exc:
                    drain_error = None
                    job_counts = None
                    file_timeout = (
                        job is not None
                        and isinstance(cmd, FileWorkerCommand)
                        and isinstance(exc, subprocess.TimeoutExpired)
                    )
                    try:
                        if lifecycle is not None:
                            if request_may_have_started:
                                lifecycle.cancel()
                                stdout, stderr = child.communicate(timeout=75)
                                lifecycle.verify()
                            else:
                                # The trusted broker cannot spawn before its
                                # request. Cancellation won the first check,
                                # so no execution authority was delivered.
                                child.kill()
                        elif job is not None:
                            try:
                                if file_timeout:
                                    job_counts = job.process_counts()
                            except OSError:
                                pass  # Accounting is diagnostic only.
                            finally:
                                job.terminate_and_drain()
                        else:
                            child.kill()
                    except BaseException as error:
                        drain_error = error
                        # Closing the owned kill-on-close job still requests
                        # termination. Failure to prove drain must not be
                        # returned as a successful cancellation acknowledgment.
                        if job is not None:
                            job.close()
                        if child.poll() is None:
                            child.kill()
                    stdout, stderr = child.communicate(timeout=10)
                    if isinstance(exc, (CommandCancelledError, subprocess.TimeoutExpired)):
                        exc.stdout = decode_command_output(stdout)
                        exc.stderr = decode_command_output(stderr)
                        if isinstance(exc, CommandCancelledError):
                            exc.cmd = description
                    if drain_error is not None:
                        raise CommandCleanupError(
                            description,
                            stdout=decode_command_output(stdout),
                            stderr=decode_command_output(stderr),
                        ) from drain_error
                    if file_timeout:
                        raise _FileWorkerTimeout(exc, job_counts) from exc
                    raise
                if job is not None:
                    job.wait_empty()
                if lifecycle is not None:
                    try:
                        lifecycle.verify()
                    except RuntimeError as error:
                        raise CommandCleanupError(
                            description,
                            stdout=decode_command_output(stdout),
                            stderr=decode_command_output(stderr),
                        ) from error
            finally:
                if job is not None:
                    job.close()
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=10)
                if lifecycle is not None:
                    lifecycle.close()
        completed = subprocess.CompletedProcess(
            description,
            child.returncode,
            decode_command_output(stdout),
            decode_command_output(stderr),
        )
        if execution_context is not None:
            completed.execution_context = execution_context
        return completed

    def start(
        self, *, root: Path, cwd: Path, cmd: str, env_overrides: dict[str, str] | None = None
    ):
        from .background_runner import BackgroundProcessSpawn

        argv, request = self._prepare(root=root, cwd=cwd, cmd=cmd, env_overrides=env_overrides)
        child = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            **_OWN_CONSOLE,
        )
        try:
            assert child.stdin is not None
            child.stdin.write(request)
            child.stdin.close()
        except BaseException:
            child.kill()
            child.wait()
            raise

        def cleanup() -> None:
            if child.poll() is None:
                child.kill()
            child.wait()

        return BackgroundProcessSpawn(
            popen=child, cleanup=cleanup, started_argv=tuple(argv), termination_mode="direct"
        )
