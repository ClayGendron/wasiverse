"use strict";

const path = require("node:path");
const fs = require("node:fs");

const {
  ERROR_CODES,
  Errno,
  invalid,
  normalizeError,
  errorMessageOf,
  toBuffer,
  wholeBuffer,
  fromBase64,
  normalizeU64Opt,
  checkMillis,
  millisOpt,
  own,
  ownOptions,
  checkPlain,
  jsonText,
  withinOneString,
  joining,
  ownValue,
  hasTestSwitches,
  refuseUnknown,
  checkSwitch,
  assertNoBigInt,
  errnoCode,
  fsError,
  describeError,
} = require("./lib/errors.cjs");
const {
  MemorySource,
  Mount,
  prepareMounts,
  checkSendable,
  sendableChars,
  OTHER_OPTIONS_ROOM,
  base64Chars,
  viewedRange,
  rangeBytes,
  useNative,
} = require("./lib/mounts.cjs");
const { Tool, ToolError, ToolDenied, tool, fromWire, toWire, refusal, prepareTools } = require(
  "./lib/tools.cjs"
);
const { nativePackageDir } = require("./lib/platform.cjs");

// The key a check of this package gives a catalog file under; not part of the package's API.
const TEST_CATALOG = Symbol.for("wasiverse.testCatalog");
// The key a check gives the most characters the memory files and stdin may take of the text a
// call sends under, so that the refusal of more is checked without hundreds of MiB; not part of
// the package's API.
const TEST_SENDABLE_CHARS = Symbol.for("wasiverse.testSendableChars");
// The key a check gives the grace a stopped call is awaited for under, so that a check of a
// call that never settles is quick; not part of the package's API.
const TEST_GRACE_MS = Symbol.for("wasiverse.testGraceMs");

let cachedNative = null;
let nativeDir = null;
// A catalog file a check of this package names for every front door made after it, the
// default one included, through the same key on the module; never set otherwise.
let testCatalogPath = null;
// The most characters a check lets the memory files and stdin take, or null for the runtime's
// own.
let testSendableChars = null;

// A catalog file a check names, or null. Only an addon built with the test switches takes one;
// the package refuses one to any other, so a check cannot run on the built-in catalog unawares.
function testCatalog(path) {
  if (path === null || path === undefined) return null;
  if (!hasTestSwitches(loadNative())) {
    throw invalid("this build of wasiverse has no test switches, so it takes no test catalog");
  }
  return path;
}

useNative(loadNative);

function loadNative() {
  if (cachedNative) return cachedNative;
  // An addon built into this folder, as a checkout builds it, comes before the platform's package.
  const local = path.join(__dirname, "wasiverse.node");
  if (fs.existsSync(local)) {
    cachedNative = require(local);
    nativeDir = __dirname;
    return cachedNative;
  }
  const dir = nativePackageDir();
  try {
    cachedNative = require(path.join(dir, "wasiverse.node"));
    nativeDir = dir;
    return cachedNative;
  } catch (err) {
    const wrapped = new Error(
      `Failed to load the native wasiverse addon from ${dir}: ${errorMessageOf(err)}`
    );
    wrapped.code = ERROR_CODES.RUNTIME;
    throw wrapped;
  }
}

function rethrow(fn) {
  try {
    return fn();
  } catch (err) {
    throw normalizeError(err);
  } finally {
    sayCacheWarning();
  }
}

// A cache folder that others may open is not used, and each module is compiled in memory. The
// first such warning in the process is emitted once, with a code a listener can match.
function sayCacheWarning() {
  const message = cachedNative?.takeCacheWarning?.();
  if (message) process.emitWarning(message, "WasiverseWarning", "WASIVERSE_CACHE_NOT_USED");
}

// ---------------------------------------------------------------------------------------------
// Options

function checkFunction(value, name) {
  if (value !== undefined && value !== null && typeof value !== "function") {
    throw invalid(`${name} must be a function`);
  }
  return value || null;
}

function checkGrants(grants) {
  if (grants === undefined || grants === null) return [];
  if (!Array.isArray(grants)) throw invalid("grants must be an array of { hostPath, sandboxPath }");
  return grants.map((given, i) => {
    const g = given !== null && typeof given === "object" ? own(given, `grants[${i}]`) : {};
    if (typeof g.hostPath !== "string" || typeof g.sandboxPath !== "string") {
      throw invalid(`grants[${i}] needs hostPath and sandboxPath strings`);
    }
    for (const key of Object.keys(g)) {
      if (!GRANT_KEYS.has(key)) throw invalid(`unknown option 'grants[${i}].${key}'`);
    }
    const writable = checkSwitch(g.writable, `grants[${i}].writable`);
    return { hostPath: g.hostPath, sandboxPath: g.sandboxPath, writable };
  });
}

// The determinism fields as JSON carries them: the seed's bytes as hex, a BigInt as text.
function determinismToNative(determinism) {
  if (determinism === undefined || determinism === null) return undefined;
  const out = own(determinism, "determinism");
  checkKeys(out, "determinism", "determinism.");
  if (out.seed !== undefined && out.seed !== null) {
    if (!(out.seed instanceof Uint8Array)) throw invalid("determinism.seed must be 32 bytes");
    out.seed = toBuffer(out.seed).toString("hex");
  }
  for (const k of ["realtimeStartNs", "monotonicStartNs", "tickPerCallNs"]) {
    out[k] = normalizeU64Opt(out[k], `determinism.${k}`);
  }
  for (const k of ["advanceOnPollSleep", "sortReaddir", "normalizeFilestat", "canonicalizeNans"]) {
    out[k] = switchOpt(out[k], `determinism.${k}`);
  }
  return out;
}

// The library's deterministic preset for `seed`, 32 bytes: seeded random bytes, virtual clocks,
// stable listings and file details, and one bit pattern for every NaN.
function deterministic(seed) {
  const { seed: hex } = determinismToNative({ seed }) ?? {};
  if (typeof hex !== "string") throw invalid("determinism.seed must be 32 bytes");
  const raw = rethrow(() => loadNative().deterministic(hex));
  const big = (v) => (v === null ? null : BigInt(v));
  return {
    ...raw,
    seed: wholeBuffer(Buffer.from(raw.seed, "hex")),
    realtimeStartNs: big(raw.realtimeStartNs),
    monotonicStartNs: big(raw.monotonicStartNs),
    tickPerCallNs: BigInt(raw.tickPerCallNs),
  };
}

// What a run or a session's options carry to the native layer, and what stays here to answer
// its events: the caller's functions and the mounts it serves.
// The options each call takes; any other is refused by name, as Python refuses a keyword it does
// not know, so a misspelt limit never runs unbounded.
const COMMON_KEYS = [
  "env", "cwd", "root", "importPath", "localImports", "grants", "mounts", "maxMemoryBytes",
  "timeoutMs", "maxFuel", "maxOutputBytes", "maxFileCalls", "maxOpenFiles",
  "maxHostCallBytes", "maxStagedBytes", "maxToolRequests", "maxToolRequestBytes", "onHostCall",
  "tools", "gate", "determinism", "results", "figures",
];
const RUN_KEYS = ["stdin", "outputKeep", "onOutput", "signal"];
const GRANT_KEYS = new Set(["hostPath", "sandboxPath", "writable"]);
const SNAPSHOT_FROM_KEYS = new Set(["code", "packages"]);
const KEYS = {
  run: new Set([...COMMON_KEYS, ...RUN_KEYS, "snapshot"]),
  // A module of the caller's own starts from no snapshot and has no Python import path.
  wasm: new Set([
    ...COMMON_KEYS.filter((k) => k !== "importPath" && k !== "localImports"),
    ...RUN_KEYS,
    // A catalog program starts where its entry says, and has no host call of its own.
    "entrypoint", "allowHostCall",
    "maxWasmBytes", "maxWasmFunctionCost",
  ]),
  session: new Set([...COMMON_KEYS, "snapshot", "idleTimeoutMs", "lifetimeMs", "shutdownTimeoutMs"]),
  turn: new Set(["stdin", "timeoutMs", "maxFuel", "maxOutputBytes", "outputKeep", "onOutput", "signal"]),
  wasiverse: new Set(["store", "cacheDir", "disableCache", "pooling", "trustCopiedCache"]),
  download: new Set(["fromDir"]),
  determinism: new Set([
    "seed", "realtimeStartNs", "monotonicStartNs", "tickPerCallNs", "advanceOnPollSleep",
    "sortReaddir", "normalizeFilestat", "canonicalizeNans",
  ]),
};

// The calls whose output streams come to `onOutput`, where a stream's own callback is pointed
// there by name.
const OUTPUT_KINDS = new Set(["run", "wasm", "session", "turn"]);

function checkKeys(o, kind, prefix = "") {
  for (const key of Object.keys(o)) {
    if (KEYS[kind].has(key)) continue;
    if (OUTPUT_KINDS.has(kind) && (key === "onStdout" || key === "onStderr")) {
      throw invalid("output comes to onOutput(chunk), whose chunk.stream says which stream");
    }
    throw invalid(`unknown option '${prefix}${key}'`);
  }
}

// A text option, or `undefined` when left out.
function checkText(value, name) {
  if (value === undefined || value === null) return undefined;
  if (typeof value !== "string") throw invalid(`${name} must be a string`);
  return value;
}

// The input, or `undefined` when left out: its `length` in bytes, and `bytes()`, which gives them.
// Text is UTF-8, and text that holds a lone surrogate is no text, and is refused, never sent as
// U+FFFD. A Uint8Array is read as a memory file's is: its length is counted now, and the bytes
// sent are that range of its memory alone, copied only once their length has been checked
// against what one string may hold, so a large input is refused before any copy is made.
function stdinOf(stdin) {
  if (stdin === undefined) return undefined;
  if (typeof stdin !== "string") {
    const range = viewedRange(stdin, "stdin");
    return { length: range.length, bytes: () => rangeBytes(range, "stdin") };
  }
  if (!stdin.isWellFormed()) throw invalid("stdin holds a lone surrogate, which is not text");
  const bytes = Buffer.from(stdin, "utf8");
  return { length: bytes.length, bytes: () => bytes };
}

function checkOutputKeep(value) {
  if (value === undefined || value === null) return undefined;
  if (value !== "head" && value !== "tail") throw invalid('outputKeep must be "head" or "tail"');
  return value;
}

// What each options object is called when it is refused.
const OPTIONS_NAMES = {
  run: "run options",
  wasm: "runWasm options",
  session: "session options",
  turn: "a turn's options",
  wasiverse: "Wasiverse options",
  download: "download options",
};

// A switch the addon gives a default of its own: true, false, or left out.
function switchOpt(value, name) {
  return value === undefined || value === null ? undefined : checkSwitch(value, name);
}

// `root`: a folder's path, `true` for a private folder, `false` for none, or left out.
function checkRoot(root) {
  if (root === undefined || root === null || typeof root === "boolean" || typeof root === "string") {
    return root;
  }
  if (root instanceof URL) throw invalid("root must be a folder's path; for a file URL, pass fileURLToPath(url)");
  throw invalid("root must be true, false, or a folder's path");
}

// A list of strings, or left out.
function checkTexts(list, name) {
  if (list === undefined || list === null) return undefined;
  const strings =
    Array.isArray(list) &&
    Object.keys(list).length === list.length &&
    list.every((item) => typeof item === "string");
  if (!strings) throw invalid(`${name} must be an array of strings`);
  return [...list];
}

// The options of a run, a session, or a snapshot as the addon reads them, and the caller's
// handlers. `what` names the call in a refusal of what it would send.
function prepareOptions(options, kind, what = kind === "session" ? "a session" : "a run") {
  const o = ownOptions(options, OPTIONS_NAMES[kind]);
  checkKeys(o, kind);
  // The input is read first, so that it is checked with the memory mounts it is sent beside.
  const stdin = kind === "session" ? undefined : stdinOf(o.stdin);
  const mounts = prepareMounts(o.mounts, { stdin, what, limit: testSendableChars ?? undefined });
  const tools = prepareTools(o.tools);
  // The run's own record, with no prototype, so `outputFailed` and the rest are read as its own.
  const handlers = Object.assign(Object.create(null), {
    onHostCall: checkFunction(o.onHostCall, "onHostCall"),
    gate: checkFunction(o.gate, "gate"),
    onOutput: checkOutput(o),
    tools: tools.byName,
    served: mounts.served,
    outputFailed: false,
  });
  const native = {
    env: checkEnv(o.env),
    cwd: checkText(o.cwd, "cwd"),
    root: checkRoot(o.root),
    importPath: checkTexts(o.importPath, "importPath"),
    localImports: o.localImports === undefined ? undefined : checkSwitch(o.localImports, "localImports"),
    grants: checkGrants(o.grants),
    mounts: mounts.native,
    maxMemoryBytes: normalizeU64Opt(o.maxMemoryBytes, "maxMemoryBytes"),
    timeoutMs: millisOpt(o.timeoutMs, "timeoutMs"),
    maxFuel: normalizeU64Opt(o.maxFuel, "maxFuel"),
    maxOutputBytes: normalizeU64Opt(o.maxOutputBytes, "maxOutputBytes"),
    maxFileCalls: normalizeU64Opt(o.maxFileCalls, "maxFileCalls"),
    maxOpenFiles: normalizeU64Opt(o.maxOpenFiles, "maxOpenFiles"),
    maxHostCallBytes: normalizeU64Opt(o.maxHostCallBytes, "maxHostCallBytes"),
    maxStagedBytes: normalizeU64Opt(o.maxStagedBytes, "maxStagedBytes"),
    maxToolRequests: normalizeU64Opt(o.maxToolRequests, "maxToolRequests"),
    maxToolRequestBytes: normalizeU64Opt(o.maxToolRequestBytes, "maxToolRequestBytes"),
    onHostCall: handlers.onHostCall !== null,
    tools: tools.native,
    gate: handlers.gate !== null,
    determinism: determinismToNative(o.determinism),
    results: switchOpt(o.results, "results"),
    figures: switchOpt(o.figures, "figures"),
  };
  if (kind === "session") {
    for (const key of ["idleTimeoutMs", "lifetimeMs"]) {
      if (o[key] !== undefined) native[key] = millisOpt(o[key], key);
    }
    // `null` gives the default, as it means "left out" for every other option.
    if (o.shutdownTimeoutMs !== undefined && o.shutdownTimeoutMs !== null) {
      const wrong = "shutdownTimeoutMs must be finite and not negative";
      native.shutdownTimeoutMs = checkMillis(o.shutdownTimeoutMs, "shutdownTimeoutMs", wrong, true);
    }
  } else {
    native.outputKeep = checkOutputKeep(o.outputKeep);
    native.streamOutput = handlers.onOutput !== null;
    native.entrypoint = checkText(o.entrypoint, "entrypoint");
    native.allowHostCall = switchOpt(o.allowHostCall, "allowHostCall");
    for (const key of ["maxWasmBytes", "maxWasmFunctionCost"]) {
      // These take no zero, so a negative value is told what they do take.
      const negative = ["number", "bigint"].includes(typeof o[key]) && o[key] < 0;
      if (negative) throw invalid(`${key} must be positive, or null for no limit`, RangeError);
      if (o[key] !== undefined) native[key] = normalizeU64Opt(o[key], key);
    }
  }
  assertNoBigInt(native, "options");
  const text = optionsText(native, what, { mounts, stdin });
  mounts.budget.limitBytes = rethrow(() => loadNative().stagedBytesLimit(text));
  return { native: text, handlers };
}

// The environment: a plain object of strings, as its own keys alone. A `Map` is refused, never
// read as empty. A key named `toJSON` is a variable like any other, so its value is a string too.
function checkEnv(env) {
  if (env === undefined || env === null) return env;
  const out = own(env, "env");
  for (const [key, value] of Object.entries(out)) {
    if (typeof value !== "string") throw invalid(`env.${key} must be a string`);
  }
  return out;
}

// Options as the JSON text the addon reads, written by the library's own walk: only each
// object's own keys, and no `toJSON` of any prototype, so neither a key the caller's objects
// inherit nor a function put on `Object.prototype` or `Array.prototype` changes what the addon
// reads. Every value has been checked and copied by then; the walk refuses anything that was
// not, and a number JSON cannot hold is never written as `null`.
function jsonOf(native) {
  return withinOneString(() => jsonText(native, "options"), "the options");
}

// The options as the JSON text the addon reads, as `jsonOf` writes them, with the memory files'
// bytes and stdin, the parts that can come near the longest string, written last. The rest is
// written first, an option at a time, and what the whole text would take is checked by lengths,
// so a text past the longest string, whatever made it long, is refused with a code that names
// the largest option before the large parts are built. The rest has room beside the most the
// memory files and stdin may take, and may use more where they take less.
function optionsText(native, what, { mounts, stdin }) {
  const most = (testSendableChars ?? sendableChars()) + OTHER_OPTIONS_ROOM;
  const piece = (key, value) =>
    withinOneString(() => {
      const text = jsonText(value, `options.${key}`);
      return joining(() => `${JSON.stringify(key)}:${text}`);
    }, `options.${key} of ${what}`);
  const pieces = new Map();
  for (const key of Object.keys(native)) {
    if (native[key] !== undefined) pieces.set(key, piece(key, native[key]));
  }
  // The braces, a comma between each two options, and stdin's key and quotes.
  let rest = 2 + Math.max(0, pieces.size - 1) + (stdin === undefined ? 0 : ',"stdinB64":""'.length);
  for (const text of pieces.values()) rest += text.length;
  const large = (mounts?.fileChars ?? 0) + (stdin === undefined ? 0 : base64Chars(stdin.length));
  if (rest + large > most) {
    const [key, text] = [...pieces].reduce((a, b) => (b[1].length > a[1].length ? b : a));
    throw invalid(
      `${what} would send the engine ${rest + large} characters of text, more than the ${most} that ` +
        `one JavaScript string may hold: the memory files and stdin take ${large}, and the other ` +
        `options ${rest}, of which ${key} takes ${text.length}. Pass less in ${key}, or serve a large ` +
        "input or file from a provider of your own.",
      RangeError
    );
  }
  if (mounts) {
    mounts.writeFiles();
    pieces.set("mounts", piece("mounts", native.mounts));
  }
  if (stdin !== undefined) pieces.set("stdinB64", piece("stdinB64", stdin.bytes().toString("base64")));
  return withinOneString(() => joining(() => `{${[...pieces.values()].join(",")}}`), `the options of ${what}`);
}

// The output callback, which receives each piece of output as `{ stream, data, truncated }`.
function checkOutput(o) {
  return checkFunction(o.onOutput, "onOutput");
}

function prepareTurn(options, session) {
  const o = ownOptions(options, OPTIONS_NAMES.turn);
  checkKeys(o, "turn");
  const onOutput = checkOutput(o);
  const stdin = stdinOf(o.stdin);
  const stdinChars = stdin === undefined ? undefined : base64Chars(stdin.length);
  checkSendable({ stdin: stdinChars }, "a turn", testSendableChars ?? undefined);
  const native = {
    timeoutMs: millisOpt(o.timeoutMs, "timeoutMs"),
    maxFuel: normalizeU64Opt(o.maxFuel, "maxFuel"),
    maxOutputBytes: normalizeU64Opt(o.maxOutputBytes, "maxOutputBytes"),
    outputKeep: checkOutputKeep(o.outputKeep),
    streamOutput: onOutput !== null,
  };
  assertNoBigInt(native, "options");
  const handlers = Object.assign(Object.create(null), session, { onOutput, outputFailed: false });
  return { native: optionsText(native, "a turn", { stdin }), handlers };
}

function takeSnapshot(options, what) {
  const rest = ownOptions(options, what);
  const snapshot = rest.snapshot;
  delete rest.snapshot;
  if (snapshot === undefined || snapshot === null) return { image: null, rest };
  if (!(snapshot instanceof Snapshot)) {
    throw invalid("snapshot must be a Snapshot, from makeSnapshot(), a session, or Snapshot.load()");
  }
  return { image: snapshot._native, rest };
}

function checkArgs(args) {
  const list = args === undefined || args === null ? [] : args;
  // An index the array lacks would be read from its prototype.
  if (!Array.isArray(list) || !list.every((a, i) => Object.hasOwn(list, i) && typeof a === "string")) {
    throw invalid("args must be an array of strings");
  }
  if (Object.keys(list).length !== list.length) throw invalid("args must be an array of strings");
  // A lone surrogate is no text, and would reach the program as U+FFFD without a word.
  const bad = list.findIndex((a) => !a.isWellFormed());
  if (bad !== -1) throw invalid(`args[${bad}] holds a lone surrogate, which is not text`);
  return [...list];
}

function checkName(name, what) {
  if (typeof name !== "string") throw invalid(`${what} takes a program's name, a string`);
  return name;
}

// ---------------------------------------------------------------------------------------------
// Results

// The file layer's record of a run or a turn, with each refused write's errno named as `Errno`
// names it.
function fileRecord(raw) {
  const r = raw || { calls: {}, faults: [], refused: [], refused_total: 0 };
  return Object.freeze({
    calls: r.calls,
    faults: r.faults,
    refused: r.refused.map((w) => ({ ...w, errno: errnoCode(w.errno) })),
    refusedTotal: r.refused_total,
  });
}

// How a run or a session's turn ended.
// One display Python sent: its content by MIME type, the types it cut to fit, and how many
// bytes of each output stream were written before it.
class Display {
  constructor(raw) {
    this.data = Object.freeze(
      Object.fromEntries(
        raw.data.map(([mime, c]) => [mime, Object.hasOwn(c, "b64") ? fromBase64(c.b64) : c.text])
      )
    );
    this.truncated = Object.freeze(raw.truncated);
    this.stdoutAt = raw.stdoutAt;
    this.stderrAt = raw.stderrAt;
    Object.freeze(this);
  }
}

class Completed {
  constructor(raw) {
    this.exitCode = raw.exitCode;
    this.stopped = raw.stopped;
    this.stdout = fromBase64(raw.stdoutB64);
    this.stderr = fromBase64(raw.stderrB64);
    this.fuelUsed = raw.fuelUsed;
    this.truncated = raw.truncated;
    this.snapshotMemorySha256 = raw.snapshotMemorySha256;
    this.files = fileRecord(raw.files);
    this.tools = raw.tools;
    this.value = raw.value ? new Display(raw.value) : null;
    this.displays = Object.freeze((raw.displays ?? []).map((d) => new Display(d)));
    this.displaysTruncated = Boolean(raw.displaysTruncated);
    this.peakMemoryBytes = raw.peakMemoryBytes;
    Object.freeze(this);
  }
}

// ---------------------------------------------------------------------------------------------
// Events

function isThenable(v) {
  return v !== null && (typeof v === "object" || typeof v === "function") && typeof v.then === "function";
}

// Whether `value` is a promise where none is awaited. The call is answered as a fault, and the
// promise's rejection is caught here, so it never ends the process as an unhandled one.
function dropped(value) {
  if (!isThenable(value)) return false;
  Promise.resolve(value).catch(() => {});
  return true;
}

const NEEDS_ASYNC = "returned a promise; a promise is awaited only by an async call";

function callOf(ev, handlers) {
  return {
    seq: ev.call.seq,
    tool: handlers.tools.get(ev.call.tool),
    arguments: fromWire(ev.call.argumentsJson),
    requestBytes: ev.call.requestBytes,
  };
}

function rawAnswer(out) {
  if (out === null || out === undefined) return { kind: "raw", responseB64: null };
  return { kind: "raw", responseB64: toBuffer(out).toString("base64") };
}

// A tool's value as its answer. Any exception reading it raises, a getter, a proxy's trap, or a
// `toJSON` that throws, is the tool's fault, whatever it throws, and fails that call alone.
function toolAnswer(value) {
  try {
    if (dropped(value)) return { kind: "tool", error: { kind: "fault", message: `the tool ${NEEDS_ASYNC}` } };
    return { kind: "tool", valueJson: toWire(value) };
  } catch (err) {
    return { kind: "tool", error: { kind: "fault", message: `its answer cannot be read: ${describeError(err)}` } };
  }
}

// Deliver one output chunk; a callback that fails stops the deliveries that follow.
function outputCallback(ev, handlers) {
  if (handlers.outputFailed) return null;
  const cb = handlers.onOutput;
  if (!cb) return null;
  const chunk = Object.freeze({
    stream: ev.stream,
    data: fromBase64(ev.bytesB64),
    truncated: Boolean(ev.truncated),
  });
  return () => cb(chunk);
}

// The failure an answer of `kind` is sent as when it cannot be sent itself: the call it answers
// fails as the caller's code failing would make it fail, and the run goes on.
function faultOf(kind, message) {
  switch (kind) {
    case "file":
      return { kind, error: { errno: "Io", message, is_fault: true } };
    case "raw":
      return { kind, responseB64: null };
    default:
      return { kind, error: { kind: "fault", message } };
  }
}

// An answer as the JSON text the addon reads, written by the library's own walk: only what the
// answer holds as its own, and no `toJSON` of any prototype, so a change to `Object.prototype`
// can neither add to an answer nor turn a denial into an allowing. Each lone surrogate is made
// U+FFFD, as a string reaches the addon in any other way, and a value the walk cannot write
// fails the call it answers.
function wire(answer) {
  try {
    return jsonText(answer, "the answer", true);
  } catch (err) {
    return jsonText(faultOf(answer.kind, `the answer cannot be sent: ${describeError(err)}`), "the answer", true);
  }
}

// The answer to an event on the JavaScript thread, or null for one that needs none.
function serveSync(ev, handlers) {
  switch (ev.kind) {
    case "output": {
      const deliver = outputCallback(ev, handlers);
      if (deliver) {
        try {
          if (dropped(deliver())) handlers.outputFailed = true;
        } catch {
          handlers.outputFailed = true;
        }
      }
      return null;
    }
    case "raw":
      try {
        const out = handlers.onHostCall(fromBase64(ev.requestB64));
        return dropped(out) ? rawAnswer(null) : rawAnswer(out);
      } catch {
        return rawAnswer(null);
      }
    case "file": {
      const adapter = handlers.served.get(ev.mount);
      if (unsettled.has(adapter)) return { kind: "file", error: cutOff(ev) };
      try {
        const reply = adapter.dispatchSync(ev.request);
        if (dropped(reply)) {
          return { kind: "file", error: { errno: "Io", message: `a mount ${NEEDS_ASYNC}`, is_fault: true } };
        }
        return { kind: "file", reply };
      } catch (err) {
        return { kind: "file", error: fsError(err) };
      }
    }
    case "gate":
      try {
        const allow = handlers.gate(callOf(ev, handlers));
        if (dropped(allow)) return { kind: "gate", error: { kind: "fault", message: `the gate ${NEEDS_ASYNC}` } };
        return { kind: "gate", allow: Boolean(allow) };
      } catch (err) {
        return { kind: "gate", error: refusal(err) };
      }
    case "tool":
      try {
        const call = callOf(ev, handlers);
        return toolAnswer(call.tool.fn(call.arguments));
      } catch (err) {
        return { kind: "tool", error: refusal(err) };
      }
    default:
      throw invalid(`an event this package does not know: ${ev.kind}`);
  }
}

// How long a mount's call that a stop cut short, or a close a stop or a leave makes, is awaited.
// A call that has not settled by then never may, so its mount is called no more: a second call
// beside one still in flight would ask the mount twice at once.
const GRACE_MS = 1000;
// The grace a check gives in its place, or null for the library's own.
let testGraceMs = null;

// The mounts a call of which did not settle within the grace. Nothing reaches one again.
const unsettled = new WeakSet();

// The answer to a call for a mount that is called no more. A close that keeps nothing is a stop
// letting a file go, and needs no word in the record; any other call is the mount's fault.
function cutOff(ev) {
  const close = ev.request && Object.hasOwn(ev.request, "Close") ? ev.request.Close : null;
  if (close !== null && typeof close === "object" && close.commit === false) {
    return { errno: "Canceled", message: "interrupted", is_fault: false };
  }
  return { errno: "Io", message: `the mount at ${ev.mount} is called no more, since a call of its never settled`, is_fault: true };
}

// Wait for `pending` for at most the grace: true if it settled by then. Its rejection, then or
// later, is caught here, so it never fires as an unhandled one.
function settlesInGrace(pending) {
  let timer = null;
  const settled = pending.then(() => true, () => true);
  const late = new Promise((resolve) => {
    timer = setTimeout(() => resolve(false), testGraceMs ?? GRACE_MS);
  });
  return Promise.race([settled, late]).finally(() => clearTimeout(timer));
}

// Mark the mount of `ev` as called no more, and the fault its call is answered with. The fault
// is kept for the call's record too: the engine stops the program at the stop's interrupt before
// it records the answer.
function leftUnsettled(adapter, ev, handlers) {
  unsettled.add(adapter);
  const ms = testGraceMs ?? GRACE_MS;
  const message = `the mount at ${ev.mount} did not settle its call within ${ms} ms of the stop, and is called no more`;
  const kind = Object.keys(ev.request ?? {})[0] ?? "call";
  const method = kind.replace(/[A-Z]/g, (c, i) => (i === 0 ? "" : "_") + c.toLowerCase());
  handlers.lateFaults = [...(handlers.lateFaults ?? []), { method, path: ev.mount, error: message }];
  return { errno: "Io", message, is_fault: true };
}

// A run's or a turn's result, with each fault the library kept that its record lacks.
function withLateFaults(result, handlers) {
  const late = handlers.lateFaults ?? [];
  const files = result.files;
  if (late.length === 0 || !files) return result;
  const missing = late.filter((f) => !files.faults.some((g) => g.error === f.error));
  return { ...result, files: { ...files, faults: [...files.faults, ...missing] } };
}

// Wait for `work`, or for the signal or `limitMs`, whichever comes first. A result that stopped
// carries the work still pending, which the run counts as left running until it settles.
const TIMER_MAX_MS = 2 ** 31 - 1;

function race(work, signal, limitMs) {
  // Each result is a record with no prototype, so a key a change to `Object.prototype` adds, such
  // as `stopped`, is never read as the record's own.
  const record = (fields) => Object.assign(Object.create(null), fields);
  // A call that comes once the signal has aborted is cancelled before the caller's code is
  // asked, so nothing reaches a mount after a cancel, and no call of it is left running beside
  // the next.
  if (signal?.aborted) return Promise.resolve(record({ stopped: "cancelled", pending: Promise.resolve() }));
  const pending = Promise.resolve().then(work);
  const racers = [pending.then((value) => record({ value }))];
  let timer = null;
  let onAbort = null;
  if (signal) {
    racers.push(
      new Promise((resolve) => {
        onAbort = () => resolve(record({ stopped: "cancelled", pending }));
        signal.addEventListener("abort", onAbort, { once: true });
      })
    );
  }
  if (limitMs !== null && limitMs !== undefined) {
    // A timer holds at most 2^31 - 1 milliseconds, and a longer one fires at once, so a longer
    // limit is waited for in pieces, each up to the end of the limit.
    const end = performance.now() + limitMs;
    racers.push(
      new Promise((resolve) => {
        const arm = (left) => {
          if (left > TIMER_MAX_MS) {
            timer = setTimeout(() => arm(Math.ceil(end - performance.now())), TIMER_MAX_MS);
          } else {
            timer = setTimeout(() => resolve(record({ stopped: "timeout", pending })), Math.max(left, 0));
          }
        };
        arm(Math.ceil(limitMs));
      })
    );
  }
  return Promise.race(racers).finally(() => {
    if (timer !== null) clearTimeout(timer);
    if (signal && onAbort) signal.removeEventListener("abort", onAbort);
  });
}

// The answer to an event off the JavaScript thread's step, awaiting the caller's functions within
// the time the run gives the event. A gate or a tool stopped early is answered with how it
// stopped and the work it left running.
async function serveAsync(ev, handlers, signal, limitMs, fileSignal = signal) {
  switch (ev.kind) {
    case "output": {
      const deliver = outputCallback(ev, handlers);
      if (deliver) {
        try {
          const out = await race(deliver, signal, limitMs);
          if (out.stopped) handlers.outputFailed = true;
        } catch {
          handlers.outputFailed = true;
        }
      }
      return null;
    }
    case "raw":
      try {
        const out = await race(() => handlers.onHostCall(fromBase64(ev.requestB64)), signal, limitMs);
        return rawAnswer(out.stopped ? null : out.value);
      } catch {
        return rawAnswer(null);
      }
    case "file": {
      const adapter = handlers.served.get(ev.mount);
      if (unsettled.has(adapter)) return { kind: "file", error: cutOff(ev) };
      // A close that keeps nothing is how a stop lets each open file go, so it still reaches
      // the mount once the signal has aborted, and it is awaited for the grace alone.
      const close = ev.request && Object.hasOwn(ev.request, "Close") ? ev.request.Close : null;
      const keepsNothing = close !== null && typeof close === "object" && close.commit === false;
      try {
        if (keepsNothing) {
          const pending = Promise.resolve().then(() => adapter.dispatchAsync(ev.request));
          if (!(await settlesInGrace(pending))) return { kind: "file", error: leftUnsettled(adapter, ev, handlers) };
          return { kind: "file", reply: await pending };
        }
        const out = await race(() => adapter.dispatchAsync(ev.request), fileSignal, limitMs);
        if (out.stopped) {
          // The stop's closes come next, and the mount is never asked twice at once, so the
          // call the stop cut short is awaited first, for the grace at most.
          if (!(await settlesInGrace(out.pending))) return { kind: "file", error: leftUnsettled(adapter, ev, handlers) };
          return { kind: "file", error: { errno: "Canceled", message: "interrupted", is_fault: false } };
        }
        return { kind: "file", reply: out.value };
      } catch (err) {
        return { kind: "file", error: fsError(err) };
      }
    }
    case "gate":
      try {
        const out = await race(() => handlers.gate(callOf(ev, handlers)), signal, limitMs);
        if (out.stopped) return { kind: out.stopped, pending: out.pending };
        return { kind: "gate", allow: Boolean(out.value) };
      } catch (err) {
        return { kind: "gate", error: refusal(err) };
      }
    case "tool":
      try {
        const call = callOf(ev, handlers);
        const out = await race(() => call.tool.fn(call.arguments), signal, limitMs);
        if (out.stopped) return { kind: out.stopped, pending: out.pending };
        return toolAnswer(out.value);
      } catch (err) {
        return { kind: "tool", error: refusal(err) };
      }
    default:
      throw invalid(`an event this package does not know: ${ev.kind}`);
  }
}

// A signal the caller's code aborts as it answers an event, the only time a blocking call lets
// JavaScript run, stops the run before its next step, as a signal aborted before the call does.
function driveSync(stepper, handlers, step = () => stepper.stepSync(), signal = null, cancel = null) {
  for (;;) {
    if (signal?.aborted) cancel();
    const ev = rethrow(step);
    if (ev.kind === "done") return new Completed(ev.result);
    const answer = serveSync(ev, handlers);
    if (answer !== null) rethrow(() => answerWith(stepper, handlers, ev.kind, wire(answer)));
  }
}

// Answer an event. A session's handlers name the function that serves its mounts if the answer
// gives the turn up, as a panic in the addon does, so its files are still closed there.
function answerWith(stepper, handlers, kind, wired) {
  return handlers.serveClosing ? stepper.answer(kind, wired, handlers.serveClosing) : stepper.answer(kind, wired);
}

async function driveAsync(stepper, handlers, signal, cancel, fileSignal = signal) {
  const onAbort = () => cancel();
  const running = stepper.runningCalls();
  if (signal) {
    if (signal.aborted) cancel();
    else signal.addEventListener("abort", onAbort, { once: true });
  }
  try {
    for (;;) {
      let ev;
      try {
        ev = await stepper.stepAsync();
      } catch (err) {
        throw normalizeError(err);
      }
      if (ev.kind === "done") return new Completed(withLateFaults(ev.result, handlers));
      const answer = await serveAsync(ev, handlers, signal, stepper.waitMs, fileSignal);
      if (answer === null) continue;
      // An answer this package built; `pending` is read as its own, never from a prototype.
      const pending = Object.hasOwn(answer, "pending") ? answer.pending : undefined;
      const rest = Object.assign(Object.create(null), answer);
      delete rest.pending;
      // A panic in the answer gives the turn up, and the addon asks for its closes on this
      // thread, which cannot await there. They are kept and made one at a time, each awaited,
      // before the error is raised, as a leave's are.
      const closes = handlers.serveClosing ? closesLater(handlers) : null;
      try {
        rethrow(() => (closes ? stepper.answer(ev.kind, wire(rest), closes.serve) : stepper.answer(ev.kind, wire(rest))));
      } catch (err) {
        await closes?.made();
        throw err;
      }
      if (pending) pending.then(() => running.ended(), () => running.ended());
    }
  } finally {
    if (signal) signal.removeEventListener("abort", onAbort);
  }
}

// Leave a one-shot run whose driver threw, as a session's turn is given up: the addon steps the
// run to its end here, every later call answered as cancelled without reaching the caller's
// code, except a close, which is made with `commit` false. What the caller answered before is
// kept, and nothing more is written or committed. A run a panic ended calls no mount. The
// caller's error is the one raised, so a failure here is let go.
function leaveRun(stepper, handlers, serve = (ev) => wire(serveSync(ev, handlers))) {
  try {
    stepper.abandon(serve);
  } catch {
    // The run had already ended.
  }
}

// The closes of an async call's leave. The addon asks for each on the JavaScript thread, which
// cannot await there, so each is answered at once and kept. `made` then makes them one at a
// time, each awaited before the next, so the mount is never asked twice at once, and the
// caller's promise settles only after the last. A close that fails is let go, since the call
// has no result to hold it, and its rejection is caught, so it never fires as an unhandled one.
// A close that has not settled within the grace leaves its mount called no more.
function closesLater(handlers) {
  const kept = [];
  return {
    serve(ev) {
      kept.push(ev);
      return wire({ kind: "file", reply: "Unit" });
    },
    async made() {
      for (const ev of kept.splice(0)) {
        const adapter = handlers.served.get(ev.mount);
        if (unsettled.has(adapter)) continue;
        const pending = Promise.resolve().then(() => adapter.dispatchAsync(ev.request));
        if (!(await settlesInGrace(pending))) unsettled.add(adapter);
      }
    },
  };
}

// One signal that aborts when either `a` or `b` does, and the function that stops listening.
function eitherSignal(a, b) {
  if (!a) return { signal: b, release() {} };
  const both = new AbortController();
  const abort = () => both.abort();
  if (a.aborted || b.aborted) both.abort();
  a.addEventListener("abort", abort, { once: true });
  b.addEventListener("abort", abort, { once: true });
  return {
    signal: both.signal,
    release() {
      a.removeEventListener("abort", abort);
      b.removeEventListener("abort", abort);
    },
  };
}

// The options as a plain object's own keys, and the signal among them. The object is checked as
// plain before any key of it is read, so a proxy or a getter is refused with a code before it
// runs, and each key is read once.
function withSignal(options, what) {
  const o = ownOptions(options, what);
  return { o, signal: checkSignal(o.signal) };
}

function checkSignal(signal) {
  if (signal === undefined || signal === null) return null;
  if (typeof signal.aborted !== "boolean" || typeof signal.addEventListener !== "function") {
    throw invalid("signal must be an AbortSignal");
  }
  return signal;
}

// ---------------------------------------------------------------------------------------------
// Snapshots and sessions

// A session's memory, kept to start a session or a run of the same program from.
class Snapshot {
  constructor(nativeSnapshot, maker = null) {
    if (!nativeSnapshot || typeof nativeSnapshot.save !== "function") {
      throw invalid("a Snapshot comes from makeSnapshot(), a session, or Snapshot.load()");
    }
    this._native = nativeSnapshot;
    this._maker = maker;
  }

  // Check that the program that made the snapshot is in the store with the same files, so a
  // session or a run can start from it: the store of the front door that made it, or the
  // default front door's for a snapshot loaded from a file.
  check() {
    const wv = this._maker ?? front();
    rethrow(() => wv._native.checkSnapshot(this._native));
  }

  static load(file) {
    return new Snapshot(rethrow(() => loadNative().NativeSnapshot.load(String(file))));
  }

  get origin() {
    return this._native.origin;
  }

  get memory() {
    return this._native.memory;
  }

  // Save with owner-only permissions, replacing any file at `file` in one step.
  save(file) {
    rethrow(() => this._native.save(String(file)));
  }
}

// One live instance of a catalog program, kept across turns.
class Session {
  constructor(nativeSession, handlers, maker) {
    this._native = nativeSession;
    this._handlers = handlers;
    this._maker = maker;
    // Aborted at a close, so a turn's wait on the caller's gate or tool ends with it.
    this._closing = new AbortController();
  }

  get program() {
    return this._native.program;
  }

  // Why the session ended, or null while it lives.
  get endedReason() {
    return this._ended();
  }

  // How the program's own shutdown went at a close, or null before one.
  get shutdownOutcome() {
    this._ended();
    return this._native.shutdownOutcome ?? null;
  }

  // Why the session ended, or null while it lives. Each way of learning of an ending comes
  // here, so whatever the ending, the bytes staged for the program's open files are let go of
  // at once.
  _ended() {
    const reason = this._native.endedReason ?? null;
    if (reason !== null) for (const adapter of this._handlers.served.values()) adapter.end();
    return reason;
  }

  _start(code, options) {
    if (typeof code !== "string") throw invalid("run takes the code, a string");
    if (!code.isWellFormed()) throw invalid("the code holds a lone surrogate, which is not text");
    const { native, handlers } = prepareTurn(options, this._handlers);
    rethrow(() => this._native.startTurn(code, native));
    handlers.serveClosing = (ev) => wire(serveSync(ev, handlers));
    return handlers;
  }

  // A quit ends the turn with the program's shutdown, and a mount the caller serves answers its
  // file calls there, as at a close.
  // A blocking turn sees its signal only when it calls the caller's code: one aborted before it
  // starts stops the turn before its code runs, as `runAsync` does, and one aborted in a call of
  // the caller's stops it once that call returns.
  run(code, options) {
    const { o, signal } = withSignal(options, OPTIONS_NAMES.turn);
    const handlers = this._start(code, o);
    const cancel = () => this._native.cancelTurn();
    // A quit's shutdown runs inside one step, and its file calls are the only time JavaScript
    // runs then. A signal aborted in one is passed to the engine before the next call, so the
    // files not yet handed over are closed with no commit and the turn ends cancelled.
    const serve = (ev) => {
      const answer = wire(serveSync(ev, this._handlers));
      if (signal?.aborted) cancel();
      return answer;
    };
    try {
      return driveSync(this._native, handlers, () => this._native.stepSync(serve), signal, cancel);
    } catch (err) {
      this._abandon(handlers.serveClosing);
      throw err;
    } finally {
      this._ended();
    }
  }

  async runAsync(code, options) {
    const { o, signal } = withSignal(options, OPTIONS_NAMES.turn);
    const handlers = this._start(code, o);
    const either = eitherSignal(signal, this._closing.signal);
    try {
      // A close takes effect between file calls: one in flight is awaited, so the mount is
      // never asked twice at once.
      return await driveAsync(this._native, handlers, either.signal, () => this._native.cancelTurn(), signal);
    } catch (err) {
      const closes = closesLater(handlers);
      this._abandon(closes.serve);
      await closes.made();
      throw err;
    } finally {
      either.release();
      this._ended();
    }
  }

  // A turn's event is always either answered or abandoned by the thread that holds it, and no
  // path leaves it neither. A driver that throws answers its event no more, so it is given up:
  // the turn ends here, and the session with it.
  _abandon(serve) {
    this._native.abandon(serve);
  }

  snapshot() {
    try {
      return new Snapshot(rethrow(() => this._native.snapshot()), this._maker);
    } finally {
      this._ended();
    }
  }

  // End the session. It never waits: a step under way ends the session when it returns, and a
  // turn waiting on the caller's gate or tool stops waiting and settles. The program's shutdown
  // runs here, and a mount the caller serves answers its file calls as in a turn that is not
  // async.
  close() {
    const handlers = this._handlers;
    rethrow(() => this._native.close((ev) => wire(serveSync(ev, handlers))));
    this._closing.abort();
    this._ended();
  }
}

if (typeof Symbol.dispose === "symbol") {
  Session.prototype[Symbol.dispose] = function disposeSession() {
    this.close();
  };
}

// ---------------------------------------------------------------------------------------------
// The front door

// The catalog file a check names under the test key, read only from the options' own keys.
function ownTestCatalog(options) {
  const path = ownValue(options, TEST_CATALOG);
  if (path !== undefined && path !== null && typeof path !== "string") {
    throw invalid("a test catalog is a file's path");
  }
  return path;
}

function checkWasiverseOptions(options) {
  const o = ownOptions(options, OPTIONS_NAMES.wasiverse);
  checkKeys(o, "wasiverse");
  for (const key of ["store", "cacheDir"]) {
    if (o[key] !== undefined && typeof o[key] !== "string") throw invalid(`${key} must be a string`);
  }
  return o;
}

function readWasm(wasm) {
  if (typeof wasm === "string") {
    // A file that cannot be read is refused as a catalog file that cannot be read is, with the
    // library's code, and the system's error kept as its cause.
    try {
      return fs.readFileSync(wasm);
    } catch (err) {
      throw Object.assign(invalid(`cannot read the WebAssembly file ${wasm}: ${errorMessageOf(err)}`, Error), { cause: err });
    }
  }
  if (Buffer.isBuffer(wasm) || wasm instanceof Uint8Array) return toBuffer(wasm);
  throw invalid("wasm must be a Buffer, a Uint8Array, or a file's path");
}

// A package, whose text is the one line the front door gives it, as in
// `scikit-learn 1.7.2 (import sklearn)`.
function asPackage({ text, ...pkg }) {
  return Object.defineProperty(pkg, "toString", { value: () => text });
}

// A store of catalog programs, and the engines that run them and modules of the caller's own.
class Wasiverse {
  constructor(options) {
    const o = checkWasiverseOptions(options);
    const native = loadNative();
    const protectedDirs = [__dirname];
    if (nativeDir && nativeDir !== __dirname) protectedDirs.push(nativeDir);
    this._native = rethrow(
      () =>
        new native.NativeWasiverse(
          jsonOf({
            store: checkText(o.store, "store"),
            cacheDir: checkText(o.cacheDir, "cacheDir"),
            disableCache: checkSwitch(o.disableCache, "disableCache"),
            pooling: checkSwitch(o.pooling, "pooling"),
            trustCopiedCache: checkSwitch(o.trustCopiedCache, "trustCopiedCache"),
            testCatalogPath: testCatalog(ownTestCatalog(options) ?? testCatalogPath),
            protected: protectedDirs,
          })
        )
    );
  }

  // Fetch each named catalog program once, checking every file against its pin.
  async download(names, options) {
    if (!Array.isArray(names) || !names.every((n, i) => Object.hasOwn(names, i) && typeof n === "string") ||
      Object.keys(names).length !== names.length) {
      throw invalid("download takes an array of program names");
    }
    const o = ownOptions(options, OPTIONS_NAMES.download);
    checkKeys(o, "download");
    const fromDir = o.fromDir ?? null;
    if (fromDir !== null && (typeof fromDir !== "string" || fromDir === "")) {
      throw invalid("fromDir must be a folder's path");
    }
    try {
      return await this._native.download(names, fromDir);
    } catch (err) {
      throw normalizeError(err);
    }
  }

  _start(program, args, options) {
    checkName(program, "run");
    const { image, rest } = takeSnapshot(options, OPTIONS_NAMES.run);
    const { native, handlers } = prepareOptions(rest, "run");
    const stepper = rethrow(() => this._native.start(program, checkArgs(args), native, image));
    return { stepper, handlers };
  }

  _startWasm(wasm, args, options) {
    const bytes = readWasm(wasm);
    const { native, handlers } = prepareOptions(options, "wasm");
    const stepper = rethrow(() => this._native.startWasm(bytes, checkArgs(args), native));
    return { stepper, handlers };
  }

  // Run a downloaded catalog program by name or alias, and wait for it to end.
  // A signal aborted before the call starts stops the run before it runs anything; one aborted
  // in a call of the caller's code stops it once that call returns, and one aborted otherwise
  // while it runs cannot be seen until it returns.
  run(program, args, options) {
    const { o, signal } = withSignal(options, OPTIONS_NAMES.run);
    const { stepper, handlers } = this._start(program, args, o);
    try {
      return driveSync(stepper, handlers, undefined, signal, () => stepper.cancel());
    } catch (err) {
      leaveRun(stepper, handlers);
      throw err;
    } finally {
      stepper.close();
    }
  }

  async runAsync(program, args, options) {
    const { o, signal } = withSignal(options, OPTIONS_NAMES.run);
    const { stepper, handlers } = this._start(program, args, o);
    try {
      return await driveAsync(stepper, handlers, signal, () => stepper.cancel());
    } catch (err) {
      const closes = closesLater(handlers);
      leaveRun(stepper, handlers, closes.serve);
      await closes.made();
      throw err;
    } finally {
      stepper.close();
    }
  }

  // Run a WebAssembly module of the caller's own; `args` is the list it sees, its name first.
  // A signal aborted before the call starts stops the run, as for `run`.
  runWasm(wasm, args, options) {
    const { o, signal } = withSignal(options, OPTIONS_NAMES.wasm);
    const { stepper, handlers } = this._startWasm(wasm, args, o);
    try {
      return driveSync(stepper, handlers, undefined, signal, () => stepper.cancel());
    } catch (err) {
      leaveRun(stepper, handlers);
      throw err;
    } finally {
      stepper.close();
    }
  }

  async runWasmAsync(wasm, args, options) {
    const { o, signal } = withSignal(options, OPTIONS_NAMES.wasm);
    const { stepper, handlers } = this._startWasm(wasm, args, o);
    try {
      return await driveAsync(stepper, handlers, signal, () => stepper.cancel());
    } catch (err) {
      const closes = closesLater(handlers);
      leaveRun(stepper, handlers, closes.serve);
      await closes.made();
      throw err;
    } finally {
      stepper.close();
    }
  }

  // Open a session of a downloaded catalog program by name or alias.
  openSession(program, options) {
    checkName(program, "openSession");
    const { image, rest } = takeSnapshot(options, OPTIONS_NAMES.session);
    const { native, handlers } = prepareOptions(rest, "session");
    const session = rethrow(() => this._native.openSession(program, native, image));
    return new Session(session, handlers, this);
  }

  // A snapshot of `program` made from `{ code }`, or from `{ packages }`: the names to import,
  // or null for every package the program lists.
  makeSnapshot(program, from, options) {
    checkName(program, "makeSnapshot");
    if (!from || typeof from !== "object") {
      throw invalid("makeSnapshot takes { code } or { packages }");
    }
    const given = own(from, "makeSnapshot's source");
    refuseUnknown(given, SNAPSHOT_FROM_KEYS);
    const what = {};
    if (given.code !== undefined) {
      if (typeof given.code !== "string") throw invalid("makeSnapshot's code must be a string");
      what.code = given.code;
    }
    if (given.packages !== undefined) {
      const list = given.packages;
      const strings =
        list === null ||
        (Array.isArray(list) && Object.keys(list).length === list.length && list.every((p) => typeof p === "string"));
      if (!strings) throw invalid("packages must be an array of strings, or null");
      what.packages = list === null ? null : [...list];
    }
    const { image, rest } = takeSnapshot(options, OPTIONS_NAMES.session);
    const { native } = prepareOptions(rest, "session", "a snapshot");
    const whatText = withinOneString(() => jsonText(what, "makeSnapshot's source"), "makeSnapshot's source");
    return new Snapshot(
      rethrow(() => this._native.makeSnapshot(program, whatText, native, image)),
      this
    );
  }

  // The packages a program carries, read without starting it. Only Python has a listing.
  packages(program) {
    checkName(program, "packages");
    return rethrow(() => this._native.packages(program)).map(asPackage);
  }

  // Every catalog program, by tier and then name.
  catalog() {
    return rethrow(() => this._native.catalog());
  }

  // The manual of any name the catalog answers to, or null.
  manual(name) {
    checkName(name, "manual");
    return rethrow(() => this._native.manual(name)) ?? null;
  }

  stats() {
    return rethrow(() => this._native.stats());
  }
}

let defaultWasiverse = null;

function front() {
  if (!defaultWasiverse) defaultWasiverse = new Wasiverse();
  return defaultWasiverse;
}

// The tool protocol's version, as the program sees it; a check holds it to the library's.
const PROTOCOL_VERSION = 1;

module.exports = {
  PROTOCOL_VERSION,
  Errno,
  Wasiverse,
  Session,
  Snapshot,
  Completed,
  Display,
  MemorySource,
  Mount,
  Tool,
  ToolError,
  ToolDenied,
  ERROR_CODES,
  tool,
  deterministic,
  download: (names, options) => front().download(names, options),
  run: (program, args, options) => front().run(program, args, options),
  runAsync: (program, args, options) => front().runAsync(program, args, options),
  runWasm: (wasm, args, options) => front().runWasm(wasm, args, options),
  runWasmAsync: (wasm, args, options) => front().runWasmAsync(wasm, args, options),
  openSession: (program, options) => front().openSession(program, options),
  makeSnapshot: (program, from, options) => front().makeSnapshot(program, from, options),
  packages: (program) => front().packages(program),
  catalog: () => front().catalog(),
  manual: (name) => front().manual(name),
  stats: () => front().stats(),
};

// Only an addon built with the test switches takes a limit of a check's own on the characters
// a run sends as one string.
Object.defineProperty(module.exports, TEST_SENDABLE_CHARS, {
  set(chars) {
    if (chars !== null && !hasTestSwitches(loadNative())) {
      throw invalid("this build of wasiverse has no test switches, so it takes no test limit on the text sent");
    }
    testSendableChars = chars;
  },
  enumerable: false,
});

// Only an addon built with the test switches takes a grace of a check's own, so a check of a
// call that never settles waits less than the library's second.
Object.defineProperty(module.exports, TEST_GRACE_MS, {
  set(ms) {
    if (ms !== null && !hasTestSwitches(loadNative())) {
      throw invalid("this build of wasiverse has no test switches, so it takes no test grace");
    }
    testGraceMs = ms;
  },
  enumerable: false,
});

Object.defineProperty(module.exports, TEST_CATALOG, {
  set(path) {
    testCatalogPath = testCatalog(path);
    defaultWasiverse = null;
  },
  enumerable: false,
});
