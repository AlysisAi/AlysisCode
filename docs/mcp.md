# MCP

Alysis can connect to external Model Context Protocol (MCP) servers and expose selected MCP tools, resources, roots, and prompts to supported runtimes.

MCP integration is intentionally explicit. User configuration defines connection details, project configuration may only narrow exposure, and readonly sessions do not expose MCP tools.

## Supported Transports

Alysis supports:

- stdio MCP servers
- synchronous Streamable HTTP MCP servers
- `tools/list` and `tools/call`
- optional `roots/list` support for the current workspace root
- optional listed resource access through Alysis-managed `mcp_resources_list` and `mcp_resource_read`
- optional manual prompt listing and retrieval through `alysis mcp prompts ...`
- static HTTP headers with `${ENV_VAR}` expansion
- OAuth for configured HTTP MCP servers through manual `alysis mcp auth ...` commands

Alysis does not currently implement GET SSE listening, resumability, polling, HTTP+SSE fallback, sampling, elicitation, resource subscriptions, resource templates, prompt subscriptions, or broad server-initiated request flows beyond the supported `roots/list` path.

## Runtime Exposure

MCP tools are exposed only in write-capable top-level runtimes:

- `interactive_chat`
- `one_shot`

MCP tools are not exposed in:

- `readonly` sessions, including the `ask` persona and `/ask` turns
- `subagent`

`enabled_in` entries that name a retired runtime (`forge_exec`, `swarm_worker`,
`conflict_auto_resolve`) are skipped. A server scoped only to retired runtimes runs nowhere.

## Config Files

User configuration uses the platform's configuration directory:

| Platform | Default user MCP file |
|---|---|
| Windows | `%LOCALAPPDATA%\alysis\alysis\mcp.json` |
| macOS | `~/Library/Application Support/alysis/mcp.json` |
| Linux | `~/.config/alysis/mcp.json` |

On Linux, `XDG_CONFIG_HOME` replaces `~/.config` when set. For CLI sessions,
`ALYSIS_CONFIG_DIR` overrides the configuration directory on any platform;
the MCP file is `<ALYSIS_CONFIG_DIR>/mcp.json`.

Project configuration lives at:

```text
<workspace_root>/.alysis/mcp.json
```

Both files use `schema_version: 1`. User config is authoritative for server connection details. Project config is lower-trust and can only narrow or disable an existing user-defined server.

One entry of a project file that can't be applied costs only itself; the session starts and
the other entries stay in force. An entry for a server the user doesn't have is left out. A
server whose entry is invalid, or allows more than the user's settings do, does not start in
that project, because the entry may have been meant to limit it. A warning names the file and
the server, and `alysis mcp status --json` lists each one under `config_problems`. The
same goes for a mistake in one server of the user's own file: that server does not start and
its name stays taken. A file that can't be read as a whole is still refused, and commands that
change the user's file refuse one with a mistake in it, so that no entry is lost.

## User Config Example

```json
{
  "schema_version": 1,
  "servers": {
    "docs": {
      "transport": "stdio",
      "command": "uvx",
      "args": ["example-docs-mcp"],
      "trust": "explicit",
      "enabled": true,
      "enabled_in": ["interactive_chat", "one_shot"],
      "allowed_tools": ["search", "read"],
      "roots_mode": "workspace",
      "resources_mode": "listed_read_only",
      "prompts_mode": "listed_get_only"
    },
    "tickets": {
      "transport": "http",
      "url": "https://mcp.example.com/mcp",
      "headers": {
        "Authorization": "Bearer ${TICKETS_MCP_TOKEN}"
      },
      "trust": "explicit",
      "enabled_in": ["interactive_chat"]
    }
  }
}
```

For stdio servers:

- `command` is required
- `args` is optional
- `env` may define per-server environment variables, including `${ENV_VAR}` references

For HTTP servers:

- `url` is required
- HTTPS is required except for loopback development hosts such as `localhost` or `127.0.0.1`
- `headers` may define static request headers with `${ENV_VAR}` references
- `oauth` may be used instead of an `Authorization` header

The only supported `trust` value is `explicit`.

## Parallel Search MCP example

[Parallel Search MCP](https://docs.parallel.ai/integrations/mcp/search-mcp) provides
web search and page extraction without a Parallel API key. Its anonymous tier is
free for exploration and light use, with rate limits.

Merge the `parallel` server from
[`examples/parallel-search-mcp.json`](examples/parallel-search-mcp.json) into the
`servers` object in your **user MCP file** (see [Config Files](#config-files)
for your platform's location), retaining your other servers. If you have no MCP
config yet, you can use the example as the whole file:

```json
{
  "schema_version": 1,
  "servers": {
    "parallel": {
      "transport": "http",
      "url": "https://search.parallel.ai/mcp",
      "trust": "explicit",
      "enabled_in": ["interactive_chat", "one_shot"],
      "allowed_tools": ["web_search", "web_fetch"]
    }
  }
}
```

No `Authorization` header, OAuth login, or additional MCP package is needed.
Connection details belong in user config; project config cannot add this server.
This opt-in server leaves the built-in `web_search` and your model settings unchanged.

Check the connection from your workspace, then start a new session:

```bash
alysis-code mcp status
alysis-code chat
```

Status should show `parallel` with `loaded:2` tools. In a write-capable session,
ask: "Use `mcp__parallel__web_search` to find the official Python venv documentation,
then use `mcp__parallel__web_fetch` to read it and explain how to create a virtual
environment." These aliases distinguish the MCP tools from the built-in web tools.
The same server is available to `alysis-code run`; it is not exposed in readonly
sessions or subagents.

If status reports a startup warning, check network access to the endpoint and any
project overrides. Free-tier rate limits can also prevent calls; wait before
retrying according to the server response. Remove the `parallel` entry or set
`"enabled": false` to disable it.

## SpecStream Search MCP example

[SpecStream](https://specstream.ai/docs/mcp) provides web search and page extraction
over a remote Streamable HTTP MCP server. Each search result carries its source URL.
It needs a SpecStream API key, sent as a Bearer token.

Merge the `specstream` server from
[`examples/specstream-search-mcp.json`](examples/specstream-search-mcp.json) into the
`servers` object in your **user MCP file** (see [Config Files](#config-files)
for your platform's location), retaining your other servers. If you have no MCP
config yet, you can use the example as the whole file:

```json
{
  "schema_version": 1,
  "servers": {
    "specstream": {
      "transport": "http",
      "url": "https://api.specstream.ai/mcp?tools=search",
      "headers": {
        "Authorization": "Bearer ${SPECSTREAM_API_KEY}"
      },
      "trust": "explicit",
      "enabled_in": ["interactive_chat", "one_shot"],
      "allowed_tools": ["search_web", "read_pages"]
    }
  }
}
```

Set `SPECSTREAM_API_KEY` in the environment that starts Alysis. The key stays out of
the config file and is expanded into the `Authorization` header at runtime. The
`?tools=search` query limits the server to its search tools, and `allowed_tools`
narrows them to `search_web` and `read_pages`.
Connection details belong in user config; project config cannot add this server.
This opt-in server leaves the built-in `web_search` and your model settings unchanged.

Check the connection from your workspace, then start a new session:

```bash
alysis-code mcp status
alysis-code chat
```

Status should show `specstream` with `loaded:2` tools. In a write-capable session,
ask: "Use `mcp__specstream__search_web` to find the official Python venv documentation,
then use `mcp__specstream__read_pages` to read it and explain how to create a virtual
environment." These aliases distinguish the MCP tools from the built-in web tools.
The same server is available to `alysis-code run`; it is not exposed in readonly
sessions or subagents.

If status reports a startup warning, check that `SPECSTREAM_API_KEY` is set and
valid; the server rejects an invalid key with HTTP 401. Also check network access to
the endpoint and any project overrides. Remove the `specstream` entry or set
`"enabled": false` to disable it.

## Project Overrides

Project config can narrow an existing user server:

```json
{
  "schema_version": 1,
  "servers": {
    "docs": {
      "enabled_in": ["interactive_chat"],
      "allowed_tools": ["search"],
      "resources_mode": "disabled"
    }
  }
}
```

Project config cannot introduce new servers, change transports, replace commands, change URLs, add headers, define OAuth, broaden runtime exposure, increase timeouts, or re-enable a server disabled by user config.

Allowed project override fields are:

- `enabled`
- `enabled_in`
- `allowed_tools`
- `denied_tools`
- `startup_timeout_s`
- `call_timeout_s`
- `roots_mode`
- `resources_mode`
- `prompts_mode`

For HTTP servers, `startup_timeout_s` applies to both the `initialize` request and
the HTTP acknowledgement of `notifications/initialized`. Each uses the configured
timeout; `call_timeout_s` governs subsequent requests. Stdio servers retain a short
post-notification observation window.

If one server fails to start, that server is left out of the session and the other
servers load. A server fails to start when it cannot be launched, `initialize` or
`tools/list` fails, its tool schemas or allow/deny policy are rejected, or adding it
would take the session past the MCP tool, schema or resource limits. Limits are applied
in configuration order, so earlier servers keep their tools. `alysis mcp status` shows
the server as `failed` with the reason (`startup_error` in `--json` rows), and the TUI
`/mcp` inspector shows it as failed. A failed server cannot be restarted into a running
session, because the session's tool list is fixed when it starts: fix it, then start a
new session.

A server that started and later ends (its program stops, or it breaks the protocol) fails
the call that was running, which is never repeated by itself. The next call starts the server
again, if it still offers exactly the session's tools, resources and prompts. A disabled server
stays off.

On Windows, when a bare `command` such as `npx` or `uvx` cannot be started directly, it
is looked up on the server's `PATH` with `PATHEXT` (for example `npx.cmd`). Arguments
passed to a `.cmd` or `.bat` launcher are quoted for `cmd.exe`; arguments containing
`"`, `%` or a line break are refused, so point `command` at the program itself (for
example `node.exe`) if you need them.

## Tool Policy

Use `allowed_tools` and `denied_tools` to keep the MCP surface narrow:

```json
{
  "allowed_tools": ["search", "read"],
  "denied_tools": ["delete"]
}
```

If `allowed_tools` is non-empty, only those tool names may be exposed. `denied_tools` removes tools from the effective catalog. A tool cannot appear in both lists.

Alysis assigns local aliases for exposed MCP tools using the server id or configured `tool_prefix`, for example:

```text
mcp__docs__search
```

## Approvals

MCP tool calls are approved like file changes, using the tool annotations the server
lists for each tool (`readOnlyHint`, `destructiveHint`):

| Mode | Asks before an MCP tool call |
|---|---|
| `readonly` | MCP tools are not available |
| `review` | Every call, unless the tool has `readOnlyHint: true` |
| `auto` | Only tools with `destructiveHint: true`, like file deletes; the approval reviewer answers when one is bound. `--yes` skips it |
| `fullaccess` | Never |

Only explicit `true` values count. A tool without annotations is treated as a write: it
asks in `review` and runs in `auto`. `destructiveHint: true` wins over `readOnlyHint`.
The approval kind is `mcp_tool_run:<server_id>/<tool_name>`, with `mcp_server_id` and
`mcp_tool_id` in the approval's tool identity. The approval preview names the server and
tool and shows the call's arguments as JSON. "Allow for this session" covers that one
tool for any arguments; a tool marked destructive asks every time. Resource tools
(`mcp_resources_list`, `mcp_resource_read`) only read the session's snapshot and never ask.

### Desktop app: your tool servers ask before every call

The desktop app turns on a stricter rule for its chat engines with
`ALYSIS_DESKTOP_TOOL_SERVER_APPROVAL` (`mcp/person_approval.py`). The CLI and IDE extensions
don't set it and keep the table above.

- Every call to a configured server asks a person, in `review`, `auto` and `fullaccess`,
  reads included. A server's `readOnlyHint` grants nothing. The approval reviewer never
  answers these, "Allow for this session" isn't offered and saved allow rules don't apply
  (deny rules still do). A run that can't ask a person doesn't dispatch the call.
  In `fullaccess` the app, and `alysis run` started by it, answer for the person.
- A tool the **person** marked "only reads" on the app's Plugins page runs without asking.
  The app stores marks in the file the variable names, tied to the server's identity: a
  SHA-256 of the transport and the URL, or of the transport, command and arguments,
  joined with NUL. A different program under the same id loses its marks. A missing,
  oversized, symlinked or malformed file means no marks.
- A value the engine can't parse keeps the rule on with no marks. The `exempt` list older
  apps sent for their Computer Use server is ignored.
- Resource tools and prompts are unchanged by this rule.
- `alysis mcp status --json` reports `tool_server_approval.active`, and per server
  `call_approval` (`every_call` or `permission_mode`) and `tools` (name, the server's
  read-only and destructive claims, and whether the person marked it), from the same code.

In Full access the agent can still run shell commands, so this rule keeps a tool server
from being used as a tool without the person; it is not a sandbox for the server.

## Roots

Roots are disabled by default. Enable the current workspace root for a server with:

```json
{
  "roots_mode": "workspace"
}
```

When enabled in a supported runtime, Alysis answers `roots/list` with a single `file://` root for the bound workspace. Roots are not exposed in subagents.

## Resources

Resources are disabled by default. Enable listed read-only resources with:

```json
{
  "resources_mode": "listed_read_only"
}
```

When enabled, Alysis lists resources for the session and exposes generic host tools:

- `mcp_resources_list`
- `mcp_resource_read`

Resource reads must target a `server_id` and `uri` that appeared in the listed session catalog. Arbitrary URI reads are blocked.

## Prompts

Prompts are disabled by default. Enable manual listed prompt access with:

```json
{
  "prompts_mode": "listed_get_only"
}
```

Prompt entries are not exposed as autonomous model tools. Users inspect them through:

```bash
alysis mcp prompts list
alysis mcp prompts get <server_id> <prompt_name>
alysis mcp status
```

Use `--refresh` on prompt list/get commands when you want to refresh the relevant prompt snapshot.

## HTTP OAuth

HTTP MCP servers may use an `oauth` block in user config:

```json
{
  "schema_version": 1,
  "servers": {
    "secure_docs": {
      "transport": "http",
      "url": "https://mcp.example.com/mcp",
      "oauth": {
        "client_id": "alysis",
        "scopes": ["docs.read"]
      },
      "trust": "explicit"
    }
  }
}
```

Supported OAuth fields are:

- `client_id`
- `redirect_host`
- `redirect_port`
- `scopes`
- `authorization_server_url`

Manage tokens with:

```bash
alysis mcp auth login <server_id>
alysis mcp auth status
alysis mcp auth logout <server_id>
```

OAuth tokens are stored in the user config scope, separate from `mcp.json`. Alysis does not write raw tokens into project config or session diagnostics.

OAuth currently requires an interactive authorization-code login. Device-code flow, dynamic client registration, token revocation, and browserless paste-back auth are not implemented.

## Environment And Secrets

Stdio servers receive a conservative baseline environment plus only the configured per-server `env` values. HTTP servers receive only configured request headers and OAuth bearer headers when applicable.

Resolved secret values are not written back into diagnostics, errors, or metadata. Missing environment variables fail clearly at config or runtime boundaries without printing the missing value.

## Diagnostics

External tool requests participate in bounded repetition reassessment even when
the task does not edit a repository. Three consecutive identical successful MCP
requests prompt the model to compare the latest evidence with its goal; a second
notice can follow at six. Changing the tool or
arguments (including a page cursor), an intervening local tool, or a failed call
breaks the exact-repetition episode. Independently, eight completed MCP calls
since the last notice trigger a progress checkpoint even when tools or arguments
change. Failed calls count toward this checkpoint; local calls do not. There is
at most one activity checkpoint, and both signals share a maximum of two notices
per turn. Routine activity therefore cannot consume the entire budget before a
later repetition episode. The checkpoint asks the model
to identify concrete evidence, remaining uncertainty and a useful next step.
Neither signal claims that external state is unchanged or the task is stuck.
The model can continue useful pagination or a justified wait, choose a
different observation or authorized action, or report a blocker. The detector
retains only an argument digest and counters. It does not force a tool, grant
permission, replay uncertain input, or supply completion evidence. MCP `is_error`
results are surfaced as failed calls.

For Responses, Chat Completions and Anthropic adapters, `llm_usage.request_plan`
retains content-free diagnostics measured from the adapted transport payload:
image/media/text part counts, final tool count, tool-choice kind and an allowlisted
reasoning-effort label where that wire dialect supplies it. Omitted effort means
the request did not specify that field, not that the provider disabled reasoning.
History/instruction/tool hashes and lengths support local request comparisons.
These fields do not log screenshots, URLs, tool arguments, tool names or credentials,
and do not prove the provider interpreted an image. Media accounting uses the
prepared-request measurement even after one-request screenshots are scrubbed.

Use:

```bash
alysis mcp status
```

`status` reports resolved server exposure, transport readiness, tool/resource/prompt stale state, and manual prompt availability without dumping secret values.

For a live IDE session, use the capability-negotiated `mcp.server.status`,
`mcp.server.enable`, `mcp.server.disable`, and `mcp.server.restart` protocol methods. These methods
are session- and server-bound and operate on the agent session's existing manager; they never create
a temporary manager. Status does not materialize a connection and reports a dead owned stdio
process as disconnected, and a server that did not start with the session as `failed`
(`startup_failed: true`). One stable client lease per
server is shared by frozen tool, resource, and prompt bindings. Lifecycle mutations require
Workspace Trust and an idle session. Reconnect is atomic: the old connection remains usable if the
replacement fails, differs from any frozen catalog, or reports a list-change notification while the
catalog fence is running. A successful validated reconnect clears stale state inherited from the
closed transport. Disabling remains fail-closed even if it happens before first catalog
materialization. Disabling or closing a session shuts down every exact owned connection and leaves
existing bindings fail-closed. Server-controlled stderr and remote response diagnostics are never
echoed through the IDE protocol error payload.

For prompt-enabled servers:

```bash
alysis mcp prompts list --server <server_id>
alysis mcp prompts get <server_id> <prompt_name>
```

Targeted prompt commands only load the requested server. Unfiltered prompt listing may touch all prompt-enabled servers for the selected runtime.

## Security Notes

- Keep MCP servers narrow with `enabled_in`, `allowed_tools`, and `denied_tools`.
- Put connection details and secrets in user config, not project config.
- Treat MCP tool results, resources, and prompts as untrusted external text.
- Tool annotations are hints from the server: a server can mark any tool read-only or leave
  out `destructiveHint`. Approval prompts rely on them, so connect only servers you trust
  and narrow the others with `allowed_tools` and `denied_tools`.
- Prefer readonly sessions for inspection when MCP access is not needed.
- Review project MCP overrides before trusting a workspace.
