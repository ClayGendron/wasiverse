"use strict";

const {
  ERROR_CODES,
  invalid,
  reading,
  itemsOf,
  isPlainArray,
  checkWellFormed,
  bigDigits,
  exactNumber,
  checkMillis,
  describeError,
  own,
  jsonText,
  withinOneString,
  isObjectPrototype,
  refuseUnknown,
  checkSwitch,
  fromBase64,
  copyOfView,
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

// Each tool's schemas as the JSON text written when it was made.
const schemaTexts = new WeakMap();

// A schema as JSON text, refused with a code when it cannot be read or is too long for one string.
const schemaText = (schema, where) =>
  withinOneString(() => reading(where, () => jsonText(schema, where)), where);

// A tool a program may call: its name, its description, the schema its arguments must fit, and
// the function that answers. `timeoutMs` bounds how long an async run waits for the function.
class Tool {
  constructor(given) {
    if (!given || typeof given !== "object") throw invalid("tool() takes an object");
    const spec = own(given, "a tool's definition");
    const { name, description, inputSchema, fn } = spec;
    if (typeof name !== "string") throw invalid("a tool's name must be a string");
    checkWellFormed(name, "a tool's name");
    if (typeof description !== "string") throw invalid(`${name}: description must be a string`);
    checkWellFormed(description, `${name}: description`);
    const isList = reading(`${name}: inputSchema`, () => Array.isArray(inputSchema));
    if (!inputSchema || typeof inputSchema !== "object" || isList) {
      throw invalid(`${name}: inputSchema must be an object`);
    }
    if (typeof fn !== "function") throw invalid(`${name}: fn must be a function`);
    refuseUnknown(spec, TOOL_KEYS, `${name}: `);
    // A schema is sent as JSON text, so it is plain data: no object of the caller's is written by
    // its own `toJSON`, nor by one a prototype lends. Its text is written here, once, so a later
    // change to the caller's object, or a getter, never changes what was checked.
    const outputGiven = spec.outputSchema !== undefined && spec.outputSchema !== null;
    schemaTexts.set(this, {
      input: schemaText(inputSchema, `${name}: inputSchema`),
      output: outputGiven ? schemaText(spec.outputSchema, `${name}: outputSchema`) : undefined,
    });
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
      inputSchemaJson: schemaTexts.get(this).input,
      outputSchemaJson: schemaTexts.get(this).output,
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

// Refuse a key that names an object every plain object inherits, and the call fails as one the
// tool refused. A tool that merges its arguments into an object of its own key by key, as many
// libraries do, would follow such a key out of that object: `__proto__` to the prototype all
// plain objects share, and `constructor` to `Object` itself, where the value under it holds keys
// to merge. So `__proto__` is refused whatever it holds, and `constructor` where it holds an
// object or an array. A `constructor` that is text or a number, and a `prototype` under any other
// key, name nothing an object inherits, and are data.
function checkKey(key, value) {
  if (key === "__proto__") throw new ToolError("the arguments hold a key named __proto__, which is not taken");
  if (key === "constructor" && value !== null && typeof value === "object") {
    throw new ToolError("the arguments hold a key named constructor that holds an object, which is not taken");
  }
}

// An argument value as JavaScript reads it: `{"$bytes": ...}` is a Buffer, `{"$bigint": ...}` a
// BigInt, and `{"$object": ...}` the program's own object of that shape.
//
// Every other key is the program's own data, as it came, after `checkKey`.
function fromWire(text) {
  return JSON.parse(text, (key, value) => {
    checkKey(key, value);
    switch (tagShaped(value)) {
      case "$bytes":
        return fromBase64(value.$bytes);
      case "$bigint":
        return BigInt(value.$bigint);
      case "$object":
        for (const [k, item] of value.$object) checkKey(k, item);
        return Object.fromEntries(value.$object);
      default:
        return value;
    }
  });
}

// The `toJSON` a tool's value has of its own or from its own class, such as a `Date`'s, or null.
// One every object or every array inherits, from `Object.prototype` or `Array.prototype`, is
// never called: a result is the caller's own value, and `JSON.stringify` users expect its class's
// `toJSON`, but a function put on those prototypes would rewrite every tool's answer.
function classToJSON(v) {
  for (let o = v; o !== null; o = Object.getPrototypeOf(o)) {
    // `Object.prototype` or `Array.prototype`, of this realm or another.
    if (isObjectPrototype(o) || Array.isArray(o)) return null;
    const found = Object.getOwnPropertyDescriptor(o, "toJSON");
    if (found) {
      const f = "value" in found ? found.value : found.get ? Reflect.apply(found.get, v, []) : undefined;
      return typeof f === "function" ? f : null;
    }
  }
  return null;
}

// The most levels below a result that any value in it may sit. The tool protocol bounds a message
// at 64 levels, and the engine keeps two of them for the message around the result and for a
// tagged value's own object, so a deeper result fails there; it is refused here first, with the
// same words.
const RESULT_LEVELS = 62;

// A result as JSON text in the same form: bytes and BigInts tagged, `undefined` as `null`. The
// text is written here, never by `JSON.stringify` of an object, which would call a `toJSON` that
// a prototype lends. A value JSON has no form for, a number that is not finite, a function or a
// symbol where JSON would write `null`, a value that holds itself, or one more than
// `RESULT_LEVELS` levels below the result, throws, and the call fails as the tool's fault, so no
// answer is changed on its way to the program.
function toWire(value) {
  const holding = new Set();
  const walk = (v, depth) => {
    if (depth > RESULT_LEVELS) throw new TypeError(`the value nests deeper than ${RESULT_LEVELS} levels`);
    if (typeof v === "bigint") return `{"$bigint":"${bigDigits(v)}"}`;
    if (typeof v === "number") {
      if (!Number.isFinite(v)) throw new TypeError(`${v} has no JSON form`);
      return exactNumber(v);
    }
    if (typeof v === "function" || typeof v === "symbol") {
      throw new TypeError(`a ${typeof v} has no JSON form`);
    }
    if (v === undefined || v === null) return "null";
    // A string or a boolean, as JSON writes the primitive, which reads no `toJSON`.
    if (typeof v !== "object") return JSON.stringify(v);
    if (holding.has(v)) throw new TypeError("a value that holds itself has no JSON form");
    holding.add(v);
    try {
      return walkObject(v, depth + 1);
    } finally {
      holding.delete(v);
    }
  };
  const walkObject = (v, depth) => {
    if (Buffer.isBuffer(v) || v instanceof Uint8Array) {
      const b64 = copyOfView(v).toString("base64");
      return `{"$bytes":${JSON.stringify(b64)}}`;
    }
    if (Array.isArray(v)) {
      // The length is read once, so an array that grows as it is read cannot hold the walk.
      const length = v.length;
      const items = [];
      for (let i = 0; i < length; i++) items.push(walk(Object.hasOwn(v, i) ? v[i] : undefined, depth));
      return `[${items.join(",")}]`;
    }
    const own = classToJSON(v);
    if (own) return walk(Reflect.apply(own, v, [""]), depth);
    // JSON drops `undefined` and functions; the tag shape is read from what remains.
    const kept = Object.entries(v).filter(([, item]) => item !== undefined && typeof item !== "function");
    if (kept.length === 1 && TAGS.includes(kept[0][0])) {
      return `{"$object":[[${JSON.stringify(kept[0][0])},${walk(kept[0][1], depth)}]]}`;
    }
    return `{${kept.map(([k, item]) => `${JSON.stringify(k)}:${walk(item, depth)}`).join(",")}}`;
  };
  return walk(value, 0);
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
  const list = itemsOf(tools, "tools", "tools must be an array of tool()", isPlainArray);
  const byName = new Map();
  for (const t of list) {
    // A tool is known by the schemas kept for it, which no object made to look like one has.
    if (!schemaTexts.has(t)) throw invalid("each tool must come from tool()");
    byName.set(t.name, t);
  }
  return { native: list.map((t) => t.toNative()), byName };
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
