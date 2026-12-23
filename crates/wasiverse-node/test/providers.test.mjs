// What a provider answers: errnos, faults, and values read by their own keys.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { createRequire } from "node:module";

import { Wasiverse, Mount, Errno, runWasm, runWasmAsync } from "../index.mjs";
import {
  __dirname, CJS_PATH, tmpWasmDir, loadWasm, testCase, moduleUrl, INDEX_URL, runChild, frontSource,
  sessionPrograms, handleStat, missing, keepingProvider, drivenMount, libraryCopy, main,
} from "./helpers.mjs";

// The answer a mount's path adapter gives one request, the way a run of the library `copy`
// serves it, blocking or async: the reply, or the error as the engine gets it.
async function servedBy(copy, provider, request, how) {
  const mount = new copy.api.Mount(provider, "/m", { writable: true });
  return asked(copy, copy.mounts.prepareMounts([mount]).served.get("/m"), request, how);
}

// The answer an adapter of the library `copy` gives one request.
async function asked(copy, adapter, request, how) {
  try {
    return { reply: how === "sync" ? adapter.dispatchSync(request) : await adapter.dispatchAsync(request) };
  } catch (err) {
    return copy.errors.fsError(err);
  }
}

// The same for a mount served by handle.
function answered(copy, handle, request, how) {
  const adapter = copy.mounts.prepareMounts([new copy.api.Mount({ handle }, "/h")]).served.get("/h");
  return asked(copy, adapter, request, how);
}

// A writable provider over `/a`, a file, and `/d`, an empty folder, whose functions that change
// files make no change and return `value`.
function returning(value, wrap = (v) => v) {
  const st = (p) => (p === "/" || p === "/d" ? { kind: "dir" } : p === "/a" ? { kind: "file", size: 1 } : missing());
  return {
    stat: (p) => wrap(st(p)),
    list: () => wrap([]),
    read: (p) => wrap(p === "/a" ? Buffer.from("a") : missing()),
    write: () => wrap(value),
    mkdir: () => wrap(value),
    remove: () => wrap(value),
    rmdir: () => wrap(value),
    rename: () => wrap(value),
  };
}

// One request that reaches each function that changes files.
const CHANGE_REQUESTS = {
  write: {
    Open: {
      path: "/n",
      folder_only: false,
      follow_symlinks: true,
      open_flags: { create: true, exclusive: false, truncate: true },
      access: "WriteOnly",
      fd_flags: {},
    },
  },
  mkdir: { Mkdir: { path: "/x" } },
  remove: { Remove: { path: "/a" } },
  rmdir: { Rmdir: { path: "/d" } },
  rename: { Rename: { old_path: "/a", new_path: "/b" } },
};

// The path adapter reads a provider's stat and listing by the keys each holds as its own,
// enumerable and named by text, as JSON would carry it. A key a change to `Object.prototype`
// lends every object, or one a prototype gives, is never read; a stat or an entry that is not a
// plain object is the mount's fault; a symbol key or one that is not enumerable is ignored. A
// child process changes `Object.prototype`, so no other check sees the change.
testCase("a_path_provider_s_answers_are_read_by_their_own_keys_alone", async () => {
    const script = `
    import { createRequire } from "node:module";
    import { Mount } from ${INDEX_URL};
    const require = createRequire(${moduleUrl(CJS_PATH)});
    const { prepareMounts } = require("./lib/mounts.cjs");
    const { fsError } = require("./lib/errors.cjs");
    const missing = () => { throw Object.assign(new Error("missing"), { code: "ENOENT" }); };
    function served(stat, list, request) {
      const provider = {
        stat: (q) => (q === "/" || q === "/d" ? { kind: "dir" } : q === "/a" ? stat() : missing()),
        list: () => list(),
        read: () => Buffer.from("a"),
      };
      const adapter = prepareMounts([new Mount(provider, "/m")]).served.get("/m");
      try {
        return adapter.dispatchSync(request);
      } catch (err) {
        return fsError(err);
      }
    }
    const statOf = (stat) => {
      const got = served(stat, () => [], { StatPath: { path: "/a", follow_symlinks: true } });
      return got.Stat ? { size: got.Stat.size, mtim: got.Stat.mtim_ns, dir: got.Stat.file_type } : got;
    };
    const listOf = (list) => {
      const opened = { Open: { path: "/d", folder_only: true, follow_symlinks: true, open_flags: {}, access: "ReadOnly", fd_flags: {} } };
      const provider = { stat: (q) => (q === "/" || q === "/d" ? { kind: "dir" } : missing()), list, read: () => Buffer.alloc(0) };
      const adapter = prepareMounts([new Mount(provider, "/m")]).served.get("/m");
      try {
        const handle = adapter.dispatchSync(opened).Opened.handle;
        return adapter.dispatchSync({ ReaddirPage: { handle, cursor: null, max_entries: 10 } }).DirPage.entries.map((e) => [e.name, e.file_type]);
      } catch (err) {
        return fsError(err);
      }
    };
    class Getters {
      get kind() { return "file"; }
      get size() { return 7; }
    }
    const seen = {};
    Object.prototype.size = 5;
    Object.prototype.mtimeNs = 7;
    seen.polluted = statOf(() => ({ kind: "file" }));
    Object.prototype.kind = "file";
    seen.noKind = statOf(() => ({ size: 1 }));
    seen.inherited = statOf(() => Object.create({ kind: "file", size: 9 }));
    seen.getters = statOf(() => new Getters());
    delete Object.prototype.kind;
    seen.hidden = statOf(() => Object.defineProperty({ kind: "file" }, "size", { value: 3, enumerable: false }));
    seen.symbol = statOf(() => ({ kind: "file", size: 2, [Symbol("size")]: 4 }));
    Object.prototype.name = "lent";
    seen.entryNoName = listOf(() => [{ kind: "file" }]);
    seen.entryInherited = listOf(() => [Object.create({ name: "x", kind: "file" })]);
    Object.prototype[0] = { name: "x", kind: "file" };
    seen.hole = listOf(() => new Array(1));
    delete Object.prototype[0];
    seen.entry = listOf(() => [{ name: "y", kind: "dir" }]);
    console.log(JSON.stringify(seen));
  `;
  const seen = runChild(script, 60000);
  const fault = (said) => (got) => got.errno === "Io" && got.is_fault && got.message.includes(said);
  assert.deepEqual(seen.polluted, { size: 0, mtim: 0, dir: "RegularFile" });
  assert.ok(fault("names its kind")(seen.noKind), JSON.stringify(seen.noKind));
  assert.ok(fault("plain object")(seen.inherited), JSON.stringify(seen.inherited));
  assert.ok(fault("plain object")(seen.getters), JSON.stringify(seen.getters));
  assert.deepEqual(seen.hidden, { size: 0, mtim: 0, dir: "RegularFile" });
  assert.deepEqual(seen.symbol, { size: 2, mtim: 0, dir: "RegularFile" });
  assert.ok(fault("has a name that is text, not nothing")(seen.entryNoName), JSON.stringify(seen.entryNoName));
  assert.ok(fault("plain object")(seen.entryInherited), JSON.stringify(seen.entryInherited));
  assert.ok(fault("hole")(seen.hole), JSON.stringify(seen.hole));
  assert.deepEqual(seen.entry, [["y", "Directory"]]);
});

// A blocking run, a session's blocking turn, and a session's close cannot wait for a promise. A
// provider function that returns one fails its call as the mount's fault, whichever function it
// is, with a reason that says so, and its rejection never fires as an unhandled one, which would
// end a host with no handler for it. A child process counts them, since the test runner has one.
testCase("a_promise_from_a_path_provider_in_a_blocking_run_is_a_fault_and_never_an_unhandled_rejection", async () => {
  const { dir, manifestPath } = sessionPrograms({ scribe: "session_scribe" });
    const script = `
    import { createRequire } from "node:module";
    import fs from "node:fs";
    import { Mount, Wasiverse, runWasm } from ${INDEX_URL};
    const require = createRequire(${moduleUrl(CJS_PATH)});
    const { prepareMounts } = require("./lib/mounts.cjs");
    const { fsError } = require("./lib/errors.cjs");
    let unhandled = 0;
    process.on("unhandledRejection", () => { unhandled += 1; });
    const later = () => new Promise((_, reject) => setTimeout(() => reject(Object.assign(new Error("full"), { code: "ENOSPC" })), 1));
    const missing = () => { throw Object.assign(new Error("missing"), { code: "ENOENT" }); };
    // A provider over "/a", a file, and "/d", an empty folder, whose function "late" returns a
    // promise that rejects.
    function provider(late) {
      const p = {
        stat: (q) => (q === "/" || q === "/d" ? { kind: "dir" } : q === "/a" ? { kind: "file", size: 1 } : missing()),
        list: () => [],
        read: (q) => (q === "/a" ? Buffer.from("a") : missing()),
        write: () => {},
        mkdir: () => {},
        remove: () => {},
        rmdir: () => {},
        rename: () => {},
      };
      p[late] = later;
      return p;
    }
    const open = (q, extra) => ({ Open: { path: q, folder_only: false, follow_symlinks: true, open_flags: {}, access: "ReadOnly", fd_flags: {}, ...extra } });
    const requests = {
      stat: { StatPath: { path: "/a", follow_symlinks: true } },
      list: { Rmdir: { path: "/d" } },
      read: open("/a"),
      write: open("/n", { open_flags: { create: true, truncate: true }, access: "WriteOnly" }),
      mkdir: { Mkdir: { path: "/x" } },
      remove: { Remove: { path: "/a" } },
      rmdir: { Rmdir: { path: "/d" } },
      rename: { Rename: { old_path: "/a", new_path: "/b" } },
    };
    const seen = {};
    for (const [late, request] of Object.entries(requests)) {
      const adapter = prepareMounts([new Mount(provider(late), "/m", { writable: true })]).served.get("/m");
      try {
        seen[late] = adapter.dispatchSync(request);
      } catch (err) {
        seen[late] = fsError(err);
      }
    }
    // A whole blocking run, whose create reaches an async write.
    const wasm = fs.readFileSync(${JSON.stringify(path.join(tmpWasmDir, "write_and_trap.wasm"))});
    const writer = provider("write");
    writer.stat = (q) => (q === "/" ? { kind: "dir" } : missing());
    const done = runWasm(wasm, ["prog"], { mounts: [new Mount(writer, "/", { writable: true })] });
    seen.run = done.files.faults.map((f) => [f.method, f.error]);
    // A session's blocking turn, whose create reaches an async write, and a session's close,
    // whose write of the file the turn left open is async.
    const wv = ${frontSource({ dir, manifestPath })};
    const turn = provider("write");
    turn.stat = (q) => (q === "/" ? { kind: "dir" } : missing());
    const sess = wv.openSession("scribe", { mounts: [new Mount(turn, "/work", { writable: true })] });
    seen.turn = sess.run("n").files.faults.map((f) => [f.method, f.error]);
    sess.close();
    // A close, as a session's close serves it, of a file written while its write was not yet
    // async.
    let armed = false;
    const closing = provider("rename");
    closing.write = () => (armed ? later() : undefined);
    const prepared = prepareMounts([new Mount(closing, "/m", { writable: true })]);
    prepared.budget.limitBytes = 1024;
    const adapter = prepared.served.get("/m");
    const { handle } = adapter.dispatchSync(requests.write).Opened;
    adapter.dispatchSync({ Write: { handle, data: Buffer.from("x"), target: "Append" } });
    armed = true;
    try {
      seen.close = adapter.dispatchSync({ Close: { handle, commit: true } });
    } catch (err) {
      seen.close = fsError(err);
    }
    await new Promise((r) => setTimeout(r, 50));
    seen.unhandled = unhandled;
    console.log(JSON.stringify(seen));
  `;
  try {
    const seen = runChild(script, 60000);
    const reason = (method) => `${method}: returned a promise, and a blocking run cannot wait for one: use runAsync`;
    for (const method of ["stat", "list", "read", "write", "mkdir", "remove", "rmdir", "rename"]) {
      assert.deepEqual(seen[method], { errno: "Io", message: reason(method), is_fault: true }, method);
    }
    assert.deepEqual(seen.run, [["open", reason("write")]]);
    assert.deepEqual(seen.turn, [["open", reason("write")]]);
    assert.deepEqual(seen.close, { errno: "Io", message: reason("write"), is_fault: true });
    assert.equal(seen.unhandled, 0, "every promise a blocking call dropped had its rejection caught");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// A handle provider may return an errno from any request, as a path provider may, from either
// copy of the library. A structured clone of one is a fault that says to throw an error instead.
testCase("a_handle_provider_may_return_an_errno_from_either_copy_of_the_library", async () => {
  const here = libraryCopy(false);
  const copy = libraryCopy(true);
  const request = { StatPath: { path: "a", follow_symlinks: true } };
  for (const how of ["sync", "async"]) {
    for (const [value, want] of [
      [Errno.ENOENT, { errno: "NoEnt", message: "handle returned ENOENT", is_fault: false }],
      [copy.api.Errno.EACCES, { errno: "Acces", message: "handle returned EACCES", is_fault: false }],
    ]) {
      for (const lib of [here, copy]) {
        const wrap = how === "async" ? async () => value : () => value;
        assert.deepEqual(await answered(lib, wrap, request, how), want, how);
      }
    }
    const got = await answered(here, () => structuredClone(Errno.EIO), request, how);
    assert.equal(got.is_fault, true);
    assert.ok(got.message.includes("whose name is EIO, which is not an Errno"), got.message);
  }
});

testCase("an_errno_from_any_copy_of_the_library_is_that_error_and_any_other_value_from_a_change_a_fault", async () => {
  const here = libraryCopy(false);
  const copy = libraryCopy(true);
  const other = copy.api;
  assert.notEqual(other.Errno, Errno, "the second copy is a copy of its own");
  assert.notEqual(other.Errno.EACCES, Errno.EACCES);
  assert.equal(Errno.EACCES, Errno.EACCES);
  const clone = structuredClone(Errno.EACCES);
  // Each value a provider might hand back for an errno, or by mistake, and what the program
  // gets: an errno from either copy is that errno, and any other value is a fault, never a
  // success, from every function that changes files.
  const cases = [
    ["this copy's Errno", Errno.EACCES, "Acces", false],
    ["the other copy's Errno", other.Errno.EACCES, "Acces", false],
    ["a structured clone", clone, "Io", true, "whose name is EACCES"],
    ["a JSON copy", JSON.parse(JSON.stringify(Errno.EACCES)), "Io", true, 'the text "EACCES"'],
    ["a look-alike", { name: "ENOENT" }, "Io", true, "whose name is ENOENT"],
    ["an error returned", Object.assign(new Error("gone"), { code: "ENOENT" }), "Io", true, "whose code is ENOENT"],
    ["an Errno's prototype", Object.create(Errno.prototype), "Io", true, "an object of type Errno"],
    ["a number", 5, "Io", true, "the number 5"],
    ["true", true, "Io", true, "the boolean true"],
    ["text", "done", "Io", true, 'the text "done"'],
    ["an object", { ok: true }, "Io", true, "an object of type Object"],
  ];
  for (const how of ["sync", "async"]) {
    for (const [method, request] of Object.entries(CHANGE_REQUESTS)) {
      for (const [lib, apiName] of [[here, "this copy"], [copy, "the other copy"]]) {
        for (const [label, value, errno, isFault, said] of cases) {
          const wrap = how === "async" ? (v) => Promise.resolve(v) : (v) => v;
          const got = await servedBy(lib, returning(value, wrap), request, how);
          const where = `${how} ${method} ${label} in ${apiName}`;
          assert.equal(got.errno, errno, `${where}: ${JSON.stringify(got)}`);
          assert.equal(got.is_fault, isFault, where);
          if (isFault) {
            assert.ok(got.message.startsWith(`${method}: returned `), `${where}: ${got.message}`);
            assert.ok(got.message.includes(said), `${where}: ${got.message}`);
          }
          if (isFault && said.startsWith("whose")) {
            assert.ok(got.message.includes("throw an error whose code is"), `${where}: ${got.message}`);
          }
        }
        // Nothing, `undefined` or `null`, is the change made, as Python's `None` is.
        for (const nothing of [undefined, null]) {
          const got = await servedBy(lib, returning(nothing), request, how);
          assert.ok(got.reply !== undefined, `${how} ${method} ${nothing}: ${JSON.stringify(got)}`);
        }
      }
    }
    // From `stat`, `list`, and `read`, the other copy's errno is that errno, and a look-alike a
    // fault that says what it looks like.
    const lookups = [
      ["stat", { StatPath: { path: "/a", follow_symlinks: true } }],
      ["list", CHANGE_REQUESTS.rmdir],
      ["read", { Open: { ...CHANGE_REQUESTS.write.Open, path: "/a", open_flags: {}, access: "ReadOnly" } }],
    ];
    for (const [method, request] of lookups) {
      const provider = returning(undefined);
      provider[method] = () => other.Errno.ENOENT;
      assert.deepEqual(await servedBy(here, provider, request, how), {
        errno: "NoEnt",
        message: `${method} returned ENOENT`,
        is_fault: false,
      });
      provider[method] = () => clone;
      const got = await servedBy(here, provider, request, how);
      assert.equal(got.is_fault, true, method);
      assert.ok(got.message.includes("whose name is EACCES, which is not an Errno"), got.message);
    }
  }
  // A thrown error whose code is either copy's errno is that errno.
  const thrower = returning(undefined);
  thrower.mkdir = () => {
    throw Object.assign(new Error("no"), { code: other.Errno.EPERM });
  };
  assert.equal((await servedBy(here, thrower, CHANGE_REQUESTS.mkdir, "sync")).errno, "Perm");

  // A whole run: the other copy's errno from `write` refuses the program's create, as this
  // copy's does, and a structured clone is a fault, in `runWasm` and `runWasmAsync`.
  const writeWasm = loadWasm("write_and_trap");
  for (const [value, cause] of [
    [other.Errno.EACCES, "denied"],
    [clone, "fault"],
  ]) {
    for (const runner of [runWasm, runWasmAsync]) {
      const store = returning(value);
      store.stat = (p) => (p === "/" ? { kind: "dir" } : missing());
      const done = await runner(writeWasm, ["prog"], { mounts: [new Mount(store, "/", { writable: true })] });
      assert.equal(done.files.refused.length, 1, JSON.stringify(done.files));
      assert.equal(done.files.refused[0].cause, cause);
      assert.equal(done.files.faults.length, cause === "fault" ? 1 : 0);
    }
  }
});

// A handle provider's stat is read by its own keys, as a path stat is: a key the engine's stat does
// not take, such as a path stat's `kind` or `mtimeNs`, is a fault that names it, never dropped.
// A stat, a listing, and a handle's stat made in another realm are taken as this realm's are. A
// reason names what came: the text of an errno's name from `stat` or `list` says it is no errno,
// text that names no errno from a change is described as text, and a listing's entry with no
// kind is called an entry.
testCase("a_handle_stat_takes_its_own_keys_and_each_reason_names_what_came", async () => {
  const here = libraryCopy(false);
  const fault = (message) => ({ errno: "Io", message, is_fault: true });
  const stat = handleStat({ size: 3 });
  const takes = "a stat takes dev, ino, file_type, nlink, size, atim_ns, mtim_ns, ctim_ns, not";
  for (const how of ["sync", "async"]) {
    const served = (reply) => (request) => answered(here, () => reply, request, how);
    const byPath = { StatPath: { path: "a", follow_symlinks: true } };
    const byHandle = { StatHandle: { handle: 1 } };
    const open = { Open: { ...CHANGE_REQUESTS.write.Open, path: "a", open_flags: {}, access: "ReadOnly" } };
    for (const [key, value] of [
      ["kind", "dir"],
      ["mtimeNs", 5],
      ["extra_key", 1],
    ]) {
      const odd = { ...stat, [key]: value };
      assert.deepEqual(await served({ Stat: odd })(byPath), fault(`handle: ${takes} ${key}`), key);
      assert.deepEqual(await served({ Stat: odd })(byHandle), fault(`handle: ${takes} ${key}`), key);
      assert.deepEqual(await served({ Opened: { handle: 1, stat: odd } })(open), fault(`handle: ${takes} ${key}`), key);
    }
    assert.deepEqual(
      await served(undefined)({ Write: { handle: 1, target: "Append", data: Buffer.from([1]) } }),
      fault(
        "handle: returned nothing for Write. The program got EIO, but the change may stand. " +
          "Answer { Written: n }, n the bytes it wrote, or an Errno."
      )
    );
    assert.deepEqual({ ...(await served({ Stat: stat })(byPath)).reply.Stat }, stat);
    const realm = vm.runInNewContext(`({ Stat: ${JSON.stringify(stat)} })`);
    assert.deepEqual({ ...(await served(realm)(byPath)).reply.Stat }, stat, "another realm's handle stat");

    // By path, another realm's stat and listing are taken.
    const other = returning(undefined);
    other.stat = (p) => vm.runInNewContext(p === "/" || p === "/d" ? "({ kind: 'dir' })" : "({ kind: 'file', size: 5 })");
    other.list = () => vm.runInNewContext("[{ name: 'x', kind: 'file' }]");
    const got = await servedBy(here, other, { StatPath: { path: "/a", follow_symlinks: true } }, how);
    assert.equal(got.reply.Stat.size, 5, JSON.stringify(got));
    const adapter = here.mounts.prepareMounts([new Mount(other, "/m")]).served.get("/m");
    const opened = adapter.dispatchSync({ Open: { ...open.Open, path: "/d", folder_only: true } });
    const page = adapter.dispatchSync({ ReaddirPage: { handle: opened.Opened.handle, cursor: null, max_entries: 9 } });
    assert.deepEqual(
      page.DirPage.entries.map((e) => [e.name, e.file_type]),
      [["x", "RegularFile"]]
    );

    // The text of an errno's name is no errno from `stat` or `list`, and the reason says so. From
    // `read` it is the file's text.
    const notErrno = (name) =>
      fault(
        `${name}: returned the text "EACCES", which is not an Errno. Return an Errno, or throw an error ` +
          "whose code is its name."
      );
    const json = returning(undefined);
    json.stat = (p) => (p === "/" || p === "/d" ? { kind: "dir" } : "EACCES");
    assert.deepEqual(await servedBy(here, json, { StatPath: { path: "/a", follow_symlinks: true } }, how), notErrno("stat"));
    const listing = returning(undefined);
    listing.list = () => "EACCES";
    assert.deepEqual(await servedBy(here, listing, CHANGE_REQUESTS.rmdir, how), notErrno("list"));
    const text = returning(undefined);
    text.read = () => "EACCES";
    const reading = here.mounts.prepareMounts([new Mount(text, "/m")]);
    reading.budget.limitBytes = 1024;
    const readOpen = { Open: { ...open.Open, path: "/a" } };
    const read = how === "sync" ? reading.served.get("/m").dispatchSync(readOpen) : await reading.served.get("/m").dispatchAsync(readOpen);
    assert.equal(read.Opened.stat.size, 6, "read's text is the file's");

    // `length`, which the Errno class holds as its own, names no errno.
    const written = await servedBy(here, returning("length"), CHANGE_REQUESTS.mkdir, how);
    assert.ok(written.message.startsWith('mkdir: returned the text "length". The program got EIO'), written.message);

    // A listing's entry with no kind, or of another kind, is called an entry, not a stat.
    for (const [entry, said] of [
      [{ name: "x" }, 'a listing\'s entry names its kind, "file" or "dir"'],
      [{ name: "x", kind: "link" }, 'a listing\'s entry\'s kind is "file" or "dir", not "link"'],
      ["x", 'a listing\'s entry is { name, kind }, not the text "x"'],
    ]) {
      const entries = returning(undefined);
      entries.list = () => [entry];
      assert.deepEqual(await servedBy(here, entries, CHANGE_REQUESTS.rmdir, how), fault(`list: TypeError: ${said}`));
    }
  }
});

// A blocking call reads a returned thenable's `then` once and calls nothing: a thenable that is no
// promise may start its work when its `then` is called, as a query builder does, and the program
// has been told EIO by then. Each method of a path provider, and a handle provider, is held.
testCase("a_blocking_call_never_calls_a_thenable_s_then", async () => {
  let calls = 0;
  let reads = 0;
  const lazy = () => ({
    get then() {
      reads += 1;
      return () => {
        calls += 1;
      };
    },
  });
  const requests = {
    stat: { StatPath: { path: "/a", follow_symlinks: true } },
    list: CHANGE_REQUESTS.rmdir,
    read: { Open: { ...CHANGE_REQUESTS.write.Open, path: "/a", open_flags: {}, access: "ReadOnly" } },
    ...CHANGE_REQUESTS,
  };
  for (const [method, request] of Object.entries(requests)) {
    const provider = returning(undefined);
    provider[method] = lazy;
    const before = reads;
    const got = await servedBy(libraryCopy(false), provider, request, "sync");
    assert.deepEqual(got, {
      errno: "Io",
      message: `${method}: returned a promise, and a blocking run cannot wait for one: use runAsync`,
      is_fault: true,
    });
    assert.equal(reads - before, 1, method);
  }
  const adapter = libraryCopy(false).mounts.prepareMounts([new Mount({ handle: lazy }, "/h")]).served.get("/h");
  assert.throws(
    () => adapter.dispatchSync({ StatPath: { path: "a", follow_symlinks: true } }),
    (err) => err.message === "handle: returned a promise, and a blocking run cannot wait for one: use runAsync"
  );
  assert.equal(calls, 0, "no thenable's then was called");
});

// A change whose function returns a value, as `map.set`, `set.add`, and `map.delete` do in an
// arrow function's body, is a fault whose reason says what came, that the change may stand, and
// what to return. The change stands in the provider's store, as the reason says.
testCase("a_change_that_returns_a_value_says_what_came_that_it_may_stand_and_what_to_return", async () => {
  const here = libraryCopy(false);
  const stands = "The program got EIO, but the change may stand.";
  const byPath = (name, what) =>
    `${name}: returned ${what}. ${stands} Return nothing or an Errno, as a block body does.`;
  const byHandle = (kind, what) =>
    `handle: returned ${what} for ${kind}. ${stands} Return nothing or an Errno, as a block body does.`;
  for (const how of ["sync", "async"]) {
    const files = new Map([["/a", Buffer.from("a")]]);
    const store = returning(undefined);
    store.write = (p, d) => files.set(p, d);
    const write = await servedBy(here, store, CHANGE_REQUESTS.write, how);
    assert.deepEqual(write, { errno: "Io", message: byPath("write", "an object of type Map"), is_fault: true });
    assert.ok(files.has("/n"), "the write stands");

    // By handle: a write is answered with its count, and any other request that changes files
    // with nothing.
    const held = new Map([["/a", Buffer.from("a")]]);
    const folders = new Set(["/"]);
    let written;
    const handle = (req) => {
      if (req.Mkdir) return folders.add(req.Mkdir.path);
      if (req.Remove) return held.delete(req.Remove.path);
      if (req.Write) return written(req.Write);
      return undefined;
    };
    const adapter = here.mounts.prepareMounts([new Mount({ handle }, "/h", { writable: true })]).served.get("/h");
    const ask = (request) => asked(here, adapter, request, how);
    const fault = (message) => ({ errno: "Io", message, is_fault: true });
    assert.deepEqual(await ask({ Mkdir: { mount_id: 1, path: "x" } }), fault(byHandle("Mkdir", "an object of type Set")));
    assert.ok(folders.has("x"), "the folder stands");
    assert.deepEqual(await ask({ Remove: { mount_id: 1, path: "/a" } }), fault(byHandle("Remove", "the boolean true")));
    assert.ok(!held.has("/a"), "the remove stands");
    const writeRequest = { Write: { mount_id: 1, handle: 1, target: { At: 0 }, data: Buffer.from("hi!") } };
    written = (p) => held.set("/f", Buffer.from(p.data));
    assert.deepEqual(
      await ask(writeRequest),
      fault(
        `handle: returned an object of type Map for Write. ${stands} Answer { Written: n }, n the bytes it ` +
          "wrote, or an Errno."
      )
    );
    assert.equal(String(held.get("/f")), "hi!", "the write stands");
    for (const [count, what] of [
      [4, "the number 4"],
      [-1, "the number -1"],
      [1.5, "the number 1.5"],
      [true, "the boolean true"],
      [4n, "the bigint 4"],
      ["3", 'the text "3"'],
    ]) {
      written = () => ({ Written: count });
      assert.deepEqual(
        await ask(writeRequest),
        fault(`handle: Write's count was ${what}. ${stands} Answer a whole number of bytes from 0 to 3.`),
        String(count)
      );
    }
    for (const count of [0, 3, 3n]) {
      written = () => ({ Written: count });
      assert.ok((await ask(writeRequest)).reply, String(count));
    }
  }
});

// A handle provider that answers a request whose answer carries a value with another variant,
// the text "Unit", nothing, or an object with a key beside its variant has given no answer. Each is a
// fault whose reason names the request, what came, and what the request takes, as Python's
// adapter faults an answer of the wrong type, and none is EIO without a word in the record.
testCase("a_handle_reply_of_another_variant_is_a_fault_that_names_what_it_takes", async () => {
  const here = libraryCopy(false);
  const fault = (message) => ({ errno: "Io", message, is_fault: true });
  const stat = handleStat({ size: 3 });
  const open = { Open: { ...CHANGE_REQUESTS.write.Open, path: "a", open_flags: {}, access: "ReadOnly" } };
  const requests = [
    [{ StatPath: { path: "a", follow_symlinks: true } }, "Stat", "{ Stat: stat }"],
    [{ StatHandle: { handle: 1 } }, "Stat", "{ Stat: stat }"],
    [open, "Opened", "{ Opened: { handle, stat } }"],
    [{ ReadAt: { handle: 1, offset: 0, max_bytes: 4 } }, "Bytes", "{ Bytes: bytes }"],
    [{ ReaddirPage: { handle: 1, cursor: null, max_entries: 4 } }, "DirPage", "{ DirPage: { entries, next_cursor } }"],
    [{ Readlink: { path: "l" } }, "LinkTarget", "{ LinkTarget: text }"],
  ];
  const replies = [
    ["Unit", 'the text "Unit"'],
    [{ Unit: null }, "{ Unit }"],
    [{ Written: 1 }, "{ Written }"],
    [{ Bytes: [] }, "{ Bytes }"],
    [{ LinkTarget: "x" }, "{ LinkTarget }"],
    [{ Stat: stat }, "{ Stat }"],
    [{ Opened: { handle: 1, stat } }, "{ Opened }"],
    [{ DirPage: { entries: [], next_cursor: null } }, "{ DirPage }"],
    [5, "the number 5"],
    [[], "an object of type Array"],
    [undefined, "nothing"],
    [null, "nothing"],
  ];
  for (const how of ["sync", "async"]) {
    for (const [request, variant, takes] of requests) {
      const kind = Object.keys(request)[0];
      const own = replies.find(([reply]) => reply && typeof reply === "object" && Object.hasOwn(reply, variant))[0];
      const wrong = [...replies.filter(([reply]) => reply !== own), [{ ...own, extra: 1 }, `{ ${variant}, extra }`]];
      for (const [reply, what] of wrong) {
        const got = await answered(here, () => reply, request, how);
        assert.deepEqual(got, fault(`handle: returned ${what} for ${kind}, which is answered with ${takes} or an Errno`), `${kind} ${what}`);
      }
    }
  }
});

// A handle read answers with the bytes a provider holds as a Node developer holds them: a
// Buffer, such as `fs.readSync` fills, a Uint8Array of any realm, or an array of byte values. A
// link's target and a listing's names are text. Any other value is a fault whose reason names
// what came, never the bridge's own words.
testCase("a_handle_read_answers_with_a_buffer_a_uint8array_or_byte_values", async () => {
  const here = libraryCopy(false);
  const fault = (message) => ({ errno: "Io", message, is_fault: true });
  const read = { ReadAt: { handle: 1, offset: 0, max_bytes: 4 } };
  const link = { Readlink: { path: "l" } };
  const list = { ReaddirPage: { handle: 1, cursor: null, max_entries: 4 } };
  const takes = "a Buffer, a Uint8Array, or an array of byte values";
  const detached = new Uint8Array(new ArrayBuffer(2));
  structuredClone(detached.buffer, { transfer: [detached.buffer] });
  const claims = new Proxy(new Uint8Array(2), {});
  for (const how of ["sync", "async"]) {
    const served = (reply, request) => answered(here, () => reply, request, how);
    for (const [bytes, what] of [
      [Buffer.from("hi!"), "a Buffer"],
      [Buffer.from("xxhi!").subarray(2), "a Buffer over part of its memory"],
      [new Uint8Array([104, 105, 33]), "a Uint8Array"],
      [vm.runInNewContext("new Uint8Array([104, 105, 33])"), "another realm's Uint8Array"],
      [[104, 105, 33], "an array of byte values"],
    ]) {
      assert.deepEqual(await served({ Bytes: bytes }, read), { reply: { Bytes: Buffer.from("hi!") } }, what);
    }
    assert.deepEqual(await served({ Bytes: Buffer.alloc(0) }, read), { reply: { Bytes: Buffer.alloc(0) } });
    for (const [bytes, what] of [
      ["hi", 'the text "hi"'],
      [new Int8Array(2), "an object of type Int8Array"],
      [new ArrayBuffer(2), "an object of type ArrayBuffer"],
      [{ 0: 104 }, "an object of type Object"],
      [claims, "an object that only claims to be a Uint8Array"],
      [[104, 256], "an array whose item 1 is the number 256"],
      [[1.5], "an array whose item 0 is the number 1.5"],
      [[-1], "an array whose item 0 is the number -1"],
      [["1"], 'an array whose item 0 is the text "1"'],
      [[104, , 105], "an array with a hole at item 1"],
    ]) {
      assert.deepEqual(await served({ Bytes: bytes }, read), fault(`handle: ReadAt's Bytes is ${takes}, not ${what}`), what);
    }
    assert.deepEqual(
      await served({ Bytes: detached }, read),
      fault("handle: ReadAt's Bytes is a Uint8Array whose memory was detached, which has no bytes to read")
    );

    // A link's target is text, whole UTF-16, as UTF-8 holds it.
    assert.deepEqual(await served({ LinkTarget: "t" }, link), { reply: { LinkTarget: "t" } });
    assert.deepEqual(
      await served({ LinkTarget: Buffer.from("t") }, link),
      fault("handle: Readlink's LinkTarget is text, not an object of type Buffer")
    );
    assert.deepEqual(
      await served({ LinkTarget: "t\ud800" }, link),
      fault("handle: Readlink's LinkTarget is text with a lone surrogate, which UTF-8 cannot hold")
    );

    // So is each name in a listing.
    const page = (name) => ({ DirPage: { entries: [{ name, ino: 1, file_type: "RegularFile" }], next_cursor: null } });
    assert.deepEqual((await served(page("n"), list)).reply.DirPage.entries[0].name, "n");
    assert.deepEqual(
      await served(page(Buffer.from("n")), list),
      fault("handle: a DirPage entry's name is text, not an object of type Buffer")
    );
    assert.deepEqual(
      await served(page("n\udc00"), list),
      fault("handle: a DirPage entry's name is text with a lone surrogate, which UTF-8 cannot hold")
    );
  }
});

// A listing's entry, a `DirPage`, and an `Opened` take their own keys, as a handle stat does. A key
// such as a path listing's `kind: "dir"` is a fault that names it and the keys taken, never
// dropped while `file_type` says another kind.
testCase("a_handle_listing_and_open_take_their_own_keys", async () => {
  const here = libraryCopy(false);
  const fault = (message) => ({ errno: "Io", message, is_fault: true });
  const stat = handleStat({ size: 3 });
  const entry = { name: "x", ino: 3, file_type: "RegularFile" };
  const open = { Open: { ...CHANGE_REQUESTS.write.Open, path: "a", open_flags: {}, access: "ReadOnly" } };
  const list = { ReaddirPage: { handle: 1, cursor: null, max_entries: 4 } };
  for (const how of ["sync", "async"]) {
    const served = (reply, request) => answered(here, () => reply, request, how);
    const page = (entries, more = {}) => ({ DirPage: { entries, next_cursor: null, ...more } });
    for (const [reply, request, message] of [
      [page([{ ...entry, kind: "dir" }]), list, "a DirPage entry takes name, ino, file_type, not kind"],
      [page([entry], { more: true }), list, "a DirPage takes entries, next_cursor, not more"],
      [page(["x"]), list, 'a DirPage entry is { name, ino, file_type }, not the text "x"'],
      [{ Opened: { handle: 1, stat, path: "/a" } }, open, "an Opened takes handle, stat, not path"],
    ]) {
      assert.deepEqual(await served(reply, request), fault(`handle: ${message}`), message);
    }
    assert.deepEqual((await served(page([entry]), list)).reply.DirPage.entries.length, 1);
    assert.deepEqual((await served({ DirPage: { entries: [entry] } }, list)).reply.DirPage.entries.length, 1);
    assert.equal((await served({ Opened: { handle: 1, stat } }, open)).reply.Opened.handle, 1);
  }
});

// A call whose reply carries no value, such as a close or a sync, is answered by a provider by
// handle that returns nothing, as most JavaScript does: `undefined` and `null` are the answer
// "Unit", blocking or async, with no fault. A close the caller was inside when it left may have
// taken effect, and a close with no commit may then come for a handle the provider released:
// one that answers it with nothing, or with "Unit", records no fault either.
testCase("a_handle_provider_that_returns_nothing_has_answered_a_call_with_no_value", async () => {
  const { prepareMounts } = createRequire(import.meta.url)(path.resolve(__dirname, "../lib/mounts.cjs"));
  const held = new Set([1]);
  for (const nothing of ["Unit", undefined, null]) {
    const handle = (req) => {
      if (req.Close) held.delete(req.Close.handle);
      return nothing;
    };
    for (const source of [{ handle }, { handle: async (req) => handle(req) }]) {
      const adapter = prepareMounts([new Mount(source, "/w", { writable: true })]).served.get("/w");
      const blocking = source.handle === handle;
      for (const req of [
        { Close: { handle: 7, commit: false } },
        { Close: { handle: 1, commit: true } },
        { Sync: { handle: 1, data_only: false } },
        { SetSize: { handle: 1, size: 0 } },
        { Mkdir: { path: "d" } },
        { Rmdir: { path: "d" } },
      ]) {
        if (blocking) assert.equal(adapter.dispatchSync(req), "Unit", JSON.stringify(req));
        assert.equal(await adapter.dispatchAsync(req), "Unit", JSON.stringify(req));
      }
    }
  }
});

// The record keeps a fault's first 200 characters, so each reason a provider's wrong answer gives
// says what came, and what to return, within them. Each is built here at its longest: the
// longest method or request, a type, a key, and a name of 300 characters, which a reason cuts,
// the longest errno, and the largest count.
testCase("every_reason_for_a_provider_s_wrong_answer_fits_the_record", async () => {
  const here = libraryCopy(false);
  const RECORD = 200;
  const long = "L".repeat(300);
  const Long = { [long]: class {} }[long];
  const longest = Object.keys(Errno).reduce((a, b) => (b.length > a.length ? b : a));
  const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 3, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
  const entry = { name: "x", ino: 3, file_type: "RegularFile" };
  const fits = (got, end, what) => {
    assert.equal(got.is_fault, true, `${what}: ${JSON.stringify(got)}`);
    assert.ok(got.message.length <= RECORD, `${what} is ${got.message.length} long: ${got.message}`);
    assert.ok(got.message.endsWith(end), `${what} ends ${JSON.stringify(end)}: ${got.message}`);
  };
  const byHandle = (reply, request) => {
    const mount = new Mount({ handle: () => reply }, "/h", { writable: true });
    return asked(here, here.mounts.prepareMounts([mount]).served.get("/h"), request, "sync");
  };
  const fields = { mount_id: 1, handle: 1, path: "a", size: 0, old_path: "a", new_path: "b", target: "Append" };

  // A path provider's change, and a value that names an errno but is none, from any function.
  for (const name of Object.keys(CHANGE_REQUESTS)) {
    fits(await servedBy(here, returning(new Long()), CHANGE_REQUESTS[name], "sync"), "as a block body does.", name);
    fits(await servedBy(here, returning(10n ** 99n), CHANGE_REQUESTS[name], "sync"), "as a block body does.", name);
    const errnoLike = Object.assign(new Long(), { code: longest });
    fits(await servedBy(here, returning(errnoLike), CHANGE_REQUESTS[name], "sync"), "whose code is its name.", name);
  }
  // A path provider's stat and listing.
  const keyed = returning(undefined);
  keyed.stat = (p) => (p === "/" || p === "/d" ? { kind: "dir" } : { kind: "file", [long]: 1 });
  fits(await servedBy(here, keyed, { StatPath: { path: "/a", follow_symlinks: true } }, "sync"), "...", "stat key");
  for (const [item, end] of [
    [{ name: long, kind: "file" }, '..."'],
    [{ name: "x", kind: "file", [long]: 1 }, "..."],
  ]) {
    const listing = returning(undefined);
    listing.list = () => [item];
    fits(await servedBy(here, listing, CHANGE_REQUESTS.rmdir, "sync"), end, "listing");
  }

  // A handle provider's change, write, and answer of another variant.
  for (const kind of ["SetSize", "SetFlags", "Sync", "Close", "Mkdir", "Remove", "Rmdir", "Rename", "SetTimes", "Symlink", "Link"]) {
    fits(await byHandle(new Long(), { [kind]: fields }), "as a block body does.", kind);
  }
  // A write that claims the largest count. The Buffer the provider is handed is made from what
  // `valueOf` gives, no bytes, so the check spends no memory on bytes it never reads.
  const write = { Write: { ...fields, data: { length: Number.MAX_SAFE_INTEGER, valueOf: () => [] } } };
  fits(await byHandle(new Long(), write), "or an Errno.", "write");
  fits(await byHandle({ Written: 10n ** 99n }, write), `from 0 to ${Number.MAX_SAFE_INTEGER}.`, "count");
  fits(await byHandle({ Written: new Long() }, write), `from 0 to ${Number.MAX_SAFE_INTEGER}.`, "count");
  for (const kind of ["Open", "ReadAt", "StatHandle", "StatPath", "ReaddirPage", "Readlink"]) {
    fits(await byHandle(new Long(), { [kind]: { ...fields, offset: 0, max_bytes: 1 } }), "or an Errno", kind);
    fits(await byHandle({ [long]: 1 }, { [kind]: { ...fields, offset: 0, max_bytes: 1 } }), "or an Errno", kind);
  }
  // A handle provider's bytes, text, and keys. A read's bad byte is named by its place, which
  // takes at most ten digits more than the first.
  const read = { ReadAt: { ...fields, offset: 0, max_bytes: 1 } };
  fits(await byHandle({ Bytes: new Long() }, read), `an object of type ${long.slice(0, 40)}...`, "bytes");
  const item = await byHandle({ Bytes: [new Long()] }, read);
  fits({ ...item, message: item.message + "0".repeat(9) }, "0".repeat(9), "a byte");
  fits(await byHandle({ LinkTarget: new Long() }, { Readlink: fields }), "...", "link");
  const list = { ReaddirPage: { ...fields, cursor: null, max_entries: 1 } };
  fits(await byHandle({ DirPage: { entries: [{ ...entry, name: new Long() }] } }, list), "...", "name");
  fits(await byHandle({ DirPage: { entries: [long] } }, list), '..."', "entry");
  fits(await byHandle({ DirPage: { entries: [{ ...entry, [long]: 1 }] } }, list), "...", "entry key");
  fits(await byHandle({ DirPage: { entries: [], [long]: 1 } }, list), "...", "page key");
  const open = { Open: { ...CHANGE_REQUESTS.write.Open, ...fields } };
  fits(await byHandle({ Opened: { handle: 1, stat, [long]: 1 } }, open), "...", "open key");
  fits(await byHandle({ Opened: { handle: 1, stat: { ...stat, [long]: 1 } } }, open), "...", "stat key");
});

// A count in a provider's answer that is no count is a fault that names the field and what came. A
// number past 2^53 - 1 may be another than the one the provider meant, so the reason says to give
// a BigInt, or, for an open's handle, which every later request carries as a number, a smaller
// one. The same words come in a blocking and an async call.
testCase("a_count_that_is_no_count_is_a_fault_that_names_its_field", async () => {
  const here = libraryCopy(false);
  const fault = (message) => ({ errno: "Io", message, is_fault: true });
  const stat = handleStat();
  const byPath = { StatPath: { path: "/a", follow_symlinks: true } };
  const open = { Open: { ...CHANGE_REQUESTS.write.Open, path: "a", open_flags: {}, access: "ReadOnly" } };
  const list = { ReaddirPage: { handle: 1, cursor: null, max_entries: 9 } };
  const past = "is the number 1152921504606847000, past 2^53 - 1, where a number is not exact.";
  const page = (ino) => ({ DirPage: { entries: [{ name: "x", ino: 1, file_type: "RegularFile" }, { name: "y", ino, file_type: "RegularFile" }], next_cursor: null } });
  for (const how of ["sync", "async"]) {
    for (const [reply, request, said] of [
      [{ Stat: { ...stat, ino: 2 ** 60 } }, byPath, "Stat.ino " + past + " Give it as a BigInt."],
      [{ Stat: { ...stat, size: "5" } }, byPath, 'Stat.size is a count, not the text "5"'],
      [{ Stat: { ...stat, size: null } }, byPath, "Stat.size is a count, not null"],
      [{ Stat: { ...stat, nlink: 1.5 } }, byPath, "Stat.nlink is a whole number from 0, not the number 1.5"],
      [{ Stat: { ...stat, dev: -1n } }, byPath, "Stat.dev is from 0 to 2^64 - 1, not the bigint -1"],
      [{ Opened: { handle: 7, stat: { ...stat, mtim_ns: 2 ** 60 } } }, open, "Opened.stat.mtim_ns " + past + " Give it as a BigInt."],
      [{ Opened: { handle: 2 ** 60, stat } }, open, "Opened.handle " + past + " Give a smaller one."],
      [{ Opened: { handle: "7", stat } }, open, 'Opened.handle is a count, not the text "7"'],
      [page(2 ** 60), list, "DirPage.entries[1].ino " + past + " Give it as a BigInt."],
    ]) {
      assert.deepEqual(await answered(here, () => reply, request, how), fault("handle: " + said), said);
    }
    for (const [info, said] of [
      [{ kind: "file", size: 2 ** 60 }, "a stat's size " + past + " Give it as a BigInt."],
      [{ kind: "file", mtimeNs: 2 ** 60 }, "a stat's mtimeNs " + past + " Give it as a BigInt."],
      [{ kind: "file", size: "3" }, 'a stat\'s size is a count, not the text "3"'],
    ]) {
      const provider = { ...returning(undefined), stat: () => info };
      assert.deepEqual(await servedBy(here, provider, byPath, how), fault("stat: TypeError: " + said), said);
    }
  }
});

// A read's answer of a wrong type is a fault that names the type it got. An errno this version of
// the library does not know, thrown as a system error's code or returned as a later version's
// Errno, is a fault that names it as an errno.
testCase("a_fault_names_the_type_or_the_errno_a_provider_gave", async () => {
  const here = libraryCopy(false);
  const fault = (message) => ({ errno: "Io", message, is_fault: true });
  const open = { Open: { ...CHANGE_REQUESTS.write.Open, path: "/a", open_flags: {}, access: "ReadOnly" } };
  const byPath = { StatPath: { path: "/a", follow_symlinks: true } };
  const full = Object.assign(new Error("too many open files"), { code: "EMFILE", syscall: "open" });
  const fields = Object.getOwnPropertyDescriptors(Errno.EIO);
  for (const key of Reflect.ownKeys(fields)) if (fields[key].value === "EIO") fields[key] = { value: "ELATER" };
  const later = Object.create(null, fields);
  for (const how of ["sync", "async"]) {
    for (const [value, what] of [
      [5, "the number 5"],
      [undefined, "nothing"],
      [[104, 105], "an object of type Array"],
      [new Map(), "an object of type Map"],
    ]) {
      const provider = { ...returning(undefined), read: () => value };
      const said = "read: TypeError: expected a Buffer, a Uint8Array, or a string, not " + what;
      assert.deepEqual(await servedBy(here, provider, open, how), fault(said), what);
    }
    const unknown = (name) => "the errno " + name + ", which this version of wasiverse does not know";
    const thrower = { ...returning(undefined), stat: () => { throw full; } };
    assert.deepEqual(await servedBy(here, thrower, byPath, how), fault("stat: " + unknown("EMFILE") + ": Error: too many open files"));
    const returner = { ...returning(undefined), stat: () => later };
    assert.deepEqual(await servedBy(here, returner, byPath, how), fault("stat: returned " + unknown("ELATER")));
    const handler = () => { throw full; };
    assert.deepEqual(await answered(here, handler, byPath, how), fault(unknown("EMFILE") + ": Error: too many open files"));
  }
});

// A provider may transfer a Buffer it gave or was given, which takes the file's bytes from under
// the program. The next call that needs them is a fault that names the Buffer and the file, never
// a read of zeros or an error of the runtime's own. What the program had written since is kept.
testCase("a_buffer_a_provider_detaches_is_named_in_the_fault", () => {
  const files = new Map([["/f", Buffer.from(new ArrayBuffer(200_000))]]);
  const provider = keepingProvider(files);
  const take = () => {
    const { buffer } = files.get("/f");
    structuredClone(buffer, { transfer: [buffer] });
  };
  const named = (err) =>
    err.message === 'the memory of the Buffer shared with the provider for "/f" was detached or cut while the file was open';
  const m = drivenMount(provider);
  const h = m.open("/f");
  m.write(h, "kept", 0);
  take();
  assert.throws(() => m.read(h, 150_000, 10), named, "a read of the provider's own Buffer");
  assert.throws(() => m.write(h, "x", 150_000), named, "a write over a part of it");
  assert.throws(() => m.sync(h), named, "a sync of the whole");
  assert.equal(m.read(h, 0, 4).toString(), "kept");
  // The same for a Buffer a sync gave the provider, which the file shares after.
  const made = m.open("/g", { create: true, truncate: true });
  m.write(made, "x".repeat(10_000), 0);
  m.sync(made);
  const { buffer } = files.get("/g");
  structuredClone(buffer, { transfer: [buffer] });
  assert.throws(() => m.read(made, 0, 10), (err) => /for "\/g" was detached/.test(err.message));
  // The write that failed counts as it was let in, and a close gives all of it back.
  assert.throws(() => m.write(h, "x".repeat(50_000), 200_000), named, "a write past the end");
  // A close still lets the file go.
  assert.throws(() => m.close(h), named);
  m.close(made, false);
  assert.deepEqual([m.adapter.handles.size, m.budget.usedBytes], [0, 0]);
});

// Each Buffer a provider is given is its own to transfer, one with no bytes too. A file cut to
// nothing shares no memory with another file, on another mount or in a later run.
testCase("an_empty_file_shares_its_buffer_with_no_other", () => {
  const transfers = () => {
    const files = new Map([["/f", Buffer.from("old text")]]);
    const provider = keepingProvider(files);
    const { write } = provider;
    provider.write = (path, data) => {
      const { buffer } = data;
      const answer = write.call(provider, path, Buffer.from(data));
      structuredClone(buffer, { transfer: [buffer] });
      return answer;
    };
    return [files, provider];
  };
  const [files, first] = transfers();
  const [others, second] = transfers();
  for (const [held, m] of [[files, drivenMount(first)], [others, drivenMount(second)]]) {
    const h = m.open("/f");
    // Cut to nothing, handed over, written again, and cut and handed over again.
    for (let i = 0; i < 2; i += 1) {
      m.size(h, 0);
      assert.equal(m.read(h, 0, 10).length, 0);
      m.sync(h);
      assert.equal(held.get("/f").length, 0);
      m.write(h, "new", 0);
      m.write(h, "er", 3);
      assert.equal(m.read(h, 0, 10).toString(), "newer");
    }
    m.close(h);
    assert.equal(held.get("/f").toString(), "newer");
  }
});

// A provider may keep the empty Buffer its own `read` gave, and transfer it while the file is open.
testCase("an_empty_buffer_a_provider_read_and_transferred_holds_nothing_up", () => {
  const files = new Map([["/f", Buffer.alloc(0)]]);
  const m = drivenMount(keepingProvider(files));
  const h = m.open("/f");
  const { buffer } = files.get("/f");
  structuredClone(buffer, { transfer: [buffer] });
  assert.equal(m.read(h, 0, 10).length, 0);
  m.size(h, 4);
  m.size(h, 0);
  m.sync(h);
  assert.equal(files.get("/f").length, 0);
  assert.notEqual(files.get("/f").buffer, buffer);
  m.close(h);
});

// A Buffer whose memory was moved to another thread, or cut, reads as empty. Taken so from a
// provider's `read`, a program that adds to a file would lose what was there.
testCase("a_buffer_with_no_memory_left_is_a_fault_and_never_an_empty_file", async () => {
  const taken = () => {
    const b = Buffer.from(new Uint8Array(8).fill(65).buffer);
    structuredClone(b.buffer, { transfer: [b.buffer] });
    return [b, "a Uint8Array whose memory was detached has no bytes to read"];
  };
  const cut = () => {
    const memory = new ArrayBuffer(8, { maxByteLength: 8 });
    const b = Buffer.from(memory, 4, 4);
    memory.resize(2);
    return [b, "a Uint8Array whose memory shrank below it has no bytes to read"];
  };
  const here = libraryCopy(false);
  const open = { Open: { ...CHANGE_REQUESTS.write.Open, path: "/a", open_flags: {}, access: "ReadWrite" } };
  for (const how of ["sync", "async"]) {
    for (const [b, why] of [taken(), cut()]) {
      const provider = { ...returning(undefined), read: () => b };
      assert.deepEqual(await servedBy(here, provider, open, how), { errno: "Io", message: `read: TypeError: ${why}`, is_fault: true });
    }
  }
  // The program that made a host call reads that the host failed, as after a throw.
  for (const runner of [runWasm, runWasmAsync]) {
    for (const [b] of [taken(), cut()]) {
      const done = await runner(loadWasm("host_door"), ["door"], { onHostCall: () => b });
      assert.equal(done.stdout.toString("utf8"), "HOST_FAULT");
    }
  }
});

// A Buffer of "AAA" whose memory is moved so many microtasks from now.
function movedAfter(steps) {
  const b = Buffer.from(new Uint8Array(3).fill(65).buffer);
  const step = (left) => (left > 0 ? queueMicrotask(() => step(left - 1)) : structuredClone(b.buffer, { transfer: [b.buffer] }));
  step(steps);
  return b;
}

// The library checks an async answer, and waits once more before the engine copies it. A caller may
// move the memory at any step between, and the program never reads that as an empty answer.
testCase("an_answer_whose_memory_is_moved_at_any_step_is_whole_or_a_fault", async () => {
  const seen = new Set();
  for (let steps = 1; steps <= 20; steps++) {
    const host = await runWasmAsync(loadWasm("host_door"), ["door"], { onHostCall: () => movedAfter(steps) });
    seen.add(host.stdout.toString("utf8"));
    let reads = 0;
    const handle = async (req) => {
      const [kind] = Object.keys(req);
      if (kind === "StatPath") return { Stat: handleStat({ file_type: "Directory" }) };
      if (kind === "Open") return { Opened: { handle: 7, stat: handleStat({ size: 3 }) } };
      if (kind === "StatHandle") return { Stat: handleStat({ size: 3 }) };
      if (kind === "ReadAt") return { Bytes: reads++ === 0 ? movedAfter(steps) : Buffer.alloc(0) };
      return "Unit";
    };
    const file = await runWasmAsync(loadWasm("read_named"), ["read", "f"], { mounts: [new Mount({ handle }, "/m")] });
    const said = file.stdout.toString("utf8");
    assert.ok(said === "AAA" || file.files.faults.length === 1, `${steps}: ${said}, ${JSON.stringify(file.files)}`);
  }
  assert.deepEqual([...seen].sort(), ["AAA", "HOST_FAULT"]);
});

// The same for a file served by its path, which a program opens and adds to. Taken as empty, it
// would be written back with only what the program added.
testCase("a_file_whose_memory_is_moved_at_any_step_keeps_what_it_held", async () => {
  const here = libraryCopy(false);
  const ends = new Set();
  for (let steps = 1; steps <= 20; steps++) {
    const files = new Map([["/a", Buffer.from("AAA")]]);
    const provider = { ...keepingProvider(files), read: async () => movedAfter(steps) };
    const { served, budget } = here.mounts.prepareMounts([new here.api.Mount(provider, "/m", { writable: true })]);
    budget.limitBytes = 1 << 20;
    const adapter = served.get("/m");
    let fault = null;
    try {
      const open = { ...CHANGE_REQUESTS.write.Open, path: "/a", open_flags: {}, access: "ReadWrite" };
      const { handle } = (await adapter.dispatchAsync({ Open: open })).Opened;
      await adapter.dispatchAsync({ Write: { handle, target: "Append", data: Buffer.from("B") } });
      await adapter.dispatchAsync({ Close: { handle, commit: true } });
    } catch (err) {
      fault = here.errors.fsError(err);
    }
    if (fault !== null) assert.deepEqual([fault.errno, fault.is_fault], ["Io", true], `${steps}: ${fault.message}`);
    const held = files.get("/a").toString();
    assert.equal(held, fault === null ? "AAAB" : "AAA", `${steps}: ${fault?.message}`);
    ends.add(held);
  }
  assert.ok(ends.has("AAA"));
});

await main();
