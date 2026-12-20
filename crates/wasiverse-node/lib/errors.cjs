"use strict";

const ERROR_CODES = Object.freeze({
  UNKNOWN_PROGRAM: "ERR_WASIVERSE_UNKNOWN_PROGRAM",
  NOT_DOWNLOADED: "ERR_WASIVERSE_NOT_DOWNLOADED",
  DOWNLOAD_FAILED: "ERR_WASIVERSE_DOWNLOAD_FAILED",
  NOT_SUPPORTED: "ERR_WASIVERSE_NOT_SUPPORTED",
  SESSION_ENDED: "ERR_WASIVERSE_SESSION_ENDED",
  SESSION_BUSY: "ERR_WASIVERSE_SESSION_BUSY",
  SNAPSHOT_MISMATCH: "ERR_WASIVERSE_SNAPSHOT_MISMATCH",
  SNAPSHOT_FAILED: "ERR_WASIVERSE_SNAPSHOT_FAILED",
  TOOL_ERROR: "ERR_WASIVERSE_TOOL_ERROR",
  TOOL_DENIED: "ERR_WASIVERSE_TOOL_DENIED",
  INVALID: "ERR_WASIVERSE_INVALID",
  INVALID_STATE: "ERR_WASIVERSE_INVALID_STATE",
  INVALID_GRANT: "ERR_WASIVERSE_INVALID_GRANT",
  DISALLOWED_IMPORT: "ERR_WASIVERSE_DISALLOWED_IMPORT",
  POOL_EXHAUSTED: "ERR_WASIVERSE_POOL_EXHAUSTED",
  PROTOCOL: "ERR_WASIVERSE_PROTOCOL",
  RUNTIME: "ERR_WASIVERSE_RUNTIME",
  UNSUPPORTED_PLATFORM: "ERR_WASIVERSE_UNSUPPORTED_PLATFORM",
  NATIVE_PACKAGE_MISSING: "ERR_WASIVERSE_NATIVE_PACKAGE_MISSING",
});

// An argument the caller passed wrongly, refused before anything starts.
function invalid(message, Kind = TypeError) {
  const err = new Kind(message);
  err.code = ERROR_CODES.INVALID;
  return err;
}

const CODE_PREFIX_RE = /^\[(ERR_WASIVERSE_[A-Z_]+)(?: ([A-Za-z0-9+/=]+))?\]\s*/;

// A refused snapshot's reason, and the output of the code that ran for it as `completed`, or
// `null` when no code ran.
function addDetail(err, detail) {
  err.reason = detail.reason;
  err.completed = detail.completed
    ? Object.freeze({
        exitCode: detail.completed.exitCode ?? null,
        stopped: detail.completed.stopped ?? null,
        stdout: fromBase64(detail.completed.stdoutB64),
        stderr: fromBase64(detail.completed.stderrB64),
        fuelUsed: null,
      })
    : null;
}

const SESSION_ENDED_PREFIX = "the session has ended: ";

// Why a session ended, as the Python and Rust libraries carry it: the message's words after
// "the session has ended: ", such as `closed`, `idle`, or `quit`.
function sessionEndedReason(message) {
  return message.startsWith(SESSION_ENDED_PREFIX)
    ? message.slice(SESSION_ENDED_PREFIX.length)
    : message;
}

function normalizeError(err) {
  if (!(err instanceof Error)) {
    const wrapped = new Error(String(err));
    wrapped.code = ERROR_CODES.RUNTIME;
    return wrapped;
  }
  const match = CODE_PREFIX_RE.exec(err.message);
  if (match) {
    err.code = match[1];
    err.message = err.message.slice(match[0].length);
    if (match[2]) addDetail(err, JSON.parse(Buffer.from(match[2], "base64").toString("utf8")));
  } else if (!err.code || err.code === "GenericFailure") {
    err.code = ERROR_CODES.RUNTIME;
  }
  if (err.code === ERROR_CODES.SESSION_ENDED && err.reason === undefined) {
    err.reason = sessionEndedReason(err.message);
  }
  return err;
}

function errorMessageOf(err) {
  try {
    if (err && typeof err === "object" && "message" in err && err.message !== undefined) {
      return String(err.message);
    }
    return String(err);
  } catch {
    return describeError(err);
  }
}

// Whether `b` is the whole of the memory it views, so code given it reads nothing else through
// its `.buffer`.
function isWhole(b) {
  return b.byteOffset === 0 && b.buffer.byteLength === b.length;
}

// The bytes of `b` in memory of their own, exactly as long: `b` itself when it is so already.
// Node makes a small Buffer as a slice of one pool that every part of the process shares, so a
// Buffer handed to a caller's code as it is could show that code another caller's bytes.
function wholeBuffer(b) {
  if (isWhole(b)) return b;
  const out = Buffer.alloc(b.length);
  b.copy(out);
  return out;
}

// Base64 text's bytes, in memory of their own.
function fromBase64(text) {
  return wholeBuffer(Buffer.from(text, "base64"));
}

// The engine's own readers of a view, which no property of the view can change.
const TYPED_ARRAY = Object.getPrototypeOf(Uint8Array.prototype);
const typedGetter = (key) => Object.getOwnPropertyDescriptor(TYPED_ARRAY, key).get;
const viewBuffer = typedGetter("buffer");
const viewOffset = typedGetter("byteOffset");
const viewLength = typedGetter("byteLength");
const setBytes = TYPED_ARRAY.set;
const Bytes = Uint8Array;

// Where the bytes of a view of any realm lie: its buffer, offset, and length, each read once.
function viewRange(view) {
  return { buffer: viewBuffer.call(view), offset: viewOffset.call(view), length: viewLength.call(view) };
}

// The bytes of a range `viewRange` read, copied into memory of their own exactly as long. Only
// that range is copied, so the copy holds no more and no less, whatever the buffer did since and
// whatever a runtime makes of a view over a buffer that can grow: a longer source cannot be set
// into the copy. Throws a TypeError where the buffer was detached, and a RangeError where it
// shrank below the range.
function copyOfRange({ buffer, offset, length }) {
  const source = new Bytes(buffer, offset, length);
  const out = Buffer.alloc(length);
  setBytes.call(out, source);
  return out;
}

// The bytes a view of any realm shows now, copied as `copyOfRange` copies them.
function copyOfView(view) {
  return copyOfRange(viewRange(view));
}

function toBuffer(input) {
  if (Buffer.isBuffer(input)) return input;
  if (input instanceof Uint8Array) {
    // A view whose memory was moved away, by a transfer, has no bytes to read.
    try {
      return copyOfView(input);
    } catch {
      throw invalid("a Uint8Array whose memory was detached has no bytes to read");
    }
  }
  if (typeof input === "string") return Buffer.from(input, "utf8");
  throw invalid("expected Buffer, Uint8Array, or string");
}

function normalizeU64Opt(val, name) {
  if (val === undefined) return undefined;
  if (val === null) return null;
  if (typeof val === "bigint") {
    if (val < 0n || val > 0xffffffffffffffffn) {
      throw invalid(`${name} out of u64 range`, RangeError);
    }
    return val <= BigInt(Number.MAX_SAFE_INTEGER) ? Number(val) : val.toString();
  }
  if (typeof val !== "number" || !Number.isInteger(val) || val < 0) {
    throw invalid(`${name} must be a non-negative integer, bigint, or null`, RangeError);
  }
  // A number at or past 2^64 is no count a limit holds, and would reach the engine as its top.
  if (val >= 2 ** 64) {
    throw invalid(`${name} must be at most 18446744073709551615; got ${val}`, RangeError);
  }
  return val;
}

// One past the most milliseconds a duration holds, 2^64 seconds.
const MILLIS_END = 2 ** 64 * 1000;

// The shortest time the engine holds, one nanosecond, in milliseconds.
const MILLIS_LEAST = 1e-6;

// A time in milliseconds that is a finite number, above 0 or, with `zero`, not below it, and no
// more than a duration holds, so no value can end the process as the engine converts it. `wrong`
// is the message for a value of the wrong type or sign. A time that must be above 0 is refused
// below one nanosecond too, since the engine would round it to no time at all and refuse it in
// its own words.
function checkMillis(val, name, wrong, zero = false) {
  if (typeof val !== "number") throw invalid(wrong);
  if (!Number.isFinite(val) || val < 0 || (val === 0 && !zero)) throw invalid(wrong, RangeError);
  if (val >= MILLIS_END) throw invalid(`${name} is too large: ${val} milliseconds`, RangeError);
  if (!zero && val < MILLIS_LEAST) throw invalid(`${name} is shorter than a nanosecond`, RangeError);
  return val;
}

// A limit in milliseconds an option may leave out (`undefined`), lift (`null`), or give.
function millisOpt(val, name) {
  if (val === undefined || val === null) return val;
  return checkMillis(val, name, `${name} must be finite and positive, or null for no limit`);
}

// The caller's object as its own enumerable keys alone, on an object with no prototype, so no
// key an object inherits is ever read: not one its prototype gives it, and not one a change to
// `Object.prototype` adds to every object. Each value is read once.
//
// Only a plain object is read: one whose prototype is `Object.prototype`, of this realm or
// another, or none. A class's instance or an `Object.create(base)` keeps options on its
// prototype that a copy of its own keys would lose without a word, so it is refused, and so is a
// Buffer or a typed array, before a single key is listed: listing the keys of 100 MB of bytes
// runs the process out of memory.
function own(value, what = "options") {
  checkPlain(value, what);
  const out = Object.create(null);
  // A proxy's trap or a getter that throws is refused with a code, as the object it reads.
  let reading = "its keys";
  try {
    for (const key of Object.keys(value)) {
      reading = key;
      out[key] = value[key];
    }
  } catch (err) {
    throw Object.assign(invalid(`${what} cannot be read at ${reading}: ${describeError(err)}`), { cause: err });
  }
  return out;
}

// Whether `proto` is `Object.prototype` of this realm or of another, such as a `vm` context's
// or a worker's: an object with no prototype of its own that owns `hasOwnProperty` and
// `isPrototypeOf`, and whose `constructor` is a function named `Object` that names it back. A
// class's prototype has a prototype, and so does an `Object.create(base)`'s, so neither passes.
function isObjectPrototype(proto) {
  if (proto === Object.prototype) return true;
  if (proto === null || typeof proto !== "object" || Object.getPrototypeOf(proto) !== null) return false;
  const ctor = Object.getOwnPropertyDescriptor(proto, "constructor")?.value;
  return (
    Object.hasOwn(proto, "hasOwnProperty") &&
    Object.hasOwn(proto, "isPrototypeOf") &&
    typeof ctor === "function" &&
    ctor.name === "Object" &&
    Object.getOwnPropertyDescriptor(ctor, "prototype")?.value === proto
  );
}

// Whether `value` is an array of this realm or another: an array whose prototype is
// `Array.prototype` of some realm, itself an array whose prototype is that realm's
// `Object.prototype`. A subclass's prototype is no array, so its instance does not pass.
function isPlainArray(value) {
  if (!Array.isArray(value)) return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Array.prototype || (Array.isArray(proto) && isObjectPrototype(Object.getPrototypeOf(proto)));
}

// Refuse `value` unless it is a plain object, reading no key of it. A proxy that cannot say its
// prototype is refused too.
function checkPlain(value, what) {
  let plain = false;
  let bytes = false;
  try {
    if (value !== null && typeof value === "object" && !Array.isArray(value)) {
      bytes = ArrayBuffer.isView(value);
      const proto = Object.getPrototypeOf(value);
      plain = !bytes && (proto === null || isObjectPrototype(proto));
    }
  } catch {
    plain = false;
  }
  if (bytes) throw invalid(`${what} must be a plain object, not bytes`);
  if (!plain) throw invalid(`${what} must be a plain object`);
}

// The deepest a value the library writes as JSON may nest: an object or an array this many
// inside another. A deeper one is refused by name, and so is one that holds itself, which is
// endlessly deep, so neither ends in a stack overflow with no code.
const MAX_DEPTH = 100;

// `value` as the JSON text the addon reads, written by the library's own walk. `JSON.stringify`
// calls a `toJSON` it finds on any object or array, from any prototype, so a function put on
// `Object.prototype` or `Array.prototype` could rewrite what the addon reads, a grant among it.
// The walk reads each object's own keys and each array's own items, and writes each string and
// number through `JSON.stringify` of the primitive, which reads no `toJSON`. It refuses what
// JSON would write as something else: an object that is not plain, a number that is not finite,
// a function, a symbol, or a BigInt. Text that is not well-formed is refused too, or, with
// `mend`, has each lone surrogate made U+FFFD.
function jsonText(value, where, mend = false, depth = 0) {
  switch (typeof value) {
    case "undefined":
      return "null";
    case "boolean":
      return value ? "true" : "false";
    case "number":
      if (!Number.isFinite(value)) throw invalid(`${where} must be a finite number`);
      return JSON.stringify(value);
    case "string": {
      const text = wellFormedText(value, where, mend);
      return joining(() => JSON.stringify(text));
    }
    case "object": {
      if (value === null) return "null";
      if (depth >= MAX_DEPTH) {
        throw invalid(`${where} is nested more than ${MAX_DEPTH} deep, or holds itself`, RangeError);
      }
      if (Array.isArray(value)) {
        checkArray(value, where);
        const items = [];
        for (let i = 0; i < value.length; i++) {
          const item = Object.hasOwn(value, i) ? value[i] : undefined;
          const at = joining(() => `${where}[${i}]`);
          items.push(jsonText(item, at, mend, depth + 1));
        }
        return joining(() => `[${items.join(",")}]`);
      }
      checkPlain(value, where);
      const fields = [];
      for (const key of Object.keys(value)) {
        const item = value[key];
        if (item === undefined) continue;
        if (!mend && !key.isWellFormed()) {
          throw invalid(`${where} has a key with a lone surrogate, which is not text`);
        }
        const at = joining(() => `${where}.${key}`);
        const text = jsonText(item, at, mend, depth + 1);
        fields.push(joining(() => `${JSON.stringify(mend ? key.toWellFormed() : key)}:${text}`));
      }
      return joining(() => `{${fields.join(",")}}`);
    }
    default:
      throw invalid(`${where} cannot be sent`);
  }
}

// Text the addon can read: refused when it holds a lone surrogate, or with `mend`, each one made
// U+FFFD, as a string reaches the addon in any other way.
function wellFormedText(text, where, mend) {
  if (text.isWellFormed()) return text;
  if (mend) return text.toWellFormed();
  throw invalid(`${where} holds a lone surrogate, which is not text`);
}

// Refuse a value that is not an array of the kind JSON writes as one.
function checkArray(value, where) {
  if (!isPlainArray(value)) throw invalid(`${where} must be an array`);
}

// The runtime's own refusals of a string past the longest, met while the library joined text.
// A RangeError the caller's code throws, from a getter read on the way, is never among them, so
// it comes back as the caller threw it.
const OVERLONG = new WeakSet();

// What `join` returns. It joins text the library already holds and reads no value of the
// caller's, so a RangeError from it is the runtime's refusal of a string too long.
function joining(join) {
  try {
    return join();
  } catch (err) {
    if (err instanceof RangeError) OVERLONG.add(err);
    throw err;
  }
}

// What `build` returns, or, when the text it joins is longer than one JavaScript string may
// hold, a refusal with a code that says which text was too long. The runtime's own error for it
// has no code, and is kept as the cause. Any other error, the caller's own among them, passes.
function withinOneString(build, what) {
  try {
    return build();
  } catch (err) {
    if (!OVERLONG.has(err)) throw err;
    throw Object.assign(invalid(`${what} is too long for one JavaScript string`, RangeError), { cause: err });
  }
}

// Refuse what JSON text would write as something else, as `jsonText` does.
function sendable(value, where) {
  jsonText(value, where);
}

// An options object: `undefined` or `null` for none, or a plain object, as its own keys alone.
function ownOptions(value, what = "options") {
  if (value === undefined || value === null) return Object.create(null);
  return own(value, what);
}

// Each key of an object the caller gave that is not one of `known` is refused by name, so a
// misspelt option never passes as one left out.
function refuseUnknown(o, known, prefix = "") {
  for (const key of Object.keys(o)) {
    if (!known.has(key)) throw invalid(`${prefix}unknown option '${key}'`);
  }
}

// A switch: true or false, or `undefined` or `null` for its default. Any other value is refused,
// never read as true or false by how it looks.
function checkSwitch(value, name, fallback = false) {
  if (value === undefined || value === null) return fallback;
  if (typeof value !== "boolean") throw invalid(`${name} must be true or false`);
  return value;
}

// The value of `key` that `value` holds as its own, or undefined.
function ownValue(value, key) {
  return value !== null && typeof value === "object" && Object.hasOwn(value, key) ? value[key] : undefined;
}

// Whether an addon was built with the test switches: its exports hold the mark `true` as their
// own, so a mark a change to `Object.prototype` lends every object is never read as one.
function hasTestSwitches(native) {
  return ownValue(native, "TEST_SWITCHES") === true;
}

function assertNoBigInt(value, fieldPath) {
  if (typeof value === "bigint") {
    throw invalid(`${fieldPath} must not be a BigInt`);
  }
  if (value === null || value === undefined || typeof value !== "object") return;
  if (Buffer.isBuffer(value) || ArrayBuffer.isView(value)) return;
  if (Array.isArray(value)) {
    for (let i = 0; i < value.length; i++) {
      assertNoBigInt(value[i], `${fieldPath}[${i}]`);
    }
    return;
  }
  for (const [k, v] of Object.entries(value)) {
    assertNoBigInt(v, `${fieldPath}.${k}`);
  }
}

// The errors a mount's code may give a file call, the same ones Python's `Errno` names: the name a
// Node error carries in `code`, and the library's name for it.
const ERRNO_NAMES = {
  EACCES: "Acces",
  EBADF: "Badf",
  EBUSY: "Busy",
  ECANCELED: "Canceled",
  EDQUOT: "Dquot",
  EEXIST: "Exist",
  EFBIG: "Fbig",
  EINVAL: "Inval",
  EIO: "Io",
  EISDIR: "IsDir",
  ELOOP: "Loop",
  ENAMETOOLONG: "NameTooLong",
  ENOENT: "NoEnt",
  ENOSPC: "NoSpc",
  ENOSYS: "NoSys",
  ENOTDIR: "NotDir",
  ENOTEMPTY: "NotEmpty",
  ENOTSUP: "NotSup",
  EPERM: "Perm",
  EROFS: "Rofs",
  ESTALE: "Stale",
  ETIMEDOUT: "TimedOut",
  EXDEV: "Xdev",
};

// The key under which each errno holds its name. It is the same symbol in every copy of the
// library a process loads, so an errno one copy made is an errno to every other copy, while a
// structured clone or a JSON copy, which drop it, is not one.
const ERRNO_BRAND = Symbol.for("wasiverse.errno");

// Each errno a mount's code may give a file call. Each is one frozen value, so no text a provider
// returns, such as a file's, is ever taken for an errno. Its string form is its name, so a thrown
// error may carry it as its `code`, as Node's own file errors carry the name:
// `throw Object.assign(new Error(m), { code: Errno.ENOENT })`. Only the library makes one.
const MAKING = Symbol("making an Errno");
class Errno {
  constructor(making, name) {
    if (making !== MAKING) throw invalid("an Errno is one of the library's, such as Errno.ENOENT");
    this.name = name;
    Object.defineProperty(this, ERRNO_BRAND, { value: name });
    Object.freeze(this);
  }

  toString() {
    return this.name;
  }

  toJSON() {
    return this.name;
  }
}
for (const name of Object.keys(ERRNO_NAMES)) {
  Object.defineProperty(Errno, name, { value: new Errno(MAKING, name), enumerable: true });
}
Object.freeze(Errno.prototype);
Object.freeze(Errno);

// The name of the errno a value a provider returned is, or undefined when it is none. The value
// is an errno when it holds the brand as its own, with a name the library knows, whichever copy
// of the library made it. Reading the brand never throws, and never reads a prototype.
function errnoName(value) {
  if (value === null || typeof value !== "object") return undefined;
  let name;
  try {
    name = Object.getOwnPropertyDescriptor(value, ERRNO_BRAND)?.value;
  } catch {
    return undefined;
  }
  return typeof name === "string" && Object.hasOwn(ERRNO_NAMES, name) ? name : undefined;
}

// Whether a value a provider returned is an errno.
function isErrno(value) {
  return errnoName(value) !== undefined;
}

// The library's name for the errno an error names in `code`, or undefined when it names none
// of them. An error that names one is an answer the program gets, and any other is a fault.
function namedErrno(err) {
  const raw = codeOf(err);
  return ERRNO_NAMES[raw === "EOPNOTSUPP" ? "ENOTSUP" : raw];
}

// The code a thrown value names, upper-cased, or "" when it names none. A value whose code
// cannot be read, a proxy or a getter that throws, names none, so it is a fault.
function codeOf(err) {
  try {
    return err && typeof err === "object" ? String(err.code || "").toUpperCase() : "";
  } catch {
    return "";
  }
}

// What a fault's reason says of the error, as Python says it of an exception: the error's type
// and the first line of its message, or the type alone. Reading the error never throws.
function describeError(err) {
  let name;
  let text;
  try {
    if (err === null || (typeof err !== "object" && typeof err !== "function")) {
      name = err === null ? "null" : typeof err;
      text = err === null || err === undefined ? "" : String(err);
    } else {
      const ctor = Object.getPrototypeOf(err)?.constructor?.name;
      name = typeof ctor === "string" && ctor ? ctor : "Object";
      const message = err.message;
      text = message === undefined ? "" : String(message);
    }
  } catch {
    return name || "Error";
  }
  const line = text.trim().split(/\r?\n/)[0];
  return line ? `${name}: ${line}` : name;
}

// Marks an error the library made for a provider's fault, whose message is the reason already.
const FAULT = Symbol("wasiverse.fault");

// The answer the engine gets for an error from a mount's code: the errno it names, or a fault.
function fsError(err) {
  // Reading what was thrown never throws: a value that cannot be read is a fault.
  try {
    if (err && typeof err === "object" && err[FAULT] === true) {
      return { errno: "Io", message: String(err.message), is_fault: true };
    }
  } catch {
    return { errno: "Io", message: describeError(err), is_fault: true };
  }
  const errno = namedErrno(err);
  if (errno) return { errno, message: errorMessageOf(err), is_fault: false };
  return { errno: "Io", message: describeError(err), is_fault: true };
}

function mapJsErrno(err) {
  const raw = codeOf(err);
  const code = raw === "EOPNOTSUPP" ? "ENOTSUP" : raw;
  return ERRNO_NAMES[code] || "Io";
}

// The errors the library makes itself, so an error a provider's value raised is told from them.
const MADE = new WeakSet();

function fsErr(message, code) {
  const err = Object.assign(new Error(message), { code });
  MADE.add(err);
  return err;
}

// Whether the library made this error. Asking never reads the value, so it never throws.
function madeHere(err) {
  return (err !== null && typeof err === "object") || typeof err === "function" ? MADE.has(err) : false;
}

const ERRNO_CODES = Object.fromEntries(Object.entries(ERRNO_NAMES).map(([code, name]) => [name, code]));

// The name an error code from the engine has in `Errno`, such as `EPERM` for the engine's `Perm`,
// so a record and a thrown error spell an errno alike.
function errnoCode(name) {
  return ERRNO_CODES[name] || `E${String(name).toUpperCase()}`;
}

module.exports = {
  ERROR_CODES,
  Errno,
  isErrno,
  errnoName,
  invalid,
  normalizeError,
  errorMessageOf,
  describeError,
  namedErrno,
  fsError,
  FAULT,
  toBuffer,
  copyOfView,
  copyOfRange,
  viewRange,
  isWhole,
  wholeBuffer,
  fromBase64,
  normalizeU64Opt,
  checkMillis,
  millisOpt,
  own,
  ownOptions,
  checkPlain,
  sendable,
  isObjectPrototype,
  jsonText,
  withinOneString,
  joining,
  MAX_DEPTH,
  ownValue,
  hasTestSwitches,
  refuseUnknown,
  checkSwitch,
  assertNoBigInt,
  mapJsErrno,
  errnoCode,
  fsErr,
  madeHere,
  codeOf,
};
