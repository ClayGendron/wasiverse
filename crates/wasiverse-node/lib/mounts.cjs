"use strict";

const { constants: bufferConstants } = require("node:buffer");
const crypto = require("node:crypto");
const { isPromise } = require("node:util").types;
const {
  invalid,
  checkPlain,
  toBuffer,
  copyOfRange,
  viewRange,
  isWhole,
  wholeBuffer,
  mapJsErrno,
  fsErr,
  describeError,
  errorMessageOf,
  madeHere,
  codeOf,
  FAULT,
  errnoName,
  isErrno,
  Errno,
  ownOptions,
  own,
  ownValue,
  refuseUnknown,
  checkSwitch,
} = require("./errors.cjs");

// The function that loads the addon, which the package's entry hands over, so that a name's
// limits are read from the engine itself.
let loadNative = () => {
  throw new Error("the addon's loader was not handed over");
};

function useNative(load) {
  loadNative = load;
}

// What each memory source holds, kept apart from the object the caller sees, so that no change
// to the object, or to the bytes it hands out, reaches a mount.
const heldBy = new WeakMap();

// What `source` holds, or a refusal when it was not made by its constructor, such as an object
// made from the class's prototype, which holds nothing.
function heldOf(source) {
  const held = heldBy.get(source);
  if (held === undefined) throw invalid("a MemorySource must be made by new MemorySource(files, dirs)");
  return held;
}

// A name as a memory source's refusals give it, the same in each library.
const quoted = (name) => JSON.stringify(name);

// A memory source's name for `key`, without its one leading `/`, or a folder's one trailing
// `/`; refused when the mount could not serve a file or folder by it. A program cannot reach a
// name with a NUL or a backslash, or with a part longer than the engine opens, and a colon is
// refused as a served mount refuses it.
function memoryName(key, folder) {
  let name = key.startsWith("/") ? key.slice(1) : key;
  if (folder && name.endsWith("/")) name = name.slice(0, -1);
  let reason = null;
  const parts = name.split("/");
  if (!name.isWellFormed()) reason = "holds a lone surrogate, which is not text";
  else if (!name) reason = "is empty";
  else if (!folder && name.endsWith("/")) reason = "ends in a slash, which names a folder";
  else if (/[\0\\:]/.test(name)) reason = "holds a NUL, a backslash, or a colon";
  else if (parts.includes("")) reason = "has an empty part";
  else if (parts.includes(".") || parts.includes("..")) reason = 'has a "." or ".." part';
  else {
    const most = loadNative().MAX_NAME_BYTES;
    const long = parts.map((part) => Buffer.byteLength(part, "utf8")).find((n) => n > most);
    if (long !== undefined) reason = `has a part of ${long} bytes, more than the ${most} a part may hold`;
  }
  if (reason !== null) {
    throw invalid(`a MemorySource's ${folder ? "folder" : "file"} ${quoted(key)} ${reason}`);
  }
  return name;
}

// The engine's own readers of what a value is, which look at the value itself, as no property
// or prototype of it can say otherwise, and which see a value from another realm as what it is.
const TYPED_ARRAY = Object.getPrototypeOf(Uint8Array.prototype);
const getter = (proto, key) => Object.getOwnPropertyDescriptor(proto, key).get;
const typedArrayName = getter(TYPED_ARRAY, Symbol.toStringTag);
const viewBuffer = getter(TYPED_ARRAY, "buffer");
// Throws for a view with no bytes to read: one whose memory was detached, or one past the end of
// a resizable buffer that shrank, whose length and offset otherwise read as 0.
const viewAt = TYPED_ARRAY.at;
const bufferDetached = Object.getOwnPropertyDescriptor(ArrayBuffer.prototype, "detached")?.get;
const mapSize = getter(Map.prototype, "size");

// Whether `value` holds a Map's entries: a Map of any realm, or of a subclass. A Proxy over a Map,
// or an object made from Map's prototype, holds none.
function isMap(value) {
  try {
    mapSize.call(value);
    return true;
  } catch {
    return false;
  }
}

// Whether `value` is a String object, which iterates by character as a string does.
function isStringObject(value) {
  if (value === null || typeof value !== "object") return false;
  try {
    String.prototype.valueOf.call(value);
    return true;
  } catch {
    return false;
  }
}

// What a refused value is, as its refusal names it. A value that names itself `kind` but is not
// one, such as a Proxy over one, is called so, never by the kind it fails to be.
function refusedKind(value, kind) {
  const named = value !== null && typeof value === "object" ? kindOfObject(value) : kindOf(value);
  const claims = named === kind || (kind === "Uint8Array" && named === "Buffer");
  return claims ? `an object that only claims to be a ${kind}` : named;
}

// Whether `buffer` was detached. Only an ArrayBuffer can shrink; any other buffer whose bytes
// cannot be read was detached.
function wasDetached(buffer) {
  try {
    return bufferDetached ? bufferDetached.call(buffer) : true;
  } catch {
    return true;
  }
}

// Where the bytes of `data`, a Uint8Array of any realm, a Buffer among them, lie, read once, so
// that a buffer that grows after cannot change what was counted. Any other value, a Proxy over a
// Uint8Array among them, is refused by what it is. A view with no bytes to read is refused, never
// read as empty: one whose memory was detached, or one past the end of a resizable buffer that
// shrank. `what` names `data` in a refusal.
function viewedRange(data, what) {
  if (typedArrayName.call(data) !== "Uint8Array") {
    throw invalid(`${what} must be a Buffer, a Uint8Array, or a string, not ${refusedKind(data, "Uint8Array")}`);
  }
  try {
    viewAt.call(data, 0);
  } catch {
    const why = wasDetached(viewBuffer.call(data)) ? "whose memory was detached" : "whose memory shrank below it";
    throw invalid(`${what} is a Uint8Array ${why}, which has no bytes to read`);
  }
  return viewRange(data);
}

// The bytes of a range `viewedRange` read, copied exactly as long as it was counted. Memory that
// was detached, or that shrank below the range, since it was read is refused, never read as fewer
// bytes.
function rangeBytes(range, what) {
  try {
    return copyOfRange(range);
  } catch (err) {
    if (!(err instanceof TypeError || err instanceof RangeError)) throw err;
    const why = wasDetached(range.buffer) ? "was detached" : "shrank below it";
    throw invalid(`${what} is a Uint8Array whose memory ${why} after it was read, which leaves no bytes to send`);
  }
}

// The bytes of `data`, read as `viewedRange` reads them, copied now.
function viewedBytes(data, what) {
  return rangeBytes(viewedRange(data, what), what);
}

// A file's bytes, copied: text as UTF-8, or a Uint8Array of any realm, a Buffer among them, read
// as `viewedBytes` reads one.
function fileBytes(key, data) {
  if (typeof data === "string") {
    // UTF-8 cannot hold a lone surrogate, which Buffer would change to U+FFFD with no word.
    if (!data.isWellFormed()) {
      throw invalid(`a MemorySource's file ${quoted(key)} is text with a lone surrogate, which UTF-8 cannot hold`);
    }
    return Buffer.from(data, "utf8");
  }
  return viewedBytes(data, `a MemorySource's file ${quoted(key)}`);
}

// What a value is, as a refusal names it.
function kindOf(value) {
  if (value === null) return "null";
  if (typeof value !== "object") return typeof value;
  return (value.constructor && value.constructor.name) || "object";
}

// A memory source's files as [key, data] pairs: a plain object's own string keys, each a file
// whether or not it is enumerable, or a `Map`'s true entries, whatever its realm or subclass. An
// inherited key is no file. Anything else is refused by name, never read as no files, and bytes
// before any key of them is listed: listing the keys of 100 MB of bytes runs the process out of
// memory.
function entriesOf(files) {
  const refused = (kind) =>
    invalid(`a MemorySource's files must be a plain object or a Map of paths to bytes or text, not ${kind}`);
  if (ArrayBuffer.isView(files)) throw refused("bytes");
  // An object whose prototype cannot be read, such as a Proxy that throws, is no plain object.
  try {
    if (files !== null && typeof files === "object") Object.getPrototypeOf(files);
  } catch {
    throw refused("object");
  }
  if (isMap(files)) {
    const entries = [...Map.prototype.entries.call(files)];
    for (const [key] of entries) {
      if (typeof key !== "string") throw invalid(`a MemorySource's path must be a string, not ${kindOf(key)}`);
    }
    return entries;
  }
  try {
    checkPlain(files, "a MemorySource's files");
  } catch {
    throw refused(refusedKind(files, "Map"));
  }
  const symbols = Object.getOwnPropertySymbols(files);
  if (symbols.length > 0) throw invalid("a MemorySource's path must be a string, not symbol");
  return Object.getOwnPropertyNames(files).map((key) => [key, files[key]]);
}

// What an object is, as a refusal names it, even when asking throws.
function kindOfObject(value) {
  try {
    return kindOf(value);
  } catch {
    return "object";
  }
}

// A memory source's folders: any iterable of paths but a string, a String object, or bytes, which
// iterate as characters or numbers.
function foldersOf(dirs) {
  if (dirs === undefined) return [];
  const iterable =
    dirs !== null && typeof dirs === "object" && typeof dirs[Symbol.iterator] === "function";
  if (!iterable || ArrayBuffer.isView(dirs) || isStringObject(dirs)) {
    const kind = ArrayBuffer.isView(dirs) ? "bytes" : isStringObject(dirs) ? "string" : kindOf(dirs);
    throw invalid(`a MemorySource's dirs must be paths, not ${kind}`);
  }
  return [...dirs];
}

// Files held in memory, by path, with empty folders. A caller makes one to mount files from
// memory, so that no object of its own is taken for one by the shape it happens to have. A
// name the mount would lose is refused here, and the bytes are copied once.
class MemorySource {
  constructor(files, dirs) {
    const entries = entriesOf(files);
    const given = foldersOf(dirs);
    const kept = new Map();
    const keys = new Map();
    for (const [key, data] of entries) {
      const bytes = fileBytes(key, data);
      const name = memoryName(key, false);
      if (keys.has(name)) {
        throw invalid(
          `a MemorySource's file ${quoted(key)} names the same file as ${quoted(keys.get(name))}`
        );
      }
      keys.set(name, key);
      kept.set(name, bytes);
    }
    const folders = new Map();
    for (const d of given) {
      if (typeof d !== "string") {
        throw invalid(`a MemorySource's folder must be a string, not ${kindOf(d)}`);
      }
      const name = memoryName(d, true);
      if (!folders.has(name)) folders.set(name, d);
    }
    // A folder named twice loses nothing, but a file that is also a folder loses its bytes.
    const madeFolders = new Map();
    for (const [name, key] of [...keys, ...folders]) {
      const parts = name.split("/");
      for (let n = 1; n < parts.length; n += 1) {
        const folder = parts.slice(0, n).join("/");
        if (!madeFolders.has(folder)) madeFolders.set(folder, key);
      }
    }
    for (const [name, key] of keys) {
      const by = folders.has(name) ? folders.get(name) : madeFolders.get(name);
      if (by !== undefined) {
        throw invalid(`a MemorySource's file ${quoted(key)} is also a folder, by ${quoted(by)}`);
      }
    }
    // What the files and folders take of a run's text, counted once here, so that a run checks
    // what it would send by lengths alone: each file as ["name","base64"] and each folder as
    // "name", in a list with commas between. `fileNames` is the files' part of `names`.
    const listed = (count) => Math.max(0, count - 1);
    let fileNames = listed(kept.size);
    let bytes = 0;
    for (const [name, data] of kept) {
      fileNames += JSON.stringify(name).length + '[,""]'.length;
      bytes += base64Chars(data.length);
    }
    let names = fileNames + listed(folders.size);
    for (const name of folders.keys()) names += JSON.stringify(name).length;
    const sent = Object.freeze({ files: bytes, names, fileNames });
    heldBy.set(this, { files: kept, dirs: Object.freeze([...folders.keys()]), sent });
    Object.freeze(this);
  }

  // Each file's name within the mount, with no leading `/`, and a copy of its bytes in memory
  // of its own, as a small copy from Node's shared pool would show other code's bytes.
  get files() {
    const { files } = heldOf(this);
    return Object.freeze(
      Object.fromEntries([...files].map(([name, bytes]) => [name, wholeBuffer(Buffer.from(bytes))]))
    );
  }

  // The empty folders, by name within the mount, with no leading or trailing `/`.
  get dirs() {
    return heldOf(this).dirs;
  }
}

// The handlers a writable mount served by path needs beyond `stat`, `list`, and `read`.
const CHANGING_METHODS = ["write", "mkdir", "remove", "rmdir", "rename"];

// The options a `Mount` takes.
const MOUNT_KEYS = new Set(["writable"]);

// A folder the program sees at `sandboxPath`, served by `source`: a `MemorySource`, handlers
// by path (`stat`, `list`, `read`, and for a writable mount `write`, `mkdir`, `remove`,
// `rmdir`, `rename`), or one handler by open handle (`handle`), which answers each file request
// as the engine writes it.
class Mount {
  constructor(source, sandboxPath, options) {
    if (!source || typeof source !== "object") {
      throw invalid(
        "a Mount's source must be an object: a MemorySource, path handlers, or { handle }"
      );
    }
    if (typeof sandboxPath !== "string") {
      throw invalid("a Mount's sandboxPath must be a string");
    }
    // The options are read as their own keys alone, as every options object of the library is,
    // so a key the caller misspelt, or one a change to `Object.prototype` lends, is never read.
    const o = ownOptions(options, "a Mount's options");
    refuseUnknown(o, MOUNT_KEYS, "a Mount's ");
    this.source = source;
    this.sandboxPath = sandboxPath;
    this.writable = checkSwitch(o.writable, "a Mount's writable");
    if (source instanceof MemorySource) {
      heldOf(source);
      this.kind = "memory";
    } else if (typeof source.handle === "function") {
      this.kind = "handles";
    } else if (["stat", "list", "read"].every((m) => typeof source[m] === "function")) {
      this.kind = "paths";
      // A writable mount served by path needs every method that changes a file, so one left out
      // is refused before any run, as in Python, not met as EPERM by the program.
      const missing = CHANGING_METHODS.filter((m) => typeof source[m] !== "function");
      if (this.writable && missing.length > 0) {
        throw invalid(`writable mount '${sandboxPath}' needs the handlers ${missing.join(", ")}`);
      }
    } else {
      throw invalid(
        `mount '${sandboxPath}' needs a MemorySource, the handlers stat, list and read, or a handle function`
      );
    }
    Object.freeze(this);
  }
}

// A mount served by open handle: the caller's function answers each request.
class HandleAdapter {
  constructor(handle) {
    this.handle = handle;
  }

  // A blocking run cannot wait for a promise, so one is that call's fault, as a path provider's
  // is, and its rejection is caught here, so it never fires as an unhandled one. Any other
  // thenable is a fault too, and its `then` is never called. A returned
  // `Errno`, from any copy of the library, is that error, as from a path provider's function.
  dispatchSync(req) {
    const { request, answer } = requestFor(req, Object.prototype);
    if (answer) return answer;
    let reply;
    try {
      reply = this.handle(request);
    } catch (err) {
      throw thrownBy(err);
    }
    let then;
    try {
      then = thenOf(reply);
    } catch (err) {
      throw readingFault(err, "handle: ");
    }
    if (then) {
      catchIfPromise(reply, then);
      throw providerFault("handle: returned a promise, and a blocking run cannot wait for one: use runAsync");
    }
    return handleReply(req, answered("handle", reply));
  }

  async dispatchAsync(req) {
    const { request, answer } = requestFor(req, Object.prototype);
    if (answer) return answer;
    let reply;
    try {
      reply = await settled(this.handle(request));
    } catch (err) {
      throw thrownBy(err);
    }
    return handleReply(req, answered("handle", reply));
  }

  // The caller's function keeps what it holds itself.
  end() {}
}

const U64_MAX = 2n ** 64n - 1n;

// The requests whose reply carries no value.
const UNIT_REPLIES = new Set([
  "SetSize",
  "SetFlags",
  "Sync",
  "Close",
  "Mkdir",
  "Remove",
  "Rmdir",
  "Rename",
  "SetTimes",
  "Symlink",
  "Link",
]);

// The variant each request whose answer carries a value takes, and the answer as a fault names
// it. A write's is checked with its count.
const VALUE_REPLIES = {
  __proto__: null,
  Open: ["Opened", "{ Opened: { handle, stat } }"],
  ReadAt: ["Bytes", "{ Bytes: bytes }"],
  StatHandle: ["Stat", "{ Stat: stat }"],
  StatPath: ["Stat", "{ Stat: stat }"],
  ReaddirPage: ["DirPage", "{ DirPage: { entries, next_cursor } }"],
  Readlink: ["LinkTarget", "{ LinkTarget: text }"],
};

// A provider's reply to `req` as the addon reads it. A request whose reply carries no value is
// answered by a function that returns nothing, as most JavaScript does, and `undefined` or
// `null` is then the answer "Unit", which it may still give by name. Any other value is a fault,
// as from a path provider's function that changes files, and so is a write's count that is not
// a whole number from 0 to the bytes it was given. Each such change has been made before its
// answer is read, so the reason says it may stand.
function handleReply(req, reply) {
  const kind = req !== null && typeof req === "object" ? Object.keys(req)[0] : undefined;
  if (UNIT_REPLIES.has(kind)) {
    if (reply === undefined || reply === null || reply === "Unit") return "Unit";
    throw providerFault(
      `handle: returned ${describedReply(reply)} for ${kind}. ${CHANGE_MAY_STAND} ${RETURN_NOTHING}`
    );
  }
  if ((reply === undefined || reply === null) && Object.hasOwn(VALUE_REPLIES, kind)) {
    throw providerFault(
      `handle: returned nothing for ${kind}, which is answered with ${VALUE_REPLIES[kind][1]} or an Errno`
    );
  }
  if (kind === "Write") checkWritten(reply, req.Write.data.length);
  if (kind === "ReadAt" || kind === "Readlink") return carried(kind, reply);
  const wire = toWire(reply);
  if (Object.hasOwn(VALUE_REPLIES, kind)) checkVariant(kind, reply, wireKeys(wire));
  if (kind === "StatPath" || kind === "StatHandle") checkHandleStat(wire, "Stat");
  if (kind === "Open") checkHandleStat(wire, "Opened");
  if (kind === "ReaddirPage") checkDirPage(reply, wire);
  return wire;
}

// The keys of a reply's copy, `wire`, of plain values alone, so reading it never throws.
function wireKeys(wire) {
  return wire !== null && typeof wire === "object" && !Array.isArray(wire) ? Object.keys(wire) : [];
}

// The answer to a read or to a link, as the addon reads it, made here from the one value it
// carries, read once: a read's bytes as an array of byte values, and a link's target as text.
// A key whose value is undefined is left out, as a copy of any other answer leaves it.
function carried(kind, reply) {
  let entries = [];
  try {
    if (reply !== null && typeof reply === "object" && !Array.isArray(reply)) {
      entries = Object.entries(reply).filter(([, value]) => value !== undefined);
    }
  } catch (err) {
    throw readingFault(err, "bad answer: it cannot be read: ");
  }
  checkVariant(kind, reply, entries.map(([key]) => key));
  const value = entries[0][1];
  if (kind === "Readlink") return { LinkTarget: checkedText(value, "Readlink's LinkTarget") };
  return { Bytes: byteValues(value) };
}

const BYTES_TAKEN = "a Buffer, a Uint8Array, or an array of byte values";

// A read's bytes as the array of byte values the addon reads: a Buffer or a Uint8Array of any
// realm, read as `viewedBytes` reads a memory file's, since a Buffer is what `fs.readSync` fills,
// or an array of whole numbers from 0 to 255. Anything else is a fault that names what came, a
// Proxy over a Uint8Array among them, never the bridge's own words for a map.
function byteValues(bytes) {
  const refused = (what) => providerFault(`handle: ReadAt's Bytes is ${BYTES_TAKEN}, not ${what}`);
  if (typedArrayName.call(bytes) === "Uint8Array") {
    let view;
    try {
      view = viewedBytes(bytes, "ReadAt's Bytes");
    } catch (err) {
      throw providerFault(`handle: ${err.message}`);
    }
    const out = new Array(view.length);
    for (let i = 0; i < view.length; i++) out[i] = view[i];
    return out;
  }
  if (!Array.isArray(bytes)) {
    if (bytes === null || typeof bytes !== "object") throw refused(describedReply(bytes));
    const named = refusedKind(bytes, "Uint8Array");
    throw refused(named.startsWith("an ") ? named : `an object of type ${shortened(String(named))}`);
  }
  // A hole is no byte, and never one a change to `Array.prototype` lends.
  try {
    const length = bytes.length;
    const out = new Array(length);
    for (let i = 0; i < length; i++) {
      if (!Object.hasOwn(bytes, i)) throw refused(`an array with a hole at item ${i}`);
      const byte = bytes[i];
      if (!Number.isInteger(byte) || byte < 0 || byte > 255) {
        throw refused(`an array whose item ${i} is ${describedReply(byte)}`);
      }
      out[i] = byte;
    }
    return out;
  } catch (err) {
    throw readingFault(err, "bad answer: it cannot be read: ");
  }
}

// `text`, a link's target or a name a provider gave, which `what` names, when it is text that
// UTF-8 holds. A lone surrogate would cross as U+FFFD, another name, so it is a fault.
function checkedText(text, what) {
  if (typeof text !== "string") throw providerFault(`handle: ${what} is text, not ${describedReply(text)}`);
  if (!text.isWellFormed()) {
    throw providerFault(`handle: ${what} is text with a lone surrogate, which UTF-8 cannot hold`);
  }
  return text;
}

// Refuse a listing that holds a key a `DirPage` or its entry does not take, such as a path
// listing's `kind`, which would be dropped while `file_type` says another kind, or whose entry's
// name is not text UTF-8 holds. `wire` is the reply's copy, which holds a Buffer as an object of
// its bytes, so a name that is not text is named by what the provider gave. A reply of another
// shape is the addon's to refuse.
function checkDirPage(reply, wire) {
  const page = ownValue(wire, "DirPage");
  if (!isWireObject(page)) return;
  refuseOtherHandleKeys(page, DIR_PAGE_KEYS, "a DirPage");
  const entries = ownValue(page, "entries");
  if (!Array.isArray(entries)) return;
  entries.forEach((entry, i) => {
    if (!isWireObject(entry)) {
      throw providerFault(`handle: a DirPage entry is { name, ino, file_type }, not ${describedReply(entry)}`);
    }
    refuseOtherHandleKeys(entry, DIR_ENTRY_KEYS, "a DirPage entry");
    const name = ownValue(entry, "name");
    if (typeof name === "string") {
      checkedText(name, "a DirPage entry's name");
      return;
    }
    let given = name;
    try {
      given = reply.DirPage.entries[i].name;
    } catch {
      // The copy's value names it then.
    }
    const what = describedReply(typeof given === "string" ? name : given);
    throw providerFault(`handle: a DirPage entry's name is text, not ${what}`);
  });
}

// Refuse a reply to `kind`, a request whose answer carries a value, unless its one key is the
// variant that request takes. Another variant, the text "Unit", or a key beside the variant
// would reach the program as EIO with no word in the record, so each is a fault that names what
// came and what the request takes, as Python's adapter faults an answer of the wrong type.
// `keys` are the reply's own keys whose values are not undefined.
function checkVariant(kind, reply, keys) {
  const [variant, takes] = VALUE_REPLIES[kind];
  if (keys.length === 1 && keys[0] === variant) return;
  throw providerFault(
    `handle: returned ${replyShape(reply, keys)} for ${kind}, which is answered with ${takes} or an Errno`
  );
}

// A reply as a fault names it: an object by its keys, such as `{ Written }`, as a variant is
// named, and any other value as `describedReply` names it. Long keys are cut, so the reason fits
// the record.
function replyShape(reply, keys) {
  if (keys.length === 0) return describedReply(reply);
  return `{ ${shortened(keys.join(", "))} }`;
}

// The keys a handle provider's stat, open, listing, and listing's entry take, the engine's own,
// as a path stat and Python's `Stat` take theirs.
const HANDLE_STAT_KEYS = new Set(["dev", "ino", "file_type", "nlink", "size", "atim_ns", "mtim_ns", "ctim_ns"]);
const OPENED_KEYS = new Set(["handle", "stat"]);
const DIR_PAGE_KEYS = new Set(["entries", "next_cursor"]);
const DIR_ENTRY_KEYS = new Set(["name", "ino", "file_type"]);

// Whether `value`, a part of a reply's copy, is an object of keys, not an array.
function isWireObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

// Refuse `value`, a part of a reply's copy that `what` names, when it holds a key not one of
// `known`, so none is dropped without a word. The reason names the key and the keys taken.
function refuseOtherHandleKeys(value, known, what) {
  const extra = Object.keys(value).find((key) => !known.has(key));
  if (extra !== undefined) {
    throw providerFault(`handle: ${what} takes ${[...known].join(", ")}, not ${shortened(extra)}`);
  }
}

// Refuse a stat in a reply of the shape `tag`, `{ Stat: stat }` or `{ Opened: { handle, stat } }`,
// that holds a key the engine's stat does not take, such as a path stat's `kind` or `mtimeNs`,
// and an `Opened` that holds a key beside its handle and stat, so none is dropped without a
// word. `wire` is the reply's copy, of plain values alone, so reading it never throws. A reply
// of another shape is the addon's to refuse.
function checkHandleStat(wire, tag) {
  const value = ownValue(wire, tag);
  if (tag === "Opened" && isWireObject(value)) refuseOtherHandleKeys(value, OPENED_KEYS, "an Opened");
  const st = tag === "Opened" ? ownValue(value, "stat") : value;
  if (isWireObject(st)) refuseOtherHandleKeys(st, HANDLE_STAT_KEYS, "a stat");
}

// Refuse a write's answer unless it is `{ Written: n }`, `n` a whole number, or a BigInt, from 0
// to `given`, the bytes the write was given. Reading the answer never throws.
function checkWritten(reply, given) {
  let shaped = false;
  let count;
  try {
    shaped = reply !== null && typeof reply === "object" && !Array.isArray(reply) && Object.hasOwn(reply, "Written");
    if (shaped) count = Object.getOwnPropertyDescriptor(reply, "Written")?.value;
  } catch {
    shaped = false;
  }
  if (!shaped) {
    throw providerFault(
      `handle: returned ${describedReply(reply)} for Write. ${CHANGE_MAY_STAND} Answer { Written: n }, ` +
        "n the bytes it wrote, or an Errno."
    );
  }
  const whole =
    (typeof count === "number" && Number.isInteger(count)) || typeof count === "bigint"
      ? count >= 0 && count <= given
      : false;
  if (!whole) {
    throw providerFault(
      `handle: Write's count was ${describedReply(count)}. ${CHANGE_MAY_STAND} Answer a whole number of bytes ` +
        `from 0 to ${given}.`
    );
  }
}

// A reply as a fault names it, even when reading it throws.
function describedReply(reply) {
  try {
    return described(reply);
  } catch {
    return "an object";
  }
}

function badAnswer(what) {
  return Object.assign(fsErr(`bad answer: ${what}`, "EIO"), { [FAULT]: true });
}

// A fault for an exception the library's own reading of a provider's value raised: a getter, a
// proxy's trap, a `toJSON`, or an iterator that throws. Whatever it is, the program gets EIO.
function readingFault(err, prefix = "") {
  if (madeHere(err)) return err;
  return Object.assign(fsErr(`${prefix}${describeError(err)}`, "EIO"), { [FAULT]: true });
}

// What a provider threw, as the library's own error: one that names an errno is that answer, and
// any other, or one whose code cannot be read, is a fault. The copy is read once, here.
function thrownBy(err, prefix = "") {
  if (madeHere(err)) return err;
  const raw = codeOf(err);
  const code = raw === "EOPNOTSUPP" ? "ENOTSUP" : raw;
  if (Object.hasOwn(Errno, code)) return fsErr(errorMessageOf(err), code);
  return Object.assign(fsErr(`${prefix}${describeError(err)}`, "EIO"), { [FAULT]: true });
}

// A reply's `then` when it is a function, or null. A `then` that cannot be read is a fault.
function thenOf(reply) {
  if (reply === null || (typeof reply !== "object" && typeof reply !== "function")) return null;
  try {
    const then = reply.then;
    return typeof then === "function" ? then : null;
  } catch (err) {
    throw badAnswer(`its then cannot be read: ${describeError(err)}`);
  }
}

// Catch the rejection of `value`, a reply a blocking call cannot wait for, when it is a promise,
// so it never fires as an unhandled one, which ends a host process that has no handler for it.
// `then` is the one its reply gave. Any other thenable's `then` is never called: calling it may
// start the work it stands for, after the program was told EIO.
function catchIfPromise(value, then) {
  if (!isPromise(value)) return;
  try {
    Reflect.apply(then, value, [undefined, () => {}]);
  } catch {
    // A `then` that throws has no rejection to catch.
  }
}

// The value a reply settles to. Its `then` is read once, so a getter cannot answer twice.
function settled(reply) {
  const then = thenOf(reply);
  if (!then) return reply;
  return new Promise((resolve, reject) => Reflect.apply(then, reply, [resolve, reject]));
}

// A copy of a request as the engine wrote it, with each object's prototype `proto`. Each field
// has one type whatever its size: a time in nanoseconds, tagged by the addon, is a BigInt, and
// every other count is a number.
function copyRequest(value, proto) {
  if (value === null || typeof value !== "object") return value;
  if (Array.isArray(value)) return value.map((item) => copyRequest(item, proto));
  const keys = Object.keys(value);
  if (keys.length === 1 && keys[0] === "$bigint") return BigInt(value.$bigint);
  const out = Object.create(proto);
  for (const key of keys) out[key] = copyRequest(value[key], proto);
  return out;
}

// The largest offset or size a request carries as a number, and so the largest file a mount
// served from JavaScript holds.
const LAST_COUNT = Number.MAX_SAFE_INTEGER;

// A request as a mount reads it, or the answer the library gives it itself. The addon tags an
// offset or a size past 2^53 - 1, which no number holds exactly, and no provider is asked such a
// request, as Linux asks no file system for one past its largest file: a read there finds the
// file's end, and a write or a cut there is EFBIG. The path adapter reads a request whose
// objects have no prototype, so a field it leaves out, such as a write's `At`, is never read
// from a change to `Object.prototype`. A write's bytes are a Buffer, as every other byte value
// the library hands a caller is.
function requestFor(req, proto) {
  const request = copyRequest(req, proto);
  const kind = Object.keys(request)[0];
  const p = request[kind];
  if (kind === "Write") p.data = Buffer.from(p.data);
  if (kind === "ReadAt" && typeof p.offset === "bigint") return { answer: { Bytes: [] } };
  const at = kind === "Write" && p.target !== null && typeof p.target === "object" ? p.target.At : undefined;
  if (
    (kind === "SetSize" && typeof p.size === "bigint") ||
    typeof at === "bigint" ||
    (typeof at === "number" && at > LAST_COUNT - p.data.length)
  ) {
    throw fsErr("past the largest file a mount served from JavaScript holds, 2^53 - 1 bytes", "EFBIG");
  }
  return { request };
}

// A reply as the addon reads it. Any exception the copy raises is the mount's fault.
function toWire(value) {
  try {
    return copyReply(value, 0);
  } catch (err) {
    throw readingFault(err, "bad answer: it cannot be read: ");
  }
}

// A reply as the addon reads it: a copy of its plain values. A number must be finite, and a
// BigInt from 0 to 2^64 - 1 goes as `{"$bigint": "<digits>"}`, since the bridge cannot carry
// one. The addon then reads each number as its field takes it. A function, a symbol, a BigInt
// out of range, or a reply nested past any reply's depth is the mount's fault, and so is any
// value the addon cannot read, so no answer of a mount can end the run or the process.
function copyReply(value, depth) {
  if (depth > 16) throw badAnswer("nested too deep");
  switch (typeof value) {
    case "number":
      if (!Number.isFinite(value)) throw badAnswer(`the number ${value}`);
      return value;
    case "bigint":
      if (value < 0n || value > U64_MAX) throw badAnswer(`the number ${value}`);
      return { $bigint: value.toString() };
    case "string":
    case "boolean":
      return value;
    case "object": {
      if (value === null) return null;
      if (Array.isArray(value)) {
        // A hole is no value, not a zero: an array of bytes with one is the mount's fault.
        const out = new Array(value.length);
        for (let i = 0; i < value.length; i++) {
          if (!Object.hasOwn(value, i)) throw badAnswer("an array with a hole");
          out[i] = copyReply(value[i], depth + 1);
        }
        return out;
      }
      // A key is copied as it is, onto an object with no prototype, so a key named `__proto__`
      // is a key like any other. A key that is not well-formed text cannot be sent, and the reply
      // is the mount's fault; a key changed to make it so could be read as another.
      const out = Object.create(null);
      for (const [key, item] of Object.entries(value)) {
        if (!key.isWellFormed()) throw badAnswer("a key holds a lone surrogate");
        if (item !== undefined) out[key] = copyReply(item, depth + 1);
      }
      return out;
    }
    default:
      throw badAnswer(`a ${typeof value}`);
  }
}

// A path's inode number: the low 53 bits of the SHA-256 of its path, little-endian, or 1 where
// those are 0. A number holds an integer exactly up to 53 bits, and Python computes the same.
function pathIno(pathKey) {
  const digest = crypto.createHash("sha256").update(pathKey, "utf8").digest();
  return (digest[6] & 0x1f) * 2 ** 48 + digest.readUIntLE(0, 6) || 1;
}

// Whether a stat or a listing's entry is a folder. `kind` is "file" or "dir", as Python's
// `Stat` and its listing's pairs must name it. Any other value, or none, is the mount's mistake,
// and the call it answered fails as a fault. Only a key the object holds as its own is read.
function isDirKind(info, what = "a stat") {
  const kind = ownValue(info, "kind");
  if (kind === "file") return false;
  if (kind === "dir") return true;
  if (kind === undefined && ownValue(info, "fileType") !== undefined) {
    throw new TypeError(`${what} names its kind as kind, "file" or "dir", not fileType`);
  }
  if (kind === undefined) throw new TypeError(`${what} names its kind, "file" or "dir"`);
  throw new TypeError(`${what}'s kind is "file" or "dir", not ${JSON.stringify(kind)}`);
}

// A stat names a kind, a size, and a time, as Python's `Stat` does. The adapter makes the rest:
// the inode number, which it keeps across a rename, one link, since a provider serves no links,
// and the time as each of the three. Its counts go to the addon as the provider gave them, so a
// value no count can be, such as NaN, a fraction, or a string, is the provider's fault and not
// read as some other number.
function makeStat(info, ino) {
  const isDir = isDirKind(info);
  const time = ownValue(info, "mtimeNs") ?? 0;
  return {
    dev: 1,
    ino,
    file_type: isDir ? "Directory" : "RegularFile",
    nlink: 1,
    size: ownValue(info, "size") ?? 0,
    atim_ns: time,
    mtim_ns: time,
    ctim_ns: time,
  };
}

// One page of a folder's listing. Only the page's own names are given their inode numbers, each
// hashed from its path, so a listing of n names costs n hashes however many pages it takes.
function buildDirPage(dirPath, items, cursor, maxEntries, inoOf) {
  const all = items || [];
  const start = cursor ? Number(cursor) || 0 : 0;
  const page = all.slice(start, start + maxEntries).map((entry) => {
    const childPath = dirPath === "/" ? `/${entry.name}` : `${dirPath}/${entry.name}`;
    return {
      name: entry.name,
      file_type: isDirKind(entry) ? "Directory" : "RegularFile",
      ino: inoOf(childPath),
    };
  });
  const next = start + page.length < all.length ? String(start + page.length) : null;
  return { DirPage: { entries: page, next_cursor: next } };
}

// A path of a request, as the provider is given it. A provider may join the path onto a folder of
// its own. A drive or a stream, which a colon spells on Windows, or a backslash, would take that
// join out of the folder, so none of them reaches the provider, on any host, as in Python.
function normMountPath(raw) {
  const text = String(raw || "");
  if (/[:\\\0]/.test(text)) throw fsErr("a name a host could read as another path", "EINVAL");
  const stripped = text.replace(/^\/+|\/+$/g, "");
  return stripped ? `/${stripped}` : "/";
}

class StagingBudget {
  constructor(limitBytes) {
    this.limitBytes = limitBytes;
    this.usedBytes = 0;
  }

  tryAdjust(oldHeld, newHeld) {
    if (!Number.isSafeInteger(newHeld) || newHeld < 0) return false;
    if (newHeld <= oldHeld) {
      this.usedBytes = Math.max(0, this.usedBytes - (oldHeld - newHeld));
      return true;
    }
    const delta = newHeld - oldHeld;
    if (this.usedBytes + delta > this.limitBytes) return false;
    this.usedBytes += delta;
    return true;
  }

  release(held) {
    if (held > 0) this.usedBytes = Math.max(0, this.usedBytes - held);
  }
}

// A failure of the provider's method `name`: an error that names an errno, EIO among them, is
// the program's answer, and any other is a fault whose reason names the method, as the record
// keeps it.
function namedFault(name, err) {
  return thrownBy(err, `${name}: `);
}

// The keys a stat takes, and the keys a listing's entry takes, as Python's `Stat` and its
// listing's pairs take them.
const STAT_KEYS = new Set(["kind", "size", "mtimeNs"]);
const ENTRY_KEYS = new Set(["name", "kind"]);

// Each key of a provider's object that is not one of `known` is the provider's mistake, a fault
// that names it, as Python's `Stat` refuses one and as an options object refuses one.
function refuseOtherKeys(value, known, what) {
  for (const key of Object.keys(value)) {
    if (!known.has(key)) throw new TypeError(`${what} takes ${[...known].join(", ")}, not ${shortened(key)}`);
  }
}

// A stat, as Python's `Stat` takes one: an object of a kind, a size, and a time and no other key.
// A size or a time left out is 0, and one given as null is the mount's mistake. A size past
// 2^63 - 1 is too, since a program reads a file's size as a signed number. It is read as JSON
// would carry it: a plain object, by the keys it holds as its own, enumerable and named by text.
// A key its prototype or a change to `Object.prototype` gives is never read, and a symbol key or
// one that is not enumerable is ignored, as every other object the library reads. The copy it
// returns, with no prototype, is what the adapter reads after.
function checkedStat(st) {
  if (st === null || typeof st !== "object" || Array.isArray(st)) {
    throw new TypeError(`a stat is { kind, size, mtimeNs }, not ${described(st)}`);
  }
  const copy = own(st, "a stat");
  // A stat that names its kind by the old key is told so, by the kind's own check below.
  if (copy.kind !== undefined || copy.fileType === undefined) refuseOtherKeys(copy, STAT_KEYS, "a stat");
  isDirKind(copy);
  for (const key of ["size", "mtimeNs"]) {
    if (copy[key] === null) throw new TypeError(`a stat's ${key} is a count, not null`);
  }
  const size = copy.size ?? 0;
  if (typeof size === "bigint" ? size >= 2n ** 63n : size >= 2 ** 63) {
    throw new TypeError(`a stat's size is less than 2^63, not ${size}`);
  }
  return copy;
}

// The check of a stat of `pathKey`. A mount's root is a folder, and a stat that calls it a file
// is the mount's mistake, a fault, as in Python.
function checkedStatAt(pathKey) {
  if (pathKey !== "/") return checkedStat;
  return (st) => {
    const copy = checkedStat(st);
    if (!isDirKind(copy)) {
      throw Object.assign(fsErr("stat: bad answer: the root is a file", "EIO"), { [FAULT]: true });
    }
    return copy;
  };
}

// A provider's answer, read and checked. An exception the reading raises is the mount's fault.
function readAnswer(name, value, check) {
  try {
    return check(answered(name, value));
  } catch (err) {
    throw readingFault(err, `${name}: `);
  }
}

// A returned `Errno` is that error, from every function, as in Python, whichever copy of the
// library made it. An `Errno` is a value of its own, so a string `read` returns is always data,
// never an errno, and from any other function the text of an errno's name is a fault that says
// it is no errno. A function that changes what a provider holds returns nothing, `undefined` or
// `null`, as Python's returns `None`, and any other value is the mount's fault, never a success:
// the program is not told of a change the provider may not have made.
function answered(name, value) {
  const errno = errnoName(value);
  if (errno !== undefined) throw fsErr(`${name} returned ${errno}`, errno);
  const like = lookalikeErrno(value, name !== "read");
  if (like !== undefined) {
    throw providerFault(
      `${name}: returned ${like}, which is not an Errno. Return an Errno, or throw an error whose code ` +
        "is its name."
    );
  }
  if (CHANGING_METHODS.includes(name) && value !== undefined && value !== null) {
    throw providerFault(
      `${name}: returned ${described(value)}. ${CHANGE_MAY_STAND} ${RETURN_NOTHING}`
    );
  }
  return value;
}

// What a fault for a change that returned a value tells its provider: the change was made before
// the value was read, and the program was told it failed. Most such values come from an arrow
// function whose body is the change itself, such as `map.set(p, d)`, where a block body,
// `{ map.set(p, d); }`, returns nothing. The record keeps a reason's first 200 characters, so
// each such reason is short enough to keep this advice after the longest value it names.
const CHANGE_MAY_STAND = "The program got EIO, but the change may stand.";
const RETURN_NOTHING = "Return nothing or an Errno, as a block body does.";

// What a value that reads as an errno but is not one is, as a fault names it: an object whose
// own `name` or `code` is an errno's name, such as a structured clone of an `Errno`, an error
// returned rather than thrown, or, where text is never an answer, an errno's name as text.
// Undefined for any other value. Reading the value never throws.
function lookalikeErrno(value, nameIsText) {
  try {
    if (typeof value === "string") {
      return nameIsText && namesErrno(value) ? `the text ${JSON.stringify(value)}` : undefined;
    }
    if (value === null || typeof value !== "object") return undefined;
    for (const key of ["name", "code"]) {
      const named = Object.getOwnPropertyDescriptor(value, key)?.value;
      if (typeof named === "string" && namesErrno(named)) {
        return `${described(value)} whose ${key} is ${named}`;
      }
    }
  } catch {
    return undefined;
  }
  return undefined;
}

// Whether `text` is the name of one of the library's errnos. The `Errno` class also holds
// `length`, `name`, and `prototype` as its own, and none of them is one.
function namesErrno(text) {
  return Object.hasOwn(Errno, text) && isErrno(Errno[text]);
}

// A value as a fault names it: its type, and a short form of a number, a string, or a boolean.
// Text, a long number, and a type's name are cut, so a reason that names one fits the record.
function described(value) {
  switch (typeof value) {
    case "string":
      return `the text ${quotedShort(value)}`;
    case "number":
    case "bigint":
    case "boolean":
      return `the ${typeof value} ${shortened(String(value))}`;
    case "object":
      return value === null ? "null" : `an object of type ${shortened(String(kindOf(value)))}`;
    case "undefined":
      return "nothing";
    default:
      return `a ${typeof value}`;
  }
}

// `text`, as a reason names it: its first 40 characters, and "..." when it is longer.
function shortened(text) {
  return text.length > 40 ? `${text.slice(0, 40)}...` : text;
}

// `text` quoted as JSON, its first 40 characters and "..." when the quoted text is longer than
// 44, so a text of escapes is cut as any other.
function quotedShort(text) {
  const quoted = JSON.stringify(text);
  return quoted.length > 44 ? `${quoted.slice(0, 40)}..."` : quoted;
}

// A fault of the provider's, whose message is the reason the record keeps.
function providerFault(reason) {
  return Object.assign(fsErr(reason, "EIO"), { [FAULT]: true });
}

// The folder that holds `pathKey`, a path of the mount.
function parentOf(pathKey) {
  const at = pathKey.lastIndexOf("/");
  return at <= 0 ? "/" : pathKey.slice(0, at);
}

// A listing, as Python takes one: an array of entries, each a name and a kind and no other key.
// A name is the program's own name for the file. It is not empty, `.`, or `..`, holds no `/` and
// no NUL, is whole UTF-16, is at most 255 bytes as UTF-8, and is in the listing once. Each entry
// is read as a stat is, by its own keys alone, and the listing it returns holds those copies. A
// hole in the array is no entry, and never one a change to `Object.prototype` lends.
function checkedList(items) {
  if (!Array.isArray(items)) throw new TypeError(`a listing is an array of entries, not ${described(items)}`);
  const seen = new Set();
  const out = [];
  for (let i = 0; i < items.length; i++) {
    if (!Object.hasOwn(items, i)) throw new TypeError("a listing with a hole has no entry there");
    const raw = items[i];
    if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
      throw new TypeError(`a listing's entry is { name, kind }, not ${described(raw)}`);
    }
    const entry = own(raw, "a listing's entry");
    refuseOtherKeys(entry, ENTRY_KEYS, "a listing's entry");
    isDirKind(entry, "a listing's entry");
    const name = entry.name;
    if (
      typeof name !== "string" ||
      name === "" ||
      name === "." ||
      name === ".." ||
      name.includes("/") ||
      name.includes("\0") ||
      !name.isWellFormed() ||
      Buffer.byteLength(name, "utf8") > 255 ||
      seen.has(name)
    ) {
      const shown = typeof name === "string" ? quotedShort(name) : JSON.stringify(name);
      throw new TypeError(`a listing's entry has the name ${shown}`);
    }
    seen.add(name);
    out.push(entry);
  }
  return out;
}

class PathMountAdapter {
  constructor(handlers, writable, budget) {
    this.h = handlers;
    this.writable = Boolean(writable);
    this.budget = budget;
    this.nextHandle = 1;
    this.handles = new Map();
    // The inode numbers of the paths a rename moved a file to, and of those it left, so a file
    // keeps its number across a rename and a new file at the old path gets a new one.
    this.inodes = new Map();
    // The path that holds each of the table's numbers, so it gives no number twice.
    this.held = new Map();
  }

  // The inode number of the file at `pathKey`.
  _ino(pathKey) {
    const kept = this.inodes.get(pathKey);
    if (kept !== undefined) return kept;
    let ino = pathIno(pathKey);
    if (this.held.has(ino)) {
      // A file that moved away took this path's own number, so a file here gets one of its own.
      ino = this._freshIno(pathKey);
      this._holdIno(pathKey, ino);
    }
    return ino;
  }

  // A number for `pathKey` that the table holds for no path.
  _freshIno(pathKey) {
    for (let k = 1; ; k += 1) {
      const ino = pathIno(`${pathKey}\0${k}`);
      if (!this.held.has(ino)) return ino;
    }
  }

  _holdIno(pathKey, ino) {
    this.inodes.set(pathKey, ino);
    this.held.set(ino, pathKey);
  }

  _dropIno(pathKey) {
    const ino = this.inodes.get(pathKey);
    this.inodes.delete(pathKey);
    if (ino !== undefined && this.held.get(ino) === pathKey) this.held.delete(ino);
  }

  // Carry the inode numbers of `oldPath`, of what is under it, and of the files open there, to
  // their new paths, and give `oldPath` a new number for a file made there later.
  _moveInodes(oldPath, newPath) {
    const oldPrefix = `${oldPath}/`;
    const newPrefix = `${newPath}/`;
    const moved = new Map([[newPath, this._ino(oldPath)]]);
    for (const [p, ino] of this.inodes) {
      if (p.startsWith(oldPrefix)) moved.set(newPath + p.slice(oldPath.length), ino);
    }
    for (const h of this.handles.values()) {
      if (!h.removed && h.path.startsWith(oldPrefix)) {
        moved.set(newPath + h.path.slice(oldPath.length), h.stat.ino);
      }
    }
    for (const p of [...this.inodes.keys()]) {
      if (p === oldPath || p === newPath || p.startsWith(oldPrefix) || p.startsWith(newPrefix)) {
        this._dropIno(p);
      }
    }
    for (const [p, ino] of moved) this._holdIno(p, ino);
    this._holdIno(oldPath, this._freshIno(oldPath));
  }

  // A call that changes what a provider holds first checks what Linux checks, with the
  // provider's `stat` and `list`, so a call Linux refuses reaches no function that changes
  // anything. These steps make those lookups, as Python's adapter does.

  // The folder that holds `pathKey` is one: a missing one is ENOENT, and a file ENOTDIR.
  *_parentIsFolder(pathKey) {
    const parent = parentOf(pathKey);
    if (parent === "/") return;
    const st = yield ["stat", [parent], checkedStatAt(parent)];
    if (!isDirKind(st)) throw fsErr("not a directory", "ENOTDIR");
  }

  // The stat of `pathKey`, or null where it is missing.
  *_statOrMissing(pathKey) {
    try {
      return yield ["stat", [pathKey], checkedStatAt(pathKey)];
    } catch (err) {
      if (mapJsErrno(err) === "NoEnt") return null;
      throw err;
    }
  }

  // The answer for a path `stat` found missing: its folder's, or ENOENT.
  *_missing(pathKey) {
    yield* this._parentIsFolder(pathKey);
    throw fsErr("missing", "ENOENT");
  }

  // Call the provider's method `name`, and check its answer, in a blocking run, a session's
  // blocking turn, or a session's close, none of which can wait for a promise. A promise from any
  // method is the mount's fault for that call, and its rejection is caught here, so it never
  // fires as an unhandled one, which ends a host process that has no handler for it. Any other
  // thenable is a fault too, and its `then` is never called.
  _ask(name, args, check = (v) => v) {
    let value;
    try {
      value = this.h[name](...args);
    } catch (err) {
      throw namedFault(name, err);
    }
    let then;
    try {
      then = thenOf(value);
    } catch (err) {
      throw readingFault(err, `${name}: `);
    }
    if (then) {
      catchIfPromise(value, then);
      throw providerFault(`${name}: returned a promise, and a blocking run cannot wait for one: use runAsync`);
    }
    return readAnswer(name, value, check);
  }

  async _askAsync(name, args, check = (v) => v) {
    let value;
    try {
      value = await settled(this.h[name](...args));
    } catch (err) {
      throw namedFault(name, err);
    }
    return readAnswer(name, value, check);
  }

  // A removed file's open handles keep their bytes for the program but are not written back,
  // so a close does not bring the file back.
  _markRemoved(pathKey) {
    const prefix = `${pathKey}/`;
    for (const h of this.handles.values()) {
      if (h.path === pathKey || h.path.startsWith(prefix)) {
        h.removed = true;
        h.dirty = false;
      }
    }
  }

  // An open file that is renamed takes its writes to its new name. A file the rename replaced
  // is gone, as if removed.
  _markRenamed(oldPath, newPath) {
    this._moveInodes(oldPath, newPath);
    this._markRemoved(newPath);
    const prefix = `${oldPath}/`;
    for (const h of this.handles.values()) {
      if (h.removed) continue;
      if (h.path === oldPath) h.path = newPath;
      else if (h.path.startsWith(prefix)) h.path = newPath + h.path.slice(oldPath.length);
    }
  }

  _requireHandle(id) {
    const h = this.handles.get(id);
    if (!h) throw fsErr("bad handle", "EBADF");
    return h;
  }

  _reserveHandleBytes(oldHeld, newHeld) {
    if (!this.budget.tryAdjust(oldHeld, newHeld)) {
      throw fsErr("staged size exceeds run-wide limit", "EFBIG");
    }
  }

  // An open file's bytes are the first `len` of `buf`, and the rest of `buf` is zeros, room to
  // grow into. The first `shared` bytes are also the provider's: the buffer its `read` returned,
  // or the bytes a sync gave its `write`. They are never changed in place, so a provider may keep
  // what it was given, and a change to them copies the buffer first.
  _registerOpened(pathKey, st, buf, fdFlags, wantWrite) {
    const isDir = isDirKind(st);
    this._reserveHandleBytes(0, buf.length);
    const id = this.nextHandle++;
    const statObj = makeStat({ ...st, size: isDir ? 0 : buf.length }, this._ino(pathKey));
    this.handles.set(id, {
      path: pathKey,
      isDir,
      writable: Boolean(wantWrite && this.writable),
      append: Boolean(fdFlags && fdFlags.append),
      buf,
      len: buf.length,
      shared: buf.length,
      held: buf.length,
      dirty: false,
      removed: false,
      stat: statObj,
      dirEntries: null,
    });
    return { Opened: { handle: id, stat: statObj } };
  }

  // Make `h.buf` hold `need` bytes, and own every byte from `from` on, before a change there.
  // It grows by doubling, so a file written in small pieces is copied a few times in all, not
  // once a write. It grows no larger than the bound on staged bytes, which the file's length
  // never passes. It holds at most twice the file as the file grows, and four times it once the
  // file is cut, so the open files hold at most about four times that bound together.
  _makeRoom(h, need, from) {
    const room = h.buf.length;
    if (need <= room && from >= h.shared) return;
    const doubled = Math.min(Math.max(2 * room, 64), this.budget.limitBytes);
    this._moveTo(h, need <= room ? room : Math.max(need, doubled), h.len);
  }

  // Copy the file's first `keep` bytes into a new buffer of `size`, zeros after them, that the
  // provider has never been given.
  _moveTo(h, size, keep) {
    const next = Buffer.alloc(size);
    h.buf.copy(next, 0, 0, keep);
    h.buf = next;
    h.shared = 0;
  }

  // The file's bytes for a sync's `write`, which the provider may keep, in memory that holds
  // them alone. A buffer that is the file's bytes and nothing more is given as it is, and is not
  // changed in place after. Any other is copied: a buffer with room would show the provider the
  // file's later writes, and one a provider's `read` gave may be a slice of memory that holds
  // other bytes of the process.
  _syncedBytes(h) {
    if (h.len !== h.buf.length || !isWhole(h.buf)) return this._copied(h);
    h.shared = h.len;
    return h.buf;
  }

  // The file's bytes for a close's `write`. The adapter lets go of the buffer, so one that holds
  // the file's bytes alone is given as it is, and any other is copied once, for the same reasons.
  _closedBytes(h) {
    return h.len === h.buf.length && isWhole(h.buf) ? h.buf : this._copied(h);
  }

  // A copy of the file's bytes in a buffer of their own, exactly as long. `Buffer.alloc` never
  // takes its memory from the pool that small Buffers share.
  _copied(h) {
    const out = Buffer.alloc(h.len);
    h.buf.copy(out, 0, 0, h.len);
    return out;
  }

  _dispatchLocal(kind, p) {
    if (kind === "ReadAt") {
      const h = this._requireHandle(p.handle);
      if (h.isDir) throw fsErr("is a directory", "EISDIR");
      const start = Math.min(Number(p.offset) || 0, h.len);
      const end = Math.min(start + Number(p.max_bytes || 0), h.len);
      return { Bytes: Array.from(h.buf.subarray(start, end)) };
    }
    if (kind === "Write") {
      const h = this._requireHandle(p.handle);
      if (!this.writable || !h.writable) throw fsErr("read-only", "EPERM");
      const chunk = p.data;
      const isAppend = p.target === "Append" || h.append;
      const offset = isAppend
        ? h.len
        : Number(p.target && p.target.At !== undefined ? p.target.At : 0);
      if (!Number.isSafeInteger(offset) || offset < 0) {
        throw fsErr("invalid write offset", "EINVAL");
      }
      const nextLen = Math.max(h.len, offset + chunk.length);
      this._reserveHandleBytes(h.held, nextLen);
      // A gap between the end of the file and the write is already zeros.
      this._makeRoom(h, nextLen, offset);
      chunk.copy(h.buf, offset);
      h.len = nextLen;
      h.held = nextLen;
      h.dirty = !h.removed;
      h.stat.size = nextLen;
      return { Written: chunk.length };
    }
    if (kind === "SetSize") {
      const h = this._requireHandle(p.handle);
      if (!this.writable || !h.writable) throw fsErr("read-only", "EPERM");
      const nextSize = Number(p.size);
      if (!Number.isSafeInteger(nextSize) || nextSize < 0) {
        throw fsErr("invalid file size", "EINVAL");
      }
      this._reserveHandleBytes(h.held, nextSize);
      if (nextSize >= h.len) {
        this._makeRoom(h, nextSize, h.len);
      } else if (4 * nextSize < h.buf.length) {
        // A file cut to less than a quarter of its buffer gives room back, keeping twice its new
        // length. A grow doubles the buffer and a cut halves it at the least, so no program can
        // make each cut and each write after it move the whole file.
        this._moveTo(h, 2 * nextSize, nextSize);
      } else if (nextSize < h.shared) {
        this._moveTo(h, h.buf.length, nextSize);
      } else {
        h.buf.fill(0, nextSize, h.len);
      }
      h.len = nextSize;
      h.held = nextSize;
      h.dirty = !h.removed;
      h.stat.size = nextSize;
      return "Unit";
    }
    if (kind === "SetFlags") {
      const h = this._requireHandle(p.handle);
      h.append = Boolean(p.fd_flags && p.fd_flags.append);
      return "Unit";
    }
    if (kind === "StatHandle") return { Stat: this._requireHandle(p.handle).stat };
    return null;
  }

  // Let go of each open file and the bytes staged for it. The session or the run has ended, so
  // no file of it is written or closed again.
  end() {
    for (const h of this.handles.values()) {
      this.budget.release(h.held);
      h.held = 0;
    }
    this.handles.clear();
  }

  // Any exception that is not the library's own was raised by reading a provider's answer, and
  // is the mount's fault.
  dispatchSync(req) {
    const { request, answer } = requestFor(req, null);
    if (answer) return answer;
    let reply;
    try {
      reply = this._dispatchSync(request);
    } catch (err) {
      throw readingFault(err);
    }
    return toWire(reply);
  }

  async dispatchAsync(req) {
    const { request, answer } = requestFor(req, null);
    if (answer) return answer;
    let reply;
    try {
      reply = await this._dispatchAsync(request);
    } catch (err) {
      throw readingFault(err);
    }
    return toWire(reply);
  }

  _dispatchSync(req) {
    const kind = Object.keys(req)[0];
    const p = req[kind];
    const local = this._dispatchLocal(kind, p);
    if (local !== null) return local;
    const steps = this._steps(kind, p);
    let next = steps.next();
    while (!next.done) {
      const [name, args, check] = next.value;
      let answer;
      try {
        answer = this._ask(name, args, check);
      } catch (err) {
        next = steps.throw(err);
        continue;
      }
      next = steps.next(answer);
    }
    return next.value;
  }

  async _dispatchAsync(req) {
    const kind = Object.keys(req)[0];
    const p = req[kind];
    const local = this._dispatchLocal(kind, p);
    if (local !== null) return local;
    const steps = this._steps(kind, p);
    let next = steps.next();
    while (!next.done) {
      const [name, args, check] = next.value;
      let answer;
      try {
        answer = await this._askAsync(name, args, check);
      } catch (err) {
        next = steps.throw(err);
        continue;
      }
      next = steps.next(answer);
    }
    return next.value;
  }

  // The answer to a request that needs the provider. It yields each call it makes, as
  // `[method, args, check]`, and the run, sync or async, makes it and sends back the answer.
  *_steps(kind, p) {
    if (kind === "StatPath") {
      const pathKey = normMountPath(p.path);
      return { Stat: makeStat(yield ["stat", [pathKey], checkedStatAt(pathKey)], this._ino(pathKey)) };
    }
    if (kind === "Open") return yield* this._openSteps(p);
    if (kind === "Sync") {
      const h = this._requireHandle(p.handle);
      if (h.dirty && this.writable) {
        yield ["write", [h.path, this._syncedBytes(h)]];
        h.dirty = false;
      }
      return "Unit";
    }
    if (kind === "Close") {
      const h = this.handles.get(p.handle);
      this.handles.delete(p.handle);
      if (h) {
        try {
          if (h.dirty && p.commit && this.writable) yield ["write", [h.path, this._closedBytes(h)]];
        } finally {
          this.budget.release(h.held);
          h.held = 0;
        }
      }
      return "Unit";
    }
    if (kind === "ReaddirPage") {
      const h = this._requireHandle(p.handle);
      if (!h.isDir) throw fsErr("not a directory", "ENOTDIR");
      // A folder removed while open lists as gone, and its provider is not asked: a folder
      // made since at the same path is another folder.
      if (h.removed) throw fsErr("removed", "ENOENT");
      if (!p.cursor || h.dirEntries === null) {
        h.dirEntries = yield ["list", [h.path], checkedList];
      }
      return buildDirPage(h.path, h.dirEntries, p.cursor, p.max_entries, (c) => this._ino(c));
    }
    if (kind === "Mkdir") {
      this._requireWritable("mkdir");
      const pathKey = normMountPath(p.path);
      if ((yield* this._statOrMissing(pathKey)) !== null) throw fsErr("file exists", "EEXIST");
      yield* this._parentIsFolder(pathKey);
      yield ["mkdir", [pathKey]];
      return "Unit";
    }
    // A `remove` takes a file, and a folder is EISDIR. An `rmdir` takes an empty folder, a file
    // is ENOTDIR, and a folder that holds anything ENOTEMPTY.
    if (kind === "Remove" || kind === "Rmdir") {
      const method = kind === "Remove" ? "remove" : "rmdir";
      this._requireWritable(method);
      const pathKey = normMountPath(p.path);
      const st = yield* this._statOrMissing(pathKey);
      if (st === null) yield* this._missing(pathKey);
      if (kind === "Remove" && isDirKind(st)) throw fsErr("is a directory", "EISDIR");
      if (kind === "Rmdir") {
        if (!isDirKind(st)) throw fsErr("not a directory", "ENOTDIR");
        const items = yield ["list", [pathKey], checkedList];
        if (items.length) throw fsErr("folder not empty", "ENOTEMPTY");
      }
      yield [method, [pathKey]];
      this._markRemoved(pathKey);
      return "Unit";
    }
    // A file onto a folder is EISDIR, a folder onto a file ENOTDIR, and a folder onto one that
    // holds anything ENOTEMPTY. A folder into itself the file layer refuses before this.
    if (kind === "Rename") {
      this._requireWritable("rename");
      const oldPath = normMountPath(p.old_path);
      const newPath = normMountPath(p.new_path);
      const src = yield* this._statOrMissing(oldPath);
      if (src === null) yield* this._missing(oldPath);
      if (newPath === oldPath) return "Unit";
      const dst = yield* this._statOrMissing(newPath);
      if (dst === null) {
        // The folder that holds the source is one, since the source is in it.
        if (parentOf(newPath) !== parentOf(oldPath)) yield* this._parentIsFolder(newPath);
      } else if (!isDirKind(src) && isDirKind(dst)) {
        throw fsErr("is a directory", "EISDIR");
      } else if (isDirKind(src) && !isDirKind(dst)) {
        throw fsErr("not a directory", "ENOTDIR");
      } else if (isDirKind(dst)) {
        const items = yield ["list", [newPath], checkedList];
        if (items.length) throw fsErr("folder not empty", "ENOTEMPTY");
      }
      yield ["rename", [oldPath, newPath]];
      this._markRenamed(oldPath, newPath);
      return "Unit";
    }
    // A path provider keeps no times, so setting them succeeds where the file exists and does
    // nothing. Only a writable mount takes it.
    if (kind === "SetTimes") {
      if (!this.writable) throw fsErr("read-only", "EPERM");
      if (p.handle !== null && p.handle !== undefined) {
        if (!this.handles.has(p.handle)) throw fsErr("bad handle", "EINVAL");
        return "Unit";
      }
      const pathKey = normMountPath(p.path);
      if (pathKey !== "/") yield ["stat", [pathKey], checkedStatAt(pathKey)];
      return "Unit";
    }
    // A path provider serves no links, so a path that exists is not one.
    if (kind === "Readlink") {
      const pathKey = normMountPath(p.path);
      yield ["stat", [pathKey], checkedStatAt(pathKey)];
      throw fsErr("not a link", "EINVAL");
    }
    throw fsErr(`unsupported fs op ${kind}`, "ENOTSUP");
  }

  _requireWritable(method) {
    if (!this.writable || typeof this.h[method] !== "function") throw fsErr("read-only", "EPERM");
  }

  // An open asks the provider as little as it can, and a file it creates or empties reaches
  // the provider at once, so the program finds it by path and sees it emptied, as on a disk.
  // A plain open reads the file alone, and a read answered EISDIR opens a folder. Only a
  // folder open, an exclusive create, or an emptying of a file that must exist asks `stat`.
  *_openSteps(p) {
    const pathKey = normMountPath(p.path);
    const flags = p.open_flags || {};
    const create = Boolean(flags.create);
    const exclusive = create && Boolean(flags.exclusive);
    const truncate = Boolean(flags.truncate);
    const wantDir = Boolean(p.folder_only);
    const wantWrite = p.access === "WriteOnly" || p.access === "ReadWrite" || create || truncate;
    if (wantWrite && !this.writable) throw fsErr("read-only", "EPERM");
    if (wantDir || exclusive || truncate) {
      let st = null;
      try {
        st = yield ["stat", [pathKey], checkedStatAt(pathKey)];
      } catch (err) {
        if (!(create && (exclusive || truncate)) || mapJsErrno(err) !== "NoEnt") throw err;
      }
      if (st === null) {
        yield* this._parentIsFolder(pathKey);
      } else if (exclusive) {
        throw fsErr("file exists", "EEXIST");
      } else if (isDirKind(st)) {
        if (wantWrite) throw fsErr("is a directory", "EISDIR");
        return this._registerOpened(pathKey, st, Buffer.alloc(0), p.fd_flags, false);
      } else if (wantDir) {
        throw fsErr("not a directory", "ENOTDIR");
      }
    }
    if (exclusive || truncate) return yield* this._openEmpty(pathKey, p.fd_flags);
    let buf;
    try {
      buf = yield ["read", [pathKey], toBuffer];
    } catch (err) {
      const errno = mapJsErrno(err);
      if (errno === "NoEnt" && create) {
        yield* this._parentIsFolder(pathKey);
        return yield* this._openEmpty(pathKey, p.fd_flags);
      }
      if (errno === "IsDir" && !wantWrite) {
        return this._registerOpened(pathKey, { kind: "dir" }, Buffer.alloc(0), p.fd_flags, false);
      }
      throw err;
    }
    return this._registerOpened(pathKey, { kind: "file" }, buf, p.fd_flags, wantWrite);
  }

  *_openEmpty(pathKey, fdFlags) {
    this._requireWritable("write");
    yield ["write", [pathKey, Buffer.alloc(0)]];
    return this._registerOpened(pathKey, { kind: "file" }, Buffer.alloc(0), fdFlags, true);
  }

}

// The room the rest of the options keep in their text, in characters.
const OTHER_OPTIONS_ROOM = 1 << 20;

// The most characters the memory mounts and stdin may take together in the options' text. It is
// one JSON string, which can be no longer than the runtime's longest string, less the room.
function sendableChars() {
  return bufferConstants.MAX_STRING_LENGTH - OTHER_OPTIONS_ROOM;
}

// The characters `bytes` bytes take as base64: four for each three, and four for a last one or
// two.
function base64Chars(bytes) {
  return Math.ceil(bytes / 3) * 4;
}

// A memory mount's own text beside its files and folders: its keys, and the marks around them.
const MOUNT_TEXT = '{"kind":"memory","sandboxPath":,"writable":,"dirs":[],"files":[]}'.length;

// What the memory mounts take of the options' text, in characters, from lengths alone: their
// files' bytes as base64, and the rest of each, its path, its folders, and its files' names.
function sentByMounts(mounts) {
  let files = 0;
  let names = 0;
  for (const m of mounts) {
    if (m.kind !== "memory") continue;
    const { sent } = heldOf(m.source);
    files += sent.files;
    names += sent.names + MOUNT_TEXT + JSON.stringify(m.sandboxPath).length + String(m.writable).length;
  }
  return { files, names };
}

// Refuse what `what` would send, as one string, past `limit` characters, before any of its text
// is built, with words that give each part's size. `sent` gives the memory files' bytes as
// base64, their names and folders, and stdin as base64, each in characters, and leaves out a
// part that is not sent.
function checkSendable(sent, what, limit = sendableChars()) {
  const { files = 0, names = 0, stdin } = sent;
  const total = files + names + (stdin ?? 0);
  if (total <= limit) return;
  const parts = [];
  if (names > 0) parts.push(`the memory files' bytes take ${files} as base64`, `their names and folders ${names}`);
  if (stdin !== undefined) parts.push(parts.length > 0 ? `stdin ${stdin} as base64` : `stdin takes ${stdin} as base64`);
  const listed =
    parts.length < 3 ? parts.join(", and ") : `${parts.slice(0, -1).join(", ")}, and ${parts.at(-1)}`;
  throw invalid(
    `${what} would send the engine ${total} characters of text, more than the ${limit} that one ` +
      `JavaScript string may hold beside the other options: ${listed}. Serve a large input or file ` +
      "from a provider of your own.",
    RangeError
  );
}

// The mounts as the native options carry them, and the adapters that serve the caller's own,
// keyed by the sandbox path a file event names. The files the path handlers' open handles hold
// share the run's bound on its writable mounts, which the library resolves and the caller sets
// on the budget before the run starts. What the memory mounts send, with `stdin`, the input sent
// beside them, is checked against `limit` characters before any text is built,
// and refused as what `what` would send. The memory files are left out of `native` until
// `writeFiles` is called, so the rest of the options can be measured first; `fileChars` is what
// they will add to the text.
function prepareMounts(mounts, { stdin, what = "a run", limit } = {}) {
  const budget = new StagingBudget(0);
  const served = new Map();
  const native = [];
  const memory = [];
  let fileChars = 0;
  const given = mounts === undefined || mounts === null ? [] : mounts;
  if (!Array.isArray(given)) throw invalid("mounts must be an array of Mount");
  for (const m of given) {
    if (!(m instanceof Mount)) throw invalid("each mount must be a Mount");
  }
  const stdinChars = stdin === undefined ? undefined : base64Chars(stdin.length);
  checkSendable({ ...sentByMounts(given), stdin: stdinChars }, what, limit);
  for (const m of given) {
    if (m.kind === "memory") {
      const held = heldOf(m.source);
      const { sandboxPath, writable } = m;
      const entry = { kind: "memory", sandboxPath, writable, dirs: [...held.dirs], files: [] };
      native.push(entry);
      memory.push([entry, held.files]);
      fileChars += held.sent.fileNames + held.sent.files;
      continue;
    }
    const adapter =
      m.kind === "handles"
        ? new HandleAdapter((req) => m.source.handle(req))
        : new PathMountAdapter(m.source, m.writable, budget);
    served.set(m.sandboxPath, adapter);
    native.push({ kind: "served", sandboxPath: m.sandboxPath, writable: m.writable });
  }
  const writeFiles = () => {
    for (const [entry, files] of memory) {
      entry.files = [...files].map(([name, bytes]) => [name, bytes.toString("base64")]);
    }
  };
  return { native, served, budget, fileChars, writeFiles };
}

module.exports = {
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
};
