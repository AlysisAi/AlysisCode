import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  createTurnStream, parseClientCommand, parseTurnEvent, validateTurn,
} from "../contracts/owls-turn-events/contract.mjs";

const at = "2026-12-10T12:00:00.000Z";
const frame = (type, seq, fields = {}) => ({ v: 1, turnId: "turn", owlId: "owl", at, type, seq, ...fields });
const reply = (seq) => frame("message.delta", seq, { messageId: "a", kind: "reply", text: "The result is ready." });
const stopped = (seq) => frame("turn.stopped", seq, { finishedBeforeStop: "Nothing was sent." });
const done = (seq, proof, outcome = "done") => frame("turn.done", seq, { outcome, proof, summary: "Checked the result." });

test("done requires proof and the other outcomes can have an empty proof list", () => {
  assert.throws(() => parseTurnEvent(done(2, [])), { code: "invalid_event" });
  assert.throws(() => parseTurnEvent(done(2, [{ kind: "test", ref: "" }])), { code: "invalid_event" });
  assert.equal(validateTurn([reply(1), done(2, [{ kind: "test", ref: "verified" }])]).outcome, "done");
  assert.equal(validateTurn([done(1, [], "waiting")]).outcome, "waiting");
});

test("strict streams reject missing or multiple terminals, stale frames and late posts", () => {
  assert.throws(() => validateTurn([reply(1)]), { code: "missing_terminal" });
  assert.throws(() => validateTurn([stopped(1), done(2, [], "waiting")]), { code: "multiple_terminals" });
  assert.throws(() => validateTurn([reply(2), reply(1), stopped(3)]), { code: "non_monotonic_sequence" });
  assert.throws(() => validateTurn([reply(1), reply(1), stopped(3)]), { code: "non_monotonic_sequence" });
  assert.throws(() => validateTurn([stopped(1), reply(2)]), { code: "after_terminal" });
  assert.throws(() => validateTurn([reply(1), { ...stopped(2), owlId: "another" }]), { code: "different_turn" });
});

test("a replay ignores unknown frames without exposing their payloads and drops all stale events", () => {
  const logged = [];
  const stream = createTurnStream({
    mode: "replay",
    expected: { turnId: "turn", owlId: "owl" },
    onIgnored: (event) => logged.push(event),
  });
  assert.deepEqual(stream.accept(reply(2)), reply(2));
  assert.equal(stream.accept(reply(2)), null);
  assert.equal(stream.accept(frame("new.event", 4, { privatePayload: "omitted" })), null);
  assert.equal(stream.accept(reply(3)), null);
  assert.equal(stream.accept({ ...reply(5), v: 2 }), null);
  assert.equal(stream.accept({ ...reply(10), turnId: "older" }), null);
  assert.deepEqual(stream.accept(stopped(5)), stopped(5));
  for (const type of ["message.delta", "artifact.created", "approval.requested", "turn.done"]) {
    assert.equal(stream.accept(frame(type, 6)), null);
  }
  assert.deepEqual(stream.finish(), stopped(5));
  assert.deepEqual(logged, [
    { reason: "replay", version: 1 },
    { reason: "unknown_event", version: 1 },
    { reason: "replay", version: 1 },
    { reason: "unsupported_version", version: 2 },
    { reason: "different_turn", version: 1 },
    ...Array.from({ length: 4 }, () => ({ reason: "after_terminal", version: 1 })),
  ]);
});

test("a future frame cannot claim an unbound reader", () => {
  const stream = createTurnStream({ mode: "replay" });
  assert.equal(stream.accept({ ...frame("future", 22), turnId: "different" }), null);
  assert.deepEqual(stream.accept(stopped(1)), stopped(1));
});

test("authored messages and summaries can name tools and contain structured examples", () => {
  for (const text of ['{"name":"read_file","turnId":"sample"}', "使用 web_search。", "Re-running run_command", "mcp__files__open", "[1,2]"]) {
    const result = { ...done(2, [{ kind: "test", ref: "verified" }]), summary: text };
    assert.equal(validateTurn([{ ...reply(1), text }, result]).summary, text);
  }
});

test("authored text can quote an error and name an address whose password is hidden, also on a card", () => {
  for (const text of [
    "Your program says:\n\nTraceback (most recent call last):\n  File \"app.py\", line 7, in <module>\nValueError: bad day",
    "TypeError: x is undefined\n    at render (app.js:10:5)\n",
    "postgres://app:<redacted>@localhost:5432/app",
    "postgres://app:••••••@localhost:5432/app",
  ]) {
    const result = { ...done(2, [{ kind: "test", ref: "verified" }]), summary: text };
    assert.equal(validateTurn([{ ...reply(1), text }, result]).summary, text);
    assert.doesNotThrow(() => parseTurnEvent(frame("approval.requested", 1, {
      approvalId: "a", title: "Send this email?", action: "send this email", intent: "warning",
      details: [{ label: "Message", value: text }], canAlwaysAllow: false, expiresAt: "2026-12-10T12:30:00Z",
    })));
  }
  assert.throws(() => parseTurnEvent({ ...reply(1), text: "postgres://app:secret@localhost:5432/app" }), { code: "unsafe_text" });
});

test("a message for sending can hold a link that lets its reader in, and nothing else private; no other text can", () => {
  const draft = (body) => parseTurnEvent(frame("draft.created", 1, {
    draftId: "d", version: 1, channel: "email", kind: "message", from: "Mail", to: ["maria@example.test"], body, warning: "privateLink",
  }));
  const edit = (body) => parseClientCommand({ type: "draft.edit", draftId: "d", version: 1, body });
  const signed = `https://files.example.org/a.pdf?X-Amz-Credential=${"AKIA"}ABCDEFGHIJKLMNOP%2F20261229&X-Amz-Signature=0123456789abcdef`;
  for (const link of [signed, "https://x.example/#access_token=abcdefgh12345678", "x.example/r?access_token=abcdefgh12345678&u=1"]) {
    for (const body of ["Hier: " + link, "这是链接：" + link + "，谢谢"]) {
      assert.equal(draft(body).body, body);
      assert.equal(edit(body).body, body);
      assert.throws(() => parseTurnEvent({ ...reply(1), text: body }), { code: "unsafe_text" });
      for (const key of [" access_token: abcdefgh12345678", " password: abcdefgh12345678", ` ${"AKIA"}ABCDEFGHIJKLMNOP`, " https://maria:geheim@x.example/"]) {
        assert.throws(() => draft(body + key), { code: "unsafe_text" });
        assert.throws(() => edit(body + key), { code: "unsafe_text" });
      }
    }
  }
  assert.throws(() => draft("https://x.example/r?access_token=abcdefgh12345678&api_key=abcdefgh12345678"), { code: "unsafe_text" });
});

test("control labels reject tool references and diagnostics, and all fields reject credentials", () => {
  for (const label of ["Calling mcp__files__open now", "Tool tool_call_17", "Traceback (most recent call last):", "at render (app.js:10:5)"]) {
    assert.throws(() => parseTurnEvent(frame("step.started", 1, { stepId: "read", label })), { code: "unsafe_text" });
  }
  assert.doesNotThrow(() => parseTurnEvent(frame("step.started", 1, { stepId: "read", label: "Abriendo el informe" })));
  assert.throws(() => parseTurnEvent({ ...reply(1), text: "Bearer abcdefghijklmnop" }), { code: "unsafe_text" });
  assert.throws(() => parseTurnEvent(frame("step.updated", 2, {
    stepId: "read", detail: JSON.stringify({ query: "private diagnostic" }),
  })), { code: "unsafe_text" });
  assert.throws(() => parseTurnEvent({ ...reply(1), rawError: "debug" }), { code: "invalid_event" });
});

test("timestamps and countable progress are checked", () => {
  for (const invalid of ["today", "2026-04-31T12:00:00Z", "2026-12-10T27:00:00Z", "2026-12-10T12:00:00"]) {
    assert.throws(() => parseTurnEvent({ ...reply(1), at: invalid }), { code: "invalid_event" });
  }
  assert.doesNotThrow(() => parseTurnEvent({ ...reply(1), at: "2024-02-29T12:00:00+02:00" }));
  assert.throws(() => parseTurnEvent(frame("step.updated", 1, {
    stepId: "work", progress: { done: 3, total: 2 },
  })), { code: "invalid_progress" });
});

test("clients can validate all six commands and questions require exactly one answer", () => {
  const question = { type: "question.answer", questionId: "q" };
  const commands = [
    { type: "turn.stop", turnId: "turn" },
    { ...question, optionId: "option" },
    { ...question, text: "Bitte heute" },
    { type: "approval.decide", approvalId: "a", decision: "deny" },
    { type: "draft.send", draftId: "d" },
    { type: "draft.discard", draftId: "d" },
    { type: "connect.completed", app: { name: "Calendar" } },
  ];
  for (const command of commands) assert.deepEqual(parseClientCommand(command), command);
  assert.throws(() => parseClientCommand(question), { code: "invalid_command" });
  assert.throws(() => parseClientCommand({ ...question, text: "today", optionId: "opt" }), { code: "invalid_command" });
  assert.throws(() => parseTurnEvent(frame("approval.requested", 1, {
    approvalId: "a", title: "Delete the file?", details: [], intent: "destructive", canAlwaysAllow: true, expiresAt: at,
  })), { code: "invalid_event" });
});

test("an approval names the action a standing choice may cover, and nothing about its content", () => {
  const card = (permission) => frame("approval.requested", 1, {
    approvalId: "a", title: "Send this email?", details: [], intent: "warning", canAlwaysAllow: true, expiresAt: at, permission,
  });
  const send = { server: "email", tool: "EMAIL_SEND_MESSAGE", name: "EMAIL SEND MESSAGE", to: ["μαρία@example.test"] };
  assert.deepEqual(parseTurnEvent(card(send)).permission, send);
  assert.deepEqual(parseTurnEvent(card({ ...send, app: "Mail", irreversible: true })).permission.irreversible, true);
  for (const wrong of [{ ...send, irreversible: false }, { ...send, text: "Hello" }, { ...send, tool: "two words" }, { server: "email", tool: "x" }]) {
    assert.throws(() => parseTurnEvent(card(wrong)), { code: "invalid_event" });
  }
});

test("the opt-in scenarios produce valid JSONL with their intended result", () => {
  const runner = new URL("../scripts/owls-scenarios.mjs", import.meta.url);
  const cwd = new URL("../", runner);
  const run = (args) => execFileSync(process.execPath, ["scripts/owls-scenarios.mjs", ...args], { cwd, encoding: "utf8" });
  const expected = {
    "quick-answer": ["turn.done", "message.done"],
    "long-task-with-artifact": ["turn.done", "artifact.created"],
    "provider-failure": ["turn.failed", "owl.state"],
    "i-dont-know": ["turn.blocked", "message.done"],
    question: ["turn.done", "question.asked"],
    "approval-allow": ["turn.done", "approval.requested"],
    "approval-deny": ["turn.blocked", "approval.requested"],
    "stop-midway": ["turn.stopped", "step.updated"],
    "missing-revenue": ["turn.done", "connect.requested"],
    "missing-person": ["turn.done", "step.finished"],
    "missing-report": ["turn.done", "step.finished"],
  };
  for (const [scenario, [terminal, feature]] of Object.entries(expected)) {
    const events = run(["--dev", scenario, "--instant"]).trim().split(/\r?\n/u).map(JSON.parse);
    assert.equal(validateTurn(events).type, terminal, scenario);
    assert.ok(events.some((event) => event.type === feature), scenario);
    assert.ok(events.every((event, index) => !index || Date.parse(event.at) >= Date.parse(events[index - 1].at)), scenario);
    if (scenario === "quick-answer") assert.ok(!events.some((event) => event.type === "turn.ack"));
    if (scenario === "missing-report") {
      const answer = events.find((event) => event.type === "message.delta" && event.kind === "final").text;
      assert.match(answer, /couldn't find the annual report.*searched for the company name and report year/iu);
      assert.doesNotMatch(answer, /https?:|\]\(/u);
    }
    if (scenario === "long-task-with-artifact") {
      const artifact = events.find((event) => event.type === feature);
      assert.equal(readFileSync(artifact.path).length, artifact.sizeBytes);
    }
  }
  const disabled = spawnSync(process.execPath, ["scripts/owls-scenarios.mjs", "quick-answer"], { cwd, encoding: "utf8" });
  assert.equal(disabled.status, 2);
  assert.equal(disabled.stdout, "");
});
