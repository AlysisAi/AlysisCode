# Owl computers for an owl host

An owl host (the Owls harness in the Alysis app) gives each owl its own private computer on the
person's device: the same sealed Linux computer Alysis Owls use, with its desktop and apps. No
folder of the device is plugged into it; files cross only as copies. Two commands provide it:

| Command | What it is |
|---|---|
| `alysis computer serve` | The **computer host**: starts, stops and keeps each owl's computer, and answers its owner on a private loopback address. |
| `alysis computer mcp` | One owl's computer tools for its model, as an MCP server on stdio. |

The owl's tools are its computer's: the desktop tools (`computer_*`) and its browser
(`browser_*`). The browser runs on the computer's own display, so a person watching sees the
owl's browsing; no browser for an owl runs on the person's device. The person's own request
permits the owl's input on the sites it leads to; the owl's engine reviews each step, and asks the
person where it should, before the step reaches the computer. The owl's browser stays signed in
to websites from one run of its computer to the next (see below).

## Starting the host

The owner starts `alysis computer serve` and writes one JSON line to its stdin:

```json
{"directory": "<absolute folder the host owns>", "token": "<at least 32 random characters>",
 "bundle": "<absolute folder of the downloaded computer image>",
 "resources": {"cpu_budget": 4, "memory_mib": 8192}, "idle_seconds": 300, "language": "el"}
```

- `resources` is the device budget for computers (each takes 2 cores and 3 GiB); left out, it is
  half the device's cores and memory. It decides how many computers run at once; an owl beyond
  that waits for one to stop.
- `idle_seconds` (default 300): how long a computer nobody uses stays on before it is stopped;
  `null` when the owner stops idle computers itself.
- `language`: the language its apps start in.

The host answers with one line: `{"type": "ready", "url": "http://127.0.0.1:<port>", "protocol": 1}`,
or `{"type": "error", "protocol": 1, "code": "settings" | "storage" | "disk_full" | "internal"}`.
It runs until its stdin closes; its computers end with it. On Windows the computer service must be
installed first (the Alysis app does this, with one Windows prompt at first use).

## Who uses an owl's computer

One owl has one computer, never shared with another owl, and its tool calls run one at a time.
An owner that manages who uses an owl's computer itself (the Owls harness does, with its own
leases and idle timer) just calls the tools, and stops the computer when it chooses.

An owner that wants the host to decide uses **turns**: it begins a turn of the owl (one answer to
the person) before the owl uses its computer, and ends it when the answer is done, however it
ends (answered, stopped, failed, or parked waiting for the person). The turn holds the computer:
a second turn of the same owl is refused with `busy` until the first ends, a call from another
conversation is refused too, and the computer is never stopped while a turn holds it unless the
owner forces it. A computer nobody has used for `idle_seconds` is stopped.

Stopping saves the computer's workspace (`/workspace`); it is restored the next time. If the host
ends unexpectedly, work since the last save is not kept: the owl starts from its last save.

A stop that saves also keeps the browser's website storage: its sign-ins, cookies, a site's
"remember this device" and its record of a passed human check. The owl's next browser starts from
it, so the owl stays signed in, also to sites a person signed in to in the owl's browser, and can
use those sign-ins later without the person there. The host keeps it on the device, encrypted, in
its own folder, never in the workspace or on the shelf. Deleting the owl (`DELETE /v1/owls/{owl}`)
clears it. Storage that can't be read never stops the owl from browsing: its browser starts empty.

## The loopback API

Every request carries `Authorization: Bearer <token>`. The host token allows everything. A
**grant** is a token for one owl, for one conversation's MCP server; it can only list and call
that owl's tools, and is refused while a turn begun for another grant holds the computer.
The owner can also make a grant itself, with no request, for an MCP server it is starting right
now: `g1.<owl as unpadded base64url>.<32 hex id>.<seal>`, where the seal is the unpadded
base64url HMAC-SHA256, keyed with the host token, of `alysis-owl-computer-grant\0<owl>\0<id>`.
The id is the grant's id, as a turn's `grant` names it.

| Request | Who | What |
|---|---|---|
| `GET /v1/status` | host | Protocol and capacity (running, limit, waiting). |
| `GET /v1/owls/{owl}` | host | `state` (`off`, `waiting`, `starting`, `running`, `stopping`, `failed`), `held`, `control`. |
| `POST /v1/owls/{owl}/start` | host | Start the computer now (for a person who opens it). |
| `POST /v1/owls/{owl}/stop` `{"force": false}` | host | Stop it, saving its workspace. |
| `DELETE /v1/owls/{owl}` | host | The owl is gone: stop without saving; remove its workspace, shelf and website storage. |
| `POST /v1/owls/{owl}/grants` | host | `{"grant", "token"}` for one conversation. `DELETE /v1/grants/{grant}` revokes it. |
| `POST /v1/owls/{owl}/turns` `{"grant": "<id>"}` | host | Begin a turn (`{"turn"}`); `grant` names the conversation whose MCP calls it makes. |
| `DELETE /v1/turns/{turn}?cancelled=1` | host | End the turn; `cancelled` also stops its tool call still running. |
| `POST /v1/owls/{owl}/run` `{"command", "timeout"}` | host | A command in `/workspace` (as `computer_run`). |
| `GET /v1/owls/{owl}/frame` | host | The screen now, for a person watching; never waits for the owl. |
| `POST /v1/owls/{owl}/viewers` | host | `{"path"}`: where one viewer watches the running computer (below). |
| `POST /v1/owls/{owl}/control` `{"held": true}` | host | The person takes the computer (`held: false` gives it back). |
| `POST /v1/owls/{owl}/input` `{"event"}` | host | One of the person's gestures while they hold control (as `bots/human_input.py` reads it). |
| `POST /v1/owls/{owl}/export` `{"path"}` | host | Hand one workspace file over: it is checked as `computer_save_file` checks it and copied to the shelf (`{"result": {"saved", "id", ...}}`); read it there, then remove it. |
| `GET /v1/owls/{owl}/files` | host | The owl's **shelf**: files it saved for the person, and files put there for it. |
| `POST /v1/owls/{owl}/files?name=<name>` | host | Put a file on the shelf (body: its bytes, at most 50 MiB) for the owl to import. |
| `GET` / `DELETE /v1/owls/{owl}/files/{id}` | host | Read or remove a shelf file. |
| `GET /v1/tools?image_input=1&leave_out=<name>` | host, grant | The computer tools, as function schemas. |
| `POST /v1/call` `{"name", "arguments", "image_input"}` | grant | Call one tool. An observation returns `image` (a data URL) beside `result`. |

A refusal is `{"error": {"code", "message"}}`: `unauthorized`, `forbidden`, `not_found`,
`invalid`, `busy`, `no_turn` (that turn has ended), `person_in_control`, `not_in_control` (input
without control), `stopped`, `refused` (the computer's own refusal, written for the model),
`no_file` or `internal`. A request's body that its route does not read is read anyway, so a kept
connection's next request starts where it should.

## Watching and taking control

`POST /v1/owls/{owl}/viewers` gives a path, `/v1/viewer/<secret>`, valid while that computer runs
(a computer that stops and starts again needs a new one). A WebSocket opened there (no token: the
secret is the credential) speaks RFB, as noVNC does, with the computer's own view-only screen
stream behind it, so the viewer sees the computer live.

The viewer's own key and pointer messages never reach that stream. While the person holds control
(`POST /v1/owls/{owl}/control {"held": true}`), they become the computer's checked human input:
keys go by their X11 keysym number (any keyboard layout, with the modifiers held), pointer buttons
and the wheel as the computer counts them, and pointer moves that wait behind a newer one are
merged. Otherwise they are dropped. While the person holds control the owl's tool calls are
refused (`person_in_control`) once a call already running has finished; giving control back lets
go of anything still pressed, and the owl's next call runs.

## The MCP server

`alysis computer mcp` reads `ALYSIS_COMPUTER_URL` (the host's loopback address) and
`ALYSIS_COMPUTER_TOKEN` (a grant). It serves `tools/list` and `tools/call`; each call goes to the
host. Options:

- `--leave-out <tool>`: a tool not to offer, for example `computer_run` when the host offers its
  own command tool.
- `--text-only`: the model takes no images. A client may instead say so on each call, in
  `_meta["com.alysisai/image_input"]`; whether the model sees images decides how some tools aim
  (pixels of the screen, or the window elements the computer reads).

A screenshot returns as MCP image content beside the observation's text; a refusal returns as a
tool error with the computer's own words.
