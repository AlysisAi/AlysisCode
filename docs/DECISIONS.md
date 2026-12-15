# Owls architecture decisions

- The Engine and App already used the architecture filename. Windows cannot keep the Engine's two case-only names in the same folder, so the existing guides move to docs/cli-architecture.md and docs/desktop-architecture.md. ARCHITECTURE.md is the shared Owls guide.
- New Owls already uses an embedded fork renderer and ACP over stdio. Keep those live paths and stage the contract and adapter beside them until consumers are switched. Desktop IPC remains the host bridge for the view and device services.
- The fork's integration branch is a patch recipe. Its replay places the inert adapter beside the Engine driver and adds comments to the legacy paths while preserving the existing handlers.
- Use one Engine schema source with standard JSON Schema and generated TypeScript declarations. An independent checksum test lets each private checkout detect local drift without connecting to either of the other repositories.
- Use a single flat type discriminator. Keep approval raw restricted to an opaque operation reference because arbitrary diagnostics or tool arguments have no place in the event stream.
- The replay reader skips and reports newer versions and unknown event types using metadata alone. The producer's strict validator treats those frames as invalid for a recorded V1 turn.

## Turn lifecycle

- New Owls mounts the fork's renderer. App owns the shared copy, tokens and event projection, and the fork stages those files during replay. The existing packaged runtime pin remains the release reference.
- The Engine negotiates V1 over ACP `session/update`. The fork carries those frames on its existing live feed and stores a bounded copy on the originating request. Existing rows still support older clients, channel delivery, file access and card actions.
- Thinking starts on ACP receipt. The model's existing progress-note gate supplies the work acknowledgement beside its first real action. The tool registry supplies a fallback when the model gives no usable acknowledgement. Provider startup and context preparation still affect first-text latency.
- Checked responses with observed read receipts and completed work with a verification record can carry proof. A plain answer uses a delivery receipt. When a work result lacks verification, the result stays visible and the terminal reports that verification is missing.
- New messages use the shell's established restart path when the Engine cannot steer a running ACP prompt. A repeated request with the same text and context keeps the running work. Text from a retired or stopped execution is fenced at the Engine and the renderer.
- Stop uses the existing cancellation scope for the active request and its delegated work. Repeating an action gets one reassessment and an existing identical-failure cap. The idle guard stops stalled work after two minutes so a retry won't silently repeat a change of uncertain outcome.
- A bare pause phrase uses the existing typed-stop handling while work is active. Pausing an idle conversation with a resumable decision card requires separate Engine support.
- The model can flag a long-work forecast beside its first real action. The Engine removes the flag and limits the acknowledgement to the action and the forecast.
- The bridge confirms whether it accepted cancellation. If a completion won the race, the Engine closes with that outcome. An unconfirmed transport stop carries a failure receipt so the app does not promise that work halted.
- The repetition guard counts the same input across intervening steps. The existing identical-failure cap still applies when a tool is safe to retry.
- A cancellation request fences subsequent output. A confirmed terminal cancellation earns the Stop receipt. If confirmation fails, the user sees the unresolved stop without a retry action that could repeat work.
- Checked Owls turns use the explicit acknowledgement and milestone events. Prelude text stays out of the reply deduplication history, so a verified answer can reuse those words and a reply posted before a tool ran cannot serve as its result.

## Failure and grounding

- Classified receipts use the V1 `turn.failed` shape, which carries a cause and separate copy for the result and impact. `turn.blocked` carries a refusal, a missing prerequisite or an unverified outcome. This keeps both terminal shapes readable by existing V1 consumers.
- The Engine uses provider reset metadata when present. It describes the weekly window only when the gateway identifies it and leaves the date out when the gateway supplies none.
- Connected-account expiry is identified from the typed sign-in exception, including when a model adapter wraps it. The reconnect card uses the existing account route.
- Read-only operations can use the existing retry gate with 1- and 4-second delays. A dispatched change with uncertain effects requires review. A provider minimum delay outside the retry window ends the turn with a recovery action.
- The existing reply reviewer identifies consequential claims. The Engine checks each cited excerpt against the request, supplied memory or a successful receipt and holds claims with missing evidence. The link gate requires an observed page fetch. Fixture tests use scripted review verdicts to exercise this path without model calls.
- An answer that exceeds the existing review input limit is returned for revision. A reviewer that received only a prefix cannot approve the rest of the answer.
- A model that is no longer offered opens the model picker. Credential recovery is reserved for a disconnected source or an explicit credential failure.
- Offline delivery starts in the composer, before the request can run. When a dispatched request loses its connection, the Engine reports the uncertainty and leaves recovery to the person.
- Wrapped connector denials and expired approvals end the turn even when the host returns them as structured tool results. A separate safety review can still allow a different, permitted action.

# Owl file delivery

- The output root follows the owl runtime's data directory because hosted New Owls has no shared, user-selected output workspace. Names are unique within each owl's dated folder.
- The V1 event shape stays compatible. A bounded sheet matrix or thumbnail fits in the existing preview text field and the renderer parses that payload locally.
- The first attachment acknowledgment names the work already known at admission. Model and disk timings determine the finished trace and the card uses the actual byte count.
- An in-progress write uses the shared activity row. The card reserves space as soon as verification emits its receipt.
- New Owls uses the App-owned presentation sources staged into the hosted view. The fork maps and archives receipts from the existing transport. Legacy attachments without verification evidence stay on their existing delivery path.
- Locate file compares the selected bytes with the original receipt. The desktop remembers the selected location for the running app.
- Duplicate CSV names get distinct labels for the file tools. Original names take precedence over generated labels, and numbered output names stay within the same filename limits.
- File proof covers the files that reopened successfully. A mixed request with unverified changes retains those attachments with the actual failure or blocked outcome. Editing a partial failure lets the person request only the missing files.

## Owl decisions

- The Engine negotiates decision cards independently of the V1 event stream. Mailed, connected and approved outcomes use typed fields on the existing timeline event so turn sequences and terminal receipts keep their original meaning.
- A question blocks the owning job and uses its question broker. The typed command must match that job, an outstanding card and a listed choice or a free-text answer. A replacement message goes through the existing stop and restart path.
- The Engine holds approvals for 30 minutes. Saved consent stores only a fingerprint for eligible exact command and file scopes, bound to the owl, workspace and approval policy. A matching Ask first rule disables the ability to reuse that scope.
- Outbound connector tool calls with an inspectable message use their exact version and recipient arguments. Opaque forwards and attachments are held before dispatch. The existing provider-hosted draft path retains its independent comparison against the live mailbox before it can send.
- A connection card uses the Hub directory and the selected active account from the live service. The owning job reloads its tool catalog once it verifies the connection. Sign-in URLs travel only in the response to the authenticated Connect press and are kept out of the timeline.
- Source fences are applied at the provider boundary. Stored tool receipts retain their original format so verification and replay can read them. Host-added context is fenced before it is handed to the job.
- An outgoing call with provider-managed or unread content creates a held draft when the client negotiates that card field. Its visible fields can be reviewed and the card can be discarded. Dispatch requires the full message to be available for review.
- A confirmed pre-dispatch refusal reopens the same draft version for an explicit retry. An uncertain delivery result closes dispatch for that version.
- The Engine's negotiated decision-card guidance takes precedence over the shell's generic widget and scheduling defaults. A date alone leaves the time open unless the person delegated it or has a saved time preference.
- Saved consent excludes the process identity so an exact grant survives an Engine restart. The current workspace and policy still have to match.
- An outgoing draft records when dispatch starts. Stop preserves a confirmed receipt or reports uncertainty for a dispatch still in flight. A connector reply without a valid dispatch field cannot authorize a retry.
- App sign-in starts outside the ACP reader so a slow directory cannot delay Stop. The Engine rechecks that the request is current before returning a URL or resuming the job.

# Owl voice and reporting

- New Owls negotiates Engine prompt ownership over ACP. The shell sends profile facts and leaves its old standing and per-turn prompt sections out of the model request. The older ACP setup remains supported for pinned clients and the separate legacy Owl service keeps its own capability guidance.
- First-run state follows the owl across ACP sessions. A greeting without a task uses a one-line introduction and one setup card. The normal question tool owns the options and supplies the localized fallback choice. Engine stops offering setup after the first real task and caps setup at three questions.
- The reply check receives the owl's configured identity and whether its first greeting is pending. It can verify the name and ask for a missing setup card without treating profile facts as evidence that work was performed.
- The shell supplies the localized fallback choice from the shared copy. Engine removes a matching model-generated choice before it publishes the card.
- Engine screens finished answer text before publishing it. Progress notes and cards still arrive during work. The shell receives the same checked text for chat history and channel delivery.
- A routine with checked evidence and no report still finishes on the typed stream so its run can settle. The delivery path gets no assistant message.
- The verbatim instruction that forbids an internal role name quotes that name once. The static linter exempts that exact instruction and rejects other occurrences. The first-run option uses the intended ellipsis glyph.
- The owl labels its own private notes by topic when saving. The Memory tab uses those labels to group rules, people and ongoing work across languages. Shared profile notes stay in their own section.
- The shell sends scoped saved notes as model-only context. Engine fences them as data before they reach the model, so dropping the shell's prompt does not drop the owl's saved preferences.
- A quiet scheduled run uses a private response value because the provider treats an empty response as a failed reply. Engine requires checked evidence before closing the run quietly and keeps the response value out of chat and channel delivery.

## QA

- T3 expects the original request to continue after a new message. Keep the existing supersession behavior required by the turn contract so a retired request cannot post a late result. Track the conflicting T3 expectation in the QA report.
- The annual-report scenario exercises missing public information and link-free copy under the existing development flag. Live search and grounding still require a connected provider run.
- T22's idle greeting is an empty-chat presentation. A starter fills the composer, and a real first task uses the normal Engine prompt without recording the greeting.
- The live timing budget includes the provider reply and its separate proof check. Keep verification and the existing stall and retry limits while the timing target remains open.
- Personal preferences shared across owls use the authenticated account profile. Owl-specific notes stay scoped to the owl.
- Return the concise file-failure callout when no file was saved. Preserve the affected filename and cause on partial success so the person can identify which output is missing.
- The live runtime treated built-in calendar, memory and saved-data operations as external changes. A negotiated direct-request grant now covers only saved-data lookup, non-deleting memory writes and scheduling for the current owl. Standing permissions and the host's scope checks still apply.
- Routine and preference outcomes use the host's structured receipts. A successful tool status without the matching write receipt still cannot confirm a change.
