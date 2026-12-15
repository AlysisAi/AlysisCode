// An opt-in JSONL player for renderer fixtures. Never imported by the Engine server.
import { createHash, randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { parseClientCommand, validateTurn } from "../contracts/owls-turn-events/contract.mjs";
import { schema } from "../contracts/owls-turn-events/schema.mjs";

const failureCopy = JSON.parse(readFileSync(new URL("../src/alysis_code/owls_failure_copy.json", import.meta.url), "utf8"));
const causes = schema.$defs.ErrorCause.enum;

const { values, positionals } = parseArgs({
  allowPositionals: true,
  options: { dev: { type: "boolean" }, instant: { type: "boolean" }, "artifact-manifest": { type: "string" } },
});
const startedAt = Date.now();
const event = (ms, type, fields) => ({ ms, type, ...fields });
const state = (ms, value, status) => event(ms, "owl.state", { state: value, ...(status ? { status } : {}) });
const reply = (ms, text, kind = "reply", messageId = "reply") => [
  event(ms, "message.delta", { messageId, kind, text }),
  event(ms + 40, "message.done", { messageId }),
];
const done = (ms, summary, outcome = "waiting", proof = []) => event(ms, "turn.done", { outcome, summary, proof });
const thinking = () => state(65, "thinking");
const working = (ms, status) => state(ms, "working", status);
const ack = (text) => event(230, "turn.ack", { text });

function quickAnswer() {
  const summary = "18% of 2,450 is 441.";
  return [
    thinking(),
    event(390, "message.delta", { messageId: "reply", kind: "reply", text: "18% of 2,450 " }),
    event(465, "message.delta", { messageId: "reply", kind: "reply", text: "is 441." }),
    event(505, "message.done", { messageId: "reply" }),
    state(510, "done"),
    done(520, summary, "done", [{ kind: "calculation", ref: "2450 × 0.18 = 441" }]),
  ];
}

function greeting() {
  const summary = "Hi! What would you like to work on?";
  return [thinking(), ...reply(280, summary), state(325, "done"), done(330, summary)];
}

function minimalTools() {
  const summary = "The budget CSV passed validation.";
  return [
    thinking(),
    event(420, "step.started", { stepId: "read", label: "Reading budget.csv" }),
    event(1020, "step.finished", { stepId: "read", label: "Read budget.csv", ok: true }),
    event(1250, "step.started", { stepId: "validate", label: "Running npm test" }),
    event(3600, "step.finished", { stepId: "validate", label: "Ran npm test", ok: true, resultNote: "npm test" }),
    ...reply(3900, summary, "final"),
    done(4000, summary, "done", [{ kind: "verification", ref: "csv-checks" }]),
  ];
}

function longTask() {
  const path = fileURLToPath(new URL("./fixtures/owls/project-budget.csv", import.meta.url));
  const content = readFileSync(path);
  const table = content.toString("utf8").trim().split(/\r?\n/u);
  const [header, ...rows] = table;
  const summary = "Saved and checked the project budget. It has " + rows.length + " rows.";
  return [
    thinking(),
    ack("Putting the project budget into a spreadsheet now."),
    working(460, "Reading the budget"),
    event(480, "step.started", { stepId: "read", label: "Reading the budget" }),
    event(1660, "step.finished", { stepId: "read", label: "Read the budget", ok: true }),
    ...reply(1790, "I have the budget items. I'm checking the spreadsheet now.", "update", "budget-update"),
    working(1950, "Checking the spreadsheet"),
    event(1990, "step.started", { stepId: "verify", label: "Checking the spreadsheet" }),
    event(4090, "step.finished", { stepId: "verify", label: "Checked the spreadsheet", ok: true }),
    event(4210, "artifact.created", {
      artifactId: "budget",
      name: "project-budget.csv",
      mime: "text/csv",
      kind: "sheet",
      sizeBytes: content.length,
      path,
      summary: "Project expenses by category.",
      verified: true,
      preview: { columns: header.split(","), rowCount: rows.length },
    }),
    ...reply(4600, summary, "final"),
    state(4680, "done"),
    done(4700, summary, "done", [{ kind: "fileReopened", ref: "budget" }]),
  ];
}

function expenseFiles(multiple) {
  const csv = readFileSync(new URL("../tests/fixtures/owl-artifacts/expenses.csv", import.meta.url), "utf8");
  const [header, ...lines] = csv.trim().split(/\r?\n/u);
  const transactions = lines.map(line => line.split(","));
  const categories = new Set(), months = new Set(), totals = new Map();
  for (const [date, category, amount] of transactions) {
    const month = date.slice(0, 7);
    const key = month + "," + category;
    categories.add(category);
    months.add(month);
    totals.set(key, (totals.get(key) ?? 0) + Math.round(Number(amount) * 100));
  }
  const format = new Intl.NumberFormat("en", { style: "currency", currency: "EUR", maximumFractionDigits: 2 });
  const monthly = [...totals].map(([key, cents]) => [...key.split(","), format.format(cents / 100)]);
  const sheet = (sheetName, columns, rows) => ({ sheetName, columns, rows: rows.slice(0, 20), rowCount: rows.length });
  const sheets = [
    sheet("Expenses", header.split(","), transactions),
    sheet("By category", ["Month", "Category", "Total"], monthly),
  ];
  const summary = `${transactions.length} rows grouped into ${categories.size} categories across ${months.size} months`;
  const name = "expenses-by-category.xlsx";
  const descriptor = (file, mime, previews, sizeBytes) => ({
    artifactId: randomUUID().replaceAll("-", "") + "." + createHash("sha256").update(file + csv).digest("hex"),
    name: file, mime, sizeBytes, path: `dev-owl/2026-12-10/${file}`, kind: "sheet", summary, verified: true,
    preview: { rowCount: previews[0].rowCount, text: JSON.stringify({ sheets: previews }) },
  });
  const demo = values["artifact-manifest"] ? JSON.parse(readFileSync(values["artifact-manifest"], "utf8")) : null;
  const pack = [demo ?? descriptor(name, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", sheets, 12 * 1024)];
  if (multiple) pack.push(descriptor("expenses.csv", "text/csv", [sheets[0]], Buffer.byteLength(csv)));
  const [peak, amount] = [...totals].sort((a, b) => b[1] - a[1])[0];
  const [month, category] = peak.split(",");
  const monthName = new Intl.DateTimeFormat("en", { month: "long", timeZone: "UTC" }).format(new Date(month + "-01"));
  const result = "Made your expenses sheet. " + category + " is the biggest category at " +
    format.format(amount / 100).replace(/\.00$/, "") + " in " + monthName + ".";
  return [
    thinking(), ack("Reading your CSV and building the sheet now."),
    event(420, "step.started", { stepId: "read", label: "Reading expenses.csv" }),
    event(2240, "step.finished", { stepId: "read", label: "Read expenses.csv", ok: true }),
    event(2370, "step.started", { stepId: "group", label: `Grouping ${transactions.length} rows by category` }),
    event(4600, "step.finished", { stepId: "group", label: `Grouped ${transactions.length} rows by category`, ok: true }),
    event(4890, "step.started", { stepId: "save", label: "Writing the spreadsheet" }),
    ...pack.map((file, index) => event(13100 + index * 90, "artifact.created", file)),
    event(13600, "step.finished", { stepId: "save", label: "Wrote the spreadsheet", ok: true }),
    done(14000, result, "done", pack.map(file => ({ kind: "file", ref: file.artifactId }))),
  ];
}

function unreadableCsv() {
  const reason = "The CSV is unreadable. Please attach a new export.";
  return [
    thinking(), ack("Checking your CSV now."),
    event(480, "step.started", { stepId: "read", label: "Reading the CSV" }),
    event(960, "step.finished", { stepId: "read", label: "Couldn’t read the CSV", ok: false }),
    event(1010, "turn.blocked", { reason, unblock: { label: "Attach another file", action: "attachFile" } }),
  ];
}

function failure(cause) {
  const provider = cause === "providerSignedOut" ? "ChatGPT" : "Test provider";
  const vars = { provider, day: "Monday", app: "Linear", action: "read your issues", things: "issues" };
  const [reason, unchanged, label, action] = failureCopy[cause].map((line) =>
    line.replace(/\{(\w+)\}/g, (_, key) => vars[key]));
  const frames = [thinking()];
  if (cause === "providerRateLimited") {
    frames.push(working(200, failureCopy.providerRateLimitedRetry.replace("{provider}", provider)));
  }
  if (cause === "appUnavailable") {
    frames.push(event(220, "step.started", { stepId: "read", label: "Reading issues" }));
    frames.push(event(500, "step.finished", { stepId: "read", label: "Couldn't reach Linear", ok: false }));
  }
  if (["appNeedsSignIn", "providerSignedOut", "apiKeyInvalid", "apiKeyQuotaExceeded"].includes(cause)) {
    frames.push(event(590, "connect.requested", {
      app: cause === "appNeedsSignIn" ? { name: vars.app, icon: "linear" } : { name: provider, icon: "fixture-profile" },
      benefit: reason, reason: "needsSignIn",
    }));
  }
  frames.push(event(640, "turn.failed", {
    cause, reason, unchanged, retryable: action === "retry", next: { label, action },
  }));
  return frames;
}

function missingInformation() {
  const reason = "I don't have the signed agreement, so I can't confirm the renewal date.";
  return [
    thinking(),
    ...reply(580, reason + " Attach the signed copy and I can check.", "final"),
    state(720, "blocked", "Waiting for the signed agreement"),
    event(760, "turn.blocked", { reason, unblock: { label: "Attach agreement", action: "attachFile" } }),
  ];
}

function question() {
  return [
    thinking(),
    ack("Checking what belongs in your report."),
    state(700, "waiting", "Waiting for your choice"),
    event(720, "question.asked", {
      questionId: "period",
      text: "Which period should the report cover?",
      options: [{ id: "month", label: "This month", style: "primary" }, { id: "quarter", label: "This quarter" }],
      allowOther: true,
    }),
    done(780, "Waiting for your reporting period."),
  ];
}

function missingRevenue() {
  const summary = "I don't have your revenue for last month. Connect your accounting app and I can look it up.";
  return [
    thinking(),
    ...reply(540, summary),
    state(600, "waiting"),
    event(610, "connect.requested", {
      app: { name: "QuickBooks", icon: "quickbooks" },
      benefit: "Look up last month's revenue.", reason: "notConnected",
    }),
    done(640, summary),
  ];
}

function missingPerson() {
  const summary = "I couldn't find that person. I searched the public web for the name you gave me. Share another spelling and I can check again.";
  return [
    thinking(),
    ack("Searching the web for that name now."),
    event(380, "step.started", { stepId: "search", label: "Searching the web" }),
    event(530, "step.finished", { stepId: "search", label: "Searched the web", ok: true }),
    ...reply(550, summary, "final"),
    done(640, summary, "done", [{ kind: "observedRead", ref: "search" }]),
  ];
}

function missingReport() {
  const summary = "I couldn't find the annual report. I searched for the company name and report year. If you have a copy, attach it and I can summarize it.";
  return [
    thinking(),
    ack("Looking for the annual report now."),
    event(380, "step.started", { stepId: "search", label: "Looking for the annual report" }),
    event(530, "step.finished", { stepId: "search", label: "Searched for the annual report", ok: true }),
    ...reply(550, summary, "final"),
    done(640, summary, "done", [{ kind: "observedRead", ref: "search" }]),
  ];
}

function approval(decision) {
  const command = parseClientCommand({ type: "approval.decide", approvalId: "approval", decision });
  const allowed = command.decision === "allowOnce";
  const summary = allowed ? "Moved the report to Archive." : "The report is still in its original folder.";
  const ending = allowed
    ? done(2350, summary, "done", [{ kind: "simulatedReceipt", ref: "archive/report" }])
    : event(2350, "turn.blocked", {
      reason: "The move needs your approval.", unblock: { label: "Review move", action: "review" },
    });
  return [
    thinking(),
    ack("Checking where the report can be archived."),
    state(620, "waiting", "Waiting for approval"),
    event(640, "approval.requested", {
      approvalId: command.approvalId,
      title: "Move the report to Archive?",
      details: [{ label: "Destination", value: "Archive" }],
      intent: "warning",
      canAlwaysAllow: false,
      expiresAt: new Date(startedAt + 15 * 60 * 1000).toISOString(),
    }),
    event(2000, "timeline.event", {
      kind: allowed ? "approvalAllowed" : "approvalDenied",
      text: allowed ? "You approved the move." : "You declined the move.",
    }),
    ...reply(2240, summary, "final"),
    state(2310, allowed ? "done" : "blocked"),
    ending,
  ];
}

function stopped() {
  return [
    thinking(),
    ack("Checking the receipt folder now."),
    working(550, "Reading receipts"),
    event(570, "step.started", { stepId: "receipts", label: "Reading receipts" }),
    event(1490, "step.updated", { stepId: "receipts", progress: { done: 2, total: 5 } }),
    event(1550, "tool.activity", {
      activityId: "receipts-activity",
      stepId: "receipts",
      app: { name: "Files" },
      state: "running",
      labelRunning: "Reading receipts",
      labelDone: "Read receipts",
    }),
    event(2010, "turn.stopped", { finishedBeforeStop: "Two receipts were read. Nothing was sent." }),
  ];
}

const scenarios = new Map([
  ["quick-answer", quickAnswer],
  ["greeting", greeting],
  ["minimal-tools", minimalTools],
  ["long-task-with-artifact", longTask],
  ["artifact-expenses", () => expenseFiles(false)],
  ["artifact-two-files", () => expenseFiles(true)],
  ["artifact-unreadable-csv", unreadableCsv],
  ["provider-failure", () => failure("providerOutage")],
  ...causes.map((cause) => [`failure-${cause}`, () => failure(cause)]),
  ["i-dont-know", missingInformation],
  ["missing-revenue", missingRevenue],
  ["missing-person", missingPerson],
  ["missing-report", missingReport],
  ["recovery-complete", () => {
    const text = "I resumed your original request.";
    return [thinking(), ...reply(300, text), done(400, text, "done", [{ kind: "replyDelivered", ref: "reply" }])];
  }],
  ["question", question],
  ["approval-allow", () => approval("allowOnce")],
  ["approval-deny", () => approval("deny")],
  ["stop-midway", stopped],
]);
const scenario = scenarios.get(positionals[0]);
if (!values.dev || positionals.length !== 1 || !scenario) {
  console.error("Usage: node scripts/owls-scenarios.mjs --dev <scenario> [--instant]");
  console.error("Scenarios: " + [...scenarios.keys()].join(", "));
  process.exitCode = 2;
} else {
  const turnId = randomUUID();
  const owlId = "dev-owl";
  const frames = scenario();
  const events = frames.map(({ ms, ...payload }, seq) => ({
    v: 1,
    turnId,
    owlId,
    seq,
    at: new Date(startedAt + ms).toISOString(),
    ...payload,
  }));
  validateTurn(events);
  const clock = performance.now();
  for (const [index, frame] of frames.entries()) {
    if (!values.instant) await sleep(Math.max(0, frame.ms - (performance.now() - clock)));
    console.log(JSON.stringify(events[index]));
  }
}
