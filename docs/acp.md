# Agent Client Protocol (ACP)

`alysis acp` runs Alysis Code as an [Agent Client Protocol](https://agentclientprotocol.com)
agent: JSON-RPC 2.0 messages, one per line, on stdin and stdout. Any ACP host can start it:
editors such as Zed, and agent harnesses such as Alysis Owls.

```bash
alysis acp
```

It uses this computer's Alysis sign-in and settings (`alysis login`, the active profile, your MCP
servers, sandbox and permission rules). There is no separate sign-in step, so `initialize`
returns no `authMethods`.

## How it works

The command runs the engine's [IDE bridge](ide_protocol.md) in the same process and translates
between the two protocols. An ACP session is an ordinary engine session: the same tools,
approvals, sandbox, cancellation and secret redaction as the desktop app and the editors.

| ACP | Engine |
|---|---|
| `initialize` | Protocol version 1; capabilities below |
| `session/new` (`cwd`, `mcpServers`) | `session.create` in `cwd`, in "Ask for approval" mode |
| `session/prompt` | `chat.send`; the reply comes when the turn's job ends |
| `session/update` (agent to host) | The reply, the provider's reasoning text and each tool call |
| `session/request_permission` (agent to host) | An approval the engine needs from a person |
| `session/cancel` | Cancels the running turn; the prompt ends with `cancelled` |
| `session/set_mode`, `session/set_config_option` (`mode`) | `session.setMode` |
| `session/set_config_option` (`model`), `session/set_model` | `session.setModel` |

`session/new` returns the mode both as `modes` and as the first config option (`mode`, then
`model`), because hosts that support config options use only those. The modes are "Ask for
approval" (`default`), "Approve for me" (`auto`) and "Read only" (`read_only`).

### Capabilities

- Prompts: text, images (PNG, JPEG, GIF, WebP; up to 8 of 10 MB each), resource links and
  embedded text resources. Each image is saved in the workspace's `.alysis_images` folder, the same
  place a pasted image goes in the CLI. A model that declares vision input sees it; a model that
  reads text only is told the person attached images it can't see, with their paths, so it says
  so in the person's language. Screenshots that MCP tools return follow the same rule. Audio is
  not taken: a prompt with it is refused rather than run without it.
- MCP servers: stdio and HTTP (`mcpCapabilities.http`); an HTTP server's address must be `https`,
  or `http` on this computer, the same rule as for your own MCP servers. SSE is not offered.
- `session/load` is not offered yet: a host that restarts the process starts a new session.

## MCP servers from the host

The servers in `session/new` are added to that session only, next to the person's own MCP
servers, and are never saved. A host server whose name is already taken gets the next free id
(`computer`, then `computer-2`). Their tools are named `mcp__<server>__<tool>` like any MCP tool
and follow the same approval rules: a tool its server does not mark read-only asks before it runs
in "Ask for approval" mode. Their environment values and headers stay in this process: they are
not written to the IDE protocol, logs or session files.

A host server's tools go with every request, so the model can call them from its first turn, up
to the session's tool budget: the tool limit the model's provider declares for it, less the
session's own tools and the room a request may still need (the 20 tools one `tool_search` result
loads and the 5 a turn may add), or 64 tools when no limit is declared (and 120,000 characters of
schemas in either case). Under a declared limit only the latest search result's tools stay
loaded, so a request never passes it. The servers share the budget: each sends its first tools in
its own order, a server with fewer tools than its share sends all of them, and the others split
what is left evenly, the earlier ones in the order the host sent them taking the remainder. No
tool is left out: the rest wait behind `tool_search`, whose description names each such server and
how many of its tools wait, and the model finds them by the server's name or by what it needs.

`initialize` gives the schema budget as `agentCapabilities._meta.alysis.mcpToolSchemaBytes`, so a
host can share it among the servers it mounts. `session/new` names each server and how many of its
tools go up front:

```json
"_meta": {"alysis": {"mcpUpFront": [
  {"server": "agents", "tools": 53, "upFront": 19},
  {"server": "browser", "tools": 32, "upFront": 19},
  {"server": "data", "tools": 5, "upFront": 5}
]}}
```

## Instructions from the host

ACP has no system role, so a host that gives an agent standing instructions (an owl's role and
rules, say) would have to put them in every prompt, where they read as part of the person's
request. `initialize` says `agentCapabilities._meta.alysis.sessionSystemPrompt: true`, and
`session/new` takes the host's instructions as `_meta.alysis.systemPrompt` (text, up to 256 KB).
They join the session's system prompt under a line naming them as the host's, and each prompt
then carries only what the person asked.

## Context from the host

A host may put more than the person's words in a prompt: the time, passages recalled from earlier
conversations, notes of its own. ACP has no role for them, so they would read as part of the
person's request, and the engine's checks of the request (what it asks for, its language, the
action reviewer's reading of what the person allowed) would take them as the person's own.

`initialize` says `agentCapabilities._meta.alysis.promptContext: true`. A text or embedded-resource
block whose `annotations.audience` leaves out `"user"` (for example `["assistant"]`) is context: it
reaches the model beside the message, under a line saying the app added it, and is never the
request. Every other block is the request, as before. A prompt with context but no words of the
person's is read whole as the request, so it still runs.

```json
"prompt": [
  {"type": "text", "text": "Current time when this message was sent: …",
   "annotations": {"audience": ["assistant"]}},
  {"type": "text", "text": "Make primes.csv with the first 10 primes."}
]
```

## Commands on a computer the host supplies

A host that runs a session's commands on a computer of its own (an owl's private computer, offered
as MCP tools) can turn the engine's own commands off: `initialize` says
`agentCapabilities._meta.alysis.sessionLocalCommands: true`, and `session/new` takes
`_meta.alysis.localCommands: false`. Such a session offers no tool that runs programs on the
engine's computer (`shell_run`, background commands and services, `verify_run`, the workspace
preview server), runs no verification commands there, and starts its helpers and subagents the same
way; a mode or model switch keeps it so. Its file, search and question tools stay. Without the
setting, or with `true`, a session runs commands as before.

## Checked answers

A host can ask for each answer to be checked against what its turn actually did before it is
final: `initialize` says `agentCapabilities._meta.alysis.replyCheck: true`, and `session/new` takes
`_meta.alysis.replyCheck: true`. Before an answer is final, a separate model call without tools
compares it with the request, the context the host added and the turn's tool calls and their
results. When the answer claims an action no result shows, or gives a file name, value or result
other than the one a result gives, or stops short of work the person asked for, the model gets the
answer back with what is wrong and answers again. After two corrections it gives a plain status of
what was and wasn't done; a claim that status still makes is marked "⚠️ Not confirmed" for the
person. If the check gives no verdict twice, the answer is not shown and the turn says so.

In such a session the host never receives an answer the check hasn't passed. Message text is sent
when a tool call follows it (the model's words before acting), when the check passes it, or when
the turn ends on it; a draft the check sends back is never sent. While the check runs, the host
sees a tool call of its own ("Checking the answer against what was done", kind `think`).

## Memory kept by the host

A host that keeps its own memory for a session (an owl harness keeps one per owl) can turn the
engine's long-term memory off for it: `initialize` says
`agentCapabilities._meta.alysis.sessionMemory: true`, and `session/new` takes
`_meta.alysis.memory: false`. That session's turns get no saved-memory context and no memory tools,
so nothing one session saves reaches another through the engine. Without the setting, or with
`true`, the session uses the engine's memory as any session does.

## Approvals

When the engine needs a person's decision, the host gets `session/request_permission` with the
action as a tool call (`kind`, `title`, `locations`, and for a shell command
`rawInput.command`) and these options. A tool from an MCP server, the host's own included, is
titled with its full name, `mcp__<server>__<tool>`, on its tool call and on its approval, so a host
can tell which of its servers' tools asks.

| Option | Kind | Meaning |
|---|---|---|
| `allow` | `allow_once` | Run this action once |
| `allow_session` | `allow_always` | Run it, and run the same action again in this chat without asking (offered only when the engine has an exact scope for it) |
| `deny` | `reject_once` | Don't run it |

The answer goes back bound to the exact action that asked. A `cancelled` outcome, an error reply
or no answer within 15 minutes is a denial.

Some actions need a fresh decision every time: an action whose tool asks before every call, a
sensitive file, a folder outside the workspace, a destructive action. Their tool call carries
`_meta.alysis.askEveryTime: true` (`initialize` says `agentCapabilities._meta.alysis.askEveryTime:
true`), and `allow_session` is not offered. A host must not answer such a request from a saved
grant or one remembered for the chat ("Always allow"): only a person's answer, or a grant the
person gave for everything in the chat, does.

## Tools that declare their approval

An MCP server can say how each tool's calls are approved, in the tool's
`_meta.alysis.effect` (`initialize` says `agentCapabilities._meta.alysis.mcpToolEffects: true`):

| Effect | A call |
|---|---|
| `read` | runs without asking; counts only when the tool's `annotations.readOnlyHint` is also true |
| `own_change` | follows the session's mode, as any tool that acts does |
| `asks` | needs a fresh decision every time (above); the action reviewer never answers it |

A declaration can only make a call stricter; anything else in that field is no declaration. Each
call to such a tool carries `_meta.alysis.approval` in `tools/call`: `person` when a person (or the
host answering for them) allowed it, `automatic` when the mode, a saved rule or the action reviewer
did. The server can refuse a call whose approval doesn't fit the tool. The Alysis desktop app
bridges its plugins to owls this way.

## Connected apps

`session/new` takes `_meta.alysis.apps: true` to add the apps the signed-in Alysis account
connected under More apps (`initialize` says `agentCapabilities._meta.alysis.apps: true`). The
engine lists and calls them itself with the account's key; each action asks as its own effect
says. The reply's `_meta.alysis.apps` says how many joined (`loaded`) or, when none could, why
(`error`, a code such as `signed_out`). Failing to load them never fails the session.

## Modes and models

`session/new` returns the modes and the model choice:

- Modes: `default` ("Ask for approval", the engine's `review`), `auto` ("Approve for me": the
  engine's action reviewer answers what would otherwise ask, and asks the host's person when it
  can't decide) and `read_only`.
- `configOptions` has the `mode` select, then the `model` select. With the Alysis account as the
  active provider, the model select lists the account's models; with any other provider, the
  session's own model.

## The end of a turn

`session/prompt` ends with `stopReason`:

- `end_turn` when the turn finished;
- `cancelled` after `session/cancel`;
- `max_turn_requests` when the turn ran out of its time budget.

A turn that failed, including one stopped by the model's provider, ends with a JSON-RPC error
whose message says what happened. The result also carries the turn's `usage` (input, output,
total and cached input tokens) and, when the engine knows it, its cost in
`_meta.alysis.costUsd`.

ACP cannot take back text already sent. If a provider restarts a streamed answer, the agent
sends only what is new when the retried answer repeats the earlier one, and otherwise sends the
complete new answer after a blank line.

The engine may answer again in a later step of the same prompt, after a check asks the model to
look once more. A message that repeats one already sent in this prompt (whitespace aside) is not
sent again; one that says something else is sent from its start.

## Using it from an editor

In Zed, add the agent to `settings.json` (JetBrains IDEs read the same block from `acp.json`):

```json
{
  "agent_servers": {
    "Alysis": { "type": "custom", "command": "alysis", "args": ["acp"] }
  }
}
```

Any other ACP host takes the same command: `alysis` with the argument `acp`.
