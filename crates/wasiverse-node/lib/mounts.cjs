"use strict";

const { constants: bufferConstants } = require("node:buffer");
const crypto = require("node:crypto");
const { isPromise } = require("node:util").types;
const {
  invalid,
  reading,
  itemsOf,
  checkWellFormed,
  kindOf,
  described,
  shortened,
  quotedShort,
  bigDigits,
  checkPlain,
  toBuffer,
  copyOfRange,
  viewRange,
  wholeBuffer,
  namedErrno,
  fsErr,
  describeError,
  errorMessageOf,
  madeHere,
  codeOf,
  FAULT,
  errnoName,
  errnoBrand,
  unknownErrno,
  Errno,
  ownOptions,
  own,
  ownValue,
  refuseUnknown,
  checkSwitch,
} = require("./errors.cjs");
const { StagedBytes, PAUSE } = require("./staged.cjs");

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
// A Map's own walk, as it was when the library loaded, so a change to either method after can
// neither hide a file from a memory source nor add one.
const mapEntries = Map.prototype.entries;
const mapNext = Object.getPrototypeOf(new Map().entries()).next;

// The entries of `map`, a Map of any realm, as [key, value] pairs.
function entriesOfMap(map) {
  const walk = mapEntries.call(map);
  const out = [];
  for (let step = mapNext.call(walk); !step.done; step = mapNext.call(walk)) out.push(step.value);
  return out;
}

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
    const entries = entriesOfMap(files);
    for (const { 0: key } of entries) {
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
  return Object.getOwnPropertyNames(files).map((key) => [
    key,
    reading(`a MemorySource's file ${quoted(key)}`, () => files[key]),
  ]);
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
    const entries = reading("a MemorySource's files", () => entriesOf(files));
    const given = reading("a MemorySource's dirs", () => foldersOf(dirs));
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
    checkWellFormed(sandboxPath, "a Mount's sandboxPath");
    // The options are read as their own keys alone, as every options object of the library is,
    // so a key the caller misspelt, or one a change to `Object.prototype` lends, is never read.
    const o = ownOptions(options, "a Mount's options");
    refuseUnknown(o, MOUNT_KEYS, "a Mount's ");
    this.source = source;
    this.sandboxPath = sandboxPath;
    this.writable = checkSwitch(o.writable, "a Mount's writable");
    this.kind = reading("a Mount's source", () => kindOfSource(source, sandboxPath, this.writable));
    Object.freeze(this);
  }
}

// Which way `source` serves the mount at `sandboxPath`, or a refusal.
function kindOfSource(source, sandboxPath, writable) {
  if (source instanceof MemorySource) {
    heldOf(source);
    return "memory";
  }
  if (typeof source.handle === "function") return "handles";
  if (["stat", "list", "read"].every((m) => typeof source[m] === "function")) {
    // A writable mount served by path needs every method that changes a file, so one left out
    // is refused before any run, as in Python, not met as EPERM by the program.
    const missing = CHANGING_METHODS.filter((m) => typeof source[m] !== "function");
    if (writable && missing.length > 0) {
      throw invalid(`writable mount '${sandboxPath}' needs the handlers ${missing.join(", ")}`);
    }
    return "paths";
  }
  throw invalid(
    `mount '${sandboxPath}' needs a MemorySource, the handlers stat, list and read, or a handle function`
  );
}

// A mount served by open handle: the caller's function answers each request.
class HandleAdapter {
  constructor(handle) {
    this.handle = handle;
  }

  // A returned `Errno`, from any copy of the library, is that error, as from a path provider's
  // function.
  dispatchSync(req) {
    const { request, answer } = requestFor(req, Object.prototype);
    if (answer) return answer;
    const reply = blockingCall("handle", () => this.handle(request));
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
      `handle: returned ${described(reply)} for ${kind}. ${CHANGE_MAY_STAND} ${RETURN_NOTHING}`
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
// carries, read once: a read's bytes as a Buffer, and a link's target as text.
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

// A read's bytes as the Buffer the addon copies them from: a view, with no copy, of the bytes a
// Buffer or a Uint8Array of any realm shows, since a Buffer is what `fs.readSync` fills, or an
// array of whole numbers from 0 to 255. Anything else is a fault that names what came, a Proxy
// over a Uint8Array among them.
function byteValues(bytes) {
  const refused = (what) => providerFault(`handle: ReadAt's Bytes is ${BYTES_TAKEN}, not ${what}`);
  if (typedArrayName.call(bytes) === "Uint8Array") {
    try {
      const { buffer, offset, length } = viewedRange(bytes, "ReadAt's Bytes");
      return Buffer.from(buffer, offset, length);
    } catch (err) {
      throw providerFault(`handle: ${errorMessageOf(err)}`);
    }
  }
  if (!Array.isArray(bytes)) {
    if (bytes === null || typeof bytes !== "object") throw refused(described(bytes));
    const named = refusedKind(bytes, "Uint8Array");
    throw refused(named.startsWith("an ") ? named : `an object of type ${shortened(String(named))}`);
  }
  // A hole is no byte, and never one a change to `Array.prototype` lends.
  try {
    const length = bytes.length;
    const out = Buffer.allocUnsafe(length);
    for (let i = 0; i < length; i++) {
      if (!Object.hasOwn(bytes, i)) throw refused(`an array with a hole at item ${i}`);
      const byte = bytes[i];
      if (!Number.isInteger(byte) || byte < 0 || byte > 255) {
        throw refused(`an array whose item ${i} is ${described(byte)}`);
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
  if (typeof text !== "string") throw providerFault(`handle: ${what} is text, not ${described(text)}`);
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
      throw providerFault(`handle: a DirPage entry is { name, ino, file_type }, not ${described(entry)}`);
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
    const what = described(typeof given === "string" ? name : given);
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
  if (keys.length === 0) return described(reply);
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
// word. A count that is no number is refused by its field and its type. `wire` is the reply's
// copy, of plain values alone, so reading it never throws. A reply of another shape is the
// addon's to refuse.
function checkHandleStat(wire, tag) {
  const value = ownValue(wire, tag);
  if (tag === "Opened" && isWireObject(value)) {
    refuseOtherHandleKeys(value, OPENED_KEYS, "an Opened");
    refuseOtherTypes(value, ["handle"], "Opened");
  }
  const st = tag === "Opened" ? ownValue(value, "stat") : value;
  if (isWireObject(st)) {
    refuseOtherHandleKeys(st, HANDLE_STAT_KEYS, "a stat");
    refuseOtherTypes(st, STAT_COUNTS, tag === "Opened" ? "Opened.stat" : "Stat");
  }
}

// The counts of a handle provider's stat.
const STAT_COUNTS = [...HANDLE_STAT_KEYS].filter((key) => key !== "file_type");

// Refuse each count of `value`, a part of a reply's copy that `what` names, that is no number and
// no BigInt, which the copy holds as an object of its digits. The copy refuses a number that is
// no count.
function refuseOtherTypes(value, counts, what) {
  for (const key of counts) {
    const count = ownValue(value, key);
    if (count === undefined || typeof count === "number" || ownValue(count, "$bigint") !== undefined) continue;
    throw providerFault(`handle: ${what}.${key} is a count, not ${described(count)}`);
  }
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
      `handle: returned ${described(reply)} for Write. ${CHANGE_MAY_STAND} Answer { Written: n }, ` +
        "n the bytes it wrote, or an Errno."
    );
  }
  const whole =
    (typeof count === "number" && Number.isInteger(count)) || typeof count === "bigint"
      ? count >= 0 && count <= given
      : false;
  if (!whole) {
    throw providerFault(
      `handle: Write's count was ${described(count)}. ${CHANGE_MAY_STAND} Answer a whole number of bytes ` +
        `from 0 to ${given}.`
    );
  }
}

function badAnswer(what) {
  return providerFault(`bad answer: ${what}`);
}

// A fault for an exception the library's own reading of a provider's value raised: a getter, a
// proxy's trap, a `toJSON`, or an iterator that throws. Whatever it is, the program gets EIO.
function readingFault(err, prefix = "") {
  if (madeHere(err)) return err;
  return providerFault(`${prefix}${describeError(err)}`);
}

// What a provider threw, as the library's own error: one that names an errno is that answer, and
// any other, or one whose code cannot be read, is a fault. The copy is read once, here.
function thrownBy(err, prefix = "") {
  if (madeHere(err)) return err;
  const code = codeOf(err);
  if (Object.hasOwn(Errno, code)) return fsErr(errorMessageOf(err), code);
  const unknown = unknownErrno(err);
  const named = unknown === undefined ? "" : `${unknownWords(unknown)}: `;
  return providerFault(`${prefix}${named}${describeError(err)}`);
}

// An errno of a later version of the library, or one of the host system's that no file call
// gives, as a fault names it.
function unknownWords(name) {
  return `the errno ${shortened(name)}, which this version of wasiverse does not know`;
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

// What `call`, a call of the provider's function `name`, returns to a blocking run, a session's
// blocking turn, or a session's close, none of which can wait for a promise. What it throws
// comes back with `prefix` before a fault's reason. A promise is the mount's fault for that
// call, and its rejection is caught here, so it never fires as an unhandled one, which ends a
// host process that has no handler for it. Any other thenable is a fault too, and its `then` is
// never called: calling it may start the work it stands for, after the program was told EIO.
function blockingCall(name, call, prefix) {
  let value;
  try {
    value = call();
  } catch (err) {
    throw thrownBy(err, prefix);
  }
  const then = thenOf(value);
  if (!then) return value;
  if (isPromise(value)) {
    try {
      Reflect.apply(then, value, [undefined, () => {}]);
    } catch {
      // A `then` that throws has no rejection to catch.
    }
  }
  throw providerFault(`${name}: returned a promise, and a blocking run cannot wait for one: use runAsync`);
}

// The value a reply settles to. Its `then` is read once, so a getter cannot answer twice.
function settled(reply) {
  const then = thenOf(reply);
  if (!then) return reply;
  return new Promise((resolve, reject) => Reflect.apply(then, reply, [resolve, reject]));
}

// A copy of a request as the engine wrote it, with each object's prototype `proto`. Each field
// has one type whatever its size: a time in nanoseconds, tagged by the addon, is a BigInt, and
// every other count is a number. A write's bytes come from the addon as a Buffer of their own.
function copyRequest(value, proto) {
  if (value === null || typeof value !== "object" || Buffer.isBuffer(value)) return value;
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
// from a change to `Object.prototype`.
function requestFor(req, proto) {
  const request = copyRequest(req, proto);
  const kind = Object.keys(request)[0];
  const p = request[kind];
  if (kind === "ReadAt" && typeof p.offset === "bigint") return { answer: { Bytes: Buffer.alloc(0) } };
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

// A reply as the addon reads it: a copy of its plain values. Every number in one is a count, and
// one that is no count is the mount's fault, in words that name its field. A BigInt goes as
// `{"$bigint": "<digits>"}`, since JSON holds none. A function, a symbol, or a reply nested past
// any reply's depth is the mount's fault too, and so is any value the addon cannot read, so no
// answer of a mount can end the run or the process. Any exception the copy raises is the mount's
// fault.
function toWire(value) {
  // The keys and places that lead to the value being copied.
  const trail = [];
  const copy = (value) => {
    if (trail.length > 16) throw badAnswer("nested too deep");
    switch (typeof value) {
      case "number":
      case "bigint": {
        // A reply that is one number has no field, and is refused as a reply of another variant.
        const why = trail.length > 0 ? notACount(value, fieldOf(trail)) : null;
        if (why !== null) throw providerFault(`handle: ${fieldOf(trail)}${why}`);
        return typeof value === "bigint" ? { $bigint: bigDigits(value) } : value;
      }
      case "string":
      case "boolean":
        return value;
      case "object": {
        if (value === null) return null;
        if (Array.isArray(value)) {
          // A hole is no value, not a zero: an array of bytes with one is the mount's fault.
          const length = value.length;
          const out = new Array(length);
          for (let i = 0; i < length; i++) {
            if (!Object.hasOwn(value, i)) throw badAnswer("an array with a hole");
            trail.push(i);
            out[i] = copy(value[i]);
            trail.pop();
          }
          return out;
        }
        // A key is copied as it is, onto an object with no prototype, so a key named `__proto__`
        // is a key like any other. A key that is not well-formed text cannot be sent, and the reply
        // is the mount's fault; a key changed to make it so could be read as another.
        const out = Object.create(null);
        for (const [key, item] of Object.entries(value)) {
          if (!key.isWellFormed()) throw badAnswer("a key holds a lone surrogate");
          if (item === undefined) continue;
          trail.push(key);
          out[key] = copy(item);
          trail.pop();
        }
        return out;
      }
      default:
        throw badAnswer(`a ${typeof value}`);
    }
  };
  try {
    return copy(value);
  } catch (err) {
    throw readingFault(err, "bad answer: it cannot be read: ");
  }
}

// A field of a reply as a fault names it, such as `DirPage.entries[3].ino`.
function fieldOf(trail) {
  return shortened(trail.map((key) => (typeof key === "number" ? `[${key}]` : `.${key}`)).join("").slice(1));
}

// What keeps `value` from being a count of a mount's answer, a whole number from 0 to 2^64 - 1, in
// words that follow the field's name, or null for a count. A number past 2^53 - 1 may be another
// than the one the mount meant, so a larger count is given as a BigInt. An open's handle has no
// larger one, since every later request carries it as a number.
function notACount(value, field) {
  if (typeof value === "bigint") {
    return value >= 0n && value <= U64_MAX ? null : ` is from 0 to 2^64 - 1, not ${described(value)}`;
  }
  if (typeof value !== "number") return ` is a count, not ${described(value)}`;
  if (!Number.isInteger(value) || value < 0) return ` is a whole number from 0, not ${described(value)}`;
  if (value <= LAST_COUNT) return null;
  const instead = field === "Opened.handle" ? "Give a smaller one." : "Give it as a BigInt.";
  return ` is ${described(value)}, past 2^53 - 1, where a number is not exact. ${instead}`;
}

// A path's inode number, from the SHA-256 of the path: its low 53 bits, little-endian, or 1 where
// those are 0. A number holds an integer exactly up to 53 bits, and Python computes the same.
function digestIno(digest) {
  return (digest[6] & 0x1f) * 2 ** 48 + digest.readUIntLE(0, 6) || 1;
}

function pathIno(pathKey) {
  return digestIno(crypto.createHash("sha256").update(pathKey, "utf8").digest());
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
  const shown = typeof kind === "string" ? quotedShort(kind) : described(kind);
  throw new TypeError(`${what}'s kind is "file" or "dir", not ${shown}`);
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

// One page of a folder's listing, from where the cursor stands. Only the page's own entries are
// checked and given their inode numbers, each hashed from its path, so a long listing is paid
// for a page at a time, and a listing of n names costs n hashes however many pages it takes.
function buildDirPage(listing, cursor, maxEntries, inoOf) {
  const start = cursor ? Number(cursor) || 0 : 0;
  const end = Math.min(start + maxEntries, listing.length);
  const entries = listing.checkedPage(start, end).map((entry) => ({
    name: entry.name,
    file_type: isDirKind(entry) ? "Directory" : "RegularFile",
    ino: inoOf(entry.name),
  }));
  return { DirPage: { entries, next_cursor: end < listing.length ? String(end) : null } };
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
    const why = copy[key] === undefined ? null : notACount(copy[key]);
    if (why !== null) throw new TypeError(`a stat's ${key}${why}`);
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
      throw providerFault("stat: bad answer: the root is a file");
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
  if (errnoBrand(value) !== undefined) throw providerFault(`${name}: returned ${unknownWords(errnoBrand(value))}`);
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
  return Object.hasOwn(Errno, text) && errnoName(Errno[text]) !== undefined;
}

// A fault of the provider's, whose message is the reason the record keeps.
function providerFault(reason) {
  return Object.assign(fsErr(reason, "EIO"), { [FAULT]: true });
}

// An adapter's own answer as the addon reads it. A read's bytes go to the addon as the Buffer
// they are, and it copies them before the file can change.
function replyOf(value) {
  return Buffer.isBuffer(value.Bytes) ? value : toWire(value);
}

// Whether `p` is `pathKey` or a path under it.
function isUnder(p, pathKey) {
  return p.startsWith(pathKey) && (p.length === pathKey.length || p[pathKey.length] === "/");
}

// The folder that holds `pathKey`, a path of the mount.
function parentOf(pathKey) {
  const at = pathKey.lastIndexOf("/");
  return at <= 0 ? "/" : pathKey.slice(0, at);
}

// How many entries a listing's first check reads, as many as the engine asks for in a page.
const FIRST_ENTRIES = 256;

// A listing, as Python takes one: an array of entries, each a name and a kind and no other key.
// A name is the program's own name for the file. It is not empty, `.`, or `..`, holds no `/` and
// no NUL, is whole UTF-16, is at most 255 bytes as UTF-8, and is in the listing once. Each entry
// is read as a stat is, by its own keys alone, and the listing keeps those copies. A hole in the
// array is no entry, and never one a change to `Object.prototype` lends.
//
// The array is copied when it comes, so a provider may go on with its own. Its entries are checked
// in their order as pages reach them, since checking a long listing at once would hold the event
// loop, and one that is wrong is the mount's fault at the page that holds it.
class Listing {
  constructor(items) {
    if (!Array.isArray(items)) throw new TypeError(`a listing is an array of entries, not ${described(items)}`);
    this.length = items.length;
    this.items = new Array(this.length);
    for (let i = 0; i < this.length; i++) if (Object.hasOwn(items, i)) this.items[i] = items[i];
    this.names = new Set();
    this.checked = 0;
    this._checkTo(Math.min(this.length, FIRST_ENTRIES));
  }

  // The entries from `start` up to `end`, checked, as every one before them is.
  checkedPage(start, end) {
    this._checkTo(end);
    return this.items.slice(start, end);
  }

  _checkTo(end) {
    for (; this.checked < end; this.checked += 1) {
      this.items[this.checked] = this._checkedEntry(this.checked);
    }
  }

  _checkedEntry(i) {
    if (!Object.hasOwn(this.items, i)) throw new TypeError("a listing with a hole has no entry there");
    const raw = this.items[i];
    if (raw === null || typeof raw !== "object" || Array.isArray(raw)) {
      throw new TypeError(`a listing's entry is { name, kind }, not ${described(raw)}`);
    }
    const entry = own(raw, "a listing's entry");
    refuseOtherKeys(entry, ENTRY_KEYS, "a listing's entry");
    isDirKind(entry, "a listing's entry");
    const name = entry.name;
    if (typeof name !== "string") {
      throw new TypeError(`a listing's entry has a name that is text, not ${described(name)}`);
    }
    if (
      name === "" ||
      name === "." ||
      name === ".." ||
      name.includes("/") ||
      name.includes("\0") ||
      !name.isWellFormed() ||
      Buffer.byteLength(name, "utf8") > 255 ||
      this.names.has(name)
    ) {
      throw new TypeError(`a listing's entry has the name ${quotedShort(name)}`);
    }
    this.names.add(name);
    return entry;
  }
}

const checkedList = (items) => new Listing(items);

// The most folders deep a name may lead before a file that moves is given a new one. No path a
// program can spell is as deep, so only a file moved into place after place reaches it.
const DEEPEST_NAME = 2048;

// One part of a name files go by, under the parts before it. It is kept while a file goes by the
// name it ends, or by a longer one that begins with it.
class NamePart {
  constructor(over, part) {
    this.over = over;
    this.part = part;
    this.parts = new Map();
    // How many entries, open files, and longer names keep this one.
    this.held = 0;
    this.deep = over === null ? 0 : over.deep + 1;
    // The hash of the whole name to here, so a number costs what comes after it alone.
    this.hashed = over === null ? crypto.createHash("sha256") : over.hashed.copy().update(`/${part}`, "utf8");
    // The entry that waits for a file, at the path whose own name this is.
    this.waits = null;
    // How many names were made from this one for other files at its path.
    this.copies = 0;
  }

  // The number of the file whose name is this one with `rest` after it.
  number(rest = "") {
    return digestIno(this.hashed.copy().update(rest, "utf8").digest());
  }

  // The name that is this one with `rest` after it, if a file goes by it or under it, or null.
  find(rest) {
    let name = this;
    for (const part of rest.split("/").slice(1)) {
      name = name.parts.get(part);
      if (name === undefined) return null;
    }
    return name;
  }
}

// One part of a path that has an entry, or that leads to one. The entry gives the file there a
// name that is not the path's own. `own` is the path's own name while the entry waits for a file.
// An entry made for a path with no file is dropped once that name is free.
class Spot {
  constructor(over, part) {
    this.over = over;
    this.part = part;
    this.spots = new Map();
    this.name = null;
    this.own = null;
  }
}

// Gives each file one number for as long as the program can tell it apart: across a rename of the
// file or of a folder over it, and while it is open after its path is gone.
//
// A number is a hash of the file's name, which is the path it was first seen at. So a file that
// never moves needs no entry here, and neither does what is under a folder that moved: it goes by
// the folder's name. An entry is held for a file or a folder that moved, and for a path whose own
// name a file that moved or an open file still goes by. It is dropped once no file and no open
// file needs it.
//
// Names and paths are each a tree of their parts, so a program that moves one folder over and over
// costs each call no more than the parts of its own path.
class Inodes {
  constructor() {
    this._names = new NamePart(null, "");
    this._spots = new Spot(null, "");
    this._renewed = 0;
    // Each open file's path, `null` once it has none, and its name.
    this._open = new Map();
  }

  // How many entries, names, and open files the table holds.
  get size() {
    const under = (map, key) => [...map.values()].reduce((sum, one) => sum + 1 + under(one[key], key), 0);
    return under(this._spots.spots, "spots") + under(this._names.parts, "parts") + this._open.size;
  }

  // The number of the file at `path`, which is there.
  of(path) {
    const [name, rest] = this._name(path, true);
    return name === this._names ? pathIno(rest) : name.number(rest);
  }

  // The number of the file at `path`, which `handle` now holds open.
  opened(handle, path) {
    this.closed(handle);
    const name = this._keep(...this._name(path, true));
    this._open.set(handle, { path, name });
    return name.number();
  }

  // The number of `entry` in the folder `handle` holds open.
  inOpen(handle, entry) {
    const { path, name } = this._open.get(handle);
    if (path === null) return name.number(`/${entry}`);
    return this.of(`${path === "/" ? "" : path}/${entry}`);
  }

  closed(handle) {
    const held = this._open.get(handle);
    if (held === undefined) return;
    this._open.delete(handle);
    this._letGo(held.name);
  }

  // The file or the empty folder at `path` was removed.
  removed(path) {
    this._leave(path);
    this._settle(path);
  }

  // What was at `src` is now at `dst`, in place of what was there.
  renamed(src, dst) {
    if (src === dst) return;
    let [name, rest] = this._name(src, true);
    if (name.deep + rest.split("/").length - 1 > DEEPEST_NAME) {
      // Nothing else goes by a name with a NUL, which no path can hold.
      this._renewed += 1;
      [name, rest] = [this._names, `/\0${this._renewed}`];
    }
    // Held while its entry moves, so the name is not given to a file made at `src` later.
    name = this._keep(name, rest);
    this._leave(dst);
    let moved = this._cut(src);
    for (const held of this._open.values()) {
      if (held.path !== null && isUnder(held.path, src)) held.path = dst + held.path.slice(src.length);
    }
    const [ownName, ownRest] = this._name(dst, false);
    const isOwn = ownName.find(ownRest) === name;
    if (moved === null && !isOwn) moved = new Spot(null, "");
    if (moved !== null) {
      const before = moved.name;
      moved.name = null;
      if (!isOwn) {
        name.held += 1;
        moved.name = name;
      }
      if (moved.name !== null || moved.spots.size > 0) this._graft(dst, moved);
      if (before !== null) this._letGo(before);
    }
    this._settle(src);
    this._letGo(name);
  }

  // What the file at `path` goes by: the name of the nearest entry over it, and the rest of the
  // path after it. With `used`, a file is there.
  _name(path, used) {
    let spot = this._spots;
    if (spot.spots.size === 0) return [this._names, path];
    let nearest = null;
    let [name, rest] = [this._names, path];
    let at = 0;
    for (const part of path.split("/").slice(1)) {
      spot = spot.spots.get(part);
      if (spot === undefined) break;
      at += 1 + part.length;
      if (spot.name !== null) [nearest, name, rest] = [spot, spot.name, path.slice(at)];
    }
    if (used && nearest !== null && nearest.own !== null) {
      nearest.own.waits = null;
      nearest.own = null;
    }
    return [name, rest];
  }

  // Take the entries at `path` and under it out of the tree, as they are.
  _cut(path) {
    let spot = this._spots;
    for (const part of path.split("/").slice(1)) {
      spot = spot.spots.get(part);
      if (spot === undefined) return null;
    }
    this._prune(spot);
    return spot;
  }

  // Take `spot` out of the tree, and each part over it that then leads to no entry.
  _prune(spot) {
    while (spot.over !== null) {
      const { over } = spot;
      over.spots.delete(spot.part);
      spot.over = null;
      if (over.spots.size > 0 || over.name !== null) return;
      spot = over;
    }
  }

  // Put `spot`, which is in no tree, at `path`, which has no entry at it or under it.
  _graft(path, spot) {
    const folders = path.split("/").slice(1);
    spot.part = folders.pop();
    let over = this._spots;
    for (const part of folders) {
      let under = over.spots.get(part);
      if (under === undefined) over.spots.set(part, (under = new Spot(over, part)));
      over = under;
    }
    over.spots.set(spot.part, spot);
    spot.over = over;
  }

  // No file is at `path` or under it any more, but for those held open.
  _leave(path) {
    for (const held of this._open.values()) {
      if (held.path !== null && isUnder(held.path, path)) held.path = null;
    }
    const left = this._cut(path);
    const under = left === null ? [] : [left];
    const names = [];
    while (under.length > 0) {
      const spot = under.pop();
      under.push(...spot.spots.values());
      if (spot.name !== null) names.push(spot.name);
      if (spot.own !== null) spot.own.waits = null;
      spot.name = spot.own = null;
    }
    for (const name of names) this._letGo(name);
  }

  // Give `path`, which has no file and no entry, a name of its own for a file made there later,
  // while another file goes by the one it would have.
  _settle(path) {
    const [name, rest] = this._name(path, false);
    const taken = name.find(rest);
    if (taken === null || taken.over === null) return;
    const beside = taken.over;
    let part;
    do {
      taken.copies += 1;
      part = `${taken.part}\0${taken.copies}`;
    } while (beside.parts.has(part));
    const spot = new Spot(null, "");
    spot.name = this._keep(beside, `/${part}`);
    spot.own = taken;
    taken.waits = spot;
    this._graft(path, spot);
  }

  // The name that is `name` with `rest` after it, kept for one more.
  _keep(name, rest) {
    for (const part of rest.split("/").slice(1)) {
      let under = name.parts.get(part);
      if (under === undefined) {
        name.parts.set(part, (under = new NamePart(name, part)));
        name.held += 1;
      }
      name = under;
    }
    name.held += 1;
    return name;
  }

  // Keep `name` for one fewer. Each part no file goes by any more is dropped, with the entry that
  // waits at the path whose own name it was.
  _letGo(name) {
    const going = [name];
    while (going.length > 0) {
      for (let free = going.pop(); free !== null; free = free.over) {
        free.held -= 1;
        if (free.held > 0 || free.over === null) break;
        free.over.parts.delete(free.part);
        const spot = free.waits;
        if (spot === null) continue;
        free.waits = null;
        spot.own = null;
        if (spot.name !== null) going.push(spot.name);
        spot.name = null;
        if (spot.spots.size === 0) this._prune(spot);
      }
    }
  }
}

class PathMountAdapter {
  constructor(handlers, writable, budget) {
    this.h = handlers;
    this.writable = Boolean(writable);
    this.budget = budget;
    this.nextHandle = 1;
    this.handles = new Map();
    this.inodes = new Inodes();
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
      if (namedErrno(err) === "NoEnt") return null;
      throw err;
    }
  }

  // The answer for a path `stat` found missing: its folder's, or ENOENT.
  *_missing(pathKey) {
    yield* this._parentIsFolder(pathKey);
    throw fsErr("missing", "ENOENT");
  }

  // Call the provider's method `name`, and check its answer.
  _ask(name, args, check = (v) => v) {
    const value = blockingCall(name, () => this.h[name](...args), `${name}: `);
    return readAnswer(name, value, check);
  }

  async _askAsync(name, args, check = (v) => v) {
    let value;
    try {
      value = await settled(this.h[name](...args));
    } catch (err) {
      throw thrownBy(err, `${name}: `);
    }
    return readAnswer(name, value, check);
  }

  // A removed file's open handles keep their bytes for the program but are not written back,
  // so a close does not bring the file back.
  _letWritesGo(pathKey) {
    for (const h of this.handles.values()) {
      if (!isUnder(h.path, pathKey)) continue;
      h.removed = true;
      h.dirty = false;
    }
  }

  _markRemoved(pathKey) {
    this.inodes.removed(pathKey);
    this._letWritesGo(pathKey);
  }

  // An open file that is renamed takes its writes to its new name. A file the rename replaced
  // is gone, as if removed.
  _markRenamed(oldPath, newPath) {
    this.inodes.renamed(oldPath, newPath);
    this._letWritesGo(newPath);
    for (const h of this.handles.values()) {
      if (!h.removed && isUnder(h.path, oldPath)) h.path = newPath + h.path.slice(oldPath.length);
    }
  }

  _requireHandle(id) {
    const h = this.handles.get(id);
    if (!h) throw fsErr("bad handle", "EBADF");
    return h;
  }

  // The open file `id` names, for a change to its bytes. A file is open for writing only where
  // the mount is writable.
  _changeable(id) {
    const h = this._requireHandle(id);
    if (!h.writable) throw fsErr("read-only", "EPERM");
    return h;
  }

  // The open file's bytes changed, which a sync or a close writes unless the file was removed.
  _changed(h) {
    h.held = h.bytes.length;
    h.dirty = !h.removed;
    h.stat.size = h.bytes.length;
  }

  _reserveHandleBytes(oldHeld, newHeld) {
    if (!this.budget.tryAdjust(oldHeld, newHeld)) {
      throw fsErr("staged size exceeds run-wide limit", "EFBIG");
    }
  }

  // `buf` is the file's bytes, which may be the provider's, and is never changed in place.
  _registerOpened(pathKey, st, buf, fdFlags, wantWrite) {
    const isDir = isDirKind(st);
    this._reserveHandleBytes(0, buf.length);
    const id = this.nextHandle++;
    const statObj = makeStat({ ...st, size: buf.length }, this.inodes.opened(id, pathKey));
    this.handles.set(id, {
      path: pathKey,
      isDir,
      writable: Boolean(wantWrite && this.writable),
      append: Boolean(fdFlags && fdFlags.append),
      bytes: new StagedBytes(buf, pathKey),
      held: buf.length,
      dirty: false,
      removed: false,
      stat: statObj,
      listing: null,
    });
    return { Opened: { handle: id, stat: statObj } };
  }

  _dispatchLocal(kind, p) {
    if (kind === "ReadAt") {
      const h = this._requireHandle(p.handle);
      if (h.isDir) throw fsErr("is a directory", "EISDIR");
      const start = Math.min(Number(p.offset) || 0, h.bytes.length);
      const end = Math.min(start + Number(p.max_bytes || 0), h.bytes.length);
      return { Bytes: h.bytes.read(start, end) };
    }
    if (kind === "Write") {
      const h = this._changeable(p.handle);
      const chunk = p.data;
      const isAppend = p.target === "Append" || h.append;
      const offset = isAppend
        ? h.bytes.length
        : Number(p.target && p.target.At !== undefined ? p.target.At : 0);
      if (!Number.isSafeInteger(offset) || offset < 0) {
        throw fsErr("invalid write offset", "EINVAL");
      }
      this._reserveHandleBytes(h.held, Math.max(h.bytes.length, offset + chunk.length));
      h.bytes.write(chunk, offset);
      this._changed(h);
      return { Written: chunk.length };
    }
    if (kind === "SetSize") {
      const h = this._changeable(p.handle);
      const nextSize = Number(p.size);
      if (!Number.isSafeInteger(nextSize) || nextSize < 0) {
        throw fsErr("invalid file size", "EINVAL");
      }
      this._reserveHandleBytes(h.held, nextSize);
      h.bytes.resize(nextSize);
      this._changed(h);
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
    this.inodes = new Inodes();
  }

  // Any exception that is not the library's own was raised by reading a provider's answer, and
  // is the mount's fault.
  dispatchSync(req) {
    const { request, answer } = requestFor(req, null);
    if (answer) return answer;
    try {
      const steps = this._steps(request);
      let next = steps.next();
      while (!next.done) {
        // A blocking run has nothing to let in between two slices of a copy.
        if (next.value === PAUSE) {
          next = steps.next();
          continue;
        }
        let got;
        try {
          got = this._ask(...next.value);
        } catch (err) {
          next = steps.throw(err);
          continue;
        }
        next = steps.next(got);
      }
      return replyOf(next.value);
    } catch (err) {
      throw readingFault(err);
    }
  }

  // `stop` says, by its `now`, that the run was stopped as it waited for this answer. The
  // provider is asked nothing more then.
  async dispatchAsync(req, stop) {
    const { request, answer } = requestFor(req, null);
    if (answer) return answer;
    try {
      const steps = this._steps(request);
      let next = steps.next();
      while (!next.done) {
        if (next.value === PAUSE) await new Promise(setImmediate);
        if (stop?.now) {
          stop.cut = true;
          next = steps.throw(fsErr("interrupted", "ECANCELED"));
          continue;
        }
        if (next.value === PAUSE) {
          next = steps.next();
          continue;
        }
        let got;
        try {
          got = await this._askAsync(...next.value);
        } catch (err) {
          next = steps.throw(err);
          continue;
        }
        next = steps.next(got);
      }
      return replyOf(next.value);
    } catch (err) {
      throw readingFault(err);
    }
  }

  // The answer to a request. It yields each call it makes of the provider, as
  // `[method, args, check]`, and the run, sync or async, makes it and sends back the answer. It
  // yields `PAUSE` between two slices of a long copy.
  *_steps(req) {
    const kind = Object.keys(req)[0];
    const p = req[kind];
    const local = this._dispatchLocal(kind, p);
    if (local !== null) return local;
    if (kind === "StatPath") {
      const pathKey = normMountPath(p.path);
      return { Stat: makeStat(yield ["stat", [pathKey], checkedStatAt(pathKey)], this.inodes.of(pathKey)) };
    }
    if (kind === "Open") return yield* this._openSteps(p);
    if (kind === "Sync") {
      const h = this._requireHandle(p.handle);
      if (h.dirty && this.writable) {
        const bytes = yield* h.bytes.whole();
        yield ["write", [h.path, bytes]];
        h.dirty = false;
      }
      return "Unit";
    }
    if (kind === "Close") {
      const h = this.handles.get(p.handle);
      this.handles.delete(p.handle);
      this.inodes.closed(p.handle);
      if (h) {
        try {
          if (h.dirty && p.commit && this.writable) {
            const bytes = yield* h.bytes.whole();
            yield ["write", [h.path, bytes]];
          }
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
      if (!p.cursor || h.listing === null) h.listing = yield ["list", [h.path], checkedList];
      try {
        return buildDirPage(h.listing, p.cursor, p.max_entries, (name) => this.inodes.inOpen(p.handle, name));
      } catch (err) {
        throw readingFault(err, "list: ");
      }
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
        if (!(create && (exclusive || truncate)) || namedErrno(err) !== "NoEnt") throw err;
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
      const errno = namedErrno(err);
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
function prepareMounts(mounts, options) {
  return reading("mounts", () => preparedMounts(mounts, options));
}

function preparedMounts(mounts, { stdin, what = "a run", limit } = {}) {
  const budget = new StagingBudget(0);
  const served = new Map();
  const native = [];
  const memory = [];
  let fileChars = 0;
  const given =
    mounts === undefined || mounts === null ? [] : itemsOf(mounts, "mounts", "mounts must be an array of Mount");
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
    native.push({ kind: "served", byPath: m.kind === "paths", sandboxPath: m.sandboxPath, writable: m.writable });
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
