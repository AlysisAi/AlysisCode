# Alysis Owls architecture

## How a message travels

The desktop App opens a sandboxed Owls view in Electron. In New Owls, the composer inside that view posts the person's message to the shell fork (MAUS). The shell routes it to the owl's conversation and sends an ACP JSON-RPC session/prompt over stdio to the Engine. The Engine runs its session loop, uses the selected model and executes authorized tools. Today the Engine's ACP updates go back through the shell, which translates them to its own feed. The embedded renderer subscribes to that feed and paints the conversation. Local views use the shell's loopback HTTP API and server-sent events. Signed-in remote views can use WebSocket or the paired relay. Desktop IPC manages the view, window, runtime, local files and settings. The target keeps those transports and uses one versioned event vocabulary from the Engine to the renderer. The separate legacy Owls UI and service use Desktop IPC and the Engine's HTTP API directly.

## Ownership

| Concern | Today | Target | Gap |
| --- | --- | --- | --- |
| Turn lifecycle | Engine owns model jobs. MAUS also owns live turns, queues, final rows and stop reconciliation. | Engine decides and emits. MAUS transports. App renders. | ACP completion, fork turn completion and renderer state arrive separately. |
| Model, provider and credentials | App hosts sign-in and key settings, MAUS persists each owl's choice, Engine resolves the choice, loads credentials and makes the call. | Engine owns catalogs, routing, keys and error classification. App presents choices. MAUS forwards the choice and session identity. | ACP model configuration and the shell's stored preference can disagree when a source disconnects. |
| Tool execution | Engine dispatches tools and applies execution policy. The fork hosts channel, app and computer tools exposed as MCP. | Engine controls execution and reports facts. MAUS transports calls to channel and host capabilities. | Engine and shell both expose host actions with their own activity records. |
| Plain-language steps | Engine has tool metadata and some activity titles, MAUS maps tool ids, and the renderer can clean up titles. | Engine supplies present- and past-tense descriptions. App renders them. | A missing title can expose a raw tool id or make status inconsistent. |
| Memory | Engine owns saved ACP sessions, context and compaction. MAUS stores transcript rows and can supply recall/context to the session. | Engine owns semantic memory and recall. MAUS can retain channel history for replay. | The host's recall window and Engine's resumed context are separate. |
| Routines and scheduler | MAUS schedules New Owls routines and restarts. The legacy Engine service has its own durable scheduler. | Engine schedules and records outcomes. MAUS translates triggers and delivers channel events. | Job limits, wake-ups and pause behavior can differ by runtime generation. |
| Approval and risk | Engine gates execution. MAUS and host computer/app endpoints also gate their own actions and settle cards. | Engine owns the turn's decision and card lifecycle. Host capability gates keep enforcing local policy. App renders and sends decisions. | More than one approval id or decision state can exist for the same action. |
| File creation and verification | Engine and mounted tools create files. MAUS stores or serves attachments and resolves paths. App owns local preview and file opening. | Engine verifies artifacts and emits facts. MAUS transports files and capabilities. App renders and opens them. | A file link or upload can look complete before a reopened file has been verified. |
| Error classification | Engine exposes ACP/provider errors. MAUS infers provider causes and supplies some messages. App handles transport and boot errors. | Engine classifies turn errors, writes plain text and offers one next action. MAUS and App report transport failures in their own layers. | A provider error can arrive as reply text, a legacy stop reason or a card. |
| Rendering | New Owls' conversation components live in the MAUS bundle hosted by App. The native legacy conversation lives in App. | App owns presentation. The hosted renderer follows the shared contract during migration. | The hosted and native reducers expect different shapes. |
| Local state | App stores desktop preferences, placement and view selection. MAUS stores channel state, conversation rows and attachments. Engine stores model session history. | App owns display state, MAUS owns delivery state, Engine owns turn and conversation facts. | Currently the same turn can be reconstituted independently from host rows and the Engine session. |
| Stop | App sends the action to the shell or legacy service. MAUS stops queued work and cards and calls ACP cancel. Engine cooperatively cancels its job and tool execution. | Engine owns stop scope, cancellation and the final receipt. MAUS forwards and App suppresses stale frames. | Shell and Engine settle separately and there is no shared terminal barrier. |

## Where things are

Paths are relative to the named repository. MAUS paths under server, shared and src refer to the
replayed tree. The fork's control checkout contains its patch series and build scripts.

| Function | App | MAUS | Engine |
| --- | --- | --- | --- |
| Entry and runtime startup | src/App.tsx, src/bots/NewOwlsHost.tsx, electron/main.ts, electron/runtime/newOwlsHarness.ts, electron/runtime/newOwlsView.ts | scripts/replay.mjs, patches/series, server/index.ts, src/main.tsx | src/alysis_code/cli_impl/commands/acp.py, src/alysis_code/acp/agent.py, src/alysis_code/bots/app.py |
| Composer to model call | src/bots/NewOwlsHost.tsx embeds the local composer. src/bots/OwlChat.tsx owns the legacy composer. | src/components/Composer.tsx, src/state/store.tsx, server/index.ts, server/alysis/engine-driver.ts, server/drivers/acp/core.ts | src/alysis_code/acp/prompt.py, src/alysis_code/acp/agent.py, src/alysis_code/ide/stdio_bridge.py, src/alysis_code/agent/session.py |
| Model/source and keys | electron/main.ts passes the detected CLI and account config, and src/settings/NewOwlsSwitch.tsx controls availability | server/alysis/engine-driver.ts, server/drivers/acp/custom-model-catalog.ts, server/drivers/acp/session-model-controls.ts | src/alysis_code/ai_sources.py, src/alysis_code/account_login.py, src/alysis_code/provider_auth/store.py, src/alysis_code/bots/owl_models.py, docs/credentials.md |
| Tools and work status | electron/runtime/newOwlsPlugins.ts connects desktop plugins | server/drivers/acp/core.ts, server/harness/live-steps.ts, server/alysis/owl-computer/mcp-proxy.ts, src/components/ChatActivity.tsx, src/components/ActivityRun.tsx | src/alysis_code/tools/registry.py, src/alysis_code/acp/updates.py, src/alysis_code/ide/stdio_bridge.py, src/alysis_code/bots/execution.py |
| Wire, transport and subscription | electron/preload.ts, electron/newOwlsPreload.ts, electron/runtime/newOwlsView.ts, electron/runtime/botsClient.ts, src/bots/api.ts | packages/phone-protocol/src/wire.ts, shared/wire.ts, server/contracts.ts, server/index.ts, server/sse-fanout.ts, src/lib/live-events.ts, src/lib/websocket-events.ts, src/state/store.tsx | src/alysis_code/acp/agent.py, src/alysis_code/acp/updates.py, src/alysis_code/ide/stdio_bridge.py, src/alysis_code/bots/app.py |
| Message storage, replay and memory | electron/runtime/appPreferencesStore.ts stores presentation settings. src/bots/BotsPage.tsx stores legacy selection. | server/store.ts, server/message-db.ts, server/routes/threads.ts, server/recall.ts, server/alysis/engine-context.ts, server/alysis/engine-checks.ts | src/alysis_code/session_reopen.py, src/alysis_code/acp/agent.py, src/alysis_code/bots/store.py, src/alysis_code/bots/memory_retrieval.py |
| Files, uploads and attachments | src/bots/OwlAttachments.tsx, electron/runtime/owlFilePreview.ts | server/attachments.ts, server/message-file.ts, server/routes/threads.ts, src/components/ComposerAttachments.tsx, src/components/AttachmentPreview.tsx | src/alysis_code/acp/prompt.py, src/alysis_code/bots/workspace_files.py, src/alysis_code/bots/files.py, src/alysis_code/bots/artifact_validation.py |
| Approvals, questions, drafts, connections | electron/main.ts owns native computer-link confirmation. src/bots/ClarificationCard.tsx handles legacy questions. | server/drivers/acp/core.ts, server/auto-approve.ts, server/host/ask-cards.ts, server/host/gmail-drafts.ts, server/host/mcp-sign-in-cards.ts, src/components/ApprovalCard.tsx, src/components/OptionCard.tsx | src/alysis_code/acp/agent.py, src/alysis_code/ide/stdio_bridge.py, src/alysis_code/bots/action_review.py, src/alysis_code/bots/clarifications.py |
| Stop and failure | src/bots/OwlChat.tsx, src/bots/api.ts, electron/runtime/newOwlsHarness.ts | src/components/Composer.tsx, src/components/ChatView.tsx, server/index.ts, server/person-stops.ts, server/live-turns.ts, server/drivers/engine-errors.ts, server/drivers/acp/core.ts | src/alysis_code/acp/errors.py, src/alysis_code/acp/agent.py, src/alysis_code/bots/runtime.py, src/alysis_code/ide/stdio_bridge.py |
| Routines and triggers | electron/runtime/owlsPlaces.ts connects local and cloud places | server/routines.ts, server/routine-due.ts, server/routine-execution.ts, server/routine-recovery.ts | src/alysis_code/bots/scheduling.py, src/alysis_code/bots/triggers.py, src/alysis_code/bots/runtime.py |
| Contract and fixtures | shared/owls-turn-events/contract.mjs, tests/owls-turn-contract-loaded.test.mjs | contracts/owls-turn-events/contract.mjs, patches/owls-turn-adapter.mts, server/alysis/owls-turn-adapter.mts in the replayed tree | contracts/owls-turn-events/schema.mjs, contracts/owls-turn-events/contract.mjs, scripts/sync-owls-turn-events.mjs, scripts/owls-scenarios.mjs |

## Three model access paths

All three start with the per-owl choice in the shell. Its ACP driver discovers the
Engine catalog and forwards model selection over ACP. The Engine separates a
source profile from its model, resolves it in the current account config and
refuses a disconnected selection.

| Path | Runtime decision | Where it can fail |
| --- | --- | --- |
| Alysis plan | The Engine reads plan availability and account model rows. Auto and Maxi route from the offered catalog and image capability. The Alysis gateway accounts for usage. | Sign-in may be missing, the plan inactive, the requested model unavailable, or a usage limit can be reached. The gateway may time out. |
| Connected provider account | The Engine opens the connected provider profile, reads its auth record and the provider's model catalog, and uses that session for the selected model. | The account can be disconnected or signed out. The provider can rate-limit the session, remove the model or become unavailable. |
| Own API key | The Engine resolves the key for the selected profile from its encrypted credential store or that profile's configured environment. It uses the profile's endpoint and protocol. | Missing or invalid keys, exhausted provider quota, model access changes, endpoint failures or network errors. The key stays out of the stream. |

## Duplication and highest-impact gaps

This ranking is based on the code paths above. There is no new latency measurement in this step.

1. **Turn ownership and Stop.** Engine jobs, shell live turns and rendered transcript rows have separate lifetimes. A delayed result can reach the renderer while the two layers are settling a stop.
2. **First visible response and activity.** Provider/session startup and model calls precede useful text. Meanwhile legacy typing and several tool/status shapes compete for one status line.
3. **Errors and recovery.** ACP error data, provider text, the shell's classification and host state have different failure vocabularies. Recovery actions depend on which layer first sees the failure.
4. **Artifact proof.** A persisted attachment, a local preview and a checked deliverable are different facts. Earlier paths can display a result before verification arrives.
5. **Questions, approvals and drafts.** Engine permissions and shell-specific cards each have their own decision and replay lifecycle. This is most visible when a session reconnects or a person stops while a card is open.

## MAUS to contract

The type-only adapter is server/alysis/owls-turn-adapter.mts in the replayed tree.
It translates trusted legacy transport data and forwards commands. It needs the
Engine's envelope, display text and evidence to publish contract events. Today
both the legacy paths and existing application behavior stay active.

| Legacy signal or concept | Event or command | What moves out of the shell |
| --- | --- | --- |
| Inbound user message, image inputs, room and channel routing | Transmit the user input to Engine. Preserve local echo and history in the existing transport. | The shell keeps routing and delivery. The contract projects the owl's own messages. |
| ACP assistant text chunks and message completion, stored assistant rows | message.delta and message.done | Remove assistant text reconstruction and competing completion notices once Engine emits stable message ids and boundaries. |
| ACP thought chunks, typing/composing, plan and live-task status | Raw thoughts are kept out of the contract. Engine's public first action and status use turn.ack and owl.state. | Retire presentation-only typing flags and fallback progress narration. |
| ACP tool call, tool call update, app/desktop work and progress | step.started, step.updated, step.finished and tool.activity | Remove identifier-derived labels, string inference and synthesis of client-side tool status. The shell still hosts capability calls. |
| File links, generated attachments and file output | artifact.created | Remove shell-generated claims of completion. Retain the file access and attachment transport. |
| Ask cards and reply routing | question.asked and question.answer | Move choice state and resumption into Engine. Preserve delivery and user identity at shell boundary. |
| ACP permission requests, human decisions and card state | approval.requested and approval.decide | Remove duplicate turn-card transitions. Keep authorization checks local to each host capability. |
| Outgoing message draft, send or discard | draft.created, draft.send and draft.discard. Engine emits timeline.event for resolutions. | Retire shell-owned decisions about whether work has been sent. Retain channel delivery and transport receipts. |
| Connected app sign-in cards and callbacks | connect.requested and connect.completed | Move ownership of why work is waiting and when it resumes into Engine. Keep auth handling in its existing secure boundary. |
| Routine and other durable status notices | timeline.event | Use Engine facts for work outcomes. Keep feed and channel delivery. |
| ACP prompt faults, sign-in or quota refusals, provider error rows | turn.blocked or turn.failed | Remove parallel classification for Engine-owned turns. Keep transport failure handling. |
| Stop button, natural stop, local work cancellation, ACP cancel and stop row | turn.stop and turn.stopped | Engine owns the cancellation receipt. Remove duplicate stop rows and turn transitions. |
| ACP prompt result and stop reason, last legacy row or tool receipt | Exactly one of turn.done, turn.blocked, turn.failed or turn.stopped | A tool receipt or partial reply cannot imply completion. Engine supplies the outcome and proof. |

## Version 1 stream rules

- Event objects have a flat type discriminator and the envelope v, turnId, owlId,
  seq and at. at is an ISO timestamp with an explicit time zone. Commands have
  their own typed payloads and use the authenticated session for routing.
- The Engine gives each event a strictly increasing safe integer sequence for
  its turn. The strict validator rejects repeated or decreasing values. The
  replay reader ignores them idempotently and drops events from other turns.
- Every recorded turn closes with exactly one terminal event. Validation fails
  if the stream closes without one or another event follows one. A done outcome
  needs at least one structured proof entry. The existing waiting, drafted,
  sent and scheduled outcomes can carry an empty proof list. The Engine owns
  the meaning and existence of proof.
- After turn.stopped all later frames are suppressed, including text, artifacts
  and approvals. Late results may be kept privately by the Engine. They never
  go into the renderer projection.
- Public labels, summaries and status come from the Engine. Correlation ids are
  opaque and stay out of rendered text. Known internal tool identifiers,
  diagnostic text and credential formats are rejected. The schema disallows
  arbitrary extra payloads, and approval raw carries only an opaque operation
  reference. Redact secrets before constructing frames, including across text
  chunks. No validator can infer every private string.
- A replay reader skips unknown event types and versions. The optional ignored
  callback receives a reason and numeric version only. The client can log that
  in development without logging the frame or showing an error to the person.
- The schema source is ENGINE/contracts/owls-turn-events/schema.mjs. The Engine
  generates standard JSON Schema and TypeScript declarations. The vendor copies
  have a checksum manifest, and the Engine sync check compares their contents to
  the canonical bundle. V1 can add event types that older readers may skip.
  A change an existing reader cannot parse requires a version bump.

## Run locally

Use Node 24, Corepack, Git and uv. The examples below are PowerShell from the
parent directory of the three worktrees. Use a fresh app profile.

~~~powershell
$engine = (Resolve-Path './AlysisCode').Path
$app = (Resolve-Path './AlysisCode-APP').Path
$fork = (Resolve-Path './alysis-owls').Path
uv sync --project $engine --frozen --extra dev --extra server --extra documents
git -C $fork fetch --refetch --no-filter origin refs/heads/upstream:refs/remotes/origin/upstream
$pin = Get-Content -Raw (Join-Path $app 'electron/runtime/owlsHarnessSource.json') | ConvertFrom-Json
$forkPin = Join-Path (Split-Path $fork) 'owls-app-pin'
git -C $fork worktree add --detach $forkPin $pin.forkCommit
git -C $forkPin sparse-checkout disable
Push-Location $app
corepack pnpm install --frozen-lockfile
corepack pnpm build:managed-cli-runtime
$env:ALYSIS_OWLS_SOURCE = $forkPin
corepack pnpm build:owls-harness
corepack pnpm build
$env:ALYSIS_APP_CLI = Join-Path $engine '.venv/Scripts/alysis.exe'
$env:ALYSIS_OWLS_HARNESS = Join-Path $app 'resources/owls-harness'
$profile = Join-Path (Split-Path $app) 'owls-local-profile'
corepack pnpm exec electron . "--user-data-dir=$profile"
Pop-Location
~~~

On macOS use .venv/bin/alysis and the same environment variables in the local
shell. Sign in to a test account or connect a test model source in that profile,
then open Owls. Enable New Owls in Settings if the development profile starts on
the legacy view. Electron supervises the fork and the fork starts the Engine, so
there is one conversation host. For a source inspection or development replay of
the **current fork branch**, run the command below in its checkout. The App
bundler checks its pinned fork commit and tree, so keep that pin for the existing
app smoke test rather than changing the release manifest.

~~~text
node scripts/replay.mjs --out ../owls-fork-dev
~~~

For renderer work, run the opt-in scripted Engine from its checkout. It writes
one event per stdout line, starts no service, and makes no provider calls.
Use --instant for tests. The production renderer does not import it in Prompt 0.

~~~text
node scripts/owls-scenarios.mjs --dev long-task-with-artifact
node scripts/owls-scenarios.mjs --dev quick-answer --instant
~~~

Available scenarios are quick-answer, long-task-with-artifact, provider-failure,
i-dont-know, question, approval-allow, approval-deny and stop-midway.

From Engine, generate or verify both vendor copies by passing the two checkout
paths. Omit --check to refresh generated files. The app and fork tests also
validate each checkout against its checked-in bundle checksum in isolation.

~~~text
node scripts/sync-owls-turn-events.mjs --app ../AlysisCode-APP --maus ../alysis-owls --check
node --test --test-concurrency=1 tests/test_owls_turn_events.mjs
~~~

## Verified owl files

New Owls keeps deliverables in the Engine's data directory at
`owl-outputs/<owl id>/<UTC date>/<filename>`. In the desktop app the root is
`<app data>/new-owls/engine/owl-outputs`. The output tool writes into a private
staging directory, reopens and checks the file, and publishes it using an
exclusive link. An explicitly requested replacement requires a fresh destructive
approval. A file that fails verification is rewritten once before the request
ends with a file failure.

The Engine advertises `owlArtifactFiles: 1` in ACP initialize. The shell can
pass bounded, UTF-8 CSV uploads as `_meta.alysis.owlFiles` on the existing
`session/prompt` request. The Engine keeps the attachment available only for
that request. The model sees checked CSV data through the file tools.

`artifact.created.path` is relative to the output root. A verified artifact's
opaque id includes the digest used to check the file before it is opened,
downloaded or accepted from Locate file. The Engine sends cards in creation
order and cites all successful artifact ids in the one terminal receipt. The
shell archives these frames with the request and resolves cloud bytes only for
authorized conversations. Desktop file actions run through the New Owls
preload. Source-code files open as plain text when their extension could
invoke executable code.

The version 1 preview uses the existing `preview.text` field. Tabular
artifacts carry a JSON `sheets` array with each sheet's name, column headings,
row count and up to 20 data rows by eight columns. Images and PDFs use the
same field for a bounded JPEG thumbnail when available. The chat previews
those bytes or strings without reopening a workbook in the renderer.
