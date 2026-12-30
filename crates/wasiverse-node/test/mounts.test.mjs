// Mounts the caller serves, by path or by handle: what reaches them and what is staged.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import { createRequire } from "node:module";

import {
  MemorySource, Mount, ERROR_CODES, tool, deterministic, Errno, runWasm, runWasmAsync,
} from "../index.mjs";
import {
  loadWasm, refusingChanges, testCase, sessionPrograms, handleStat, fileHandles, missing, awaited,
  keepingProvider, BLOB, frames, throwsWith, countingBuffers, drivenMount, main,
} from "./helpers.mjs";

testCase("js_virtual_mounts_writable_writes_rollback_ebadf_fbig_and_fault_containment", async () => {
  const fsWasm = loadWasm("fs_roundtrip");
  const writeWasm = loadWasm("write_and_trap");
  const roFiles = new Map([["/hello.txt", Buffer.from("from-js-mount")]]);
  const { stat, list, read } = awaited(keepingProvider(roFiles));
  const roMount = new Mount({ stat, list, read }, "/");
  assert.equal(roMount.kind, "paths");
  assert.equal(roMount.writable, false);

  const okRes = await runWasmAsync(fsWasm, ["fs"], { mounts: [roMount] });
  assert.equal(okRes.exitCode, 0);
  assert.equal(okRes.stdout.toString("utf8"), "from-js-mount|ROFS");
  assert.ok(okRes.files.refused.length >= 1);
  assert.equal(okRes.files.refusedTotal, okRes.files.refused.length);
  assert.equal(typeof okRes.files.refused[0].mount, "string");
  assert.equal(typeof okRes.files.refused[0].method, "string");
  assert.ok(Array.isArray(okRes.files.refused[0].paths));

  // Writable mount: sequential WriteTarget::At writes must concatenate ("AAABBB").
  const rwStore = new Map([["/out.txt", Buffer.from("ORIGINAL")]]);
  const makeRwMount = () => new Mount(awaited(keepingProvider(rwStore)), "/", { writable: true });

  // An open that empties the file reaches the provider at once. A trap before the close throws
  // the writes after it away, leaves the file empty, and the record names what was lost.
  const trappedWrite = await runWasmAsync(writeWasm, ["prog", "trap"], { mounts: [makeRwMount()], maxStagedBytes: 1024 });
  assert.equal(trappedWrite.exitCode, null);
  assert.equal(rwStore.get("/out.txt").toString("utf8"), "");
  assert.deepEqual(trappedWrite.files.refused, [
    { mount: "/", method: "close", paths: ["/out.txt"], errno: "ECANCELED", at: "end", cause: "stopped" },
  ]);

  // Normal close (argc=1) commits sequential "AAA" + "BBB" -> "AAABBB".
  const cleanWrite = await runWasmAsync(writeWasm, ["prog"], { mounts: [makeRwMount()], maxStagedBytes: 1024 });
  assert.equal(cleanWrite.exitCode, 0);
  assert.equal(rwStore.get("/out.txt").toString("utf8"), "AAABBB");

  // Seeking beyond maxStagedBytes (argc=3 -> offset 4096 > 1024) returns WASI EFBIG (22).
  const bigWrite = await runWasmAsync(writeWasm, ["prog", "a", "big"], { mounts: [makeRwMount()], maxStagedBytes: 1024 });
  assert.equal(bigWrite.exitCode, 0);
  assert.equal(bigWrite.stdout.readInt32LE(0), 22, "expected WASI Errno::Fbig (22)");

  // A named errno, EBADF and ELOOP among them, reaches the program as that error and is no
  // fault; a code outside the set is EIO and is recorded as a fault.
  // The program stats a path, which an open does not, so each error reaches it from `stat`.
  const statWasm = loadWasm("file_calls_loop");
  const throwing = (code) =>
    new Mount(
      {
        stat: () => {
          throw Object.assign(new Error(code), { code });
        },
        list: () => [],
        read: () => Buffer.alloc(0),
      },
      "/"
    );
  for (const code of [Errno.EBADF, Errno.ELOOP, Errno.EACCES, Errno.EIO]) {
    const res = await runWasmAsync(statWasm, [], { mounts: [throwing(code)] });
    assert.equal(res.exitCode, 0, code);
    assert.deepEqual(res.files.faults, [], code);
  }
  const unnamed = await runWasmAsync(statWasm, [], { mounts: [throwing("EWHATEVER")] });
  assert.ok(unnamed.files.faults.length >= 1, "a code outside the set is a fault");
  assert.equal(unnamed.files.faults[0].error, "stat: Error: EWHATEVER");

  // A stat whose kind is neither "file" nor "dir", that names it the old way, or that names
  // none, is a fault that says so, not a file, as Python's `Stat` takes no stat without one. So
  // is a stat with a key a stat does not take, or a null count, as Python's `Stat` refuses them.
  for (const [stat, said] of [
    [{ kind: "folder" }, 'not "folder"'],
    [{ fileType: "dir" }, "not fileType"],
    [{ size: 3 }, "names its kind"],
    [{ kind: "dir", size: 2n ** 63n }, "size"],
    [{ kind: "file", inode: 5 }, "not inode"],
    [{ kind: "file", nlink: 2 }, "not nlink"],
    [{ kind: "file", size: null }, "not null"],
  ]) {
    const odd = new Mount({ stat: () => stat, list: () => [], read: () => Buffer.alloc(0) }, "/");
    const res = await runWasmAsync(statWasm, [], { mounts: [odd] });
    assert.ok(res.files.faults.some((f) => f.error.includes(said)), JSON.stringify(res.files));
  }

  // Thrown JS error or non-object (`throw null`) records a FileFault without crashing native code.
  const brokenMount = new Mount(
    {
      stat: () => {
        throw null;
      },
      list: () => [],
      read: () => Buffer.alloc(0),
    },
    "/"
  );
  const faultRes = await runWasmAsync(statWasm, [], { mounts: [brokenMount] });
  assert.equal(faultRes.exitCode, 0);
  assert.ok(faultRes.files.faults.length >= 1, "expected recorded FileFault for throw null");
  assert.equal(faultRes.files.faults[0].error, "stat: null");

  // A Mount's options are read as its own keys. `writable` is true or false, and any other key
  // is refused by name, so a misspelt option or a switch given as a string never passes as
  // another value. Options that inherit a key are no plain object, and are refused.
  const pathHandlers = { stat: () => ({ kind: "dir" }), list: () => [], read: () => Buffer.alloc(0) };
  for (const [options, message] of [
    [{ writable: "false" }, "a Mount's writable must be true or false"],
    [{ writable: 1 }, "a Mount's writable must be true or false"],
    [{ writeable: true }, "a Mount's unknown option 'writeable'"],
    [true, "a Mount's options must be a plain object"],
    [["writable"], "a Mount's options must be a plain object"],
    [Object.create({ writable: true }), "a Mount's options must be a plain object"],
  ]) {
    assert.throws(
      () => new Mount(pathHandlers, "/", options),
      (err) => err instanceof TypeError && err.code === ERROR_CODES.INVALID && err.message === message,
      JSON.stringify(options)
    );
  }
  assert.equal(new Mount({ ...pathHandlers, ...refusingChanges, write() {} }, "/", { writable: true }).writable, true);
  assert.equal(new Mount(pathHandlers, "/", { writable: null }).writable, false);
  Object.prototype.writable = true;
  try {
    assert.equal(new Mount(pathHandlers, "/").writable, false);
    assert.equal(new Mount(pathHandlers, "/", {}).writable, false);
  } finally {
    delete Object.prototype.writable;
  }

  // A writable mount served by path needs every handler that changes a file. One left out is
  // refused before any run, as in Python, rather than met as EPERM by the program.
  const { rename: _rename, ...noRename } = { ...pathHandlers, write() {}, mkdir() {}, remove() {}, rmdir() {}, rename() {} };
  assert.throws(
    () => new Mount(noRename, "/w", { writable: true }),
    (err) => err instanceof TypeError && err.message === "writable mount '/w' needs the handlers rename"
  );
  assert.equal(new Mount(noRename, "/w").writable, false);

  // A source that is none of the three forms, or a mount that is not a Mount, is refused.
  assert.throws(
    () => new Mount({ bogus: true }, "/"),
    (err) =>
      err instanceof TypeError &&
      err.code === ERROR_CODES.INVALID &&
      err.message ===
        "mount '/' needs a MemorySource, the handlers stat, list and read, or a handle function"
  );
  assert.throws(
    () => runWasm(fsWasm, ["fs"], { mounts: [{ files: {} }] }),
    (err) => err instanceof TypeError && err.code === ERROR_CODES.INVALID && err.message === "each mount must be a Mount"
  );
  throwsWith(() => runWasm(fsWasm, ["fs"], { mounts: { "/": roMount } }), ERROR_CODES.INVALID, "mounts must be an array of Mount");

  // A mount served by open handle gets each file request as the engine writes it, sync and async.
  let handleOps = 0;
  const handleMount = new Mount(
    {
      handle: (req) => {
        handleOps += 1;
        assert.equal(typeof req, "object");
        throw Object.assign(new Error("not found"), { code: "ENOENT" });
      },
    },
    "/"
  );
  assert.equal(handleMount.kind, "handles");
  const handleRes = await runWasmAsync(fsWasm, ["fs"], { mounts: [handleMount] });
  assert.equal(handleRes.exitCode, 0);
  assert.ok(handleOps >= 1);
  const before = handleOps;
  const handleSync = runWasm(fsWasm, ["fs"], { mounts: [handleMount] });
  assert.equal(handleSync.exitCode, 0);
  assert.ok(handleOps > before);

  // Memory mounts hold their files, and a folder listed in `dirs` exists empty.
  const memRes = runWasm(fsWasm, ["fs"], {
    mounts: [new Mount(new MemorySource({ "hello.txt": "from-memory" }, ["empty"]), "/")],
  });
  assert.equal(memRes.exitCode, 0);
  assert.equal(memRes.stdout.toString("utf8"), "from-memory|ROFS");

  // A path provider that happens to have a `files` property is served by path, and a plain
  // object of files is no source at all: memory is mounted only through a MemorySource.
  const shaped = {
    files: { "hello.txt": "not served" },
    stat: (p) => (p === "/" ? { kind: "dir" } : { kind: "file", size: 9 }),
    list: () => [{ name: "hello.txt", kind: "file" }],
    read: () => Buffer.from("by path!!"),
  };
  const shapedMount = new Mount(shaped, "/");
  assert.equal(shapedMount.kind, "paths");
  const shapedRes = runWasm(fsWasm, ["fs"], { mounts: [shapedMount] });
  assert.equal(shapedRes.stdout.toString("utf8"), "by path!!|ROFS");
  assert.throws(
    () => new Mount({ files: { "hello.txt": "x" } }, "/"),
    (err) => err instanceof TypeError && err.code === ERROR_CODES.INVALID
  );
});

// A mount served by handle, which keeps each request it is given and takes every open and write.
function keepingHandles(requests) {
  const handle = fileHandles((kind, p, req) => {
    requests.push(req);
    if (kind === "ReadAt") return { Bytes: [] };
  });
  return new Mount({ handle }, "/", { writable: true });
}

// A close names the file and whether its writes are kept. A handle mount can do nothing more
// with a close that the ending of the run made, so it is told nothing more.
testCase("a_close_says_which_file_and_whether_its_writes_are_kept_and_nothing_more", async () => {
  const writeWasm = loadWasm("write_and_trap");
  for (const sync of [true, false]) {
    const requests = [];
    const options = { mounts: [keepingHandles(requests)] };
    const done = sync ? runWasm(writeWasm, ["prog"], options) : await runWasmAsync(writeWasm, ["prog"], options);
    assert.equal(done.exitCode, 0);
    const closes = requests.filter((r) => r.Close).map((r) => Object.keys(r.Close).sort());
    assert.deepEqual(closes, [["commit", "handle", "mount_id"]], JSON.stringify(requests));
  }
});

// An open names a folder by one field, `folder_only`, which is set by `O_DIRECTORY` and by a
// path that ends in `/` alike.
testCase("an_open_names_a_folder_by_one_field", async () => {
  const writeWasm = loadWasm("write_and_trap");
  const requests = [];
  runWasm(writeWasm, ["prog"], { mounts: [keepingHandles(requests)] });
  const opens = requests.filter((r) => r.Open).map((r) => r.Open);
  assert.ok(opens.length > 0, JSON.stringify(requests));
  for (const open of opens) {
    const names = [];
    for (const [key, value] of Object.entries(open)) {
      names.push(key);
      if (value && typeof value === "object") names.push(...Object.keys(value).map((k) => `${key}.${k}`));
    }
    assert.deepEqual(
      names.filter((n) => n.includes("folder") || n.includes("director")),
      ["folder_only"],
      JSON.stringify(open)
    );
  }
});

// A listing hashes each name once for its inode number, however many pages it takes, so a
// program that lists a big folder costs the adapter in step with the folder's size. The provider
// is asked to list the folder once.
testCase("a_listing_hashes_each_name_once_however_many_pages_it_takes", async () => {
  const listWasm = loadWasm("list_folder");
  const n = 3000;
  const names = Array.from({ length: n }, (_, i) => ({ name: `f${String(i).padStart(4, "0")}`, kind: "file" }));
  for (const sync of [true, false]) {
    const asked = [];
    const mount = new Mount(
      {
        stat: (p) => {
          asked.push(["stat", p]);
          return { kind: "dir" };
        },
        list: (p) => {
          asked.push(["list", p]);
          return names;
        },
        read: () => Buffer.alloc(0),
      },
      "/"
    );
    const realCreateHash = crypto.createHash;
    let hashes = 0;
    crypto.createHash = (...args) => {
      hashes += 1;
      return realCreateHash(...args);
    };
    let done;
    try {
      done = sync
        ? runWasm(listWasm, ["prog"], { mounts: [mount] })
        : await runWasmAsync(listWasm, ["prog"], { mounts: [mount] });
    } finally {
      crypto.createHash = realCreateHash;
    }
    assert.equal(done.exitCode, 0, done.stderr.toString());
    // Each entry is a 24-byte header and its name, five bytes, so the read holds every name,
    // with `.` and `..` before them.
    assert.equal(done.stdout.readUInt32LE(0), 25 + 26 + n * 29);
    assert.deepEqual(asked.filter(([m]) => m === "list"), [["list", "/"]]);
    assert.ok(hashes <= n + 8, `${hashes} hashes to list ${n} names`);
  }
});

// Every number in a mount's answer is a count from 0 to 2^64 - 1. A whole number up to
// 2^53 - 1 and a BigInt up to 2^64 - 1 are read exactly. Any other value, a fraction, a whole
// number past 2^53 - 1, a negative, a string, a BigInt out of range, a function, or a symbol, is
// the mount's fault: the call it answered fails with EIO, and the run goes on.
testCase("a_mount_answers_counts_to_2_64_and_any_other_number_is_its_fault", async () => {
  const statWasm = loadWasm("stat_inode");
  const serving = (ino, size) => {
    const handle = fileHandles((kind, p) => {
      if (kind === "StatPath" && p.path === "a") return { Stat: handleStat({ ino, size }) };
      if (kind !== "StatPath") missing();
    });
    return new Mount({ handle }, "/");
  };
  const read = [
    [2 ** 53 - 1, 5, 2n ** 53n - 1n, 5n],
    [2n ** 64n - 1n, 2n ** 40n, 2n ** 64n - 1n, 2n ** 40n],
    [7n, 0, 7n, 0n],
  ];
  for (const [ino, size, wantIno, wantSize] of read) {
    for (const done of [
      runWasm(statWasm, ["stat"], { mounts: [serving(ino, size)] }),
      await runWasmAsync(statWasm, ["stat"], { mounts: [serving(ino, size)] }),
    ]) {
      const label = String(ino);
      assert.equal(done.exitCode, 0, label);
      assert.deepEqual([done.stdout.readBigUInt64LE(0), done.stdout.readBigUInt64LE(8)], [wantIno, wantSize], label);
      assert.deepEqual(done.files.faults, [], label);
    }
  }
  const refused = [2 ** 60, 1.5, -1, NaN, Infinity, "5", 2n ** 64n, -1n, () => 1, Symbol("n"), null];
  for (const ino of refused) {
    for (const done of [
      runWasm(statWasm, ["stat"], { mounts: [serving(ino, 0)] }),
      await runWasmAsync(statWasm, ["stat"], { mounts: [serving(ino, 0)] }),
    ]) {
      const label = String(ino);
      assert.equal(done.exitCode, 29, label); // EIO
      assert.equal(done.files.faults.length, 1, label);
    }
  }
});

// A handle is a number in every request a `{ handle }` mount is given, in a turn and at a
// session's close alike, so the provider finds it in its own table and closes the file. An open
// that answers a handle past 2^53 - 1, which a number cannot hold, is the mount's fault.
testCase("a_handle_is_the_same_number_in_every_request_and_one_past_2_53_is_a_fault", async () => {
  const callsWasm = loadWasm("handle_calls");
  const { dir, wv } = sessionPrograms({ scribe: "session_scribe" });
  const provider = (id) => {
    const open = new Map();
    const seen = [];
    const stat = () => handleStat({ size: 2 });
    return {
      open,
      seen,
      handle(req) {
        const kind = Object.keys(req)[0];
        const p = req[kind];
        if (p.mount_id !== undefined && typeof p.mount_id !== "number") seen.push(`${kind} mount_id ${typeof p.mount_id}`);
        if (kind === "StatPath") return { Stat: { ...stat(), size: 0, file_type: "Directory" } };
        if (kind === "Open") {
          open.set(id, true);
          return { Opened: { handle: id, stat: stat() } };
        }
        seen.push(`${kind} ${typeof p.handle} ${open.has(p.handle)}`);
        if (kind === "ReadAt") return { Bytes: p.offset === 0 ? [104, 105] : [] };
        if (kind === "Write") return { Written: p.data.length };
        if (kind === "StatHandle") return { Stat: stat() };
        if (kind === "Close") open.delete(p.handle);
        return "Unit";
      },
    };
  };
  for (const id of [2 ** 32, 2 ** 53 - 1]) {
    const label = String(id);
    // A run: the program's calls, and the close at the run's end, are each made in a turn.
    const inRun = provider(id);
    const done = runWasm(callsWasm, ["prog"], { mounts: [new Mount(inRun, "/", { writable: true })] });
    assert.equal(done.exitCode, 0, label);
    assert.deepEqual([...Array(5).keys()].map((i) => done.stdout.readUInt32LE(4 * i)), [0, 0, 0, 0, 0], label);
    assert.deepEqual(done.files.faults, [], label);
    assert.deepEqual(inRun.seen, [
      "ReadAt number true",
      "Write number true",
      "StatHandle number true",
      "Sync number true",
      "Close number true",
    ], label);
    assert.equal(inRun.open.size, 0, label);
    // A session: a turn leaves the file open, and the session's close syncs and closes it.
    const inSession = provider(id);
    const sess = wv.openSession("scribe", { mounts: [new Mount(inSession, "/work", { writable: true })] });
    assert.equal(sess.run("n").exitCode, 0, label);
    sess.close();
    assert.deepEqual(inSession.seen.filter((s) => !s.startsWith("Write") && !s.startsWith("StatHandle")), [
      "Sync number true",
      "Close number true",
    ], label);
    assert.ok(inSession.seen.includes("Write number true"), `${label}: ${inSession.seen}`);
    assert.equal(inSession.open.size, 0, label);
  }
  for (const id of [2n ** 53n, 2n ** 64n - 1n]) {
    const label = String(id);
    const past = provider(id);
    const done = runWasm(callsWasm, ["prog"], { mounts: [new Mount(past, "/", { writable: true })] });
    assert.equal(done.exitCode, 0, label);
    assert.equal(done.stdout.readUInt32LE(0), 29, `${label}: the open fails with EIO`);
    assert.equal(done.files.faults.length, 1, label);
    assert.deepEqual(past.seen, [], label);
  }
  fs.rmSync(dir, { recursive: true, force: true });
});

// Each field of a request has one type whatever its size: a time is always a BigInt, and a
// handle, an offset, a size, and a length are always numbers. No provider is asked a request
// whose offset or size no number holds: the library answers a read there as the file's end, and
// a write or a cut there with EFBIG, for a mount served by handle or by path alike. An open
// answered with a BigInt handle, however small, is the mount's fault.
testCase("a_request_field_has_one_type_whatever_its_size", async () => {
  const wasm = loadWasm("big_counts");
  const typeOf = (v) => {
    if (Buffer.isBuffer(v)) return "Buffer";
    if (Array.isArray(v)) return v.length ? `${typeOf(v[0])}[]` : "[]";
    if (v === null || typeof v !== "object") return v === null ? "null" : typeof v;
    return Object.fromEntries(Object.entries(v).map(([k, item]) => [k, typeOf(item)]));
  };
  const serving = (handleId = 4) => {
    const asked = [];
    const handle = fileHandles((kind, p) => {
      if (kind === "StatPath") return p.path === "f" ? { Stat: handleStat() } : undefined;
      if (kind === "Open") return { Opened: { handle: handleId, stat: handleStat() } };
      asked.push({ [kind]: kind === "SetTimes" ? p : typeOf(p) });
      if (kind === "ReadAt") return { Bytes: [] };
    });
    return { asked, mount: new Mount({ handle }, "/", { writable: true }) };
  };
  const counts = (done) => [...Array(11).keys()].map((i) => done.stdout.readUInt32LE(4 * i));
  const number = { mount_id: "number", handle: "number" };
  for (const sync of [true, false]) {
    const { asked, mount } = serving();
    const done = sync ? runWasm(wasm, ["prog"], { mounts: [mount] }) : await runWasmAsync(wasm, ["prog"], { mounts: [mount] });
    assert.equal(done.exitCode, 0, done.stderr.toString());
    // EFBIG is 22.
    assert.deepEqual(counts(done), [0, 0, 0, 0, 22, 22, 0, 0, 0, 22, 0]);
    assert.deepEqual(done.files.faults, []);
    const times = (atim, mtim, handle, path, follow) => ({
      SetTimes: { mount_id: 1, path, handle, follow_symlinks: follow, atim: { TimestampNs: atim }, mtim: { TimestampNs: mtim } },
    });
    const at = (i) => JSON.parse(JSON.stringify(asked[i], (k, v) => (typeof v === "bigint" ? `${v}n` : v)));
    const mountId = asked[0].SetTimes.mount_id;
    assert.equal(typeof mountId, "number");
    assert.deepEqual(asked.slice(0, 2), [times(5n, 2n ** 62n, 4, null, true), times(0n, 0n, null, "f", false)].map((t) => {
      t.SetTimes.mount_id = mountId;
      return t;
    }), JSON.stringify([at(0), at(1)]));
    assert.deepEqual(asked.slice(2), [
      { Write: { ...number, target: { At: "number" }, data: "Buffer" } },
      { SetSize: { ...number, size: "number" } },
      { ReadAt: { ...number, offset: "number", max_bytes: "number" } },
      { Close: { ...number, commit: "boolean" } },
    ]);
  }
  // The same program over a mount served by path: the same answers, the large write and cut
  // refused where the staged bytes end.
  for (const sync of [true, false]) {
    const provider = keepingProvider(new Map([["/f", Buffer.from("hi")]]));
    const mount = new Mount(provider, "/", { writable: true });
    const done = sync ? runWasm(wasm, ["prog"], { mounts: [mount] }) : await runWasmAsync(wasm, ["prog"], { mounts: [mount] });
    assert.deepEqual(counts(done), [0, 0, 0, 22, 22, 22, 0, 0, 22, 22, 0]);
    assert.deepEqual(done.files.faults, []);
  }
  // An open answered with a BigInt handle, however small, is the mount's fault.
  for (const id of [5n, 0n]) {
    const { asked, mount } = serving(id);
    const done = runWasm(wasm, ["prog"], { mounts: [mount] });
    assert.equal(counts(done)[0], 29, "the open fails with EIO");
    assert.equal(done.files.faults.length, 1);
    assert.match(done.files.faults[0].error, /handle must be a number, not a BigInt/);
    assert.deepEqual(asked.filter((r) => !r.SetTimes || r.SetTimes.handle !== null), []);
  }
});

// A handle provider's write arrives as a Buffer of the bytes the program wrote, as every other
// byte value the library hands a caller does, from a blocking run and from one that is not.
testCase("a_handle_providers_write_arrives_as_a_buffer", async () => {
  const wasm = loadWasm("write_and_trap");
  for (const sync of [true, false]) {
    const writes = [];
    const handle = fileHandles((kind, p) => {
      if (kind === "StatPath") return p.path === "out.txt" ? { Stat: handleStat() } : undefined;
      if (kind === "Write") writes.push([Buffer.isBuffer(p.data), Buffer.from(p.data).toString()]);
    });
    const mount = new Mount({ handle }, "/", { writable: true });
    const done = sync ? runWasm(wasm, ["prog"], { mounts: [mount] }) : await runWasmAsync(wasm, ["prog"], { mounts: [mount] });
    assert.equal(done.exitCode, 0, done.stderr.toString());
    assert.deepEqual(done.files.faults, []);
    assert.deepEqual(writes, [[true, "AAA"], [true, "BBB"]], `sync: ${sync}`);
  }
});

// A file a program writes in small pieces is held in pages that a write copies no other part of,
// so the bytes the adapter allocates for it, and its time, grow in step with the file, not with
// its square. The provider gets the file whole at the close.
testCase("a_file_written_in_small_pieces_costs_the_adapter_in_step_with_its_size", async () => {
  const appendWasm = loadWasm("append_chunks");
  const CHUNK = 64 * 1024;
  const measure = (writes) => {
    const kept = new Map();
    const mount = new Mount(keepingProvider(kept), "/", { writable: true });
    const counter = countingBuffers();
    const started = process.hrtime.bigint();
    let done;
    try {
      done = runWasm(appendWasm, ["prog", String(writes)], { mounts: [mount], timeoutMs: 120000 });
    } finally {
      counter.stop();
    }
    const { made } = counter;
    const ms = Number(process.hrtime.bigint() - started) / 1e6;
    assert.equal(done.exitCode, 0, done.stderr.toString());
    assert.deepEqual([done.stdout.readUInt32LE(0), done.stdout.readUInt32LE(4)], [writes, 0]);
    const file = kept.get("/grow.bin");
    assert.equal(file.length, writes * CHUNK);
    assert.ok(file.every((b) => b === 120));
    return { ms, made, size: writes * CHUNK };
  };
  measure(16);
  const small = measure(64);
  const big = measure(512);
  // The library's own bytes are each piece as it arrives, the pages, and the file's bytes at the
  // close: a few times the file. Copying the file on every write made 256 times it.
  for (const m of [small, big]) {
    assert.ok(m.made <= 6 * m.size, `${m.made} bytes made for a file of ${m.size}`);
  }
  // Eight times the file takes about eight times as long. Its square would take sixty-four.
  assert.ok(big.ms < 24 * small.ms + 2000, `${small.ms} ms for 4 MiB, ${big.ms} ms for 32 MiB`);
});

// The library holds each open file of a mount served by path whole, and hands the program's half a
// long piece at a time, so a program that reads in small pieces does not come to JavaScript's
// thread for each. A mount served by handle is asked for each, since its file may change.
testCase("a_file_served_by_path_is_asked_for_in_long_pieces", async () => {
  const { StagedBytes } = createRequire(import.meta.url)("../lib/staged.cjs");
  const own = StagedBytes.prototype.read;
  const file = crypto.randomBytes(900_000);
  const wasm = loadWasm("read_named");
  const reads = [];
  StagedBytes.prototype.read = function (start, end) {
    reads.push([start, end]);
    return own.call(this, start, end);
  };
  try {
    const byPath = keepingProvider(new Map([["/f", file]]));
    for (const [run, provider] of [[runWasm, byPath], [runWasmAsync, awaited(byPath)]]) {
      const res = await run(wasm, ["read_named", "f"], { mounts: [new Mount(provider, "/m")] });
      assert.ok(res.exitCode === 0 && res.stdout.equals(file), "the bytes are the file's");
      assert.deepEqual(reads.splice(0), [[0, file.length]]);
    }
  } finally {
    StagedBytes.prototype.read = own;
  }
  let asked = 0;
  const handle = fileHandles((kind) => {
    if (kind === "ReadAt") return { Bytes: Buffer.from(asked++ < 3 ? `${asked}` : "") };
  });
  const res = runWasm(wasm, ["read_named", "f"], { mounts: [new Mount({ handle }, "/m")] });
  assert.equal(res.stdout.toString(), "123");
});

// Every Buffer the library hands the caller's code holds those bytes alone: its memory is its own
// and exactly as long, so code that reads `.buffer`, as a hash or `fs.write` without the offset
// does, reads nothing else. Node makes small Buffers as slices of one pool the whole process
// shares, so the pool is filled with a marker before each call, and no Buffer may show it.
testCase("a_buffer_the_library_hands_over_holds_those_bytes_alone", async () => {
  const MARK = "another tenant's marker";
  const sprinkle = () => {
    for (let i = 0; i < 64; i += 1) Buffer.from(MARK);
  };
  const seen = new Map();
  // What each Buffer showed beyond its bytes, kept rather than thrown, since a throw in a
  // provider would only fail the program's call.
  const showed = [];
  const check = (what, b) => {
    seen.set(what, (seen.get(what) ?? 0) + 1);
    if (!Buffer.isBuffer(b)) showed.push(`${what}: not a Buffer`);
    else if (b.byteOffset !== 0 || b.buffer.byteLength !== b.length) {
      const marked = Buffer.from(b.buffer).includes(MARK) ? ", the marker among them" : "";
      showed.push(`${what}: ${b.length} bytes in memory of ${b.buffer.byteLength}${marked}`);
    }
    sprinkle();
  };
  const checking = (files) =>
    keepingProvider(files, (p, data) => check(`write ${p} ${data.length}`, data));

  // A file read as text, written past its end, synced, and closed at the run's end; a file
  // created, written, and closed; each in a blocking and an async run.
  for (const sync of [true, false]) {
    const go = (wasm, provider, args) => {
      sprinkle();
      const options = { mounts: [new Mount(provider, "/", { writable: true })] };
      return sync ? runWasm(wasm, args, options) : runWasmAsync(wasm, args, options);
    };
    const read = checking(new Map([["/f", "abc"]]));
    read.read = (p) => {
      sprinkle();
      return Buffer.from(read.files.get(p));
    };
    const handled = await go(loadWasm("handle_calls"), read, ["prog"]);
    assert.deepEqual([...handled.stdout], [...Buffer.alloc(20)], "every call succeeds");
    assert.equal(read.files.get("/f").toString(), "abchi");
    const made = checking(new Map());
    const written = await go(loadWasm("write_and_trap"), made, ["prog"]);
    assert.equal(written.exitCode, 0);
    assert.equal(made.files.get("/out.txt").toString(), "AAABBB");
  }
  assert.deepEqual([...seen.keys()].sort(), ["write /f 5", "write /out.txt 0", "write /out.txt 6"]);
  assert.equal(seen.get("write /f 5"), 2, "a sync in each run");

  // A file whose buffer is the provider's own, from `read`, synced and closed unchanged after a
  // cut to its own length: the provider's slice of the pool is never handed back.
  const echo = checking(new Map([["/e", Buffer.from("echoed")]]));
  const m = drivenMount(echo);
  const h = m.open("/e");
  m.size(h, 6);
  sprinkle();
  m.sync(h);
  m.size(h, 6);
  sprinkle();
  m.close(h);
  assert.equal(seen.get("write /e 6"), 2);

  // A host call's request, each piece of output, a result's output, a tool's bytes, and a seed.
  const out = (done) => {
    check("stdout", done.stdout);
    check("stderr", done.stderr);
  };
  sprinkle();
  out(
    runWasm(loadWasm("host_door"), ["door"], {
      onHostCall: (frame) => {
        check("host call", frame);
        return Buffer.from("pong");
      },
      onOutput: (chunk) => check("output", chunk.data),
    })
  );
  const blob = tool({
    name: "blob",
    description: "Keep the bytes.",
    inputSchema: BLOB,
    fn: ({ data }) => {
      check("tool bytes", data);
      return null;
    },
  });
  sprinkle();
  const stdin = frames({ v: 1, id: 1, op: "call", tool: "blob", args: { data: { $bytes: "AAEC/w==" } } });
  out(runWasm(loadWasm("tool_frames"), ["calls"], { stdin, tools: [blob] }));
  out(await runWasmAsync(loadWasm("tool_frames"), ["calls"], { stdin, tools: [blob] }));
  sprinkle();
  check("seed", deterministic(Buffer.alloc(32, 7)).seed);
  // A memory source's files, from text and from bytes, at sizes below, at, and above the size
  // Node takes a Buffer from its shared pool.
  for (const size of [1, 4095, 4096, 8192]) {
    const source = new MemorySource({ text: "t".repeat(size), bytes: Buffer.alloc(size, 9) });
    sprinkle();
    for (const [name, bytes] of Object.entries(source.files)) {
      check(`memory file ${name} ${size}`, bytes);
      assert.equal(bytes.length, size);
    }
  }
  assert.deepEqual(showed, []);
  for (const what of ["host call", "output", "tool bytes"]) assert.ok(seen.has(what), what);
});

// A provider may keep every Buffer the adapter gives it, and the Buffer its `read` returned: the
// adapter never changes one after, whatever the program does to the file next. A buffer the file
// fills exactly is given as it is at a sync, so a later write must copy it first.
testCase("a_buffer_a_provider_was_given_or_gave_never_changes_after", () => {
  const kept = [];
  const files = new Map([["/r", Buffer.from("read-only-bytes-of-the-provider")]]);
  const provider = keepingProvider(files, (p, data) => kept.push([data, Buffer.from(data)]));
  const m = drivenMount(provider);
  const unchanged = (when) => {
    for (const [buffer, was] of kept) assert.deepEqual(buffer, was, when);
  };
  kept.push([files.get("/r"), Buffer.from(files.get("/r"))]);
  const r = m.open("/r");
  m.write(r, "X", 0);
  unchanged("a write over a file's first byte");
  const steps = [
    ["a write that fills the buffer exactly", (h) => m.write(h, "a".repeat(64), 0)],
    ["a write over the first byte", (h) => m.write(h, "B", 0)],
    ["a write over the last byte", (h) => m.write(h, "C", 63)],
    ["an append past the buffer", (h) => m.write(h, "D".repeat(100))],
    ["a cut", (h) => m.size(h, 20)],
    ["a cut to the same length", (h) => m.size(h, 20)],
    ["a grow by a cut", (h) => m.size(h, 300)],
    ["a far write", (h) => m.write(h, "E", 5000)],
    ["a write that fills the buffer exactly again", (h) => m.write(h, "F".repeat(8192 - 5001), 5001)],
    ["a write over the first byte again", (h) => m.write(h, "G", 0)],
  ];
  for (const h of [m.open("/w", { create: true, truncate: true }), r]) {
    for (const [what, step] of steps) {
      step(h);
      unchanged(what);
      m.sync(h);
      unchanged(`${what}, synced`);
    }
    m.close(h);
    unchanged("the close");
  }
  assert.ok(kept.length >= 2 * steps.length, `${kept.length} buffers kept`);
});

// A file cut short and grown again, by a far write or a cut that lengthens it, reads zeros
// between its old end and its new bytes: never bytes it held before the cut, and never another
// file's. The pool small Buffers share is filled with a marker, as old bytes of another file.
testCase("a_cut_file_grown_again_reads_zeros_in_the_gap", () => {
  const MARK = 0x4d;
  const pool = () => {
    for (let i = 0; i < 256; i += 1) Buffer.from("M".repeat(31));
  };
  const zerosFrom = (b, from, to, what) => {
    const at = b.subarray(from, to).findIndex((x) => x !== 0);
    assert.equal(at, -1, `${what}: byte ${from + at} is ${b[from + at]}`);
  };
  const m = drivenMount(keepingProvider());
  for (const [length, cut] of [[100, 10], [100, 40], [120, 63], [3000, 10], [3000, 800], [1 << 20, 10], [1 << 20, 300000]]) {
    for (const grow of ["far write", "cut that lengthens", "far write in room"]) {
      const what = `${length} bytes cut to ${cut}, grown by a ${grow}`;
      pool();
      const h = m.open(`/f${length}-${cut}`, { create: true, truncate: true });
      m.write(h, Buffer.alloc(length, MARK), 0);
      m.size(h, cut);
      pool();
      const end = grow === "far write in room" ? length - 1 : 1 << 20;
      if (grow === "cut that lengthens") m.size(h, end);
      else m.write(h, "z", end);
      const bytes = m.read(h, 0, (1 << 20) + 1);
      assert.equal(bytes.length, grow === "cut that lengthens" ? end : end + 1, what);
      assert.ok(bytes.subarray(0, cut).every((x) => x === MARK), what);
      zerosFrom(bytes, cut, end, what);
      m.close(h, false);
    }
  }
});

// Writes that end one byte under, at, and one byte over each size the buffer doubles to land
// where they are written, in each of two files that grow in turn, and nowhere else: each file
// reads as a plain copy of its writes says, and neither changes the other.
testCase("writes_at_each_doubling_land_in_their_own_file_alone", () => {
  const m = drivenMount(keepingProvider());
  const model = { a: Buffer.alloc(0), b: Buffer.alloc(0) };
  const handle = { a: m.open("/a", { create: true, truncate: true }), b: m.open("/b", { create: true, truncate: true }) };
  const put = (name, at, data) => {
    m.write(handle[name], data, at);
    const next = Buffer.alloc(Math.max(model[name].length, at + data.length));
    model[name].copy(next);
    data.copy(next, at);
    model[name] = next;
  };
  const same = (what) => {
    for (const name of ["a", "b"]) assert.deepEqual(m.read(handle[name], 0, 1 << 18), model[name], `${name}: ${what}`);
  };
  let fill = 1;
  for (let size = 64; size <= 1 << 16; size *= 2) {
    for (const end of [size - 1, size, size + 1]) {
      for (const name of ["a", "b"]) {
        fill = (fill % 250) + 1;
        const len = Math.min(end, 7 + (fill % 50));
        put(name, end - len, Buffer.alloc(len, fill));
        same(`a write ending at ${end}`);
      }
    }
    for (const name of ["a", "b"]) {
      m.sync(handle[name]);
      put(name, 0, Buffer.from([fill]));
    }
    same(`a write at 0 after a sync at ${size}`);
  }
});

// A program that cuts a file and writes past the cut, a thousand times, moves the file a few times
// in all, not once a pair, wherever it cuts. Each cut is chosen from the size of the largest
// piece the adapter holds the file in, as a program can compute it, just under each fraction of
// that piece a rule could give room back at.
testCase("a_file_cut_and_written_again_is_not_moved_at_each_pair", () => {
  for (const fraction of [2, 3, 4, 8]) {
    const m = drivenMount(keepingProvider());
    const h = m.open("/t", { create: true, truncate: true });
    m.write(h, "x".repeat(1 << 20), 0);
    m.write(h, "x");
    const { bytes } = m.adapter.handles.get(h);
    const room = () => Math.max(bytes.base.length, ...[...bytes.pages.values()].map((page) => page.length));
    const counter = countingBuffers();
    try {
      for (let i = 0; i < 1000; i += 1) {
        const cut = Math.max(Math.ceil(room() / fraction) - 1, 0);
        m.size(h, cut);
        m.write(h, "ab", cut);
      }
    } finally {
      counter.stop();
    }
    const { made } = counter;
    assert.ok(made <= 4 << 20, `cuts at 1/${fraction}: ${made} bytes made for a file of at most 1 MiB`);
    m.close(h, false);
  }
});

// A path provider that keeps files and folders in a Map, a folder as null, and takes every change.
function treeProvider(tree = new Map([["/", null]])) {
  const at = (p) => (tree.has(p) ? tree.get(p) : missing());
  const under = (p) => (q) => q === p || q.startsWith(p === "/" ? p : p + "/");
  return {
    tree,
    stat: (p) => (at(p) === null ? { kind: "dir" } : { kind: "file", size: at(p).length }),
    list: (p) => {
      const top = p === "/" ? p : p + "/";
      const names = [...tree.keys()].filter((q) => q !== "/" && q.startsWith(top) && !q.slice(top.length).includes("/"));
      return names.map((q) => ({ name: q.slice(top.length), kind: tree.get(q) === null ? "dir" : "file" }));
    },
    read: (p) => (at(p) === null ? Errno.EISDIR : at(p)),
    write: (p, data) => void tree.set(p, data),
    mkdir: (p) => void tree.set(p, null),
    remove: (p) => void tree.delete(p),
    rmdir: (p) => void tree.delete(p),
    rename: (from, to) => {
      const moved = [...tree.keys()].filter(under(from));
      const kept = moved.map((q) => [to + q.slice(from.length), tree.get(q)]);
      for (const q of moved) tree.delete(q);
      tree.delete(to);
      for (const [q, data] of kept) tree.set(q, data);
    },
  };
}

// The number of a file is its own for as long as the program can tell the file apart: by its
// path, under whatever folder it was renamed to, in a listing, and by a handle that is open. No
// two files that can be told apart at once share one. Random calls are made beside a model that
// gives each file an identity as it is made, and once every file is closed and gone, the
// adapter's tables hold nothing.
testCase("each_file_keeps_a_number_of_its_own_through_any_calls", () => {
  let seed = 20260101;
  const random = (n) => {
    seed = (Math.imul(seed, 1103515245) + 12345) & 0x7fffffff;
    return (seed >>> 8) % n;
  };
  const pick = (list) => list[random(list.length)];
  for (let round = 0; round < 30; round += 1) {
    const provider = treeProvider();
    const m = drivenMount(provider);
    // Each path's identity, each open handle's, and the number each identity was given.
    const ids = new Map();
    const open = new Map();
    const numbers = new Map();
    let next = 0;
    const log = [];
    const told = (id, ino, how) => {
      if (!numbers.has(id)) numbers.set(id, ino);
      assert.equal(ino, numbers.get(id), how + " after " + log.slice(-12).join(", "));
    };
    const ask = (req) => m.call(req);
    const stat = (p) => ask({ StatPath: { mount_id: 1, path: p, follow_symlinks: true } }).Stat.ino;
    const alive = () => [...ids.keys()];
    const folders = () => ["/", ...alive().filter((p) => provider.tree.get(p) === null)];
    const isFree = (p) => !provider.tree.has(p);
    const childOf = (dir) => (dir === "/" ? "/" : dir + "/") + pick(["a", "b", "c"]);
    const isEmpty = (p) => !alive().some((q) => q.startsWith(p + "/"));
    const openFlags = { mount_id: 1, folder_only: false, follow_symlinks: true, open_flags: {}, access: "ReadOnly", fd_flags: {} };
    const steps = {
      make() {
        const p = childOf(pick(folders()));
        if (!isFree(p)) return;
        if (random(2)) ask({ Mkdir: { mount_id: 1, path: p } });
        else m.close(m.open(p, { create: true, truncate: true }));
        ids.set(p, next++);
        log.push("make " + p);
      },
      open() {
        if (alive().length === 0) return;
        const p = pick(alive());
        const { handle, stat: st } = ask({ Open: { ...openFlags, path: p } }).Opened;
        open.set(handle, ids.get(p));
        log.push("open " + p);
        told(ids.get(p), st.ino, "open " + p);
      },
      close() {
        if (open.size === 0) return;
        const handle = pick([...open.keys()]);
        m.close(handle);
        open.delete(handle);
        log.push("close");
      },
      remove() {
        const gone = alive().filter(isEmpty);
        if (gone.length === 0) return;
        const p = pick(gone);
        ask(provider.tree.get(p) === null ? { Rmdir: { mount_id: 1, path: p } } : { Remove: { mount_id: 1, path: p } });
        ids.delete(p);
        log.push("remove " + p);
      },
      rename() {
        if (alive().length === 0) return;
        const from = pick(alive());
        const to = childOf(pick(folders()));
        if (to === from || to.startsWith(from + "/") || from.startsWith(to + "/")) return;
        if (!isFree(to)) {
          const kinds = [from, to].map((p) => provider.tree.get(p) === null);
          if (kinds[0] !== kinds[1] || (kinds[1] && !isEmpty(to))) return;
        }
        ask({ Rename: { mount_id: 1, old_path: from, new_path: to } });
        const moved = alive().filter((p) => p === from || p.startsWith(from + "/")).map((p) => [to + p.slice(from.length), ids.get(p), p]);
        ids.delete(to);
        for (const [, , p] of moved) ids.delete(p);
        for (const [p, id] of moved) ids.set(p, id);
        log.push("rename " + from + " " + to);
      },
    };
    const check = () => {
      for (const [p, id] of ids) if (random(3)) told(id, stat(p), "stat " + p);
      for (const [handle, id] of open) told(id, ask({ StatHandle: { mount_id: 1, handle } }).Stat.ino, "fstat");
      const dir = pick(folders());
      const { handle } = ask({ Open: { ...openFlags, path: dir, folder_only: true } }).Opened;
      const top = dir === "/" ? "/" : dir + "/";
      for (const entry of ask({ ReaddirPage: { mount_id: 1, handle, cursor: null, max_entries: 99 } }).DirPage.entries) {
        told(ids.get(top + entry.name), entry.ino, "list " + dir);
      }
      m.close(handle);
      const now = [...new Set([...ids.values(), ...open.values()])].filter((id) => numbers.has(id));
      assert.equal(new Set(now.map((id) => numbers.get(id))).size, now.length, "two files share a number after " + log.slice(-12).join(", "));
    };
    for (let i = 0; i < 120; i += 1) {
      steps[pick(["make", "make", "open", "close", "remove", "rename", "rename"])]();
      check();
    }
    for (const handle of open.keys()) m.close(handle);
    while (ids.size > 0) steps.remove();
    assert.equal(m.adapter.inodes.size, 0, "entries no file needs");
  }
});

// A folder moved into the place of the one it was made in keeps its number, so what is made in it
// next is named under it, and so on each time round. No name may be held whole for each round.
testCase("a_folder_moved_round_and_round_costs_what_one_folder_costs", () => {
  const { inodes } = drivenMount(treeProvider()).adapter;
  const seen = new Set([inodes.of("/a")]);
  const begun = performance.now();
  for (let i = 0; i < 5000; i++) {
    seen.add(inodes.of("/a/b"));
    inodes.renamed("/a/b", "/t");
    inodes.removed("/a");
    inodes.renamed("/t", "/a");
  }
  assert.ok(performance.now() - begun < 10_000, `took ${performance.now() - begun} ms`);
  assert.equal(seen.size, 5001);
  // A name the folder goes by has at most as many parts as its bound, and a few names beside it.
  assert.ok(inodes.size < 2100, `the table holds ${inodes.size}`);
  inodes.removed("/a");
  assert.equal(inodes.size, 0);
});

await main();
