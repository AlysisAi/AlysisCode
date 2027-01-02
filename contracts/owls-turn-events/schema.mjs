// This file is the source of the JSON Schema and the TypeScript wire types.
const ref = (name) => ({ $ref: `#/$defs/${name}` });
const enumeration = (...values) => ({ enum: values });
const literal = (value) => ({ const: value });
const list = (items, minItems = 0) => ({ type: "array", items, minItems });
const object = (required, optional = {}) => ({
  type: "object",
  properties: { ...required, ...optional },
  required: Object.keys(required),
  additionalProperties: false,
});
const text = { type: "string" };
// A message a person reads and sends themselves: it may hold a link that lets its reader in, and
// the card says so.
const message = { ...text, "x-owl-private-links": true };
const nonempty = { ...text, minLength: 1 };
const display = { ...nonempty, "x-owl-display": true };
const plain = { ...display, "x-owl-plain": true };
const label = { ...plain, pattern: "^[^\\r\\n]+$" };
// One line of display text that may quote a tool or the person, unlike a plain label.
const line = { ...display, pattern: "^[^\\r\\n]+$" };
const id = { ...nonempty, pattern: "^[^\\s\\u0000-\\u001f\\u007f]+$" };
const counter = { type: "integer", minimum: 0, maximum: Number.MAX_SAFE_INTEGER };
const bool = { type: "boolean" };
const instant = { ...text, format: "date-time" };

export const envelope = {
  v: literal(1),
  turnId: id,
  owlId: id,
  seq: counter,
  at: instant,
};

const definitions = {
  AppRef: object({ name: label }, { icon: id }),
  TurnAction: object({ label, action: id }),
  Progress: object({ done: counter, total: { ...counter, minimum: 1 } }),
  Proof: object({ kind: id, ref: nonempty }),
  QuestionOption: object({ id, label }, { style: enumeration("primary", "neutral", "danger") }),
  // An approval card's fixed words as keys the client translates (the Engine sends them only on a
  // turn whose host asked for approvalCopy). Values from the tool, the person or the owl travel as
  // parameters, as the English title, action and details already show them.
  ApprovalCopyKey: enumeration(
    "title.fileChange", "title.replaceFile", "title.replaceNamed", "title.operation", "title.operationScope",
    "title.operationIn", "title.deleteData", "title.deleteDataScope", "title.deleteDataIn", "title.runCommand",
    "title.runCommandScope", "title.runCommandIn", "title.allowChange", "title.allowChangeScope",
    "title.allowChangeIn", "title.deleteSelected", "title.deleteSelectedIn", "title.forgetMemories",
    "title.removeNote", "title.createOwl", "title.shareTaskWith", "title.shareTaskWithOwls",
    "title.shareTaskWithOwl", "action.changeFile", "action.replaceFile", "action.deleteThem", "action.runCommand",
    "action.takeAction", "action.forgetMemories", "action.removeNote", "action.createRoutine", "action.createOwl",
    "action.shareTask", "label.app", "label.action", "label.scope", "label.matching", "label.note", "label.where",
    "label.when", "label.firstRun", "label.owl", "label.runsOn", "label.settings", "label.task", "label.name",
    "label.role", "label.instructions", "label.completeWhen", "value.selectedItems", "value.selectedItemsScope",
    "value.whereConversation", "value.whereOwlAndProfile", "value.whereEverything", "value.whereOwlNotes",
    "value.whereConversationOrOwl", "value.privateText", "value.alsoAtStartup",
  ),
  ApprovalCopyParams: object({}, {
    operation: line, scope: line, app: line, name: line, names: line, when: line, count: counter,
  }),
  ApprovalCopyRef: object({ key: ref("ApprovalCopyKey") }, { params: ref("ApprovalCopyParams") }),
  ApprovalCopy: object({}, { title: ref("ApprovalCopyRef"), action: ref("ApprovalCopyRef") }),
  ApprovalDetailCopy: object({}, { label: ref("ApprovalCopyRef"), value: ref("ApprovalCopyRef") }),
  ApprovalDetail: object({ label, value: display }, { copy: ref("ApprovalDetailCopy") }),
  ApprovalRaw: object({}, { operationId: id, request: text }),
  // The action a standing choice may cover: one tool of one server. "to" lists who a message goes to.
  // An irreversible one takes a choice only from the host's settings, never from a card. An "everyTime" one asks at
  // every approval level until a choice covers it.
  // "rule" is the person's own rule, by the host's id, that made the engine's reviewer ask.
  ApprovalPermission: object({ server: id, tool: id, name: label }, { app: label, to: list(id), rule: id, irreversible: literal(true), everyTime: literal(true) }),
  DecisionResolution: object({
    id,
    status: enumeration("answered", "skipped", "allowed", "saved", "denied", "expired",
      "failed", "sending", "sent", "discarded", "replaced", "signingIn", "connected", "dismissed", "canceled", "uncertain"),
  }, { answer: display }),
  DraftAttachment: object({ artifactId: id, name: display }, { mime: id, sizeBytes: counter }),
  ArtifactPreview: object({}, {
    text,
    sheetName: display,
    columns: list(display),
    rowCount: counter,
    pageCount: counter,
    width: counter,
    height: counter,
  }),
  // A failure or blocked card's words as keys the client translates; reason, unchanged and the
  // action's label stay as the English text for clients without a translation.
  CopyKey: enumeration(
    "title.planLimitReached", "title.planLimitWithoutReset", "title.planInactive",
    "title.providerNotConnected", "title.modelNotOfferedHere", "title.imagesNotReadHere",
    "title.providerSignedOut",
    "title.providerRateLimited", "title.providerOutage", "title.apiKeyInvalid", "title.apiKeyQuotaExceeded",
    "title.apiKeyQuotaWithoutProvider", "title.networkOffline", "title.networkInterrupted",
    "title.appNeedsSignIn", "title.appUnavailable", "title.fileGenerationFailed", "title.toolFailed",
    "title.pageUnavailable", "title.timeout", "title.safetyBlocked", "title.unknown", "title.tooLarge", "title.fileNotSaved",
    "title.stopEnded", "title.stopUnconfirmed", "title.actionHeld", "title.actionNotApproved",
    "title.noResult", "title.unverified", "title.unverifiedChange", "title.secretInChat",
    "title.modelTimeout", "title.connectionLost",
    "body.resetsAt", "body.checkPlan", "body.choosePlan", "body.chooseModel",
    "body.chooseModelForImages", "body.reconnectProvider",
    "body.tryInAMinute", "body.tryInFewMinutes", "body.tryInAMoment", "body.updateKey", "body.addCredit",
    "body.sendWhenBack", "body.checkConnection", "body.reconnectApp", "body.nothingSaved",
    "body.checkDetails", "body.tryAgainOrSmaller", "body.tryDifferentRequest",
    "body.checkModelConnection", "body.uncertain", "body.stepsFinished", "body.stepsFinishedUncertain",
    "body.shorterMessage", "body.messageSaved", "body.filesAttached",
    "action.seePlans", "action.choosePlan", "action.chooseModel", "action.reconnect", "action.tryAgain",
    "action.updateKey", "action.waitForConnection", "action.tryDifferentMessage", "action.editMessage",
    "action.sendNewMessage", "action.reviewRun", "action.reviewResult", "action.openModelSettings",
  ),
  CopyParams: object({}, { provider: label, app: label, name: label, resetAt: instant, count: counter }),
  CopyRef: object({ key: { $ref: "#/$defs/CopyKey" } }, { params: { $ref: "#/$defs/CopyParams" } }),
  TurnCopy: object({ title: { $ref: "#/$defs/CopyRef" } }, {
    body: { $ref: "#/$defs/CopyRef" }, action: { $ref: "#/$defs/CopyRef" },
  }),
  ErrorCause: enumeration(
    "planLimitReached", "planInactive", "providerNotConnected", "providerSignedOut",
    "providerRateLimited", "providerOutage", "apiKeyInvalid", "apiKeyQuotaExceeded",
    "appNeedsSignIn", "appUnavailable", "fileGenerationFailed", "toolFailed",
    "networkOffline", "timeout", "safetyBlocked", "unknown",
  ),
};

const events = {};
function event(name, type, required = {}, optional = {}) {
  const shape = object({ ...envelope, type: literal(type), ...required }, optional);
  events[name] = shape;
  return shape;
}

event("TurnAck", "turn.ack", { text: display });
event("OwlState", "owl.state", {
  state: enumeration("idle", "thinking", "working", "waiting", "blocked", "done"),
}, { status: label });
event("StepStarted", "step.started", { stepId: id, label });
event("StepUpdated", "step.updated", { stepId: id }, { label, detail: plain, progress: ref("Progress") });
event("StepFinished", "step.finished", { stepId: id, label, ok: bool }, { resultNote: plain });
event("ToolActivity", "tool.activity", {
  activityId: id,
  state: enumeration("running", "done", "failed"),
  labelRunning: label,
  labelDone: label,
}, { stepId: id, app: ref("AppRef"), detail: plain });
event("MessageDelta", "message.delta", {
  messageId: id, kind: enumeration("ack", "update", "final", "reply"), text: display,
});
event("MessageDone", "message.done", { messageId: id });
event("ArtifactCreated", "artifact.created", {
  artifactId: id,
  name: display,
  mime: id,
  kind: enumeration("sheet", "doc", "pdf", "image", "code", "page", "file"),
  sizeBytes: counter,
  path: nonempty,
  summary: display,
  verified: bool,
}, { preview: ref("ArtifactPreview") });
event("QuestionAsked", "question.asked", {
  questionId: id, text: display, options: list(ref("QuestionOption")), allowOther: bool,
}, { description: display });
event("ApprovalRequested", "approval.requested", {
  approvalId: id,
  title: display,
  details: list(ref("ApprovalDetail")),
  intent: enumeration("neutral", "primary", "warning", "destructive"),
  canAlwaysAllow: bool,
  expiresAt: instant,
}, {
  // privateLink: see DraftCreated.
  warning: enumeration("irreversible", "security", "sharesData", "privateLink"), raw: ref("ApprovalRaw"), action: label,
  // Full access would let this step run without asking; sent to hosts whose turn says owlTurn.fullAccess 1.
  fullAccessAllows: bool,
  // Sent to hosts whose turn says owlTurn.permissions 1. A step without it asks every time.
  permission: ref("ApprovalPermission"),
  copy: ref("ApprovalCopy"),
});
event("DraftCreated", "draft.created", {
  draftId: id, channel: id, from: display, to: list(display), body: message,
}, {
  version: { ...counter, minimum: 1 }, cc: list(display), bcc: list(display), replaces: id,
  kind: enumeration("email", "reply", "message"), subject: display, attachments: list(ref("DraftAttachment")),
  sendable: bool,
  // The message holds a link that lets whoever has it in. Only for a turn whose owlTurn says privateLinks 1.
  warning: enumeration("privateLink"),
});
event("ConnectRequested", "connect.requested", {
  app: ref("AppRef"), benefit: display, reason: enumeration("notConnected", "needsSignIn"),
}, { requestId: id });
event("TimelineEvent", "timeline.event", { kind: id, text: display }, { link: nonempty, decision: ref("DecisionResolution") });
event("TurnBlocked", "turn.blocked", { reason: display, unblock: ref("TurnAction") }, { copy: ref("TurnCopy") });
event("TurnFailed", "turn.failed", {
  reason: display, unchanged: display, retryable: bool, cause: ref("ErrorCause"),
}, { next: ref("TurnAction"), copy: ref("TurnCopy") });
event("TurnStopped", "turn.stopped", { finishedBeforeStop: display });
const turnDone = event("TurnDone", "turn.done", {
  outcome: enumeration("done", "drafted", "sent", "scheduled", "waiting"),
  summary: display,
  proof: list(ref("Proof")),
}, { linkNotice: literal("unverified") });
turnDone.if = { properties: { outcome: literal("done") } };
turnDone.then = { properties: { proof: { minItems: 1 } } };

const commands = {
  TurnStop: object({ type: literal("turn.stop"), turnId: id }),
  QuestionAnswer: object({ type: literal("question.answer"), questionId: id }, { optionId: id, text: nonempty }),
  ApprovalDecide: object({
    type: literal("approval.decide"), approvalId: id, decision: enumeration("allowOnce", "alwaysAllow", "fullAccess", "deny"),
  }),
  DraftSend: object({ type: literal("draft.send"), draftId: id }, { version: { ...counter, minimum: 1 } }),
  DraftDiscard: object({ type: literal("draft.discard"), draftId: id }, { version: { ...counter, minimum: 1 } }),
  DraftEdit: object({ type: literal("draft.edit"), draftId: id, version: { ...counter, minimum: 1 }, body: message }),
  ConnectCompleted: object({ type: literal("connect.completed"), app: ref("AppRef") }, { requestId: id }),
  ConnectStart: object({ type: literal("connect.start"), requestId: id }),
  ConnectDismiss: object({ type: literal("connect.dismiss"), requestId: id }),
};
commands.QuestionAnswer.oneOf = [{ required: ["optionId"] }, { required: ["text"] }];
events.ApprovalRequested.if = { properties: { intent: literal("destructive") } };
events.ApprovalRequested.then = { properties: { canAlwaysAllow: literal(false) } };

const choice = (shapes) => ({ oneOf: Object.keys(shapes).map(ref) });
export const schema = {
  $schema: "https://json-schema.org/draft/2020-12/schema",
  title: "Alysis Owls turn events v1",
  oneOf: [ref("TurnEvent"), ref("ClientCommand")],
  $defs: {
    ...definitions,
    ...events,
    ...commands,
    EventEnvelope: object(envelope),
    TurnEvent: choice(events),
    ClientCommand: choice(commands),
  },
};
