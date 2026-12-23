// A cancel, a time limit, or a thrown error while a mount holds open files.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";

import { Wasiverse, Mount, Errno, runWasm, runWasmAsync } from "../index.mjs";
import {
  CJS_PATH, tmpWasmDir, loadWasm, freshFront, testCase, INDEX_URL, runChild, sessionPrograms,
  handleStat, fileHandles, keepingProvider, settles, main,
} from "./helpers.mjs";

// A mount served by handle for the duo program: `a.txt` is handle 1 and `b.txt` handle 2. It
// logs each sync and close by the file's name, and calls `onSync` with the name before a sync.
function duoHandles(log, onSync = () => {}) {
  const name = (h) => (h === 1 ? "a" : "b");
  const handle = fileHandles((kind, p) => {
    if (kind === "Open") return { Opened: { handle: p.path.endsWith("a.txt") ? 1 : 2, stat: handleStat() } };
    if (kind === "Sync") {
      onSync(name(p.handle));
      log.push(`sync ${name(p.handle)}`);
    }
    if (kind === "Close") log.push(`close ${name(p.handle)} keeps=${p.commit}`);
  });
  return new Mount({ handle }, "/work", { writable: true });
}

// An error thrown out of the driver as the turn hands its two files over, here by the answer to
// the sync of `a`, gives the turn's event up. What was handed over before is kept, and nothing
// was: so no more is synced, each file is closed with no commit, and the shutdown is skipped.
testCase("a_turn_its_driver_leaves_by_a_thrown_error_keeps_only_what_was_handed_over", async () => {
  const { dir, wv } = sessionPrograms({ duo: "session_duo" });
  try {
    for (const how of ["run", "runAsync"]) {
      const log = [];
      let armed = false;
      const sess = wv.openSession("duo", { mounts: [duoHandles(log, (f) => { armed = f === "a"; })] });
      const answer = sess._native.answer.bind(sess._native);
      // The error is thrown before the addon is reached, so no barrier in the addon sees it,
      // and the session's own abandon alone ends the turn.
      sess._native.answer = (...args) => {
        if (armed) {
          armed = false;
          throw new Error("an internal error");
        }
        return answer(...args);
      };
      await assert.rejects(async () => sess[how]("n"), /an internal error/);
      assert.deepEqual(
        [sess.endedReason, sess.shutdownOutcome],
        ["closed", "skipped"],
        `${how}: ${JSON.stringify(log)}`,
      );
      assert.deepEqual(log, ["sync a", "close a keeps=false", "close b keeps=false"], how);
      assert.throws(() => sess.run("n"), { code: "ERR_WASIVERSE_SESSION_ENDED" });
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// The caller's signal aborts in its mount's sync of `a`, the first of the two files a finished
// turn hands over. A cancel stops the call: no file call reaches the mount after it, so `b` is
// never synced, and nothing is committed.
testCase("a_signal_aborted_in_the_hand_over_calls_the_mount_no_more", async () => {
  const { dir, wv } = sessionPrograms({ duo: "session_duo" });
  try {
    const log = [];
    const ac = new AbortController();
    const sess = wv.openSession("duo", {
      mounts: [duoHandles(log, (f) => { if (f === "a") ac.abort(); })],
    });
    await sess.runAsync("n", { signal: ac.signal }).catch(() => {});
    await new Promise((resolve) => setTimeout(resolve, 100));
    assert.deepEqual(log.slice(0, 1), ["sync a"], JSON.stringify(log));
    assert.deepEqual(log.slice(1).filter((e) => !e.endsWith("keeps=false")), [], JSON.stringify(log));
    try {
      sess.close();
    } catch {}
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// A mount served by handle for the trio programs: `a.txt`, `b.txt`, and `c.txt` are handles 1,
// 2, and 3. It logs each write, sync, and close by the file's name, and calls `onCall` with what it
// logged once it has answered. With `asynchronous` its method returns a promise.
function trioHandles(log, onCall = () => {}, asynchronous = false) {
  const name = (h) => "abc"[h - 1];
  const handle = fileHandles((kind, p) => {
    if (kind === "Open") return { Opened: { handle: 1 + "abc".indexOf(p.path.slice(-5, -4)), stat: handleStat() } };
    let entry = null;
    if (kind === "Write") entry = `write ${name(p.handle)}`;
    if (kind === "Sync") entry = `sync ${name(p.handle)}`;
    if (kind === "Close") entry = `close ${name(p.handle)} keeps=${p.commit}`;
    if (entry !== null) {
      log.push(entry);
      onCall(entry);
    }
  });
  return new Mount({ handle: asynchronous ? async (req) => handle(req) : handle }, "/work", { writable: true });
}

// The program leaves `a`, `b`, and `c` open, and its turn returns, or its run exits. The
// caller's signal aborts from inside the mount's call for `a`, the first file handed over: its
// sync in a turn, its committing close at a run's exit. What the mount answered stays answered.
// No file call reaches the mount after it but a close with no commit for each file still open.
// The call is stopped `cancelled`, and a session ends with it, its shutdown skipped.
testCase("a_signal_aborted_in_the_hand_over_closes_each_open_file_and_ends_cancelled", async () => {
  const { dir, wv } = sessionPrograms({ trio: "session_trio" });
  try {
    for (const how of ["run", "runAsync", "runWasm", "runWasmAsync"]) {
      for (const asynchronous of how.endsWith("Async") ? [false, true] : [false]) {
        const log = [];
        const ac = new AbortController();
        const oneShot = how.startsWith("runWasm");
        const first = oneShot ? "close a keeps=true" : "sync a";
        const mount = trioHandles(log, (entry) => { if (entry === first) ac.abort(); }, asynchronous);
        const options = { mounts: [mount], signal: ac.signal };
        const at = `${how}${asynchronous ? " with an async mount" : ""}`;
        let done;
        let sess = null;
        if (oneShot) {
          done = await wv[how](loadWasm("run_trio"), ["trio"], options);
        } else {
          sess = wv.openSession("trio", { mounts: [mount] });
          done = await sess[how]("n", { signal: ac.signal });
        }
        const after = log.slice(log.indexOf(first) + 1);
        const open = oneShot ? "bc" : "abc";
        assert.deepEqual(after, [...open].map((f) => `close ${f} keeps=false`), `${at}: ${JSON.stringify(log)}`);
        assert.equal(done.stopped, "cancelled", at);
        if (sess !== null) {
          assert.equal(sess.endedReason, "cancelled", at);
          assert.equal(sess.shutdownOutcome, "skipped", at);
        }
      }
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// A one-shot run's driver throws as it answers the mount's call named: the write of `a` while
// the program runs, or the committing close of `a` at its exit. The run is left as a session's
// turn is given up: what the mount answered before is kept, no call reaches it after but a
// close with no commit for each file still open, the one whose call was left among them, and
// the caller's error is the one raised.
testCase("a_run_its_driver_leaves_by_a_thrown_error_closes_each_open_file", async () => {
  const wv = freshFront();
  for (const how of ["runWasm", "runWasmAsync"]) {
    for (const [at, after] of [
      ["write a", ["close a keeps=false"]],
      ["close a keeps=true", ["close a keeps=false", "close b keeps=false", "close c keeps=false"]],
    ]) {
      const log = [];
      let armed = false;
      const mount = trioHandles(log, (entry) => { armed = armed || entry === at; });
      throwingAnswers(wv, () => {
        const now = armed;
        armed = false;
        return now;
      });
      try {
        await assert.rejects(async () => wv[how](loadWasm("run_trio"), ["trio"], { mounts: [mount] }), /an internal error/);
      } finally {
        delete wv._startWasm;
      }
      const row = `${how} at ${at}: ${JSON.stringify(log)}`;
      assert.deepEqual(log.slice(log.indexOf(at) + 1), after, row);
    }
  }
});

// Make `wv` throw an internal error as it answers the first event after `armed()` holds, as a
// driver that fails does, for the one-shot runs of a module of the caller's own.
function throwingAnswers(wv, armed) {
  const start = wv._startWasm.bind(wv);
  wv._startWasm = (...args) => {
    const got = start(...args);
    const answer = got.stepper.answer.bind(got.stepper);
    got.stepper.answer = (...a) => {
      if (armed()) throw new Error("an internal error");
      return answer(...a);
    };
    return got;
  };
}

// An async provider by handle is asked one call at a time, at a cancel and at a leave as in a
// run: a call the cancel cut short is awaited before the first close, and a leave's closes are
// made one at a time, each awaited, all before the caller's promise settles. Both come at the
// run's exit, inside the committing close of `a`, so two files or three are still open.
testCase("an_async_provider_is_asked_one_call_at_a_time_at_a_cancel_and_a_leave", async () => {
  const wv = freshFront();
  const at = "close a keeps=true";
  for (const [how, closes] of [["cancel", "bc"], ["leave", "abc"]]) {
    const log = [];
    const counts = { now: 0, most: 0 };
    const ac = new AbortController();
    let tripped = false;
    const inner = trioHandles(log, (entry) => {
      if (entry !== at) return;
      tripped = true;
      if (how === "cancel") ac.abort();
    }).source.handle;
    const mount = new Mount(
      {
        handle: async (req) => {
          counts.now += 1;
          counts.most = Math.max(counts.most, counts.now);
          try {
            const reply = inner(req);
            await new Promise((resolve) => setTimeout(resolve, 30));
            return reply;
          } finally {
            counts.now -= 1;
          }
        },
      },
      "/work",
      { writable: true },
    );
    if (how === "leave") throwingAnswers(wv, () => tripped);
    try {
      const run = wv.runWasmAsync(loadWasm("run_trio"), ["trio"], { mounts: [mount], signal: ac.signal });
      if (how === "cancel") assert.equal((await run).stopped, "cancelled");
      else await assert.rejects(run, /an internal error/);
    } finally {
      delete wv._startWasm;
    }
    const row = `${how}: ${JSON.stringify(log)}`;
    assert.equal(counts.now, 0, `every call settled before the caller's promise: ${row}`);
    assert.equal(counts.most, 1, row);
    assert.deepEqual(log.slice(log.indexOf(at) + 1), [...closes].map((f) => `close ${f} keeps=false`), row);
  }
});

// A close that rejects at a cancel or a leave, blocking or async, never fires as an unhandled
// rejection: each such promise has its rejection caught.
testCase("a_close_that_rejects_at_a_cancel_or_a_leave_is_never_an_unhandled_rejection", async () => {
  const wasmPath = path.join(tmpWasmDir, "run_trio_child.wasm");
  fs.writeFileSync(wasmPath, loadWasm("run_trio"));
  const storeDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-front-"));
    const script = `
    import fs from "node:fs";
    import { Errno, Mount, Wasiverse } from ${INDEX_URL};
    let unhandled = 0;
    process.on("unhandledRejection", () => { unhandled += 1; });
    const wasm = fs.readFileSync(${JSON.stringify(wasmPath)});
    const wv = new Wasiverse({ store: ${JSON.stringify(storeDir)}, disableCache: true });
    const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
    let armed = false;
    const ac = new AbortController();
    const reply = (req) => {
      const kind = Object.keys(req)[0];
      if (kind === "StatPath") return { Stat: { ...stat, file_type: "Directory" } };
      if (kind === "Open") return { Opened: { handle: 1, stat } };
      if (kind === "StatHandle") return { Stat: stat };
      if (kind === "Write") { armed = true; if (cancels) ac.abort(); return { Written: req.Write.data.length }; }
      return "Unit";
    };
    let cancels = false;
    const handle = (asynchronous) => (req) => {
      if (req.Close) return Promise.reject(new Error("the close failed"));
      return asynchronous ? Promise.resolve(reply(req)) : reply(req);
    };
    const start = wv._startWasm.bind(wv);
    wv._startWasm = (...args) => {
      const got = start(...args);
      const answer = got.stepper.answer.bind(got.stepper);
      got.stepper.answer = (...a) => { if (armed && !cancels) throw new Error("left"); return answer(...a); };
      return got;
    };
    const mount = (asynchronous) => new Mount({ handle: handle(asynchronous) }, "/work", { writable: true });
    try { wv.runWasm(wasm, ["trio"], { mounts: [mount(false)] }); } catch {}
    armed = false;
    try { await wv.runWasmAsync(wasm, ["trio"], { mounts: [mount(true)] }); } catch {}
    armed = false;
    cancels = true;
    const done = await wv.runWasmAsync(wasm, ["trio"], { mounts: [mount(true)], signal: ac.signal });
    await new Promise((r) => setTimeout(r, 50));
    console.log(JSON.stringify({ unhandled, stopped: done.stopped, faults: done.files.faults.length }));
  `;
  try {
    const seen = runChild(script, 120000);
    assert.equal(seen.unhandled, 0, JSON.stringify(seen));
    assert.equal(seen.stopped, "cancelled", JSON.stringify(seen));
  } finally {
    fs.rmSync(storeDir, { recursive: true, force: true });
  }
});

// A blocking turn that quits runs the program's shutdown before its result is made, and serves
// the shutdown's closes. The signal aborts inside the committing close of `a`, the only time
// JavaScript runs then. What the mount answered stays answered, `b` and `c` are closed with no
// commit, and the turn and the session end `cancelled`, the shutdown cut short.
testCase("a_signal_aborted_in_a_quits_shutdown_stops_the_turn_cancelled", () => {
  const { dir, wv } = sessionPrograms({ trio: "session_trio" });
  try {
    const log = [];
    const ac = new AbortController();
    const at = "close a keeps=true";
    const mount = trioHandles(log, (entry) => { if (entry === at) ac.abort(); });
    const s = wv.openSession("trio", { mounts: [mount] });
    const done = s.run("q", { signal: ac.signal });
    assert.deepEqual(log.slice(log.indexOf(at) + 1), ["close b keeps=false", "close c keeps=false"], JSON.stringify(log));
    assert.equal(done.stopped, "cancelled");
    assert.equal(s.endedReason, "cancelled");
    assert.equal(s.shutdownOutcome, "stopped");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// The key a check gives the grace a stopped call is awaited for, in place of the library's
// second, so a check of a call that never settles takes a fifth of it.
const TEST_GRACE_MS = Symbol.for("wasiverse.testGraceMs");

const GRACE_MS = 200;

// Give the library the grace a check takes, or its own again with `null`.
function setGrace(ms) {
  createRequire(import.meta.url)(CJS_PATH)[TEST_GRACE_MS] = ms;
}

// An async provider by handle for the pair program, mounted at `/<tag>`. Each file is the handle
// of its name's letter. It logs each call that names a file, as `<tag> <call> <name>`, counts the
// calls it has in flight in `counts`, and answers each as `answer(entry, reply)` says: by
// default with `reply` at once.
function pairHandles(tag, log, counts, answer = (_entry, reply) => reply) {
  const stat = handleStat({ size: 1 });
  const folder = { ...stat, file_type: "Directory" };
  const name = (h) => String.fromCharCode(h);
  const handle = async (req) => {
    const kind = Object.keys(req)[0];
    const p = req[kind];
    counts.now += 1;
    counts.most = Math.max(counts.most, counts.now);
    try {
      if (kind === "StatPath") return { Stat: folder };
      if (kind === "Open") {
        const file = /([a-z])\.txt$/.exec(p.path);
        return { Opened: { handle: file ? file[1].charCodeAt(0) : 1, stat: file ? stat : folder } };
      }
      if (kind === "StatHandle") return { Stat: p.handle === 1 ? folder : stat };
      if (p.handle === 1) return "Unit";
      const entry = `${tag} ${kind === "ReadAt" ? "read" : kind.toLowerCase()} ${name(p.handle)}` +
        (kind === "Close" ? ` keeps=${p.commit}` : "");
      log.push(entry);
      const reply = kind === "ReadAt" ? { Bytes: Buffer.from("R") } : kind === "Write" ? { Written: p.data.length } : "Unit";
      return await answer(entry, reply);
    } finally {
      counts.now -= 1;
    }
  };
  return new Mount({ handle }, `/${tag}`, { writable: true });
}

// Count the unhandled rejections while `fn` runs, and for `settleMs` after.
async function unhandledDuring(fn, settleMs) {
  let unhandled = 0;
  const count = () => {
    unhandled += 1;
  };
  process.on("unhandledRejection", count);
  try {
    await fn();
    await new Promise((resolve) => setTimeout(resolve, settleMs));
  } finally {
    process.off("unhandledRejection", count);
  }
  return unhandled;
}

// The program writes `a` on `/one` and reads `r` on `/two`, whose read never settles: the
// caller's signal aborts inside it, or the turn's time limit passes. The read is awaited for the
// grace alone. Then `/two` is called no more, since a call of its is still in flight, and the
// record names it as a fault. The turn stops, the session ends and lets go of what it staged, and
// `a` on `/one` is still closed with no commit. A read that settles later, by a rejection, is
// caught. `/one` is served by handle, whose close is seen, and by path, whose staged bytes are.
testCase("a_call_a_stop_cut_short_that_never_settles_is_given_a_grace_then_its_mount_no_more", async () => {
  const { dir, wv } = sessionPrograms({ pair: "session_pair" });
  setGrace(GRACE_MS);
  try {
    for (const how of ["abort", "time limit"]) {
      for (const one of ["handle", "path"]) {
        const row = `${how}, /one by ${one}`;
        const log = [];
        const counts = { now: 0, most: 0 };
        const ac = new AbortController();
        const late = how === "abort" ? () => new Promise(() => {}) : () => new Promise((_, reject) => {
          setTimeout(() => reject(new Error("too late")), 3 * GRACE_MS);
        });
        const two = pairHandles("two", log, counts, (entry, reply) => {
          if (entry !== "two read r") return reply;
          if (how === "abort") ac.abort();
          return late();
        });
        const files = new Map();
        const first = one === "handle"
          ? pairHandles("one", log, { now: 0, most: 0 })
          : new Mount(keepingProvider(files), "/one", { writable: true });
        const s = wv.openSession("pair", { mounts: [first, two] });
        const t0 = performance.now();
        let done;
        const unhandled = await unhandledDuring(async () => {
          const turn = s.runAsync("n", how === "abort" ? { signal: ac.signal } : { timeoutMs: 300 });
          done = await settles(turn, row);
        }, 4 * GRACE_MS);
        const ms = performance.now() - t0;
        assert.equal(done.error, undefined, `${row}: ${done.error}`);
        assert.equal(done.value.stopped, how === "abort" ? "cancelled" : "timeout", row);
        assert.ok(ms >= GRACE_MS, `${row}: settled in ${ms} ms, before the grace`);
        assert.ok(ms < 10_000, `${row}: settled in ${ms} ms`);
        assert.equal(s.endedReason, how === "abort" ? "cancelled" : "timeout", row);
        assert.equal(s.shutdownOutcome, "skipped", row);
        const fault = done.value.files.faults.find((f) => f.path.startsWith("/two"));
        assert.ok(fault, `${row}: ${JSON.stringify(done.value.files.faults)}`);
        assert.match(fault.error, /\/two.*did not settle/, row);
        const after = log.slice(log.indexOf("two read r") + 1);
        assert.deepEqual(after.filter((e) => e.startsWith("two")), [], `${row}: ${JSON.stringify(log)}`);
        if (one === "handle") assert.deepEqual(after, ["one close a keeps=false"], `${row}: ${JSON.stringify(log)}`);
        else assert.deepEqual([...files.keys()], ["/a.txt"], row);
        for (const adapter of s._handlers.served.values()) {
          assert.equal(adapter.budget?.usedBytes ?? 0, 0, `${row}: staged bytes`);
          assert.equal(adapter.handles?.size ?? 0, 0, `${row}: staged files`);
        }
        assert.equal(counts.most, 1, row);
        assert.equal(unhandled, 0, row);
      }
    }
  } finally {
    setGrace(null);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// A close of a leave or a cancel that never settles is given the grace too: then its mount is
// called no more, the other mount's file is still closed, and the caller's promise settles. The
// leave is the driver's error as it answers the read of `r`; the cancel is the signal aborted
// inside that read, which answers.
testCase("a_close_at_a_leave_or_a_cancel_that_never_settles_is_given_a_grace_then_its_mount_no_more", async () => {
  const { dir, wv } = sessionPrograms({ pair: "session_pair" });
  setGrace(GRACE_MS);
  try {
    for (const how of ["leave", "cancel"]) {
      const log = [];
      const counts = { one: { now: 0, most: 0 }, two: { now: 0, most: 0 } };
      const ac = new AbortController();
      let armed = false;
      const one = pairHandles("one", log, counts.one, (entry, reply) => (entry === "one close a keeps=false" ? new Promise(() => {}) : reply));
      const two = pairHandles("two", log, counts.two, (entry, reply) => {
        if (entry === "two read r") {
          if (how === "cancel") ac.abort();
          else armed = true;
        }
        return reply;
      });
      const s = wv.openSession("pair", { mounts: [one, two] });
      const answer = s._native.answer.bind(s._native);
      s._native.answer = (...a) => {
        if (armed) {
          armed = false;
          throw new Error("an internal error");
        }
        return answer(...a);
      };
      let done;
      const unhandled = await unhandledDuring(async () => {
        done = await settles(s.runAsync("n", { signal: ac.signal }), how);
      }, 2 * GRACE_MS);
      if (how === "leave") assert.match(String(done.error), /an internal error/, how);
      else assert.equal(done.value.stopped, "cancelled", how);
      const after = log.slice(log.indexOf("two read r") + 1);
      assert.deepEqual(after, ["one close a keeps=false", "two close r keeps=false"], `${how}: ${JSON.stringify(log)}`);
      assert.equal(s.endedReason, how === "leave" ? "closed" : "cancelled", how);
      assert.deepEqual([counts.one.most, counts.two.most], [1, 1], how);
      assert.equal(unhandled, 0, how);
      s.close();
      assert.deepEqual(log.slice(log.indexOf("two read r") + 1), after, how);
    }
  } finally {
    setGrace(null);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// One stop waits one grace in all, however many mounts' calls never settle, so the caller's
// promise settles in about that time. A mount whose close settles soon still has it made after
// another took the whole grace.
testCase("a_stop_s_calls_and_closes_share_one_grace", async () => {
  const { dir, wv } = sessionPrograms({ pair: "session_pair" });
  const grace = 600;
  setGrace(grace);
  try {
    for (const closes of ["never", "soon"]) {
      const log = [];
      const ac = new AbortController();
      let closed = false;
      const one = pairHandles("one", log, { now: 0, most: 0 }, (entry, reply) => {
        if (entry !== "one close a keeps=false") return reply;
        if (closes === "never") return new Promise(() => {});
        return new Promise((resolve) => setTimeout(() => resolve(((closed = true), reply)), 5));
      });
      let stopped;
      const two = pairHandles("two", log, { now: 0, most: 0 }, (entry, reply) => {
        if (entry !== "two read r") return reply;
        stopped = performance.now();
        ac.abort();
        return new Promise(() => {});
      });
      const s = wv.openSession("pair", { mounts: [one, two] });
      const done = await s.runAsync("n", { signal: ac.signal });
      const ms = performance.now() - stopped;
      assert.equal(done.stopped, "cancelled", closes);
      assert.ok(ms >= grace - 5 && ms < 1.7 * grace, closes + ": settled " + ms + " ms after the stop");
      assert.deepEqual(log.slice(log.indexOf("two read r") + 1), ["one close a keeps=false"], closes);
      const late = done.files.faults.filter((f) => /did not settle/.test(f.error)).map((f) => f.path);
      assert.deepEqual(late, closes === "never" ? ["/two", "/one"] : ["/two"], JSON.stringify(done.files.faults));
      assert.equal(closed, closes === "soon", closes);
    }
  } finally {
    setGrace(null);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// A signal aborts inside the committing close of \`a\`, the first of three files a run hands over
// at its exit, and the mount answers it a moment later. The answer is kept: the record says
// what the mount took, and names \`a\` only where the mount said it took nothing.
testCase("an_answer_that_settles_after_a_stop_is_kept_in_the_record", async () => {
  const wv = freshFront();
  for (const says of ["taken", "no space"]) {
    const ac = new AbortController();
    const { handle } = trioHandles([]).source;
    const mount = new Mount(
      {
        handle: async (req) => {
          const reply = handle(req);
          if (req.Close?.handle === 1) {
            ac.abort();
            await new Promise((resolve) => setTimeout(resolve, 30));
            if (says === "no space") return Errno.ENOSPC;
          }
          return reply;
        },
      },
      "/work",
      { writable: true },
    );
    const done = await wv.runWasmAsync(loadWasm("run_trio"), ["trio"], { mounts: [mount], signal: ac.signal });
    assert.equal(done.stopped, "cancelled", says);
    const refused = done.files.refused.map((r) => [r.method, r.paths[0], r.errno]);
    const lost = [["close", "/work/b.txt", "ECANCELED"], ["close", "/work/c.txt", "ECANCELED"]];
    assert.deepEqual(refused, says === "taken" ? lost : [["close", "/work/a.txt", "ENOSPC"], ...lost], says);
    assert.deepEqual(done.files.faults, [], says);
  }
});

// The time limit ends a turn or a run that waits on a provider, as it ends one that waits on a
// tool, while the program runs and while its files are handed over. A call that settles within
// the grace keeps its answer. Each file still open is closed with no commit.
testCase("the_time_limit_ends_a_call_that_waits_on_a_provider", async () => {
  const { dir, wv } = sessionPrograms({ trio: "session_trio" });
  setGrace(GRACE_MS);
  try {
    for (const oneShot of [false, true]) {
      for (const [at, waits] of [["write a", "never"], ["hand-over", "never"], ["hand-over", "a while"]]) {
        const row = (oneShot ? "a run" : "a turn") + ", " + at + ", " + waits;
        const held = at === "hand-over" ? (oneShot ? "close a keeps=true" : "sync a") : at;
        const log = [];
        const { handle } = trioHandles(log).source;
        const mount = new Mount(
          {
            handle: async (req) => {
              const reply = handle(req);
              if (log.at(-1) === held && !req.StatHandle) {
                await new Promise((resolve) => waits === "never" || setTimeout(resolve, 400));
              }
              return reply;
            },
          },
          "/work",
          { writable: true },
        );
        const started = performance.now();
        let sess;
        let done;
        if (oneShot) {
          done = await wv.runWasmAsync(loadWasm("run_trio"), ["trio"], { mounts: [mount], timeoutMs: 300 });
        } else {
          sess = wv.openSession("trio", { mounts: [mount], timeoutMs: 300 });
          done = await sess.runAsync("n");
        }
        const ms = performance.now() - started;
        assert.equal(done.stopped, "timeout", row);
        assert.ok(ms >= 290 && ms < 5000, row + ": ended after " + ms + " ms");
        if (sess) assert.deepEqual([sess.endedReason, sess.shutdownOutcome], ["timeout", "skipped"], row);
        const after = log.slice(log.indexOf(held) + 1);
        const open = at === "hand-over" ? (oneShot ? "bc" : "abc") : "a";
        const closes = waits === "never" ? [] : [...open].map((f) => "close " + f + " keeps=false");
        assert.deepEqual(after, closes, row + ": " + JSON.stringify(log));
        const never = done.files.faults.filter((f) => /did not settle/.test(f.error));
        assert.equal(never.length, waits === "never" ? 1 : 0, row + ": " + JSON.stringify(done.files.faults));
      }
    }
  } finally {
    setGrace(null);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// The wait on a mount ends a little before the run's own time does. A call that gave no answer by
// then stops the run there: a program that is given an errno goes on, and one that takes no
// notice of it could end by itself in what is left. The wait here ends far ahead of the limit, so
// a program that goes on is seen to. A call the mount did answer is answered with that, and the
// program has the rest of its time.
testCase("a_wait_that_ends_at_the_time_limit_stops_a_program_that_takes_no_notice_of_errnos", async () => {
  const { dir, wv } = sessionPrograms({ duo: "session_duo" });
  setGrace(GRACE_MS);
  try {
    const waitOnce = (stepper) => Object.defineProperty(stepper, "waitMs", { get: () => 20 });
    const start = wv._startWasm.bind(wv);
    wv._startWasm = (...args) => {
      const got = start(...args);
      waitOnce(got.stepper);
      return got;
    };
    for (const oneShot of [false, true]) {
      for (const [held, waits, stops] of [
        // An open that creates a file asks for more than its first stat, so the stop cuts it.
        ["stat /b.txt", "a while", true],
        ["stat /b.txt", "never", true],
        ["write /b.txt", "never", true],
        // The write is the open's last call, so the mount's answer is the open's.
        ["write /b.txt", "a while", false],
      ]) {
        const row = (oneShot ? "a run" : "a turn") + ", " + held + ", " + waits;
        const log = [];
        const files = new Map();
        const kept = keepingProvider(files);
        let first = true;
        const answer = async (call, reply) => {
          log.push(call);
          if (call === held && first) {
            first = false;
            await new Promise((resolve) => waits === "never" || setTimeout(resolve, 60));
          }
          return reply();
        };
        const source = Object.fromEntries(
          Object.entries(kept)
            .filter(([, fn]) => typeof fn === "function")
            .map(([method, fn]) => [method, (p, ...rest) => answer(method + " " + p, () => fn(p, ...rest))]),
        );
        const mount = new Mount(source, "/work", { writable: true });
        let done;
        let sess;
        if (oneShot) {
          done = await wv.runWasmAsync(loadWasm("run_trio"), ["trio"], { mounts: [mount], timeoutMs: 60_000 });
        } else {
          sess = wv.openSession("duo", { mounts: [mount], timeoutMs: 60_000 });
          waitOnce(sess._native);
          done = await sess.runAsync("n");
        }
        assert.equal(done.stopped, stops ? "timeout" : null, row);
        if (stops) {
          assert.equal(done.exitCode, null, row);
          assert.equal(log.at(-1), held, row + ": the mount is asked no more: " + JSON.stringify(log));
          if (sess) assert.equal(sess.endedReason, "timeout", row);
        } else {
          assert.equal(files.get("/b.txt").toString(), "B", row);
          sess?.close();
        }
        const faults = done.files.faults.map((x) => /did not settle/.test(x.error));
        assert.deepEqual(faults, waits === "never" ? [true] : [], row + ": " + JSON.stringify(done.files.faults));
      }
    }
  } finally {
    setGrace(null);
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

await main();
