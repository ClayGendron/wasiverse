"use strict";

const {
  ERROR_CODES,
  invalid,
  checkMillis,
  describeError,
  own,
  sendable,
  refuseUnknown,
  checkSwitch,
  fromBase64,
} = require("./errors.cjs");

// A tool's failure the program reads as the tool's own error, with this message.
class ToolError extends Error {
  constructor(message) {
    super(String(message));
    this.name = "ToolError";
    this.code = ERROR_CODES.TOOL_ERROR;
  }
}

// A refusal of the call, by the gate or by the tool, with the message the program reads. It is a
// `ToolError`, as in the Python library, and is always told apart from one as a denial.
class ToolDenied extends ToolError {
  constructor(message) {
    super(message);
    this.name = "ToolDenied";
    this.code = ERROR_CODES.TOOL_DENIED;
  }
}

const HINTS = ["readOnly", "destructive", "idempotent", "openWorld"];
const TOOL_KEYS = new Set([
  "name", "description", "inputSchema", "outputSchema", "fn", "timeoutMs", "validatesInput", ...HINTS,
]);

// A tool a program may call: its name, its description, the schema its arguments must fit, and
// the function that answers. `timeoutMs` bounds how long an async run waits for the function.
class Tool {
  constructor(given) {
    if (!given || typeof given !== "object") throw invalid("tool() takes an object");
    const spec = own(given, "a tool's definition");
    const { name, description, inputSchema, fn } = spec;
    if (typeof name !== "string") throw invalid("a tool's name must be a string");
    if (typeof description !== "string") throw invalid(`${name}: description must be a string`);
    if (!inputSchema || typeof inputSchema !== "object" || Array.isArray(inputSchema)) {
      throw invalid(`${name}: inputSchema must be an object`);
    }
    if (typeof fn !== "function") throw invalid(`${name}: fn must be a function`);
    refuseUnknown(spec, TOOL_KEYS, `${name}: `);
    // A schema is sent as JSON text, so it is plain data: no object of the caller's is written by
    // its own `toJSON`.
    sendable(inputSchema, `${name}: inputSchema`);
    if (spec.outputSchema !== undefined && spec.outputSchema !== null) {
      sendable(spec.outputSchema, `${name}: outputSchema`);
    }
    if (spec.timeoutMs !== undefined && spec.timeoutMs !== null) {
      checkMillis(spec.timeoutMs, `${name}: timeoutMs`, `${name}: timeoutMs must be a positive number`);
    }
    this.name = name;
    this.description = description;
    this.inputSchema = inputSchema;
    this.outputSchema = spec.outputSchema ?? null;
    this.fn = fn;
    this.timeoutMs = spec.timeoutMs ?? null;
    this.validatesInput = checkSwitch(spec.validatesInput, `${name}: validatesInput`);
    for (const hint of HINTS) this[hint] = checkSwitch(spec[hint], `${name}: ${hint}`);
    Object.freeze(this);
  }

  // The tool as the native options carry it; its schemas as JSON text, in the order written.
  toNative() {
    const out = {
      name: this.name,
      description: this.description,
      inputSchemaJson: JSON.stringify(this.inputSchema),
      outputSchemaJson: this.outputSchema === null ? undefined : JSON.stringify(this.outputSchema),
      timeoutMs: this.timeoutMs ?? undefined,
      validatesInput: this.validatesInput,
    };
    for (const hint of HINTS) out[hint] = this[hint];
    return out;
  }
}

function tool(spec) {
  return new Tool(spec);
}

// The keys a one-key object takes as a tag between the layers. Data of that shape travels
// escaped, as `{"$object": [[key, value]]}`, so it never reads as a tag.
const TAGS = ["$bigint", "$bytes", "$object"];

function tagShaped(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const keys = Object.keys(value);
  return keys.length === 1 && TAGS.includes(keys[0]) ? keys[0] : null;
}

// An argument value as JavaScript reads it: `{"$bytes": ...}` is a Buffer, `{"$bigint": ...}` a
// BigInt, and `{"$object": ...}` the program's own object of that shape.
//
// A key named `__proto__` is refused, and the call fails as one the tool refused: an ordinary
// assignment of that key, as a merge in a tool makes, changes an object's prototype, so a
// program could reach the host's objects through it. No other key is dropped or refused.
function fromWire(text) {
  return JSON.parse(text, (key, value) => {
    if (key === "__proto__") throw new ToolError("the arguments hold a key named __proto__, which is not taken");
    switch (tagShaped(value)) {
      case "$bytes":
        return fromBase64(value.$bytes);
      case "$bigint":
        return BigInt(value.$bigint);
      case "$object":
        if (value.$object.some((entry) => Array.isArray(entry) && entry[0] === "__proto__")) {
          throw new ToolError("the arguments hold a key named __proto__, which is not taken");
        }
        return Object.fromEntries(value.$object);
      default:
        return value;
    }
  });
}

// A result as JSON text in the same form: bytes and BigInts tagged, `undefined` as `null`. A
// value JSON has no form for, a number that is not finite, a function or a symbol where JSON
// would write `null`, or a value that holds itself, throws, and the call fails as the tool's
// fault, so no answer is changed on its way to the program.
function toWire(value) {
  const holding = new Set();
  const walk = (v) => {
    if (typeof v === "bigint") return { $bigint: v.toString() };
    if (typeof v === "number" && !Number.isFinite(v)) {
      throw new TypeError(`${v} has no JSON form`);
    }
    if (typeof v === "function" || typeof v === "symbol") {
      throw new TypeError(`a ${typeof v} has no JSON form`);
    }
    if (v && typeof v === "object") {
      if (holding.has(v)) throw new TypeError("a value that holds itself has no JSON form");
      holding.add(v);
      try {
        return walkObject(v);
      } finally {
        holding.delete(v);
      }
    }
    return v === undefined ? null : v;
  };
  const walkObject = (v) => {
    if (Buffer.isBuffer(v) || v instanceof Uint8Array) {
      return { $bytes: Buffer.from(v.buffer, v.byteOffset, v.byteLength).toString("base64") };
    }
    if (Array.isArray(v)) return v.map(walk);
    if (typeof v.toJSON === "function") return walk(v.toJSON());
    // JSON drops `undefined` and functions; the tag shape is read from what remains.
    const kept = Object.entries(v).filter(([, item]) => item !== undefined && typeof item !== "function");
    if (kept.length === 1 && TAGS.includes(kept[0][0])) {
      return { $object: [[kept[0][0], walk(kept[0][1])]] };
    }
    return Object.fromEntries(kept.map(([k, item]) => [k, walk(item)]));
  };
  return JSON.stringify(walk(value));
}

// A failure as the native answer carries it: a tool's error and a refusal keep their kind and
// message; anything else is a fault the program reads as an internal error.
function refusal(err) {
  // Reading what was thrown never throws, whatever it is: a proxy, or a getter that throws, is
  // a fault.
  try {
    // A denial is a `ToolError` too, so it is asked first.
    if (err instanceof ToolDenied) return { kind: "denied", message: String(err.message) };
    if (err instanceof ToolError) return { kind: "tool_error", message: String(err.message) };
    return {
      kind: "fault",
      message: err && typeof err === "object" && "message" in err ? String(err.message) : String(err),
    };
  } catch {
    return { kind: "fault", message: describeError(err) };
  }
}

// The tools of an options object, checked, as the native options carry them.
function prepareTools(tools) {
  if (tools === undefined || tools === null) return { native: [], byName: new Map() };
  if (!Array.isArray(tools)) throw invalid("tools must be an array of tool()");
  const byName = new Map();
  for (const t of tools) {
    if (!(t instanceof Tool)) throw invalid("each tool must come from tool()");
    byName.set(t.name, t);
  }
  return { native: tools.map((t) => t.toNative()), byName };
}

module.exports = {
  Tool,
  ToolError,
  ToolDenied,
  tool,
  fromWire,
  toWire,
  refusal,
  prepareTools,
};
