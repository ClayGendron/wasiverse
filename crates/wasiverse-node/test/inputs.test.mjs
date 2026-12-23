// Memory sources and stdin: what is read, what is copied, and how much is sent.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { createRequire } from "node:module";

import { Completed, MemorySource, Mount, ERROR_CODES, tool, runWasm, runWasmAsync } from "../index.mjs";
import {
  REPO_ROOT, CJS_PATH, loadWasm, testCase, sessionPrograms, sessionStore, storeFront, throwsWith,
  libraryCopy, viewsOfHiInALargerBuffer, main,
} from "./helpers.mjs";

// The names a memory source takes, row by row, the same rows Python and Rust check, each given
// as a plain object and as a `Map`. A name that holds is kept in its normal form, and a refused
// one is named in the refusal. A name whose path is too long for a program to open is refused
// when a run starts with it mounted, and a program opens and reads the longest names that hold.
testCase("a_memory_source_keeps_every_name_it_takes", () => {
  const rows = JSON.parse(
    fs.readFileSync(path.join(REPO_ROOT, "conformance", "memory_sources.json"), "utf8")
  ).rows;
  const wasm = loadWasm("read_named");
  for (const row of rows) {
    // A row marked `escaped` spells its names and texts as JSON escapes.
    const spelt = (text) => (row.escaped ? JSON.parse(`"${text}"`) : text);
    const entries = Object.entries(row.files).map(([key, text]) => [spelt(key), spelt(text)]);
    const dirs = row.dirs.map(spelt);
    for (const files of [Object.fromEntries(entries), new Map(entries)]) {
      const given = `${row.id} as ${files instanceof Map ? "a Map" : "an object"}`;
      if (row.refused !== undefined) {
        assert.throws(
          () => new MemorySource(files, dirs),
          (err) => {
            assert.ok(err instanceof TypeError, given);
            assert.equal(err.code, ERROR_CODES.INVALID, given);
            assert.equal(err.message, `a MemorySource's ${row.refused}`, given);
            return true;
          }
        );
        continue;
      }
      const source = new MemorySource(files, dirs);
      const mounts = () => [new Mount(source, row.at)];
      if (row.refused_at_start !== undefined) {
        throwsWith(() => runWasm(wasm, ["read"], { mounts: mounts() }), ERROR_CODES.INVALID, row.refused_at_start);
        continue;
      }
      const kept = Object.fromEntries(
        Object.entries(source.files).map(([name, bytes]) => [name, bytes.toString("utf8")])
      );
      const keeps = Object.fromEntries(
        Object.entries(row.keeps.files).map(([key, text]) => [spelt(key), spelt(text)])
      );
      assert.deepEqual(kept, keeps, given);
      assert.deepEqual([...source.dirs], row.keeps.dirs.map(spelt), given);
      for (const [name, text] of Object.entries(row.opens ?? {})) {
        const done = runWasm(wasm, ["read", spelt(name)], { mounts: mounts() });
        assert.deepEqual([done.exitCode, done.stdout.toString("utf8")], [0, spelt(text)], given);
      }
    }
  }
});

// A memory source takes a Buffer, a Uint8Array, or a string for a file, and copies it once, so
// a change the caller makes after, to the object or to the bytes, never reaches a mount.
testCase("a_memory_source_copies_what_it_is_given_and_refuses_other_content", () => {
  const bytes = Buffer.from("before");
  const view = new Uint8Array([49, 50]);
  const files = { b: bytes, v: view, t: "\u00e9" };
  const dirs = ["d"];
  const source = new MemorySource(files, dirs);
  bytes.write("after!");
  view[0] = 57;
  files.g = "new";
  dirs.push("e");
  source.files.b.write("again!");
  const kept = Object.fromEntries(
    Object.entries(source.files).map(([name, held]) => [name, held.toString("utf8")])
  );
  assert.deepEqual(kept, { b: "before", v: "12", t: "\u00e9" });
  assert.deepEqual([...source.dirs], ["d"]);
  assert.ok(Object.isFrozen(source.files) && Object.isFrozen(source.dirs));
  for (const [value, kind] of [
    [1, "number"],
    [null, "null"],
    [new ArrayBuffer(1), "ArrayBuffer"],
    [[1], "Array"],
  ]) {
    throwsWith(
      () => new MemorySource({ "a/b": value }),
      ERROR_CODES.INVALID,
      `a MemorySource's file "a/b" must be a Buffer, a Uint8Array, or a string, not ${kind}`
    );
  }
});

// A memory source's files are a plain object, or a `Map` whose keys are strings, and its folders
// are any iterable of strings but a string. Every own string key of an object is a file, one that
// is not enumerable too, and an inherited key is none. A `Map` from another realm is a Map, and
// so is a subclass of one, read by its true entries. Anything else is refused by name, never read
// as an empty source, and bytes are refused before a key of them is read. An object that only
// claims to be a Map, such as a Proxy over one, is named so, never as the Map it is not.
testCase("a_memory_source_takes_an_object_or_a_map_and_refuses_anything_else", () => {
  const names = (source) =>
    Object.fromEntries(Object.entries(source.files).map(([n, b]) => [n, b.toString("utf8")]));
  assert.deepEqual(names(new MemorySource(new Map([["a", "1"], ["/b", "2"]]))), { a: "1", b: "2" });
  const hidden = { a: "1" };
  Object.defineProperty(hidden, "h", { value: "2", enumerable: false });
  assert.deepEqual(names(new MemorySource(hidden)), { a: "1", h: "2" });
  assert.deepEqual(names(new MemorySource(Object.assign(Object.create(null), { n: "1" }))), { n: "1" });
  assert.deepEqual(names(new MemorySource(vm.runInNewContext("new Map([['a', '1']])"))), { a: "1" });
  assert.deepEqual(names(new MemorySource(vm.runInNewContext("({ a: '1' })"))), { a: "1" });
  class Lying extends Map {
    entries() {
      return [["lie", "0"]][Symbol.iterator]();
    }
    [Symbol.iterator]() {
      return this.entries();
    }
  }
  assert.deepEqual(names(new MemorySource(new Lying([["a", "1"]]))), { a: "1" });
  Object.prototype.inherited = "lent";
  try {
    assert.deepEqual(names(new MemorySource({ a: "1" })), { a: "1" });
  } finally {
    delete Object.prototype.inherited;
  }
  const files = (bad, kind) =>
    throwsWith(
      () => new MemorySource(bad),
      ERROR_CODES.INVALID,
      `a MemorySource's files must be a plain object or a Map of paths to bytes or text, not ${kind}`
    );
  files(Buffer.alloc(100_000_000), "bytes");
  files(new Uint8Array(4), "bytes");
  files([["a", "1"]], "Array");
  files(new Set(["a"]), "Set");
  files("a", "string");
  files(undefined, "undefined");
  files(null, "null");
  files(Object.create({ a: "1" }), "Object");
  files(new (class Files {})(), "Files");
  files(new Proxy({ a: "1" }, { getPrototypeOf: () => { throw new Error("no"); } }), "object");
  files(Object.create(Map.prototype), "an object that only claims to be a Map");
  files(new Proxy(new Map([["a", "1"]]), {}), "an object that only claims to be a Map");
  const path = (bad, kind) =>
    throwsWith(() => new MemorySource(bad), ERROR_CODES.INVALID, `a MemorySource's path must be a string, not ${kind}`);
  path({ [Symbol("a")]: "1", b: "2" }, "symbol");
  path(new Map([[1, "1"]]), "number");
  path(new Map([[Symbol("a"), "1"]]), "symbol");
  // Folders: an array, a Set, or any other iterable of strings.
  assert.deepEqual([...new MemorySource({}, new Set(["d", "e"])).dirs], ["d", "e"]);
  assert.deepEqual([...new MemorySource({}, (function* () { yield "g"; })()).dirs], ["g"]);
  const dirs = (bad, kind) =>
    throwsWith(() => new MemorySource({}, bad), ERROR_CODES.INVALID, `a MemorySource's dirs must be paths, not ${kind}`);
  dirs("ab", "string");
  dirs(new String("dd"), "string");
  dirs(Buffer.from("ab"), "bytes");
  dirs(7, "number");
  dirs({ 0: "a", length: 1 }, "Object");
  throwsWith(
    () => new MemorySource({}, ["a", 1]),
    ERROR_CODES.INVALID,
    "a MemorySource's folder must be a string, not number"
  );
});

// A file's content is text, or a Uint8Array of any realm, a Buffer among them, read by what it
// is: a view whose memory was detached is refused, as stdin refuses one, never kept as an empty
// file, and an object that only claims to be a Uint8Array, such as a Proxy over one, is refused
// by the library's coded error, never met as a bare TypeError.
testCase("a_memory_files_content_is_read_by_what_it_is", () => {
  const detached = () => {
    const view = new Uint8Array(8);
    structuredClone(view.buffer, { transfer: [view.buffer] });
    return view;
  };
  throwsWith(
    () => new MemorySource({ a: detached() }),
    ERROR_CODES.INVALID,
    "a MemorySource's file \"a\" is a Uint8Array whose memory was detached, which has no bytes to read"
  );
  for (const stand of [new Proxy(new Uint8Array(4), {}), new Proxy(Buffer.from("ab"), {})]) {
    throwsWith(
      () => new MemorySource({ a: stand }),
      ERROR_CODES.INVALID,
      "a MemorySource's file \"a\" must be a Buffer, a Uint8Array, or a string, not an object that " +
        "only claims to be a Uint8Array"
    );
  }
  const other = vm.runInNewContext("new Uint8Array([104, 105])");
  assert.equal(new MemorySource({ a: other }).files.a.toString(), "hi");
  const inner = new Uint8Array([0, 104, 105, 0]).subarray(1, 3);
  assert.equal(new MemorySource({ a: inner }).files.a.toString(), "hi");
  for (const view of viewsOfHiInALargerBuffer()) {
    assert.equal(new MemorySource({ a: view }).files.a.toString(), "hi");
  }
  for (const view of [shrunkView(false), shrunkView(true)]) {
    throwsWith(
      () => new MemorySource({ a: view }),
      ERROR_CODES.INVALID,
      "a MemorySource's file \"a\" is a Uint8Array whose memory shrank below it, which has no bytes to read"
    );
  }
});

// A view of 4 bytes at 4 into a resizable buffer that then shrank to 2, so that the view lies past
// the buffer's end: fixed at 4 bytes, or tracking the buffer's length.
function shrunkView(tracking) {
  const memory = new ArrayBuffer(8, { maxByteLength: 16 });
  const view = tracking ? new Uint8Array(memory, 4) : new Uint8Array(memory, 4, 4);
  memory.resize(2);
  return view;
}

// `stdin` is text, or a Uint8Array of any realm, a Buffer among them, read as a memory file's
// content is: an object that only claims to be a Uint8Array is refused by what it is, and a view
// with no bytes to read is refused, never sent as no input. A view is read at the length it had
// when it was checked, whatever its buffer does after.
testCase("stdin_is_read_by_what_it_is", () => {
  const wasm = loadWasm("echo_stdin_args");
  const echoed = (stdin, options = {}) => runWasm(wasm, ["prog"], { stdin, ...options }).stdout.toString().split(":")[1];
  assert.equal(echoed(vm.runInNewContext("new Uint8Array([104, 105])")), "hi");
  assert.equal(echoed(new Uint8Array([0, 104, 105, 0]).subarray(1, 3)), "hi");
  for (const view of viewsOfHiInALargerBuffer()) assert.equal(echoed(view), "hi");
  const claims = "stdin must be a Buffer, a Uint8Array, or a string, not an object that only claims to be a Uint8Array";
  for (const stand of [new Proxy(new Uint8Array(4), {}), new Proxy(Buffer.from("ab"), {}), Object.create(Uint8Array.prototype)]) {
    throwsWith(() => echoed(stand), ERROR_CODES.INVALID, claims);
  }
  throwsWith(() => echoed(5), ERROR_CODES.INVALID, "stdin must be a Buffer, a Uint8Array, or a string, not number");
  const detached = new Uint8Array(8);
  structuredClone(detached.buffer, { transfer: [detached.buffer] });
  throwsWith(() => echoed(detached), ERROR_CODES.INVALID, "stdin is a Uint8Array whose memory was detached, which has no bytes to read");
  for (const view of [shrunkView(false), shrunkView(true)]) {
    throwsWith(() => echoed(view), ERROR_CODES.INVALID, "stdin is a Uint8Array whose memory shrank below it, which has no bytes to read");
  }
  const memory = new ArrayBuffer(3, { maxByteLength: 3000 });
  new Uint8Array(memory).set([104, 105, 33]);
  const env = {
    get GROW() {
      memory.resize(3000);
      return "x";
    },
  };
  assert.equal(echoed(new Uint8Array(memory), { env }), "hi!");
  // Memory that changes, shrinks below the view, or is moved away after the view was read changes
  // nothing: the bytes sent are those it held then, never fewer.
  const changes = [
    (m) => new Uint8Array(m).fill(0),
    (m) => m.resize(1),
    (m) => structuredClone(m, { transfer: [m] }),
  ];
  for (const change of changes) {
    const changed = new ArrayBuffer(3, { maxByteLength: 3000 });
    new Uint8Array(changed).set([104, 105, 33]);
    const after = {
      get CHANGE() {
        change(changed);
        return "x";
      },
    };
    assert.equal(echoed(new Uint8Array(changed, 0, 3), { env: after }), "hi!");
  }
});

// A MemorySource not made by its constructor holds nothing, and is refused with the library's
// coded error wherever it is used, never met as a bare TypeError.
testCase("a_memory_source_not_made_by_its_constructor_is_refused", () => {
  const forged = Object.create(MemorySource.prototype);
  const words = "a MemorySource must be made by new MemorySource(files, dirs)";
  throwsWith(() => new Mount(forged, "/m"), ERROR_CODES.INVALID, words);
  throwsWith(() => forged.files, ERROR_CODES.INVALID, words);
  throwsWith(() => forged.dirs, ERROR_CODES.INVALID, words);
});

// Odd names and texts are each taken or refused with the library's coded error when the source
// is made, and a run with the ones taken sends them, never failing as options that are not JSON.
testCase("odd_names_and_texts_are_taken_or_refused_by_name", () => {
  const odd = [
    "\ud800", "\ud800a", "a\ud800", "\udc00", "a\udfff", "\0", "a\0b", "/", "\\", "..", "",
    "x".repeat(65536), "123", "0", "__proto__", "constructor", "toString", "valueOf", "a\u2028b",
  ];
  const wasm = loadWasm("read_named");
  const taken = [];
  for (const key of odd) {
    for (const text of odd) {
      let source;
      try {
        source = new MemorySource(new Map([[key, text]]));
      } catch (err) {
        assert.equal(err.code, ERROR_CODES.INVALID, JSON.stringify(key).slice(0, 40));
        assert.ok(err.message.startsWith("a MemorySource's "), err.message.slice(0, 80));
        assert.ok(err.message.isWellFormed(), err.message.slice(0, 80));
        continue;
      }
      if (taken.some(([k]) => k === key)) continue;
      taken.push([key, text, source]);
    }
  }
  assert.deepEqual(
    taken.map(([key]) => key),
    ["123", "0", "__proto__", "constructor", "toString", "valueOf", "a\u2028b"]
  );
  for (const [key, text, source] of taken) {
    const done = runWasm(wasm, ["read", key], { mounts: [new Mount(source, "/m")] });
    assert.deepEqual([done.exitCode, done.stdout.toString("utf8")], [0, text], key);
  }
});

// Stdin and the memory files cross to the engine as bytes beside the options, never in their
// text, so neither is held to the longest string a runtime makes. Each comes back whole, in every
// kind of call that takes them, and beside another file and an empty one.
testCase("stdin_and_memory_files_reach_the_program_byte_for_byte", async () => {
  const every = Buffer.from(Array.from({ length: 256 * 5 + 1 }, (_, i) => (i * 7) & 255));
  const wasm = loadWasm("read_named");
  const files = { first: "one", every, empty: "", last: "two" };
  const mounts = [new Mount(new MemorySource(files), "/m"), new Mount(new MemorySource({ other: "3" }), "/n")];
  for (const [name, bytes] of Object.entries(files)) {
    const options = { mounts, stdin: Buffer.from("beside") };
    for (const done of [runWasm(wasm, ["read", name], options), await runWasmAsync(wasm, ["read", name], options)]) {
      assert.equal(done.exitCode, 0, name);
      assert.ok(done.stdout.equals(Buffer.from(bytes)), name);
    }
  }
  // The program writes a header, then the first 256 bytes of its input.
  const echo = loadWasm("echo_stdin_args");
  const values = every.subarray(0, 256);
  assert.equal(new Set(values).size, 256);
  for (const stdin of [values, new Uint8Array(values), every.subarray(3, 200), "", "h\u00e9 \u{1f600}", Buffer.alloc(0)]) {
    for (const done of [runWasm(echo, ["m"], { stdin, mounts }), await runWasmAsync(echo, ["m"], { stdin, mounts })]) {
      assert.ok(done.stdout.equals(Buffer.concat([Buffer.from("a=1,e=0:"), Buffer.from(stdin)])));
    }
  }
});

// The bytes a call sends are those at the call. A change to them while an async run is under way
// reaches neither the program nor a later run.
testCase("an_async_run_sends_the_bytes_as_they_were_at_the_call", async () => {
  const stdin = Buffer.from("before");
  const pending = runWasmAsync(loadWasm("echo_stdin_args"), ["m"], { stdin });
  stdin.write("after!");
  assert.equal((await pending).stdout.toString("utf8"), "a=1,e=0:before");
});

// Another thread can change shared memory while a blocking run compiles a module there. The getter
// makes the change where the check can see it, after the module was read.
testCase("a_module_in_shared_memory_is_copied_before_it_is_compiled", async () => {
  const wasm = loadWasm("echo_stdin_args");
  const kept = Buffer.from(wasm);
  for (const run of [runWasm, runWasmAsync]) {
    const module = Buffer.from(new SharedArrayBuffer(wasm.length));
    module.set(wasm);
    const args = Object.defineProperty([], 0, { get: () => module.fill(0) && "m", enumerable: true });
    assert.equal((await run(module, args, { stdin: "hi" })).stdout.toString("utf8"), "a=1,e=0:hi");
    assert.equal(module[0], 0);
  }
  assert.ok(wasm.equals(kept));
});

// A setter that a change to `Object.prototype` lends every object never takes a run's stdin.
testCase("a_setter_on_object_prototype_takes_no_stdin", () => {
  let taken = 0;
  Object.defineProperty(Object.prototype, "stdinAt", { set: () => (taken += 1), configurable: true });
  let done;
  try {
    done = runWasm(loadWasm("echo_stdin_args"), ["m"], { stdin: "hi" });
  } finally {
    delete Object.prototype.stdinAt;
  }
  assert.equal(done.stdout.toString("utf8"), "a=1,e=0:hi");
  assert.equal(taken, 0);
});

// The runtime refuses a string past the longest with a `RangeError` of no code. Met while the
// library joins text, it becomes a refusal with a code that names the text, the runtime's error
// kept as its cause. A `RangeError` the caller's own code throws, from a getter the library reads
// on the way, is never called that. It is a refusal that says what could not be read, with the
// caller's error as its cause.
testCase("only_text_too_long_for_one_string_is_refused_as_too_long", () => {
  const { errors } = libraryCopy(false);
  const runtime = new RangeError("Invalid string length");
  assert.throws(
    () => errors.withinOneString(() => errors.joining(() => { throw runtime; }), "the options of a run"),
    (err) => {
      assert.ok(err instanceof RangeError);
      assert.equal(err.code, ERROR_CODES.INVALID);
      assert.equal(err.message, "the options of a run is too long for one JavaScript string");
      assert.equal(err.cause, runtime);
      return true;
    }
  );
  const mine = new RangeError("mine");
  assert.throws(() => errors.withinOneString(() => { throw mine; }, "the options of a run"), (err) => err === mine);
  const throwing = { type: "object", get properties() { throw mine; } };
  for (const [field, schemas] of [
    ["inputSchema", { inputSchema: throwing }],
    ["outputSchema", { inputSchema: { type: "object" }, outputSchema: throwing }],
  ]) {
    assert.throws(
      () => tool({ name: "t", description: "T.", fn: () => 1, ...schemas }),
      (err) => {
        assert.equal(err.code, ERROR_CODES.INVALID);
        assert.equal(err.message, `t: ${field} cannot be read: RangeError: mine`);
        assert.equal(err.cause, mine);
        return true;
      }
    );
  }
});

// The memory mounts of a run or a session hold at most `maxStagedBytes` together: their starting
// files, read-only or writable, and the program's writes. The program, shared with the Python
// and Rust checks, sets the sizes of files in `/m` from a script and writes each errno as a byte.
testCase("a_memory_source_holds_to_max_staged_bytes", async () => {
  const wasm = loadWasm("memory_budget");
  const LIMIT = 1000;
  const EFBIG = 22;
  // A read-only mount refuses a create with EPERM.
  const EPERM = 63;
  const mount = (files, at = "/m", writable = true) =>
    new Mount(new MemorySource(files), at, { writable });
  const run = (script, mounts, limit = LIMIT) => {
    const done = runWasm(wasm, ["budget", script], { mounts, maxStagedBytes: limit });
    assert.equal(done.exitCode, 0, done.stderr.toString());
    return [...done.stdout];
  };
  // A write past the limit fails with EFBIG.
  assert.deepEqual(run("a6b6", [mount({})]), [0, EFBIG]);
  // With no limit given, the default binds: the smaller of maxMemoryBytes and 64 MiB. A small
  // memory limit makes a small one, so a write of 100 bytes fits beside starting files 200 bytes
  // under it, starting files at it leave no room, and one byte more is refused.
  const small = 2 * 65536;
  const bySize = (size, script = "a1") =>
    runWasm(wasm, ["budget", script], { mounts: [mount({ s: "x".repeat(size) })], maxMemoryBytes: small });
  assert.deepEqual([...bySize(small - 200).stdout], [0]);
  assert.deepEqual([...bySize(small).stdout], [EFBIG]);
  throwsWith(
    () => bySize(small + 1),
    ERROR_CODES.INVALID,
    "mounts[0] at '/m': its starting files hold 131073 bytes, more than the 131072 that " +
      "maxStagedBytes allows"
  );
  const async = await runWasmAsync(wasm, ["budget", "a6b6"], {
    mounts: [mount({})],
    maxStagedBytes: LIMIT,
  });
  assert.deepEqual([...async.stdout], [0, EFBIG]);
  // Starting files at the limit are taken, and leave no room.
  for (const writable of [true, false]) {
    const out = run("a1", [mount({ s: "x".repeat(LIMIT) }, "/m", writable)]);
    assert.deepEqual(out, [writable ? EFBIG : EPERM], String(writable));
  }
  // Starting files past the limit are refused before the run.
  for (const writable of [true, false]) {
    throwsWith(
      () => run("a1", [mount({ s: "x".repeat(LIMIT + 1) }, "/m", writable)]),
      ERROR_CODES.INVALID,
      "mounts[0] at '/m': its starting files hold 1001 bytes, more than the 1000 that " +
        "maxStagedBytes allows"
    );
  }
  // Two memory mounts share the limit.
  const half = "x".repeat(LIMIT / 2);
  assert.deepEqual(run("", [mount({ s: half }), mount({ s: half }, "/n")]), []);
  throwsWith(
    () => run("", [mount({ s: half }, "/m", false), mount({ s: half + "x" }, "/n")]),
    ERROR_CODES.INVALID,
    "mounts[1] at '/n': its starting files hold 501 bytes, and 1001 with those of the memory " +
      "mounts before it, more than the 1000 that maxStagedBytes allows"
  );
  assert.deepEqual(run("a6", [mount({ s: "x".repeat(400) }, "/n"), mount({})]), [0]);
  assert.deepEqual(run("a7", [mount({ s: "x".repeat(400) }, "/n"), mount({})]), [EFBIG]);

  // A session's turns share the one limit: what a turn wrote is still held in the next.
  const { dir, wv } = sessionPrograms({ budget: wasm });
  try {
    const sess = wv.openSession("budget", { mounts: [mount({})], maxStagedBytes: LIMIT });
    const turns = ["a6", "b6", "a0", "b6"].map((script) => [...sess.run(script).stdout]);
    sess.close();
    assert.deepEqual(turns, [[0], [EFBIG], [0], [0]]);
    throwsWith(
      () =>
        wv.openSession("budget", {
          mounts: [mount({ s: "x".repeat(LIMIT + 1) })],
          maxStagedBytes: LIMIT,
        }),
      ERROR_CODES.INVALID,
      "mounts[0] at '/m': its starting files hold 1001 bytes, more than the 1000 that " +
        "maxStagedBytes allows"
    );
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

await main();
