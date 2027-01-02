// Distributed by the Engine sync script. This module has no runtime dependencies.
import schema from "./schema.json" with { type: "json" };

const definitions = schema.$defs;
const envelope = definitions.EventEnvelope.properties;
const terminals = new Set(["turn.done", "turn.blocked", "turn.failed", "turn.stopped"]);
const typeShapes = (name) => new Map(
  definitions[name].oneOf.map(({ $ref }) => {
    const shape = definitions[$ref.slice("#/$defs/".length)];
    return [shape.properties.type.const, shape];
  }),
);
const eventShapes = typeShapes("TurnEvent");
const commandShapes = typeShapes("ClientCommand");
const isRecord = (value) => value !== null && typeof value === "object" && !Array.isArray(value);
const own = (value, key) => Object.hasOwn(value, key);
const definition = (ref) => definitions[ref.slice("#/$defs/".length)];

const instant = /^(\d{4})-(\d\d)-(\d\d)[Tt](?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:[Zz]|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/;
function validInstant(value) {
  const match = instant.exec(value);
  if (!match) return false;
  const [, yearText, monthText, dayText] = match;
  const year = Number(yearText);
  const month = Number(monthText);
  const day = Number(dayText);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  return year > 0 && day > 0 && day <= (days[month - 1] ?? 0);
}

const checkType = {
  object: isRecord,
  array: Array.isArray,
  integer: Number.isSafeInteger,
  boolean: (value) => typeof value === "boolean",
  string: (value) => typeof value === "string",
};

// This evaluates the JSON Schema keywords used by schema.mjs. The Engine tests
// also validate the generated schema and scenario output with a Draft 2020-12 validator.
function conforms(value, shape) {
  if (shape.$ref) return conforms(value, definition(shape.$ref));
  if (shape.type && !checkType[shape.type](value)) return false;
  if (own(shape, "const") && value !== shape.const) return false;
  if (shape.enum && !shape.enum.includes(value)) return false;
  if (shape.type === "string") {
    if (shape.minLength !== undefined && value.length < shape.minLength) return false;
    if (shape.pattern && !new RegExp(shape.pattern, "u").test(value)) return false;
    if (shape.format === "date-time" && !validInstant(value)) return false;
  }
  if (shape.minimum !== undefined && value < shape.minimum) return false;
  if (shape.maximum !== undefined && value > shape.maximum) return false;
  if (shape.minItems !== undefined && value.length < shape.minItems) return false;
  if (shape.items && !value.every((item) => conforms(item, shape.items))) return false;
  if (shape.required && !shape.required.every((key) => own(value, key))) return false;
  if (shape.properties) {
    for (const [key, field] of Object.entries(value)) {
      if (own(shape.properties, key)) {
        if (!conforms(field, shape.properties[key])) return false;
      } else if (shape.additionalProperties === false) {
        return false;
      }
    }
  }
  if (shape.oneOf && shape.oneOf.filter((part) => conforms(value, part)).length !== 1) return false;
  return !shape.if || !conforms(value, shape.if) || conforms(value, shape.then);
}

// Only plain status and control labels are restricted to unstructured copy.
// Authored messages, summaries and filenames may discuss tools, contain JSON or quote an error.
const toolReference = /(?:^|[^\p{L}\p{N}_])(?:mcp__|tool_call_)[\p{L}\p{N}_-]+(?=$|[^\p{L}\p{N}_])/iu;
const diagnostic =
  /(?:^|\n)\s*(?:Traceback \(most recent call last\):|File "[^"\n]+", line \d+, in |at [^\n]+\([^\n]+:\d+:\d+\)\s*(?:\n|$))/u;
// Private wherever it stands, also inside a link.
const keys = [
  /-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----/u,
  /\b(?:sk-[\w-]{16,}|(?:gh[pousr]_|github_pat_)[\w_]{16,}|xox[baprs]-[\w-]{12,})\b/u,
  /\bBearer\s+[A-Za-z0-9._~+/-]{12,}/iu,
  /\b(?:api[_ -]?key|password)\s*[:=]\s*["']?[A-Za-z0-9._~+/-]{12,}/iu,
  // The password of an address, unless it is already hidden.
  /:\/\/[^/\s:@]+:(?!(?:[•*]+|<redacted>)@)[^/\s@]+@/u,
];
// In a link these let its reader in, which may be what the link is sent for.
const waysIn = [
  /\bAKIA[A-Z0-9]{16}\b/u,
  /\baccess[_ -]?token\s*[:=]\s*["']?[A-Za-z0-9._~+/-]{12,}/iu,
];
const link =
  /(?:[a-z][a-z0-9+.-]{1,31}:\/\/|www\.)[^\s"'<>\\^`{|}，。、；！？「」]+|(?:(?:[\p{L}\p{N}][\p{L}\p{N}_-]{0,62}\.){1,8}\p{L}{2,24}|localhost|\d{1,3}(?:\.\d{1,3}){3})(?::\d{1,5})?[/?#][^\s"'<>\\^`{|}，。、；！？「」]*/giu;
const wayIn =
  /([?&#;][\w.-]{0,40}(?:tokens?|jwt|sig|signatures?|auth|authorization|credentials?|tickets?|access[_-]?key[_-]?id)=)[^&#;]{12,}/giu;

function holdsPrivateText(value, privateLinks) {
  const rest = privateLinks ? value.replace(link, (found) => found.replace(wayIn, "$1")) : value;
  return keys.some((pattern) => pattern.test(value)) || waysIn.some((pattern) => pattern.test(rest));
}

function isStructuredText(value) {
  const text = value.trim();
  if (!text.startsWith("{") && !text.startsWith("[")) return false;
  try {
    JSON.parse(text);
    return true;
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    return false;
  }
}

function safeFields(value, shape) {
  if (shape.$ref) return safeFields(value, definition(shape.$ref));
  if (shape.type === "string") {
    return !holdsPrivateText(value, shape["x-owl-private-links"]) &&
      (!shape["x-owl-plain"] ||
        (!toolReference.test(value) && !diagnostic.test(value) && !isStructuredText(value)));
  }
  if (shape.items) return value.every((item) => safeFields(item, shape.items));
  if (shape.properties) {
    return Object.entries(value).every(([key, field]) =>
      !own(shape.properties, key) || safeFields(field, shape.properties[key]));
  }
  return true;
}

export class TurnContractError extends Error {
  constructor(code) {
    super(code);
    this.name = "TurnContractError";
    this.code = code;
  }
}

function validate(value, shape, invalidCode) {
  if (!shape || !conforms(value, shape)) throw new TurnContractError(invalidCode);
  if (!safeFields(value, shape)) throw new TurnContractError("unsafe_text");
  return value;
}

export function parseTurnEvent(value) {
  const shape = isRecord(value) ? eventShapes.get(value.type) : undefined;
  const event = validate(value, shape, "invalid_event");
  if (event.type === "step.updated" && event.progress && event.progress.done > event.progress.total) {
    throw new TurnContractError("invalid_progress");
  }
  return event;
}

export function parseClientCommand(value) {
  const shape = isRecord(value) ? commandShapes.get(value.type) : undefined;
  return validate(value, shape, "invalid_command");
}

/**
 * A stream belongs to one turn. Producers use strict mode and call finish()
 * when the stream closes. A client creates a replay stream for the active turn
 * and discards it when the active turn changes.
 */
export function createTurnStream({ mode = "strict", expected, onIgnored } = {}) {
  let identity = expected ? { ...expected } : undefined;
  let seq = -1;
  let terminal = null;

  function ignore(reason, version) {
    onIgnored?.({ reason, version });
    return null;
  }

  return {
    accept(value) {
      if (!isRecord(value) || typeof value.type !== "string" ||
          !Number.isSafeInteger(value.v) || value.v < 1) {
        throw new TurnContractError("invalid_event");
      }
      if (value.v !== 1) {
        if (mode === "replay") return ignore("unsupported_version", value.v);
        throw new TurnContractError("unsupported_version");
      }
      if (!["turnId", "owlId", "seq", "at"].every((key) =>
        own(value, key) && conforms(value[key], envelope[key]) && safeFields(value[key], envelope[key]))) {
        throw new TurnContractError("invalid_event");
      }
      if (identity && (value.turnId !== identity.turnId || value.owlId !== identity.owlId)) {
        if (mode === "replay") return ignore("different_turn", value.v);
        throw new TurnContractError("different_turn");
      }
      if (value.seq <= seq) {
        if (mode === "replay") return ignore("replay", value.v);
        throw new TurnContractError("non_monotonic_sequence");
      }
      if (terminal) {
        if (mode === "replay") return ignore("after_terminal", value.v);
        throw new TurnContractError(terminals.has(value.type) ? "multiple_terminals" : "after_terminal");
      }
      if (!eventShapes.has(value.type)) {
        if (mode !== "replay") throw new TurnContractError("unknown_event");
        // An unknown first frame cannot choose which turn the reader follows.
        if (identity) seq = value.seq;
        return ignore("unknown_event", value.v);
      }
      const event = parseTurnEvent(value);
      identity ??= { turnId: event.turnId, owlId: event.owlId };
      seq = event.seq;
      if (terminals.has(event.type)) terminal = event;
      return event;
    },
    finish() {
      if (!terminal) throw new TurnContractError("missing_terminal");
      return terminal;
    },
  };
}

export function validateTurn(events) {
  const stream = createTurnStream();
  for (const event of events) stream.accept(event);
  return stream.finish();
}
