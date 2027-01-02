# Shell Sandbox

Alysis can run shell and verification commands inside a sandboxed environment. The sandbox is designed to reduce the blast radius of local command execution while keeping normal repository workflows usable.

The shell sandbox applies to `shell_run` and `shell_background`. `shell_output`, `shell_wait`, `shell_list`, and `shell_kill` operate on already tracked background processes and do not launch new sandboxed or host commands. Verification commands and the `verify_run` tool use the verification sandbox path, which reuses the same backend settings unless configured otherwise.

Sandboxing is not a substitute for reviewing code, dependencies, or commands before running them.

## Quick Start

Diagnose the current machine:

```bash
alysis sandbox doctor --smoke
```

Run guided setup:

```bash
alysis sandbox setup
```

Useful commands:

| Goal | Command |
| --- | --- |
| Diagnose readiness | `alysis sandbox doctor [--smoke] [--env]` |
| Guided setup (installs Bubblewrap on Linux when missing) | `alysis sandbox setup [--no-install]` |

## Backends

Alysis uses the sandbox built into each system:

- `bwrap`: Bubblewrap-based isolation on Linux, including WSL 2.
- `seatbelt`: the native macOS sandbox, used for shell commands and contained file workers.
- `windows-mxc`: the native Windows beta backend built on Microsoft's upstream
  sandbox runtime. The standalone Windows x64 CLI bundles its signed helper and
  selects it by default. See [installation and limits](windows-cli-sandbox.md).

Backend selection defaults to `auto`, which selects `windows-mxc` on native
Windows, native Seatbelt on macOS, and Bubblewrap on Linux/WSL.
An unavailable Windows helper fails closed; it does not trigger a host fallback.
On Linux without Bubblewrap, commands are refused until it is installed
(`alysis sandbox setup` installs it with the system package manager), unless
`shell_sandbox.unavailable_fallback` is `ask`.

Earlier versions also had a Docker backend. It was removed: configuring
`backend=docker` is now a configuration error that names the replacement.

Native Windows and WSL are separate runtime environments. The Windows candidate
runs Windows programs directly; Bubblewrap requires Linux (including a suitable WSL 2 environment).
Check backend availability from the same environment that runs Alysis with
`alysis sandbox doctor --smoke`. A passing CLI startup check does not prove
sandbox readiness.

### Bubblewrap

The Bubblewrap backend mounts the workspace at `/workspace`, provides isolated temporary and process namespaces where supported, and can use a hardened profile that avoids broad host mounts.

Install Bubblewrap with your operating-system package manager, for example:

```bash
sudo apt update && sudo apt install -y bubblewrap
```

Bubblewrap can run inside WSL 2 when its Linux namespace requirements are available.
When no backend is found, `alysis setup` offers to run the command above for you.
It is not a native PowerShell backend.

Bubblewrap finds commands through the launcher's `PATH`, without a list of known
language or package-manager names, using the same discovery logic as Seatbelt.
It mounts executable files, their canonical targets, and conventional adjacent
code directories (`lib`, `lib64`, `libexec`, `share`, `include`) read-only.
A `PATH` directory is not a recursive read grant: adjacent private files remain
unavailable. Relative and project-controlled PATH entries cannot promote external
symlink targets into runtime authority. Executable aliases preserve their identity,
so the requested custom installation does not silently fall back to a system one.
System tools and the engine's own Python runtime remain available. Aliases to
already mounted tools do not rescan or remount their system libraries. Links in
system PATH directories can also expose tools installed outside those mounts;
discovery admits their executable targets and code directories through the same
scope validation. Linked code directories include their canonical targets so
their dependencies remain readable, while private targets remain blocked.

A folder found this way can also hold private app state or the home folder. One
example is `share` beside `~/.local/bin`, when Alysis keeps its data in the default
place. Bubblewrap leaves such a folder out as a whole, with everything else in it,
and the command still runs. The program and its other code directories stay
available. Seatbelt blocks only the private part, so other files in the folder
stay readable there.

The engine's own Python follows the same rule. In a folder of its own, such as a
virtual environment, all of it is readable. Python can also be installed into a
folder that holds private app state or the home folder, such as `~/.local`. Then
commands can read only the interpreter, its library folders (`lib`, and `lib64`
where Python uses it) and `pyvenv.cfg`. If a link on the way to Python sits in such
a folder, for example `~/miniconda` leading to another disk, commands get the link
alone and its folder stays hidden. If the private state is inside Python's library
folder itself, every command is refused until Alysis is installed in its own virtual
environment or keeps its data elsewhere.

A tool that keeps support data in a left-out folder, or in another nonstandard
place, needs an explicit read-only installation scope from the launcher via the
`ALYSIS_DESKTOP_RUNTIME_ROOTS` JSON array (also usable when launching the CLI):

```bash
ALYSIS_DESKTOP_RUNTIME_ROOTS='["/opt/my-tool-installation"]' \
PATH="/opt/my-tool-installation/executables:$PATH" alysis
```

Use absolute canonical installation directories for support data outside the
discovered code paths. An executable shim does not grant arbitrary adjacent data.
The whole explicitly approved directory is readable,
so choose installation folders rather than a home directory or a mixed private
data/cache tree. An approved directory that holds private app state or the home
folder is refused, and so is any overlap with a writable workspace.
New non-system runtime grants require copy installation semantics, rather than hardlinks to
an external package store. Workspace symlinks, including npm executable links,
resolve within the mounted namespace; external ungranted targets stay unavailable.
A workspace file with several hardlinked names is accepted when all of them lie in
the approved folders, and all or none of them in protected metadata. Any other
hardlink is rejected because it can alias unapproved host content.
Approved Git metadata writes remain available when runtime or extra workspace
mounts are present; ordinary commands retain metadata protection on both aliases.
Missing future runtime generations stay protected but
are not mounted. Changes apply to the next launch; existing processes retain
their launch-time mounts until stopped.

This replaces implicit Node/Rust/version-manager root guesses and synthesized
language-specific environment variables. A tool that needs configuration should
receive it in its reviewed command or launcher configuration, within the normal
sandbox policy. This does not add the macOS permission-profile workflow to WSL.
Native Windows MXC is unchanged. Seatbelt retains its existing discovery semantics.

One existing language-specific compatibility rule remains in
`sandbox_runner._hardened_java_config_ro_bind_paths`: it admits `/etc/java-*` and
`/etc/.java` read-only. That convention can miss custom JDK configuration layouts.
Explicit runtime scopes are the general alternative; this change does not expand
the legacy exception.

Hardened Bubblewrap commands get a small `/etc` of their own: `passwd`, `group`,
`nsswitch.conf`, `hosts` and `resolv.conf` (the host's when the network is on).
Alysis writes these files into `alysis-code-<uid>` in the temporary directory, a
folder only the current user can change (mode 0700). It uses the folder only while
it is a real directory that this user owns and others can't write to, and while
every folder above it belongs to this user or root and is closed to others or
sticky, like `/tmp`. If someone else has taken the name, Alysis makes a folder with
a random name beside it, once per process. If no temporary directory is safe, it
uses its own data folder and creates the parts that are missing with mode 0700.
Root and other users never share these files, so none of them can choose the hosts
or DNS servers another user's commands see.

Bubblewrap mounts these files by name, so Alysis never keeps them inside a folder a
command is given: the project, another granted folder or a server job's folder,
even one the command may only read, because the next command may write to it.
Otherwise a command could replace `hosts` with a link to any file on the computer,
and later commands would read that file as `/etc/hosts`. When `TMPDIR` is inside
such a folder, or such a folder holds `TMPDIR`, Alysis uses `/tmp` or its data folder
instead. If neither is safe, the command fails with an error that asks for another
`TMPDIR`.

The opt-in native regression is
`ALYSIS_RUN_BWRAP_RUNTIME_TESTS=1 python -m pytest -q tests/test_bwrap_runtime_scopes.py`.
It exercises arbitrary executable names, Unicode installation paths, separate
shims/dependencies, scope removal, denied sibling/private reads and denied runtime
writes in both read-only and workspace-write modes. Runtime inspection checks
cancellation and the foreground command deadline; background preparation has a
30-second deadline. Replay on WSL before qualifying a Windows/WSL release.

A command with the default access (strict mode, the hardened profile, network off,
clean environment, protected metadata, nothing granted) also gets limits for what
Linux namespaces leave open. They apply in the foreground, in verification and in
the background, for every user, on x86-64 and ARM outside WSL:

- A system call filter. It refuses kernel keyrings, io_uring, namespaces of the
  command's own, and every socket that is not a Unix, IP or netlink one. A program
  that builds its own sandbox from user namespaces, as some browsers do, needs its
  option to run without it, as it does in a container.
- Sockets and named pipes inside the tool directories above are hidden if they are
  there when the command starts. A service outside the sandbox may be listening on
  them.
- A `.git` or `.alysis` that an approved folder does not have yet is reserved
  while the command runs, so the command cannot create it. The empty placeholder
  is removed once everything the command started has ended, so a server in the
  background keeps it in the project for as long as it runs. Git does not take the
  empty folder for a repository. `git init` keeps working; a person approves it.

The same limits do not make a background command skip anybody:
a person approves each one whose effects cannot be read from its text.

Bubblewrap takes every capability from a normal user's command, and leaves root's
all of them unless told otherwise. Alysis drops them for every command that root
runs in it, whatever its access. Everything in `/proc` that is not about a process
becomes read-only there too, because root owns kernel settings that name programs to
run outside the sandbox. Without capabilities, root can change a file in the project
only where the file's permissions allow it, as any other user can. Use the project's owner
instead of root if commands cannot write there.

#### Inside a host's own sandbox

A launcher can hold the whole engine in a sandbox of its own whose filter refuses `mount`,
as an Alysis Cloud server does for each owl. Bubblewrap can't start a second sandbox there.
Such a launcher sets `ALYSIS_HOST_SANDBOX=1` in the engine's environment. The engine then
runs its own file worker (reading, listing, searching and approved changes) directly, in the
launcher's sandbox. The worker gets the same folder checks and the same cleaned environment,
it has no input, and it can't change what a Bubblewrap launch mounts read-only, such as `.git`.

With no sandbox around it, the worker holds itself to what Bubblewrap would have shown it: it
opens no file and lists no folder outside the project folders and its own runtime, also not
through a link. At most it can show whether a path that a link or an argument names exists. Git
can't be held like that, and a repository's own files can point it anywhere, so it never sees
the project folder as a repository: patches are applied from an empty one, and the tools that
read a repository (`git_status`, `git_diff`, `git_history`) are refused. Searches read no ignore
files, so they also cover ignored files. These are the worker's own rules for Alysis's code, not
a boundary against hostile code, so the launcher's sandbox has to limit what the whole engine
can reach.

This covers only the engine's own file worker. Commands that a person or a model writes still
need a sandbox of their own and are refused without one. The variable changes nothing where
Bubblewrap can start.

#### In a machine with a closed network

With `ALYSIS_SHELL_SANDBOX_NETWORK=on` a person decides about every command whose effects
can't be read from its text, because it could change something on another computer. Some
launchers run the engine in a machine whose network lets nothing out, for example one that only
passes downloads from package sites on. Such a launcher sets
`ALYSIS_SHELL_SANDBOX_NETWORK_ENDS_HERE=1` in the engine's environment. Commands in Bubblewrap
then keep that network, and the approval rules and the system call filter are those of a command
without one. A project, a model or a saved setting can't set it.

The engine can't check this from inside. Set it only where uploads, messages and pushes are
impossible for the whole machine, and where it runs no service that commands must not use: they
share its network, so they also reach what listens on `localhost`, such as a database or
`alysis server`. It is meant for a machine that is made for one job. It has no effect on macOS
and Windows.

### macOS Seatbelt

Seatbelt uses `/usr/bin/sandbox-exec`; nothing needs to be installed. Shell commands,
background commands and contained file workers share the same filesystem policy.
Commands can read approved project folders and the system/toolchain/runtime files
needed to execute tools. Other file contents are denied; the names, sizes and dates of
files in other folders can be listed, except in Alysis's own data. Workspace-write permits
edits in approved folders; read-only denies edits in every approved folder.

Each invocation gets its own temporary directory and HOME, with a sanitized
environment by default. The directory survives for a background process's lifetime
and is removed during cleanup. Other system temporary directories are not writable.
A command in the Windows sandbox gets a scratch folder as well, for its temp folder
and its local application data. Its home is the person's real profile, where it can
read what tools keep and write nothing
([details](windows-cli-sandbox.md#what-a-command-finds-around-it)).
Private configuration, credentials and Desktop control state remain unreadable;
runtime files and protected repository metadata remain unwritable even when nested
inside a project. Ancestors of protected paths cannot be renamed out of their rules.

Seatbelt resolves symlinks at access time. Existing hardlinks require all aliases
to have the same approved access; unknown or mixed writable/read-only aliases
are rejected. New hardlinks are restricted to writable project sources.
Filesystem roots and the entire
home directory cannot be granted as a project. Read-only mode and multi-folder
requests never silently fall back to unsandboxed host execution.

With local-preview access disabled, network-off blocks loopback as well as external
IP traffic. An explicit local-preview grant permits loopback clients and listeners.
`verify_run` never has that grant: a check that was refused a local port carries
`local_port_refused` in its result, stays unpassed, and can run again through `shell_run`
with `permissions.local_preview`. On Windows a connection to a server outside the sandbox
times out instead. It carries the same mark only when Alysis itself is connected to that port,
so a server that is missing stays the failure it is.
This is
filesystem/process containment, not a VM or complete isolation from host services.
Run `alysis sandbox doctor --smoke` to verify native readiness on the current Mac.

### Background commands and previews

Background commands belong to the agent session on every system and backend:
they stop when the session closes, and none can be kept running after it. The
only process that outlives a session is a workspace preview (see "Local workspace
previews" below), which runs no commands and ends with the desktop app or editor that started it. Its metadata contains process
identity, readiness config, and runtime log paths, not raw commands or
inherited secret environment values.

## Default Settings

Current defaults:

| Setting | Default |
| --- | --- |
| `shell_sandbox.mode` | `strict` |
| `shell_sandbox.backend` | `auto` |
| `shell_sandbox.network` | `off` |
| `shell_sandbox.preview_access` | `auto` (resolves to `local` unless overridden) |
| `shell_sandbox.bwrap_profile` | `hardened` |
| `shell_sandbox.clear_env` | `true` |
| `shell_sandbox.protect_repo_meta` | `true` |
| `shell_sandbox.unavailable_fallback` | `refuse` |

In environment shorthand, the production default is:

- `network=off`

Mode behavior:

- `strict`: require a usable sandbox backend.
- `warn`: attempt sandbox execution and warn on setup problems; with the default fallback, it does
  not run on the host when a backend is unavailable.
- `off`: run on the host shell. This is an explicit unsafe opt-in.

The CLI defaults to refusing commands when no backend is available. A host that can display
per-command approvals may explicitly set `shell_sandbox.unavailable_fallback="ask"` (or
`ALYSIS_SHELL_SANDBOX_FALLBACK=ask`); each fallback command then needs approval to run on the host.
This fallback does not provide sandbox isolation.

### Permission modes decide the sandbox in a chat

In an interactive chat the permission mode sets the sandbox, the same way it does in the
desktop app, and changing the mode changes it from the next message:

| Permission mode | Sandbox | Writes | No backend available |
| --- | --- | --- | --- |
| Read only (`readonly`) | on | none | commands are not offered |
| Ask first (`review`) | on | workspace | asks before each command |
| Ask if risky (`auto`) | on | workspace | asks before each command |
| Full access (`fullaccess`) | off | not restricted | runs on the host |

A saved `shell_sandbox.mode` or `verify_sandbox.mode` does not change this. Two saved settings
that make it stricter do: `filesystem_access: "read-only"` and `unavailable_fallback: "refuse"`.
To keep the sandbox in Full access too, choose "Always on" under `/config` → Sandbox, or set:

```json
{
  "shell_sandbox": {
    "strict_under_full_access": true
  }
}
```

`ALYSIS_SHELL_SANDBOX_*` environment variables still override the permission mode.

One-shot runs (`alysis run`), piped chats, editor and ACP connections, and servers have nobody
in a chat to ask, so they keep using the saved settings and environment described above.

### Turning the sandbox off

To disable shell sandboxing for those runs:

```bash
export ALYSIS_SHELL_SANDBOX_MODE=off
```

or equivalent config:

```json
{
  "shell_sandbox": {
    "mode": "off"
  }
}
```

Use `off` only for trusted local work where you would run the same commands directly.

### Local workspace previews

Static HTML/CSS/JavaScript previews use the dedicated `workspace_preview_start` tool. The model
requests semantic access (`auto`, `local`, or `lan`) instead of choosing a raw bind address. The
runtime resolves an interface from the operating system and asks the OS for an available port
unless the user requested one. `auto` follows `shell_sandbox.preview_access` and currently falls
back to `local` when that setting is also `auto`.

LAN access requires approval unless the session already has explicit full-access consent. Each
LAN preview receives a random temporary credential; the returned `access_url` installs an
HTTP-only, same-site cookie and then removes the credential from the browser address. Tokens are
kept in a user-private service file, excluded from service metadata and request logs, and removed
when the preview stops.

The preview server disables directory listings, blocks hidden files, rejects symlink escapes
outside the selected workspace directory. Stop it with `shell_service_stop` using the returned
service id.

## Environment Configuration

Environment variables override config values:

```bash
export ALYSIS_SHELL_SANDBOX_MODE=strict
export ALYSIS_SHELL_SANDBOX_BACKEND=auto
export ALYSIS_SHELL_SANDBOX_NETWORK=off
export ALYSIS_SHELL_SANDBOX_PREVIEW_ACCESS=auto
export ALYSIS_SHELL_SANDBOX_CLEAR_ENV=1
```

Supported shell sandbox variables:

- `ALYSIS_SHELL_SANDBOX_MODE=off|warn|strict`
- `ALYSIS_SHELL_SANDBOX_BACKEND=auto|bwrap|seatbelt|windows-mxc`
- `ALYSIS_SHELL_SANDBOX_FALLBACK=refuse|ask`
- `ALYSIS_SHELL_SANDBOX_NETWORK=off|on`
- `ALYSIS_SHELL_SANDBOX_PREVIEW_ACCESS=auto|local|lan`
- `ALYSIS_SHELL_SANDBOX_BWRAP_PROFILE=compat|hardened`
- `ALYSIS_SHELL_SANDBOX_CLEAR_ENV=0|1`
- `ALYSIS_SHELL_SANDBOX_PROTECT_REPO_META=0|1`

Equivalent `config.json` shape:

```json
{
  "shell_sandbox": {
    "mode": "strict",
    "backend": "auto",
    "network": "off",
    "preview_access": "auto",
    "bwrap_profile": "hardened",
    "clear_env": true,
    "protect_repo_meta": true
  }
}
```

## Verification Sandbox

Verification commands use `ALYSIS_VERIFY_SANDBOX_MODE` or `verify_sandbox.mode`:

```bash
export ALYSIS_VERIFY_SANDBOX_MODE=strict
```

Supported values are `off`, `warn`, and `strict` (default `strict`).

Example config:

```json
{
  "verify_sandbox": {
    "mode": "strict"
  }
}
```

Verification commands default to strict sandboxing too. Verification reuses the
shell sandbox backend, network policy, and environment settings. Keep
network disabled unless a verification command genuinely needs outbound access.

The sandbox receives only commands that pass the verification contract
preflight. Ordinary verification commands are argv-compatible shapes. Exact
pipelines, redirections, or shell chaining are executed as trusted shell
expressions only when the expression came unchanged from host configuration, an
explicit user command, or a pre-existing repo/task checker. Model-inferred
shell chaining is rejected before sandbox launch. Interpreter snippets are
converted to explicit interpreter commands, such as `python -c`, when language
and syntax are clear; malformed prose is retained only as diagnostic/advisory
contract data.

Direct task-native evidence follows the same sandbox and mutation policy. If a
trusted command succeeds through `shell_run`, it can cover the verification
contract without a second `verify_run`. If that command changes
verification-relevant source, configuration, or requested outputs, the coverage
is stale until a later clean run succeeds.

## Production Profile

For production-style or shared environments:

```bash
export ALYSIS_SHELL_SANDBOX_MODE=strict
export ALYSIS_SHELL_SANDBOX_BACKEND=auto
export ALYSIS_SHELL_SANDBOX_NETWORK=off
export ALYSIS_SHELL_SANDBOX_BWRAP_PROFILE=hardened
export ALYSIS_SHELL_SANDBOX_PROTECT_REPO_META=1
export ALYSIS_SHELL_SANDBOX_CLEAR_ENV=1
```

Recommended practices:

- keep network disabled by default
- install project dependencies before the run instead of downloading packages during verification
- keep repository metadata protection enabled
- keep the environment cleared

## Troubleshooting

Run:

```bash
alysis sandbox doctor --smoke --env
```

Common cases:

| Symptom | Likely cause | Next step |
| --- | --- | --- |
| No usable backend | Bubblewrap is missing on Linux | Run `alysis sandbox setup`, or install the `bubblewrap` package, then rerun doctor. |
| Bubblewrap smoke test fails | The kernel does not allow unprivileged user namespaces | Allow them, or set `ALYSIS_SHELL_SANDBOX_FALLBACK=ask` to approve each command. |
| Slow WSL2 mounts | Repository is under `/mnt/c/...` | Prefer a Linux filesystem checkout under WSL. |
| `.git/` write denied | Repository metadata protection is active | Avoid writing repo metadata, or disable only for trusted local work. |

Disable repository metadata protection only when the task is trusted and needs it:

```bash
export ALYSIS_SHELL_SANDBOX_PROTECT_REPO_META=0
```

## Limitations

### File tools in the Windows candidate

The `host.file-policy-v1` capability extends the shell boundary to model-facing
file tools. Direct reads validate opened file objects and refuse private state,
reparse paths and multiply linked files. Recursive readers and final mutations
run in fixed workers inside the selected OS sandbox after the usual approval and
stale-file checks. Workers receive only bounded tool arguments, never provider
credentials. Their network is disabled independently of shell network access.

The supported worker implementations are Windows MXC, the explicitly selected
legacy Windows helper, hardened Bubblewrap, and macOS Seatbelt. Unsupported backends refuse these
operations instead of falling back to host execution. Explicit Full access with
sandbox mode off retains host execution; Full access paired with strict sandbox
settings does not disable the protected-path policy.

Windows uses a retained directory-relative file handle for larger request packets,
so junction changes cannot redirect host packet writes or cleanup. Git patches use
a temporary index and object store; they preserve the real index and LF/CRLF file
endings. If image publication partly succeeds, successful images remain in place
and the error identifies them; cleanup never follows a newly substituted path.

Bubblewrap refuses primary workspaces overlapping private configuration/data or
trusted writable runtime paths, including a project containing the active engine
virtual environment. Place the engine environment outside that project. Linked
folders, OneDrive placeholders and hardlinked source trees can be refused rather
than silently granted access. Installed-runtime tests are separate from unit tests
that deliberately run with shell containment disabled.

Candidate verification uses `scripts/qualify_contained_file_tools.py` with the
installed Python and a new synthetic output directory. Standalone Windows uses its
bundled pinned helper; explicit development overrides still require both helper
path and digest. WSL requires Bubblewrap. Neither successful local tests nor
Windows Server CI replace clean supported Windows client, signing and remote-peer
network qualification.

### Additional approved folders

Use repeatable launcher options before the command, for example
`alysis --add-dir C:\projects\engine run --path C:\projects\desktop`.
Desktop supplies per-chat grants and per-turn project-folder snapshots selected
through its native folder picker. The project controls shared instructions and
memory; each chat keeps its working directory for relative paths, repository
discovery and change history. File tools and shell commands can read/edit additional folders
using absolute paths or use one as their `cwd`. Additional folders are disclosed
in the model's environment context; they do not inherit instructions automatically.

CLI grants are captured from the trusted launcher for the process lifetime.
Desktop project-folder snapshots are captured per turn and propagated to worker
threads/processes; later turns use the current snapshot after folders are detached.
Project configuration, command environment overrides and later environment edits
cannot expand a captured runner's scope. Approval mode, filesystem write mode and
network access remain independent. Every approved folder is read-only under a
read-only policy, and every writable folder retains instruction/repository metadata
protection. Effective engine settings, Desktop control state and trusted runtimes
cannot become writable workspace roots.

Native MXC and the explicitly selected legacy Windows backend support these grants.
Linux/WSL requires hardened Bubblewrap with clean environment and metadata protection.
Real paths and the primary `/workspace` alias receive the same protections, including
nested approved roots. macOS Seatbelt supports these folders under the policy above.
Without one of these sandboxes, additional folders are refused; the engine never silently drops
the list or switches to host execution. Full access remains an explicit choice to run without the sandbox.

Approved folders, approval decisions and network policy stay separate. Not every
related feature is provided: secondary repository/history
selection, native protected Git writes and host-loopback
access are not provided by this candidate. MXC network-on permits outbound traffic;
inbound and host-loopback restrictions remain in place.

### Commands that need no person decision

A command whose effects cannot be read from its text needs a separate person
decision unless the sandbox it runs in bounds it. These do, each with its own
rule:

- macOS Seatbelt was proven to leave a command no route to a remote, no
  credentials and no way to stage a remote write, so a command with no grant
  follows the mode (`macos_seatbelt_20261024.md`).
- Bubblewrap on Linux leaves a command no route to a remote either, under
  the conditions below. A command with no grant then follows the mode.
- The Windows MXC sandbox is the boundary: a command in
  it follows the mode, and access it asks for (network, a local preview,
  folders) is decided by the access review, with no second mandatory card.
  Credentials, a literal Git command that changes the repository and
  networking the launcher turned on itself still need a person.
  [The Windows document](windows-cli-sandbox.md#commands-in-the-sandbox-follow-the-mode)
  has the conditions, the probe results and the known limits.

The legacy Windows helper is not claimed.

#### Bubblewrap on Linux

A command is bounded when all of this holds. Otherwise a person decides, and a run
with nobody to ask refuses it.

- The sandbox is strict, with network off, a clean environment, protected
  repository metadata and no granted access of any kind.
- Bubblewrap uses the hardened profile on x86-64 or ARM and is not run by root. Root's
  commands get the same limits and lose root's capabilities, but the kernel still treats
  that user id unlike any other, and not all of that was measured.
- Alysis does not run in WSL. Programs there can start Windows programs, and the
  sandbox was not measured against that yet.
- The command runs in the foreground or as verification. Background commands are not
  claimed, although Bubblewrap limits them in the same way.
- The project's Git metadata is in one place the sandbox can write-protect. A
  project that contains another repository, a submodule or a linked worktree is
  not bounded. Neither is one whose `.git` or `.alysis` is a symlink, or whose
  `.git` file names a directory inside the project.
- The project folder tells `.git` from `.GIT`. A folder shared from macOS or Windows
  often does not, and the second name gets past the protection of the first.

Some commands keep the person in every case:

- A push, a pull request or another write to a remote that the command states.
- A Git command that changes the repository (`git add`, `git commit`, `git switch`,
  `git merge`, `git init` and so on). It gets the whole Git directory
  writable, which includes the configuration and hooks that a later Git runs.
  `git config`, `git remote` and Git within a script never get it.

A command can still create a repository in a subfolder, as in the Windows sandbox.
Commands after that need a person, because the project then contains another
repository. Check such a folder before you run Git in it yourself.

The opt-in native tests run commands that try to leave the sandbox:
`ALYSIS_RUN_LINUX_CONTAINMENT_TESTS=1 python -m pytest -q tests/test_contained_command_approval_linux.py`.
Run them as a normal user and once more as root.

### Other limits

- The shell sandbox isolates shell and verification command execution, not every host-side orchestration step.
- Sandboxed commands can modify the mounted workspace. Protected repository
  metadata is mounted read-only for arbitrary shell commands.
- A sandbox reduces impact; it does not make untrusted code safe.
- Custom tools have their own subprocess execution and capability checks; they are not automatically routed through the shell sandbox.
