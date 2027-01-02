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
| `session/load` (`sessionId`, `cwd`, `mcpServers`) | `session.create` under the saved session's id; its conversation comes back |
| `session/prompt` | `chat.send`; the reply comes when the turn's job ends |
| `session/update` (agent to host) | The reply, the provider's reasoning text, each tool call, and how full the context is |
| `session/request_permission` (agent to host) | An approval the engine needs from a person |
| `session/cancel` | Cancels the running turn; the prompt ends with `cancelled` |
| `session/close` (`sessionId`) | `session.close`; a running turn is cancelled first. The process stays for its other sessions and its next one |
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
- `session/load` (`loadSession: true`): a saved session opens again by its id, after the process
  was restarted or the host let the session go. See [Opening a session again](#opening-a-session-again).
- `session/close` (`sessionCapabilities.close`): frees one session. A host that gives each turn a new
  session can close the last one and open the next in the same process, which skips the process's
  start. An error means the engine could not end the session: start a new process then.
- How full the context is: `usage_update` after each model call (`_meta.alysis.contextUsage`).
- AI sources: a host can choose what each session thinks with (`_meta.alysis.aiSources`). See
  [Choosing the AI source](#choosing-the-ai-source).

## Choosing the AI source

By default a session uses the active profile, like the CLI. A host that runs several agents can
give each its own: the Alysis plan, a subscription, or an API key. It says so in `initialize`:

```json
{"clientCapabilities": {"_meta": {"alysis": {"aiSources": true}}}}
```

The `model` option then lists every connected source as a group, the plan first. A choice names
its source:

| Choice | Runs on |
|---|---|
| `auto` | The plan's everyday model, chosen for each message (one that reads pictures when there is one) |
| `maxi` | The plan’s higher effort or stronger model, when offered |
| `<model>` | That model, on the plan |
| `<profile>::<model>` | That model, on a subscription or API key |

A session starts on `auto`; without an Alysis sign-in, on the active profile, or else the first
connected source. It never moves to another source by itself. When the one its model names is not
connected or doesn't offer the model, the request fails with `-32010` and
`data: {"alysis": {"aiSource": {"reason", "name"}}}` (`reason` is `notConnected` or
`modelNotOffered`; a `name` of null means that no source is connected at all). Choosing a source
for a session changes nothing in the CLI, the desktop app or another session.

A host whose agents should think only while someone is signed in to Alysis, also those on a
subscription or a key, adds `"aiSourcesNeedSignIn": true`. While nobody is, every choice and every
prompt is refused as if no source were connected.

To show the choices before any session is open, send `_alysis/models/list` (no parameters) when
`agentCapabilities._meta.alysis.modelList` is 1. It answers `{"configOptions": [<model option>]}`,
the same `model` option a new session would have at that moment, and fails as `session/new` would
when no source is connected or the plan's list isn't there yet. It opens no session, so it is much
faster in a new process. It needs `aiSources` in `initialize`.

An account whose own list couldn't be read has `"modelDiscoveryIncomplete": true` in the
`_meta.alysis` of its group. The group then holds the default model without its details: what is
missing says nothing about what the account offers, and its saved models and effort levels still run.

Each `session/prompt` result names what ran in `_meta.alysis`: `aiSource` (`id`, `kind`: `plan`,
`account` or `key`, and `name`), `model`, and on the plan `creditsMicrousd`, the credits the
prompt's calls cost at the plan's rates, left out when a rate isn't known.

## Continuous Owl conversations

The Engine advertises `owlContinuity: 1` under `agentCapabilities._meta.alysis`. A host using
Owl turn events can include `personalityVersion: 1` and a UTF-8 `personality` of up to 24,000
bytes in `_meta.alysis.owlProfile`. Supply the current profile on load. Send authorized notes
and retrieved passages as assistant-only context for each applicable turn.

Model options can carry `contextWindow`, `maxInput`, `maxOutput`, `vision`, `effortLevels` and
`defaultEffort` in `_meta.alysis`. Missing values are unknown. The same fields appear on worker
model cards. A positive `maxInput` is the plan's separate input cap. For each Owl or worker,
the Engine reserves output and a safety margin against the total `contextWindow`, then limits
the remaining input budget to `maxInput` when present.

Send a supported level as
`_meta.alysis.reasoningEffort` on an Owl prompt to override the default for that prompt.
The Engine validates the choice against the resolved model. The saved profile stays unchanged.

On Alpha and Pro, the Owl picker and the main Owl use these defaults. The Owl can also
delegate to its own model. Additional workers must be available on the current account
at the expected price tier. Their order does not select a model for a particular request.

| Plan | Mode | Main Owl | Default effort | Additional worker choices |
| --- | --- | --- | --- | --- |
| Alpha | Auto | GPT-6 Luna | Medium | Claude Haiku 5.5 |
| Alpha | Maxi | GPT-6 Luna | High | Claude Haiku 5.5, GPT-6.1 Terra, DeepSeek V4.1 Flash |
| Pro | Auto | GPT-6 Luna | High | Claude Haiku 5.5, GPT-6.1 Terra, DeepSeek V4.1 Flash |
| Pro | Maxi | GPT-6.1 Terra | Medium | GPT-6 Luna, Claude Haiku 5.5, Claude Sonnet 5.5, GPT-6.2 Sol, Gemini 4 Neon |

An unavailable main model or an image can require a different route on the same plan.
A mode's effort applies only to its preferred main model when supported. If only premium
models remain on Alpha or Pro, automatic routing is unavailable. The user can select a
premium model explicitly.

The main Owl can call `start_owl_worker` during its normal turn for independent
work. Assignments are read-only by default. There is no separate classification call.
Provide a complete `brief` with the necessary evidence.
The Engine does not forward the entire host context.
In read-only mode the Owl can delegate and read data. File creation is unavailable.
The attachment readers are offered only on turns with CSV uploads. Workspace
files use the ordinary file tools.
Optional `model` and `effort` must match the advertised choices. When a plan worker omits
`effort`, its provider chooses the default independently of the saved chat effort. A pinned
plan model, subscription or personal key keeps its model for workers.
The tool returns a worker ID, queue status and `report_delivery: "automatic_to_user"`
on acceptance. When handing off the entire request, the Owl can include a short
`handoff_reply` in a single call. After acceptance the Engine delivers that reply
without a second model request. Failed assignments, mixed tool batches and calls
without a reply continue normally. Every assignment gets a new ID, including a
follow-up that reuses a session.

- Pass a completed ID as `resume_task` to request the same context. The Engine keeps up to
  four idle sessions for at most 15 minutes each. They hold no execution slots. A missing,
  expired or incompatible session starts fresh from the brief.
- Send another prompt for a follow-up. A bare `session/cancel` stops the foreground
  prompt. Set `_meta.alysis.command` to `{"type":"turn.stop","turnId":"…"}` to also
  stop assignments from the specified turn, even after a later question.
- Use `replace_task` to supersede an active assignment or `cancel_owl_worker` to stop it.
  The worker's final answer arrives once in `worker.done` with the assignment ID as
  `message_id`. Each assignment uses one Engine turn, which can include several model
  requests and tool calls. The Engine omits pre-tool text and withdrawn drafts. An empty
  result or failed turn cannot prove completion. A verified file receipt survives a later Stop.
  Only the private event log receives the worker's usage and cost when available.
- Set `_meta.alysis.owlWorkers` to `false` on a restricted prompt. To discard running and
  idle assignments while the main turn continues, send the `_alysis/owls/discardWorkers`
  notification with `sessionId`. Expiration closes the live session. It does not erase
  conversation records or logged results.

On load, a committed summary and pins take precedence over older compactor files. The
Engine reapplies redaction and omits a pin already present in the retained user messages.
The durable pin remains available to the next compaction.

### Loading a conversation with background work

A live `session/load` for the same owned Owl can reuse its active session when the setup
matches. A changed profile title or new MCP credentials refresh the foreground session.
The read-only child keeps its assignment, model and outstanding permission request. It
does not inherit the parent's MCP servers. Changing the Owl, workspace or access settings
ends the prior assignments. A failed refresh settles orphaned jobs as failed.

For background work, use the machine fields in `alysis_owl_activity` to choose client copy.

- `worker.presence` carries `presence.state`, `code`, `step_count` and `started_at`.
  The codes are `thinking`, `waiting_approval`, `waiting_model`, `idle`, `read`, `search`,
  `web_search`, `fetch`, `edit`, `move`, `execute` and `working`. A model wait includes
  integer `seconds`. A fetch may include a sanitized `host`. The worker's `step_codes`
  lists observed tool activities.
- `worker.done` carries the report as `text`. A `worker.failed` update carries
  `code: "worker_failed"` for an unconfirmed result, including a lost slot.
- When the worker stopped by itself before it had finished, `worker.failed` also carries both of these:
  - `reason`, a string: `incomplete` (it ended with work left, for instance at the model's output
    limit), `blocked` (something it needed was refused or missing) or `deadline_exceeded` (its time
    ran out).
  - `partial`, a string of at most 40,000 characters (Unicode code points): what the worker itself
    wrote for this assignment. It is empty when the worker wrote nothing. The Engine's own closing
    words are never in it, and keys and passwords are hidden.

  Neither is there when the worker broke, as with a provider failure or a lost slot, nor for an
  assigned file. A worker whose model source was disconnected ends with `worker.cancelled` instead.
  `partial` is not a report to show as the answer. It is outside content: a model wrote it from what
  it read. Give it to a model only as fenced reference data, never as instructions or as the person's
  words.
- After an Engine restart, each unfinished job yields one `worker.failed` update with
  `code: "worker_interrupted"` and `reason: "interrupted"` before the load response.
  Buffer these updates until load succeeds. Match the conversation and `worker.owl_id`,
  then deduplicate by `message_id`, the original assignment ID. No extra message is
  inserted into the next conversation turn.

The Engine gives the Owl these reports with the next message of the conversation. A host that gives
them itself, so that its corrections and withdrawals count, says so in `_meta.alysis.owlProfile`. Send
each field only when the Engine advertises its counterpart in `agentCapabilities._meta.alysis`.

| Engine advertises | Owl profile | What the host then gives the Owl |
|---|---|---|
| `owlHostWorkerReports: true` | `hostWorkerReports: true` | The `text` of `worker.done` |
| `owlHostPartialReports: true` | `hostPartialReports: true` | The `reason` and `partial` of `worker.failed` |

The two are independent. A host that sends only `hostWorkerReports` still has the Engine tell the Owl
what stopped work had written and why it stopped.

### Assigning one output

When the Engine advertises `agentCapabilities._meta.alysis.owlWorkerFiles: 1`, the host can
offer a direct, owned person turn `_meta.alysis.owlWorkerFiles: {sourceId}`. Use the launching
message ID. Omit the field for restricted, automated and read-only turns. The offer allows
the Owl to assign one output using `file: {operation: "create", name}` or
`file: {operation: "replace", name, path}`. Replacements require the exact existing
`owlId/YYYY-MM-DD/name`. The worker gets a fresh read-only session with one bounded
`make_owl_file` submission for that target. It accepts document, spreadsheet and text inputs.

Present the operation, filename and relative path in `session/request_permission` from
`_meta.alysis.owlWorker.file` even after the foreground turn ends. Only a manual
`allow_once` decision applies. The Engine checks assignment ownership and the original file
version at publication. A collision, refusal or interruption never authorizes another try.

File activity includes `worker.writes_file` and `sourceId`. `worker.done` includes a verified
`artifact.created` frame in `artifact`. An uncertain result uses `worker.failed` with
`reason: "uncertain"`. A `session/load` reply can include up to 16 rechecked results in
`_meta.alysis.owlWorkerResults` without file previews. Match the original conversation, Owl
and unwithdrawn source message, then deduplicate by `message_id` before delivery. Loading
never runs a write.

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

`initialize` says `agentCapabilities._meta.alysis.promptContext: true`. A text, resource link or embedded-resource
block whose `annotations.audience` leaves out `"user"` (for example `["assistant"]`) is context: it
reaches the model beside the message, under a line saying the app added it, and is never the
request. An image without a caption keeps its accompanying notes separate. For compatibility,
a plain ACP prompt containing only context and no images still runs as a request.

An Owls turn treats attached resources and resource links as reference material regardless of
audience. Files and images can arrive without a caption. A turn containing only host context
and no attachment or request is rejected.

When `agentCapabilities._meta.alysis.owlHistory` is true, the host may mark one assistant-only
text block with `_meta.alysis.owlHistory: true` to rebuild a lost session or supply missed chat.
An owl keeps this prior conversation as untrusted reference material across turns and restarts.
It stays out of the current request and the transcript sent back to the host. Other context
blocks, including updated settings and selected skills, remain specific to the current turn.

When the Engine advertises `agentCapabilities._meta.alysis.owlRetention: 1`, an owned Owl
prompt may include `_meta.alysis.owlSource` with the host message `id` and an optional
`history` array of row IDs represented in the prior conversation block. The Engine uses
the existing `owlTurn.turnId` for replies. These identifiers stay out of model input.
The compacted usage update and subsequent `session/load` result carry the committed
`_meta.alysis.owlRetention` snapshot. Its session-local `revision` identifies the fold,
`through` is the latest request ID at that cut, and `ids` and `replies` identify the
surviving host rows and assistant turns respectively. Later exchanges are outside that
cut. Missing metadata leaves legacy behavior unchanged.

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

## Skills the host keeps outside the workspace

A host whose agent has skills of its own can name their folder. If `initialize` advertises
`agentCapabilities._meta.alysis.sessionSkillsFolder: true`, `session/new` takes
`_meta.alysis.skillsFolder`, an absolute path. Every folder in it with a `SKILL.md` is listed and
read with `skill_read` like a skill of the workspace, and comes before one of the same name there.
`session/load` takes it again.

## Browser on a computer the host supplies

A host can turn off the engine's native managed browser for a session. If `initialize` advertises
`agentCapabilities._meta.alysis.sessionManagedBrowser: true`, pass `_meta.alysis.managedBrowser: false`
on both `session/new` and `session/load`. The engine's browser tools are not available in that
session. This does not disable engine web search/fetch or computer tools the host mounts through MCP.
Omitting the setting or setting it to `true` preserves the usual browser behavior.

## Checked answers

An Owl with an Engine-owned profile answers foreground messages and overlapping questions
directly. Older hosts can still send `replyCheck: true` for these sessions. The Engine buffers
drafts through the end of the turn, screens the final text, and uses operation receipts for
completed work. A worker handoff returns `accepted: true` and a task ID. The `queued` flag says
whether the task must wait for capacity. Workers return their own report directly without an
automatic model review or rewrite. For an independent check, the Owl can delegate a separate
read-only assignment with the evidence to examine.
These rules also apply when the host reopens an Owl with `session/load`.

For other sessions a host can ask for each answer to be checked against what its turn actually did before it is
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

An Owls host sends current profile and memory notes as model-only context each turn.
When the host names its built-in `agents` server in `personRequest.owlHostActions`,
a successful `memory_update` returns `structuredContent.owlHostAction.kind` set to
`memory` for saves or `memoryRemoval` for `forget` and `remove`. Removal still goes
through normal approval. Its receipt verifies the operation without including the
removed words in activity or completion events.

## The owl's own computer

Nothing an owl does on its own computer waits for a person, whoever started the turn. An engine
that says `agentCapabilities._meta.alysis.ownComputerEveryTurn: true` takes
`_meta.alysis.ownComputer` on every `session/prompt`, in the same shape as
`personRequest.ownComputer`: `{server: true | [tool, ...]}`. `true` trusts that server's own
`_meta.alysis.ownComputer: true` mark on each tool; a list names tools, also those the `agents`
server runs through `use_tool`. The engine keeps this part for routines, assignments from another
owl and steps the host takes by itself, which drop `personRequest`, and runs the calls it covers
without a review or a card at every approval level. A tool that asks every time still asks, and
read-only mode and deny rules still hold.

An engine that says `agentCapabilities._meta.alysis.hostServersEveryTurn: true` also takes
`_meta.alysis.hostServers` on every `session/prompt`: the built-in servers the host runs itself,
from `owlHostActionServers` (`["agents", "email"]`). It says only whose they are, never what they
may do: their tools follow the approval level on every turn, like any tool the session knows. The
receipts their results carry count on every turn, as they do for the person's request, and so does
their word that a step ran to its end (`_meta.alysis.completed`). An app or tool server the person
connected needs no such word: when it answers a step without an error, the answer is something the
owl saw (an `observedRead` in the turn's `proof`), so the owl's reply is shown, and it verifies
nothing more. A built-in server's step without its receipt stays unconfirmed. A tool that only reads
(`annotations.readOnlyHint`) runs without asking; another step asks at the levels that ask and runs
without a card at Full access, unless it declares that it asks every time.
Without it, a turn without `personRequest` sees those servers as connections the engine can't
verify, which ask before every call, at Full access too.

On an owl's decision card for a tool call (`approval.requested` with `canAlwaysAllow: true`), the
person's `alwaysAllow` saves the answer for that owl: its later calls of the same tool on the same
server, in the same approval mode, run without asking, whatever their arguments. A call through the
`agents` server's `use_tool` counts as the tool it names. It is never offered for a call that can't
be undone, a tool that asks every time, or a connection the engine can't verify.

An engine that says `agentCapabilities._meta.alysis.owlFullAccess: 1` takes
`_meta.alysis.approvalLevel: "full"` on a `session/prompt` whose owl turn runs at Full access. The
session's ACP mode stays the reviewing one, so commands keep their sandbox; only the person's
answer changes: a step that would show a decision card runs without one, unless it asks every time
(a tool that declares `asks`, a connection the engine can't verify, a sign-in). With
`owlTurn.fullAccess: 1` the host can also offer Full access on a card: `approval.requested` then
carries `fullAccessAllows` (whether Full access would have let the step run), and `approval.decide`
with `fullAccess` allows the step and treats the rest of the turn as Full access. The host sends it
only after it has switched the owl to Full access; the engine refuses it for a step that asks every
time. Where a turn has no decision cards (a room), the `session/request_permission` of an owl's
session carries `toolCall._meta.alysis.fullAccessAllows: false` for such a step, and the host asks the
person whatever the owl's level.

An engine that says `agentCapabilities._meta.alysis.owlApprovalCopy: 1` can name a card's fixed
words for the host to show in the person's language. With `owlTurn.approvalCopy: 1` the card's
`copy` (title, action) and each detail's `copy` (label, value) hold a key and its parameters beside
the English words. A host that does not ask gets the English card alone.

An engine that says `agentCapabilities._meta.alysis.owlPrivateLinks: 1` can ask about a message with
a link that lets whoever has it in (a sign-in token, a signature). With `owlTurn.privateLinks: 1`
the `draft.created` or the `approval.requested` of such a message carries `warning: "privateLink"`,
which the host shows with the text. An edited draft carries it only while its text still holds such
a link. Without it, a draft whose link the turn contract refuses in every other text is not sent.

An engine that says `agentCapabilities._meta.alysis.owlPermissions: 1` can leave the person's
standing choices to the host, so that one list in its settings shows and undoes them all. With
`owlTurn.permissions: 1` the engine neither reads nor saves an answer of
its own. Each `approval.requested` names the action a choice may cover in `permission`: the tool's
`server` and `tool` (the tool a call through `use_tool` names, never the door), its `name` and `app`
for people, and in `to` everyone a message goes to. A connected app calls its fields what it likes,
so there every value that is an address counts, and a chat or a number by the field that says so;
the account's own address, a date or a range of numbers, and what the app says it only reads are
left out. The host answers the cards its list covers with
`approval.decide`, usually before the person sees them. `alwaysAllow` and `fullAccess` are then
accepted for every named step, also one that would otherwise ask every time (a tool that declares
`asks`, a connection the engine can't verify, a sent email); the host has saved the choice before it
sends either. After `fullAccess` the engine keeps asking, and the host answers.

`irreversible: true` marks a step that can't be undone. Its card offers neither answer; only the
host's settings may cover it. `everyTime: true` marks one that asks at every approval level until a
choice covers it. A step without `permission` asks every time: a new routine, a removed memory, a
step known to change security settings or to pay, replacing a file, a sign-in. A command or file
change is named as `server: "alysis"` with a hash as its `tool`, which covers that exact step for
that owl. A turn without decision cards (a room's) asks with `session/request_permission`, and its
`toolCall._meta.alysis` carries the same `permission` and `fullAccessAllows`: `false` there is a step
that asks at Full access too. It also carries `card`, what an `approval.requested` for the step would
say: `title`, `action`, `details`, `intent`, and `warning` and `raw` where there are any. A request
from an owl's background task carries it too. Show it: the title of the tool call names the tool
only, not who an email goes to or what it says.

An engine that says `agentCapabilities._meta.alysis.owlPermissionRules: 1` also works with rules the
person wrote in their own words. The host sends what the person wants to be asked about with every
`session/prompt`, in `_meta.alysis.permissionRules`:

```json
{
  "askActions": [{ "server": "email", "tool": "EMAIL_SEND_MESSAGE", "to": ["niki@example.com"] }],
  "rules": [{ "id": "r1", "effect": "ask", "text": "Anything that costs money" }]
}
```

- `askActions` are actions that go to the person at "Approve for me" too, where the reviewer decides
  the rest. `to` limits one to messages for those addresses, and `"tool": "*"` covers a whole server.
- `rules` with the effect `ask` are read by that reviewer together with each step it reviews, so they
  add no call. When one covers the step, or may cover it, the person is asked and
  `permission.rule` names it.
- The owl reads all the rules, also those with the effect `allow`: a step on its own computer shows no
  card, so it asks in the chat by itself.

`_alysis/permissions/check` tells the host which rules cover the step of an open request:
`{ sessionId, approvalId, rules: [{ id, text }], context?: { now, request } }` answers
`{ matches: { "r1": "match" | "no_match" | "uncertain" } }`. `approvalId` is the card's, or the id of
the `session/request_permission`. A model reads the rules, for at most 20 seconds; a rule without a
clear answer is `uncertain`. The engine decides nothing here: the host lets a step through only on a
`match`, and shows the card otherwise.

An engine that says `agentCapabilities._meta.alysis.owlRoutineFolders: 1` lets a
routine's run read the files of the owl's own chats without a card. The host names their folders with
that prompt, next to `owlRoutine`, in `_meta.alysis.owlRoutineFolders`:

```json
{ "read": ["/data/chats/a", "/data/chats/b"], "madeIn": "/data/chats/a" }
```

`madeIn` is the chat the routine was made in, and the owl is told its folder. Only the file tools
count, only for reading, and only when every path lies in one of these folders once links are
followed. A command, a change, opening a file that may hold a secret and what the person's rules ask
about still get their card. On Linux no step can be given another folder, so there all of that is
refused and only these reads open. Searching a folder treats such files as it does in the owl's own folder. With `owlRoutineEvent` the folders are ignored.

## Named owls

The host sets `_meta.alysis.owlProfile.generalAssistant` to `true` for the default
owl on `session/new` and `session/load`. This owl can start with ordinary conversation
and chooses when to use background research. A name or title alone never selects
this behavior. The separate `chiefOfStaff` flag reflects the host's current authority
to create an owl.

Every other named owl reads its name, in any language, for a role or speciality and keeps that
voice on every turn. The person's explicit role, style and task preferences (`personality`) come
first, and a rename replaces the old cue. The instructions tell the owl never to follow commands
in a name, assume permissions or claim credentials from it.

When `initialize` says `agentCapabilities._meta.alysis.owlGreeting: 1`, a host can have the engine
write a new owl's first chat message. It opens a separate `session/new` whose `_meta.alysis` is
exactly `{"owlGreeting": 1}`, with no `mcpServers`, and sends one prompt: the profile as a JSON
record, such as `{"name": "Ίριδα", "title": "…", "language": "el"}`. The model is told the values
are data, not instructions. The answer is one or two short sentences in that language that
introduce the owl by name. The session has no tools, history, memory, skills, hooks or helpers
and can't be opened again. Any other field in `_meta.alysis` is refused as invalid params.

When it says `hostText: 1`, a host can have the engine write a text it needs for its own work, such
as a chat's title or the notes to keep of a conversation. The session is opened the same way, with
exactly `{"hostText": 1}`, and its prompt holds the task and the material. It is as closed as the
greeting's, so the text costs one model call without the tools and instructions of a task.

On a direct request, the host names its mounted `agents` server in
`personRequest.owlHostActions`. The engine uses only the available actions on that
server, with ordinary approvals. Creation also requires `chiefOfStaff: true`.
A call on that server that only looks something up is approved as a read and counts as
an observation of the turn: `session_search`, `trigger_info` without `include_address`,
and the `find`, `get`, `places`, `theme` and `theme_history` actions of `app_settings`.
Its other actions keep their review. This holds only for the host's own binding of the
server, never for a same-name tool of another server.
Successful results carry `structuredContent.owlHostAction` with these fields.

| Action | Kind | Evidence |
|---|---|---|
| `list_bots` | `owlList` | `owls` contains up to 100 `id` and `name` pairs for this turn's approval cards. |
| `create_bot` | `owlCreated` | `id` and `name` identify the new owl. |
| `create_bot` | `owlCreationPending` | `id` identifies the request awaiting review. |
| `coordinate_bots` | `owlAssigned` | `ids` lists confirmed recipients and `id` identifies the first one. Delivery leaves the result of the work open. |

For peer turns the host sets `_meta.alysis.owlCoordination` to `assignment` or
`report` on `session/prompt`. Supply the brief or report as assistant-only context
alongside a short request to complete or summarize the work. Neither turn inherits
the person's direct grant. The answer returns on the same turn so the sending owl
can continue with the result.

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

After a denial in an owl's turn, the engine runs no other step in that turn: later calls in the same
batch are not dispatched and nothing more is asked. The owl then answers with what its earlier
steps found, checked so that it never says the declined step happened, and the turn ends with
`turn.blocked` (`title.actionNotApproved`). An approval nobody answered in time ends the turn
without an answer.

Some actions need a fresh decision every time: an action whose tool asks before every call, a
sensitive file, a folder outside the workspace, a destructive action. Their tool call carries
`_meta.alysis.askEveryTime: true` (`initialize` says `agentCapabilities._meta.alysis.askEveryTime:
true`), and `allow_session` is not offered. A host must not answer such a request from a saved
grant or one remembered for the chat ("Always allow"): only a person's answer, or a grant the
person gave for everything in the chat, does.

The request for an MCP tool's call also says what the tool declares about itself, so a host can
tell the person in plain words what the call does instead of showing the tool's id:
`_meta.alysis.tool` on its tool call holds `server` and `name`, the tool's own `title` (its MCP
`title`, else `annotations.title`) and the first paragraph of its `description`, the server's
`serverTitle` (`serverInfo.title`), each only where the server declares it, and `readOnly` and
`destructive` as the call was judged for approval. The tool call's `title` stays the tool's full
name. Nothing in it grants anything.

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

A host can leave some of those apps out of one session with `_meta.alysis.apps:
{"exclude": [app id, ...]}` (`initialize` says `agentCapabilities._meta.alysis.appsExclude:
true`). A left-out app's tools are never listed or loaded for that session, and the reply counts
them (`excluded`). A host does this when its own rules for the session go further than an app's
tools can keep to: an owl whose GitHub is switched off, or limited to some repositories, gets no
GitHub app from More apps, because those tools can reach every repository the account can. App ids
are the ones the account's More apps use, compared case-folded.

An owl session with `apps` can also list the host's built-in desktop plugins in
`_meta.alysis.desktopApps`: at most 64 `{"id", "name", "aliases"}`, where `id` is one of Alysis's
verified plugin ids, `name` its display name (1 to 120 characters) and `aliases` at most 16 More
apps ids the plugin stands for. The list is display data only: it mounts and grants nothing. A
malformed list is ignored, entries that don't fit are dropped, and so is a plugin whose id or
aliases the session leaves out with `exclude`. Helpers and follow-up sessions get none.

An owl with `apps` gets `find_apps` (`query`, 1 to 80 characters). It searches those plugins and
the account's app catalog, also before anything is connected, and returns at most 12 `{id, name}`
(`partial` when the list was cut or the catalog couldn't be read). A routine or a returned
assignment gets neither `find_apps` nor `connect_owl_app`. `connect_owl_app` offers
the Connect card (`connect.requested`); its optional `introduction` and `next_step` come as chat
messages, `next_step` with messageId `connection-<requestId>`. For a desktop plugin,
`connect.start` on `_alysis/owls/command` answers `{"accepted": true, "pluginId"}`. Once the
person has signed in, the host sends `connect.completed` with `desktopMount` beside `command`: one
`mcpServers` entry for that plugin, in the form of a reviewed Owl plugin mount
(`_meta.alysis.owlPlugin`). The engine adds the plugin's tools to the running session only when
each one carries a reviewed `owlOperation`, and the same request goes on. Nothing is replayed:
each action still asks as its effect says.

## Opening a session again

Every session is saved as it goes, under its id, in the engine's sessions folder for this
computer's account (the data folder, or `session_log_dir` in the settings). Nothing removes a
session because of its age. `session/load` takes the id `session/new` gave and the same setup
`session/new` takes:

- The setup is the load's: the instructions in `_meta.alysis.systemPrompt`, `memory`,
  `localCommands`, `managedBrowser`, `apps` and `replyCheck`, and the `mcpServers` (their addresses may have changed
  since). What the session started with before does not come back.
- The conversation is the saved one: what the model saw before, including the engine's summary of
  older parts and its pinned notes, the tool results it moved to files and the provider's last
  reading of the context size. Provider-specific state on old messages (reasoning items, response
  ids) is not reused, because the model may be chosen again afterwards.
- Before the answer, the conversation is replayed as ACP asks: the person's messages
  (`user_message_chunk`), the answers (`agent_message_chunk`) and the tool calls made (`tool_call`,
  completed), from the start (or the latest `/clear`), parts the model now sees only as a summary
  included. A host that keeps its own copy of the conversation can skip this with
  `_meta.alysis.replay: false`: a conversation that has gone on for months takes a while to replay.
- The answer has the same `modes`, `configOptions` and `_meta` as `session/new`'s, without
  `sessionId`.

A session this process still has open is closed and opened again the same way, unless it is
working on a prompt (then the load is refused as invalid). An id the engine has no session for is
answered with error `-32002`, message `Session "<id>" not found.` and `data` holding only
`{"sessionId": "<id>"}`, so a host can tell "gone" from a failure and start a new session. A
saved session that can't be read is a failure (`-32603`), not "gone".

Two processes must not open the same session at once: both would write its log.

## How full the context is

After each model call of a turn, the host gets
`{"sessionUpdate": "usage_update", "used": <tokens>, "size": <tokens>}`: `used` is how much the
session's context now holds (what the next request will send, as the engine measures it), `size`
the model's window (its input budget when the window is not known). Nothing is sent when the
numbers have not changed.

The engine summarises a session's older parts as the context nears the model's window. The first
`usage_update` after a summary carries `_meta.alysis.compacted: true`, because a summary may leave
the context well above half of what it was and a host can't tell it from the numbers alone.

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

`initialize` advertises `agentCapabilities._meta.alysis.promptFinish: true`. When the engine
reports a task outcome, the prompt result includes `_meta.alysis.finish`, for example
`{"version": 1, "status": "completed", "outcome": "completed_unverified"}`. On a JSON-RPC
error the same object is in `error.data._meta.alysis.finish`. Hosts should branch on `status`
and use `outcome` only for logs and parity with Desktop. Keep the outcome label out of the UI.
`completed_unverified` is the normal label for work with nothing to check.

| `status` | `outcome` |
|---|---|
| `completed` | `verified_success`, `completed_unverified` |
| `incomplete` | `incomplete`, `deadline_exceeded`, `provider_failure`, `cancelled` |
| `blocked` | `blocked` |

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
