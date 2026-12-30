// Sessions by name: turns, snapshots, bounds, and how a session ends.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  Wasiverse, Session, Snapshot, Completed, Mount, ERROR_CODES, tool, runWasm, packages, stats,
} from "../index.mjs";
import {
  loadWasm, testCase, INDEX_URL, runChild, frontSource, sessionPrograms, handleStat, fileHandles,
  missing, emptyFolder, keepingProvider, EMPTY, catalogEntry, catalogStore, sessionStore, storeFront, freshFront,
  throwsWith, settles, main,
} from "./helpers.mjs";

// A session that ends, whatever ended it, lets go of the bytes the path adapter staged for the
// program's open files. The adapter's own table and count say so.
testCase("an_ended_session_holds_no_staged_bytes", async () => {
  const { dir, wv } = sessionPrograms({ scribe: "session_scribe" });
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const endings = [
    ["idle", { idleTimeoutMs: 300 }, async (sess) => { await sleep(600); return sess.endedReason; }],
    ["lifetime", { lifetimeMs: 1500 }, async (sess) => { await sleep(1800); return sess.endedReason; }],
    ["close", {}, async (sess) => { sess.close(); return sess.endedReason; }],
    ["a stop", {}, async (sess) => { sess.run("f", { timeoutMs: 200 }); return sess.endedReason; }],
    ["an exit", {}, async (sess) => { sess.run("x"); return sess.endedReason; }],
    ["an async stop", {}, async (sess) => { await sess.runAsync("f", { timeoutMs: 200 }); return sess.endedReason; }],
  ];
  for (const [label, options, end] of endings) {
    const mount = new Mount(emptyFolder(), "/work", { writable: true });
    const sess = wv.openSession("scribe", { mounts: [mount], ...options });
    const adapter = sess._handlers.served.get("/work");
    assert.equal(sess.run("n").exitCode, 0, label);
    assert.deepEqual([adapter.handles.size, adapter.budget.usedBytes], [1, 5], label);
    assert.notEqual(await end(sess), null, label);
    assert.deepEqual([adapter.handles.size, adapter.budget.usedBytes], [0, 0], label);
    sess.close();
  }
});

// A turn a cancel stopped ends its session, whenever the signal was aborted: one aborted before
// the turn stops it before its code runs. The file an earlier turn left open is closed as at any
// stop, without the writes the mount was not yet given.
testCase("a_signal_aborted_before_the_turn_runs_nothing_and_ends_the_session", async () => {
  const { dir, wv } = sessionPrograms({ scribe: "session_scribe" });
  const log = [];
  const handle = fileHandles((kind, p) => {
    if (kind === "Sync") log.push("sync");
    if (kind === "Close") log.push(`close keeps=${p.commit}`);
  });
  const mount = new Mount({ handle }, "/work", { writable: true });
  const sess = wv.openSession("scribe", { mounts: [mount] });
  assert.equal(sess.run("n").exitCode, 0);
  const abort = new AbortController();
  abort.abort();
  const done = await sess.runAsync("n", { signal: abort.signal });
  assert.deepEqual([done.exitCode, done.stopped, done.fuelUsed], [null, "cancelled", null]);
  assert.deepEqual(done.files.refused, []);
  assert.deepEqual([sess.endedReason, sess.shutdownOutcome], ["cancelled", "skipped"]);
  throwsWith(() => sess.run("n"), ERROR_CODES.SESSION_ENDED, "the session has ended: cancelled");
  assert.deepEqual(log, ["sync", "close keeps=false"]);
  fs.rmSync(dir, { recursive: true, force: true });
});

// A blocking call cannot see a signal aborted while it runs, but one aborted before it starts
// stops it as a cancel does: a one-shot run runs nothing, and a turn ends its session.
testCase("a_signal_aborted_before_a_blocking_call_stops_it_before_it_runs", () => {
  const store = sessionStore();
  const wv = storeFront(store);
  const aborted = () => {
    const abort = new AbortController();
    abort.abort();
    return abort.signal;
  };
  const seen = {};
  const stoppedBefore = (done, what) => { seen[what] = [done.exitCode, done.stopped, done.fuelUsed]; };
  try {
    stoppedBefore(wv.runWasm(loadWasm("exit_code"), ["0"], { signal: aborted() }), "runWasm");
    stoppedBefore(runWasm(loadWasm("exit_code"), ["0"], { signal: aborted() }), "the module's runWasm");
    stoppedBefore(wv.run("plain", ["0"], { signal: aborted() }), "run");
    assert.equal(wv.runWasm(loadWasm("exit_code"), ["0"], { signal: new AbortController().signal }).exitCode, 42);
    const sess = wv.openSession("toy");
    assert.equal(sess.run("one;").exitCode, 0);
    stoppedBefore(sess.run("one;", { signal: aborted() }), "a session's run");
    seen.endedReason = sess.endedReason;
    const before = [null, "cancelled", null];
    assert.deepEqual(seen, {
      runWasm: before,
      "the module's runWasm": before,
      run: before,
      "a session's run": before,
      endedReason: "cancelled",
    });
    throwsWith(() => sess.run("one;"), ERROR_CODES.SESSION_ENDED, "the session has ended: cancelled");
    assert.throws(() => wv.run("toy", [], { signal: {} }), (err) => err.message === "signal must be an AbortSignal");
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

// A mount's answer that cannot be read fails the call it answered, and the session goes on to
// serve the next turn's calls.
testCase("a_session_goes_on_after_a_mount_answers_what_cannot_be_read", async () => {
  const { dir, wv } = sessionPrograms({ scribe: "session_scribe" });
  for (const bad of [2 ** 60, 2n ** 64n, -1, "5"]) {
    let size = bad;
    const written = [];
    const handle = fileHandles((kind, p) => {
      const stat = handleStat({ size });
      if (kind === "Open") return { Opened: { handle: 7, stat } };
      if (kind === "StatHandle") return { Stat: stat };
      if (kind === "Write") written.push(Buffer.from(p.data).toString());
    });
    const mount = new Mount({ handle }, "/work", { writable: true });
    const sess = wv.openSession("scribe", { mounts: [mount] });
    const label = String(bad);
    const first = sess.run("n");
    assert.equal(first.exitCode, 0, label);
    assert.ok(first.files.faults.length >= 1, label);
    assert.deepEqual(written, [], label);
    size = 0;
    const second = await sess.runAsync("n");
    assert.deepEqual([second.exitCode, second.files.faults], [0, []], label);
    assert.deepEqual(written, ["saved"], label);
    assert.equal(sess.endedReason, null, label);
    sess.close();
  }
});

// Whatever a mount answers or throws, reading it never throws out of the turn: an array with a
// hole, or a thrown value whose `code` or prototype cannot be read, fails the call it answered
// with EIO as the mount's fault, and the session's next turn runs. A child runs the turns, so an
// abort is seen as the child's signal.
testCase("no_answer_or_thrown_value_of_a_mount_leaves_a_session_busy", () => {
  const { dir, manifestPath } = sessionPrograms({ scribe: "session_scribe" });
  const script = `
    import api from ${INDEX_URL};
    const { Wasiverse, Mount } = api;
    const wv = ${frontSource({ dir, manifestPath })};
    const stat = () => ({ dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 });
    const holed = [];
    holed[2] = 1;
    const unreadable = (message) => new Proxy({}, {
      get() { throw new Error(message); },
      getPrototypeOf() { throw new Error(message); },
      has() { throw new Error(message); },
      ownKeys() { throw new Error(message); },
    });
    const badOpen = {
      "a hole": () => ({ Opened: { handle: 7, stat: { ...stat(), size: holed } } }),
      "a code getter that throws": () => { throw { get code() { throw new Error("code getter"); } }; },
      "a proxy that throws": () => { throw unreadable("trap"); },
      "a reply that is a proxy": () => unreadable("trap"),
      "a key with a lone surrogate": () => ({ Opened: { handle: 7, stat: { ...stat(), ["x\\ud800"]: 1 } } }),
    };
    const seen = {};
    for (const [name, open] of Object.entries(badOpen)) {
      for (const firstAsync of [false, true]) {
        let bad = true;
        const written = [];
        const mount = new Mount({
          handle: (req) => {
            const kind = Object.keys(req)[0];
            const p = req[kind];
            if (kind === "StatPath") return { Stat: { ...stat(), file_type: "Directory" } };
            if (kind === "Open") {
              if (bad) { bad = false; return open(); }
              return { Opened: { handle: 7, stat: stat() } };
            }
            if (kind === "StatHandle") return { Stat: stat() };
            if (kind === "Write") { written.push(Buffer.from(p.data).toString()); return { Written: p.data.length }; }
            return "Unit";
          },
        }, "/work", { writable: true });
        const sess = wv.openSession("scribe", { mounts: [mount] });
        const key = name + (firstAsync ? " async" : " sync");
        try {
          const first = firstAsync ? await sess.runAsync("n") : sess.run("n");
          const second = firstAsync ? sess.run("n") : await sess.runAsync("n");
          seen[key] = [first.exitCode, first.files.faults.map((f) => f.error), second.exitCode,
            second.files.faults.length, written, sess.endedReason];
        } catch (err) {
          seen[key] = ["threw", err.code, String(err.message).slice(0, 200)];
        } finally {
          sess.close();
        }
      }
    }
    console.log(JSON.stringify(seen));
  `;
  try {
    const seen = runChild(script, 60000);
    for (const name of [
      "a hole", "a code getter that throws", "a proxy that throws", "a reply that is a proxy",
      "a key with a lone surrogate",
    ]) {
      for (const how of ["sync", "async"]) {
        const got = seen[`${name} ${how}`];
        assert.equal(got[0], 0, `${name} ${how}: ${JSON.stringify(got)}`);
        assert.equal(got[1].length, 1, `${name} ${how}: ${JSON.stringify(got)}`);
        assert.deepEqual(got.slice(2), [0, 0, ["saved"], null], `${name} ${how}: ${JSON.stringify(got)}`);
      }
    }
    for (const how of ["sync", "async"]) {
      assert.match(seen[`a hole ${how}`][1][0], /an array with a hole/);
      assert.match(seen[`a key with a lone surrogate ${how}`][1][0], /a key holds a lone surrogate/);
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// A store of two session programs that use the host door: `door` counts its turns and answers
// `d-<text>` through the door, and `broken` has no `host_alloc`, so a door turn of it fails.
function doorStore() {
  return catalogStore("door", (dir) => [
    catalogEntry(dir, "door", "", true, false, "reactor", loadWasm("session_reactor"), true),
    catalogEntry(dir, "broken", "", true, false, "reactor", loadWasm("broken_reactor"), true),
  ]);
}

testCase("an_idle_session_ends_at_its_idle_time_and_frees_its_memory", async () => {
  const wv = storeFront(sessionStore());
  const sess = wv.openSession("toy", { idleTimeoutMs: 1 });
  // The session's timer ends it with no call and frees its memory before the end is told; the
  // backstop fails the test by name.
  assert.equal(await sess._native.waitEnded(60_000), "idle", "the timer ended the session before the backstop");
  assert.equal(sess.endedReason, "idle");
  assert.throws(() => sess.run("i"), (err) => err.code === ERROR_CODES.SESSION_ENDED);
});

testCase("a_refused_second_turn_keeps_the_first_turns_cancel", async () => {
  const wv = storeFront(doorStore());
  let entered;
  const inDoor = new Promise((resolve) => (entered = resolve));
  const sess = wv.openSession("door", {
    timeoutMs: 30_000,
    onHostCall: () => {
      entered();
      return new Promise(() => {});
    },
  });
  const abort = new AbortController();
  const first = sess.runAsync("d-held", { signal: abort.signal });
  await inDoor;
  throwsWith(() => sess.run("i"), ERROR_CODES.SESSION_BUSY, "a turn is already running in this session");
  abort.abort();
  const done = await first;
  assert.equal(done.stopped, "cancelled");
  sess.close();
});

testCase("a_close_during_a_step_closes_after_it_and_nothing_waits_on_the_step", async () => {
  const wv = storeFront(sessionStore());
  const sess = wv.openSession("toy");
  const pending = sess.runAsync("s;", { stdin: Buffer.alloc(8 * 1024 * 1024, 120), maxOutputBytes: 16 });
  // The getters are read first, and the refused snapshot then says whether the turn was still
  // under way. A turn that was answers both getters with null at once. How long a step takes is
  // not the test's to fix, so either case may come, and each is checked exactly.
  const read = [sess.endedReason, sess.shutdownOutcome];
  let refusal = null;
  try {
    sess.snapshot();
  } catch (err) {
    refusal = [err.code, err.message];
  }
  if (refusal && refusal[0] === ERROR_CODES.SESSION_BUSY) {
    assert.deepEqual(read, [null, null]);
    assert.equal(refusal[1], "a turn is already running in this session");
  } else {
    assert.equal(refusal[0], ERROR_CODES.SESSION_ENDED, JSON.stringify([read, refusal]));
  }
  sess.close();
  await pending.catch(() => {});
  // The close interrupts the step, which may end first by its own cut output, by the interrupt,
  // or by the close: which one wins is the scheduler's. No shutdown runs after any of them.
  assert.ok(["error", "cancelled", "closed"].includes(sess.endedReason), sess.endedReason);
  assert.equal(sess.shutdownOutcome, "skipped");
  assert.throws(() => sess.run("i"), (err) => err.code === ERROR_CODES.SESSION_ENDED);
});

// A store of one program, `life`: a session program with snapshots and the host door. Its turn
// `d` sends the rest of its code through the door, `s` sleeps until the turn is cancelled, `q`
// quits, and any other code is written back.
function lifeStore() {
  return catalogStore("life", (dir) => [
    catalogEntry(dir, "life", "", true, true, "reactor", loadWasm("session_life"), true),
  ]);
}

const TURN_RUNNING = "a turn is already running in this session";

testCase("a_sessions_calls_answer_with_the_tables_codes_and_words", async () => {
  const wv = storeFront(lifeStore());
  let entered;
  let release;
  const inDoor = new Promise((resolve) => (entered = resolve));
  const sess = wv.openSession("life", {
    onHostCall: () => {
      entered();
      return new Promise((resolve) => (release = resolve));
    },
  });
  // Before a turn of its own has returned, a session is refused in plain words.
  assert.throws(
    () => sess.snapshot(),
    (err) =>
      err.code === ERROR_CODES.SNAPSHOT_FAILED &&
      err.message === "snapshot failed (no turn): a snapshot needs a turn that returned: run a turn first" &&
      err.reason === "no turn" &&
      err.completed === null
  );
  assert.throws(
    () => sess._native.stepSync(),
    (err) => err.message === "[ERR_WASIVERSE_INVALID_STATE] no turn is running in this session"
  );
  // While a turn waits on the caller's function, a turn and a snapshot are busy, and the
  // getters answer at once.
  const first = sess.runAsync("dwait");
  await inDoor;
  throwsWith(() => sess.run("x"), ERROR_CODES.SESSION_BUSY, TURN_RUNNING);
  throwsWith(() => sess.snapshot(), ERROR_CODES.SESSION_BUSY, TURN_RUNNING);
  assert.deepEqual([sess.endedReason, sess.shutdownOutcome], [null, null]);
  release(Buffer.from("ok"));
  await first;
  assert.ok(sess.snapshot() instanceof Snapshot);
  const fork = wv.openSession("life", { snapshot: sess.snapshot() });
  // A session from a snapshot needs a turn of its own too, and is refused in the same words.
  assert.throws(
    () => fork.snapshot(),
    (err) =>
      err.code === ERROR_CODES.SNAPSHOT_FAILED &&
      err.message === "snapshot failed (no turn): a snapshot needs a turn that returned: run a turn first"
  );
  fork.run("x");
  assert.ok(fork.snapshot() instanceof Snapshot);
  fork.close();
  const quit = sess.run("q");
  assert.equal(quit.exitCode, 7);
  for (const call of [() => sess.run("x"), () => sess.snapshot()]) {
    throwsWith(call, ERROR_CODES.SESSION_ENDED, "the session has ended: quit");
    // The error carries why the session ended, as the other libraries' errors do.
    assert.throws(call, (err) => err.reason === "quit");
  }
  await assert.rejects(
    sess.runAsync("x"),
    (err) => err.code === ERROR_CODES.SESSION_ENDED && err.reason === "quit"
  );
  assert.throws(
    () => sess._native.stepSync(),
    (err) => err.message === "[ERR_WASIVERSE_SESSION_ENDED] the session has ended: quit"
  );
  sess.close();
  assert.deepEqual([sess.endedReason, sess.shutdownOutcome], ["quit", "finished"]);
});

testCase("a_close_during_a_turn_never_waits_and_the_turn_settles", async () => {
  const wv = storeFront(lifeStore());
  const sess = wv.openSession("life");
  const pending = sess.runAsync("sleep");
  throwsWith(() => sess.run("x"), ERROR_CODES.SESSION_BUSY, TURN_RUNNING);
  throwsWith(() => sess.snapshot(), ERROR_CODES.SESSION_BUSY, TURN_RUNNING);
  assert.deepEqual([sess.endedReason, sess.shutdownOutcome], [null, null]);
  sess.close();
  await settles(pending, "the sleeping turn");
  assert.equal(sess.endedReason, "closed");
  assert.equal(sess.shutdownOutcome, "skipped");
  throwsWith(() => sess.run("x"), ERROR_CODES.SESSION_ENDED, "the session has ended: closed");
  assert.throws(() => sess.run("x"), (err) => err.reason === "closed");
});

testCase("a_close_during_runAsync_while_a_tool_with_no_limit_waits_returns_and_the_turn_settles", async () => {
  const wv = storeFront(lifeStore());
  let entered;
  const inTool = new Promise((resolve) => (entered = resolve));
  const stuck = tool({
    name: "stuck",
    description: "Wait.",
    inputSchema: EMPTY,
    fn: () => {
      entered();
      return new Promise(() => {});
    },
  });
  // No timeout for the turn, so nothing but the close can end the tool's wait.
  const sess = wv.openSession("life", { tools: [stuck], timeoutMs: null });
  const pending = sess.runAsync('d{"v":1,"id":1,"op":"call","tool":"stuck","args":{}}');
  await inTool;
  sess.close();
  assert.equal(sess.endedReason, "closed");
  const settled = await settles(pending, "the turn waiting on the tool");
  assert.ok(settled.error, "the turn's promise is rejected");
  assert.equal(settled.error.code, ERROR_CODES.SESSION_ENDED);
  assert.equal(settled.error.message, "the session has ended: closed");
  assert.equal(settled.error.reason, "closed");
  assert.equal(sess.shutdownOutcome, "skipped");
});

// A close may come at a time and on a thread the caller did not pick, so its shutdown calls no
// host function, tool, or gate of the caller's. The program's shutdown sends a frame through the
// door and writes what it was answered to `seen`, in the one folder it is given.
testCase("a_close_calls_nothing_of_the_callers_and_the_program_is_told", async () => {
  const wv = storeFront(lifeStore());
  const calls = [];
  const ping = tool({
    name: "ping",
    description: "Count.",
    inputSchema: EMPTY,
    fn: () => {
      calls.push("tool");
      return "p";
    },
  });
  const denied =
    '{"v":1,"id":7,"ok":false,"error":{"kind":"denied","message":"ping was not called: a session that is closing calls no tool"}}';
  const cases = [
    [{ onHostCall: () => calls.push("host") && Buffer.from("answered") }, "x", "fault"],
    [{ tools: [ping], gate: () => calls.push("gate") && true }, 'k{"v":1,"id":7,"op":"call","tool":"ping","args":{}}', denied],
  ];
  for (const [options, code, seen] of cases) {
    for (const ending of ["close", "dispose"]) {
      const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-closing-"));
      try {
        const grants = [{ hostPath: dir, sandboxPath: "/w", writable: true }];
        const sess = wv.openSession("life", { ...options, grants });
        sess.run(code);
        if (ending === "close") sess.close();
        else sess[Symbol.dispose]();
        assert.deepEqual([sess.endedReason, sess.shutdownOutcome], ["closed", "finished"]);
        assert.deepEqual(calls, [], ending);
        assert.equal(fs.readFileSync(path.join(dir, "seen"), "utf8"), seen, ending);
      } finally {
        fs.rmSync(dir, { recursive: true, force: true });
      }
    }
  }
});

// A mount the caller serves is still served at a close, as in a turn that is not async, so what
// the program's shutdown writes there reaches it. Here the mount is the program's one folder.
// A function that returns a promise is not awaited there: a write that settles later has not
// reached the mount when the close returns.
testCase("a_close_serves_the_callers_mount_as_a_turn_that_is_not_async_does", async () => {
  const wv = storeFront(lifeStore());
  const servedMount = (later) => {
    const files = new Map();
    const keep = (p, data) => {
      files.set(p, Buffer.from(data).toString());
    };
    const handlers = keepingProvider(files);
    handlers.write = (p, data) =>
      later ? new Promise((resolve) => setTimeout(() => resolve(keep(p, data)), 0)) : keep(p, data);
    return { files, mount: new Mount(handlers, "/w", { writable: true }) };
  };
  for (const ending of ["close", "dispose"]) {
    for (const later of [false, true]) {
      const { files, mount } = servedMount(later);
      const sess = wv.openSession("life", { onHostCall: () => Buffer.from("answered"), mounts: [mount] });
      sess.run("x");
      if (ending === "close") sess.close();
      else sess[Symbol.dispose]();
      assert.deepEqual([sess.endedReason, sess.shutdownOutcome], ["closed", "finished"]);
      const want = later ? [] : [["/seen", "fault"]];
      assert.deepEqual([...files], want, `${ending}, promises: ${later}`);
    }
  }
});

// A turn that ends itself, by returning, by `proc_exit`, by quitting, or by an exit in its
// shutdown, hands the writes of a file it left open to the mount, as a run's exit does. Only a
// stop, at a limit or a trap, throws them away, and the turn's record names them.
testCase("a_turn_hands_its_open_files_writes_over_unless_it_is_stopped", async () => {
  const { wv } = sessionPrograms({ scribe: "session_scribe", duo: "session_duo" });
  // A writable mount whose provider logs each write in `writes`.
  const keeping = (writes) => {
    const write = (p, data) => {
      writes.push([p, Buffer.from(data).toString()]);
    };
    return new Mount(emptyFolder({ write }), "/work", { writable: true });
  };
  const endings = [
    ["n", {}, 0, null],
    ["x", {}, 3, null],
    ["q", {}, 7, null],
    ["s", {}, 7, null],
    ["t", {}, null, "trap"],
    ["f", { maxFuel: 2_000_000 }, null, "out of fuel"],
    ["f", { timeoutMs: 200 }, null, "timeout"],
  ];
  for (const [code, options, exitCode, stopped] of endings) {
    const writes = [];
    const mount = keeping(writes);
    const sess = wv.openSession("scribe", { mounts: [mount] });
    const done = sess.run(code, options);
    sess.close();
    const kept = stopped === null;
    const label = `${code} ${JSON.stringify(options)}`;
    assert.deepEqual([done.exitCode, kept ? null : done.stopped !== null], [exitCode, kept ? null : true], label);
    assert.deepEqual(
      done.files.refused.map((r) => [r.method, r.paths, r.errno, r.at, r.cause]),
      kept ? [] : [["close", ["/work/out.txt"], "ECANCELED", "end", "stopped"]],
      label,
    );
    assert.deepEqual(writes, kept ? [["/out.txt", ""], ["/out.txt", "saved"]] : [["/out.txt", ""]], label);
  }
  // `runAsync` takes its steps off JavaScript's thread. A turn that ends there hands its writes
  // over as `run` does, a quit included, since a quitting turn hands them over before its
  // shutdown runs. The shutdown runs there too, where JavaScript cannot be called, so only what
  // the shutdown itself writes would miss the mount.
  for (const code of ["n", "x", "q", "s"]) {
    const writes = [];
    const mount = keeping(writes);
    const sess = wv.openSession("scribe", { mounts: [mount] });
    const done = await sess.runAsync(code);
    sess.close();
    assert.deepEqual([done.stopped, done.files.refused], [null, []], `async ${code}`);
    assert.deepEqual(writes, [["/out.txt", ""], ["/out.txt", "saved"]], `async ${code}`);
  }
  // A close while JavaScript serves the turn's hand-over, its write still awaited, leaves the
  // mount to JavaScript: the write is kept, the mount is never asked twice at once, and the
  // turn ends with the session closed.
  for (const run of ["run", "runAsync"]) {
    const writes = [];
    let active = 0;
    let most = 0;
    let sess = null;
    // `run` calls it and takes its answer at once, and `runAsync` awaits it.
    const write = (p, data) => {
      active += 1;
      most = Math.max(most, active);
      const done = () => {
        writes.push([p, Buffer.from(data).toString()]);
        active -= 1;
      };
      if (Buffer.from(data).toString() !== "saved") return done();
      sess.close();
      if (run === "run") return done();
      return new Promise((resolve) => setTimeout(resolve, 100)).then(done);
    };
    const mount = new Mount(emptyFolder({ write }), "/work", { writable: true });
    sess = wv.openSession("scribe", { mounts: [mount] });
    if (run === "run") {
      assert.throws(() => sess.run("n"), { code: "ERR_WASIVERSE_SESSION_ENDED" }, run);
    } else {
      await assert.rejects(sess.runAsync("n"), { code: "ERR_WASIVERSE_SESSION_ENDED" }, run);
    }
    await new Promise((resolve) => setTimeout(resolve, 200));
    assert.deepEqual(writes, [["/out.txt", ""], ["/out.txt", "saved"]], run);
    assert.equal(most, 1, run);
    assert.equal(sess.endedReason, "closed", run);
  }
  // The same, with two files to hand over and an async write, under runAsync: the close comes
  // inside the first file's write. The second file's write waits for the first, and both are
  // kept.
  {
    const calls = [];
    let active = 0;
    let most = 0;
    let sess = null;
    const write = async (p, data) => {
      active += 1;
      most = Math.max(most, active);
      const text = Buffer.from(data).toString();
      if (text === "A") sess.close();
      await new Promise((resolve) => setTimeout(resolve, 50));
      calls.push([p, text]);
      active -= 1;
    };
    const mount = new Mount(emptyFolder({ write }), "/work", { writable: true });
    sess = wv.openSession("duo", { mounts: [mount] });
    await assert.rejects(sess.runAsync("n"), { code: "ERR_WASIVERSE_SESSION_ENDED" });
    await new Promise((resolve) => setTimeout(resolve, 200));
    assert.equal(most, 1, JSON.stringify(calls));
    assert.deepEqual(
      calls.filter(([, text]) => text),
      [
        ["/a.txt", "A"],
        ["/b.txt", "B"],
      ],
    );
    assert.equal(sess.endedReason, "closed");
  }
});

// A session that the process's exit or a garbage collection closes still runs its shutdown, which
// writes `seen` to a granted folder. JavaScript cannot be called there, so a mount the caller
// serves gets none of the program's file calls. The garbage collection is Node's alone.
testCase("an_exit_or_a_garbage_collection_runs_the_shutdown_and_cannot_serve_a_mount", async () => {
  const { dir, manifestPath } = lifeStore();
  const ends = process.versions.bun ? ["exit"] : ["exit", "gc"];
  for (const end of ends) {
    for (const folder of ["grant", "mount"]) {
      const out = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-ending-"));
      const script = `
        import fs from "node:fs";
        import { Wasiverse, Mount, stats } from ${INDEX_URL};
        const out = ${JSON.stringify(out)};
        const wv = ${frontSource({ dir, manifestPath })};
        const served = new Mount(
          {
            stat: (p) => {
              fs.appendFileSync(out + "/calls", p + "\\n");
              if (p === "/") return { kind: "dir", size: 0 };
              throw Object.assign(new Error("missing"), { code: "ENOENT" });
            },
            list: () => [],
            read: () => Buffer.alloc(0),
            write: (p, data) => fs.writeFileSync(out + "/written", Buffer.from(data)),
            mkdir: () => {},
            remove: () => {},
            rmdir: () => {},
            rename: () => {},
          },
          "/w",
          { writable: true },
        );
        const folder = ${JSON.stringify(folder)} === "grant"
          ? { grants: [{ hostPath: out, sandboxPath: "/w", writable: true }] }
          : { mounts: [served] };
        let s = wv.openSession("life", { onHostCall: () => Buffer.from("answered"), ...folder });
        s.run("x");
        fs.rmSync(out + "/calls", { force: true });
        if (${JSON.stringify(end)} === "gc") {
          s = null;
          for (let i = 0; i < 100 && stats().sessionsOpen > 0; i += 1) {
            globalThis.gc();
            await new Promise((resolve) => setImmediate(resolve));
          }
          if (stats().sessionsOpen > 0) process.exit(8);
        }
      `;
      const flags = end === "gc" ? ["--expose-gc"] : [];
      try {
        runChild(script, 30000, { flags, label: `${end} ${folder}` });
        const files = fs.readdirSync(out).sort();
        if (folder === "grant") {
          assert.equal(fs.readFileSync(path.join(out, "seen"), "utf8"), "fault", end);
        } else {
          assert.deepEqual(files, [], `${end}: the mount was called`);
        }
      } finally {
        fs.rmSync(out, { recursive: true, force: true });
      }
    }
  }
  fs.rmSync(dir, { recursive: true, force: true });
});

testCase("session_stateful_turns_streaming_door_and_error_end", async () => {
  const store = doorStore();
  const wv = storeFront(store);
  try {
    // While `held` is set, the door waits for it, so a turn stays under way.
    let held = null;
    const sess = wv.openSession("door", {
      onHostCall: async (frame) => {
        if (held) await held.promise;
        return Buffer.concat([Buffer.from("reply:"), frame]);
      },
    });
    assert.ok(sess instanceof Session);
    assert.equal(sess.program, "door");
    assert.equal(sess.endedReason, null);

    const streamed = [];
    const t1 = sess.run("i", {
      onOutput: (chunk) => {
        assert.equal(chunk.stream, "stdout");
        assert.equal(chunk.truncated, false);
        streamed.push(chunk.data.toString("utf8"));
      },
    });
    assert.throws(() => sess.run("i", { onStdout: () => {} }), (err) => err.code === ERROR_CODES.INVALID);
    assert.ok(t1 instanceof Completed);
    assert.equal(t1.exitCode, 0);
    assert.equal(t1.stdout.toString("utf8"), "n=1\n");
    assert.equal(streamed.join(""), "n=1\n");
    assert.equal(sess.endedReason, null);

    const asyncStreamed = [];
    const t2 = await sess.runAsync("i", {
      onOutput: async (chunk) => {
        asyncStreamed.push(chunk.data.toString("utf8"));
      },
    });
    assert.equal(t2.stdout.toString("utf8"), "n=2\n");
    assert.equal(asyncStreamed.join(""), "n=2\n");

    const tDoor = await sess.runAsync("d-hello");
    assert.equal(tDoor.stdout.toString("utf8"), "reply:d-hello");

    // One turn at a time: a second turn while one waits on the door is refused.
    // The turn starts before runAsync returns, and cannot end before the door is released.
    let release;
    held = { promise: new Promise((resolve) => (release = resolve)) };
    const first = sess.runAsync("d-held");
    assert.throws(
      () => sess.run("i"),
      (err) => err.code === ERROR_CODES.SESSION_BUSY && err.message === "a turn is already running in this session"
    );
    held = null;
    release();
    assert.equal((await first).stdout.toString("utf8"), "reply:d-held");
    assert.equal(sess.run("i").stdout.toString("utf8"), "n=3\n");

    const tQuit = await sess.runAsync("q");
    assert.equal(tQuit.stdout.toString("utf8"), "bye\n");
    assert.equal(tQuit.exitCode, 7);
    assert.equal(sess.endedReason, "quit");

    assert.throws(
      () => sess.run("i"),
      (err) => err instanceof Error && err.code === ERROR_CODES.SESSION_ENDED
    );
    sess.close();

    // A turn that fails ends the session and releases it from the count of open sessions.
    const openBefore = wv.stats().sessionsOpen;
    const brokenSess = wv.openSession("broken", { onHostCall: () => Buffer.from("reply") });
    assert.equal(wv.stats().sessionsOpen, openBefore + 1);
    let turnErr = null;
    try {
      await brokenSess.runAsync("trigger");
    } catch (err) {
      turnErr = err;
    }
    assert.ok(turnErr instanceof Error && turnErr.code === ERROR_CODES.RUNTIME, String(turnErr && turnErr.code));
    assert.ok(brokenSess.endedReason && brokenSess.endedReason.length > 0);
    assert.equal(wv.stats().sessionsOpen, openBefore);
    brokenSess.close();
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

testCase("a_session_opens_by_name_and_forks_from_its_snapshot", async () => {
  const store = sessionStore();
  const wv = storeFront(store);
  const { dir } = store;
  try {
    const base = wv.openSession("toy", { env: { K: "v" } });
    assert.ok(base instanceof Session);
    assert.equal(base.program, "toy");
    assert.equal(base.run("one;").stdout.toString(), "one;");
    assert.equal(base.run("two;", { stdin: "<in>" }).stdout.toString(), "<in>one;two;");
    assert.equal(base.run("a").stdout.toString(), "toy\0");
    assert.equal((await base.runAsync("e")).stdout.toString(), "K=v\0");
    const image = base.snapshot();
    assert.ok(image instanceof Snapshot);
    assert.equal(image.origin.program, "toy");
    assert.equal(image.origin.madeFrom, "session");
    assert.equal(image.origin.memorySha256, crypto.createHash("sha256").update(image.memory).digest("hex"));
    assert.equal(image.origin.memoryBytes, image.memory.length);
    assert.ok(image.origin.sandboxPaths.every((p) => p.startsWith("/")));
    for (const old of ["imageBytes", "guestPaths"]) assert.equal(old in image.origin, false, old);
    assert.equal(image.image, undefined);
    assert.match(image.origin.madeAt, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/);
    assert.equal(base.run("base;").stdout.toString(), "one;two;base;");

    const a = wv.openSession("toy", { snapshot: image });
    const b = wv.openSession("toy-alias", { snapshot: image });
    assert.equal(a.run("three;").stdout.toString(), "one;two;three;");
    assert.equal(b.run("four;").stdout.toString(), "one;two;four;");
    assert.equal(b.run("a").stdout.toString(), "toy-alias\0");
    const fromImage = a.run("x");
    assert.equal(fromImage.snapshotMemorySha256, image.origin.memorySha256);

    const file = path.join(dir, "saved", "toy.wpsnap");
    fs.mkdirSync(path.dirname(file), { mode: 0o700 });
    image.save(file);
    // A folder a live session may write to is refused, in the front door's words. It is
    // beside the store, which a writable grant may not cover.
    const out = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-out-"));
    const writer = wv.openSession("toy", {
      grants: [{ hostPath: out, sandboxPath: "/out", writable: true }],
    });
    throwsWith(
      () => image.save(path.join(out, "again.wpsnap")),
      ERROR_CODES.INVALID_GRANT,
      `invalid grant or mount configuration: snapshot folder '${out}' overlaps a writable grant in use`
    );
    writer.close();
    fs.rmSync(out, { recursive: true, force: true });
    const loaded = Snapshot.load(file);
    assert.deepEqual(loaded.origin, image.origin);
    const c = wv.openSession("toy", { snapshot: loaded });
    assert.equal(c.run("five;").stdout.toString(), "one;two;five;");
    const ran = wv.run("toy", [], { snapshot: loaded });
    assert.equal(ran.exitCode, 0);
    assert.equal(ran.stdout.toString(), "one;two;");
    assert.equal((await wv.runAsync("toy", [], { snapshot: loaded })).stdout.toString(), "one;two;");

    // A snapshot made from code by makeSnapshot starts a session as a session's own does.
    const made = wv.makeSnapshot("toy", { code: "made;" });
    assert.ok(made instanceof Snapshot);
    assert.equal(made.origin.program, "toy");
    // A snapshot checks against the store of the front door that made it, and a loaded one
    // against the default front door's, whose catalog has no `toy`.
    made.check();
    const madeFile = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-check-")), "m.snap");
    made.save(madeFile);
    assert.throws(() => Snapshot.load(madeFile).check(), (err) => err.code === ERROR_CODES.UNKNOWN_PROGRAM);
    const d = wv.openSession("toy", { snapshot: made });
    assert.equal(d.run("six;").stdout.toString(), "made;six;");
    for (const bad of [{}, { code: "x", packages: [] }, null]) {
      assert.throws(() => wv.makeSnapshot("toy", bad), (err) => err.code === ERROR_CODES.INVALID, JSON.stringify(bad));
    }
    // Code that fails refuses the snapshot with its reason and the output of the code that ran.
    assert.throws(
      () => wv.makeSnapshot("toy", { code: "x" }),
      (err) => {
        assert.equal(err.code, ERROR_CODES.SNAPSHOT_FAILED);
        assert.match(err.message, /^snapshot failed \(exit\): /);
        assert.equal(err.reason, "exit");
        assert.ok(err.completed !== null && Buffer.isBuffer(err.completed.stdout));
        assert.equal(err.completed.exitCode, 3);
        assert.equal(err.completed.stopped, null);
        return true;
      }
    );

    const quit = base.run("q");
    assert.equal(quit.exitCode, 7);
    assert.equal(base.endedReason, "quit");
    assert.throws(() => base.run("x"), (err) => err.code === ERROR_CODES.SESSION_ENDED);
    for (const s of [a, b, c, d]) s.close();
    assert.equal(a.endedReason, "closed");
    assert.equal(a.shutdownOutcome, "finished");
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

testCase("a_program_without_sessions_or_snapshots_is_refused_by_name", () => {
  const store = sessionStore();
  const wv = storeFront(store);
  const NOT_SUPPORTED = ERROR_CODES.NOT_SUPPORTED;
  assert.equal(NOT_SUPPORTED, "ERR_WASIVERSE_NOT_SUPPORTED");
  assert.ok(!("NOT_OFFERED" in ERROR_CODES));
  try {
    throwsWith(
      () => wv.openSession("plain"),
      NOT_SUPPORTED,
      "'plain' has no sessions; programs with sessions: quiet, toy, twin"
    );
    assert.throws(() => wv.openSession("nope"), (err) => err.code === ERROR_CODES.UNKNOWN_PROGRAM);
    const quiet = wv.openSession("quiet");
    quiet.run("one;");
    throwsWith(
      () => quiet.snapshot(),
      NOT_SUPPORTED,
      "'quiet' has no snapshots, so its session cannot be snapshotted; programs with snapshots: toy, twin"
    );
    assert.equal(quiet.run("two;").stdout.toString(), "one;two;");
    quiet.close();
    const toy = wv.openSession("toy");
    toy.run("one;");
    const image = toy.snapshot();
    toy.close();
    throwsWith(
      () => wv.openSession("quiet", { snapshot: image }),
      NOT_SUPPORTED,
      "'quiet' has no snapshots, so a session of it cannot start from one; programs with snapshots: toy, twin"
    );
    throwsWith(
      () => wv.run("quiet", [], { snapshot: image }),
      NOT_SUPPORTED,
      "'quiet' has no snapshots, so a run of it cannot start from one; programs with snapshots: toy, twin"
    );
    const mismatch = "snapshot mismatch: this snapshot was made by 'toy', so 'twin' cannot start from it";
    throwsWith(() => wv.openSession("twin", { snapshot: image }), ERROR_CODES.SNAPSHOT_MISMATCH, mismatch);
    throwsWith(() => wv.run("twin", [], { snapshot: image }), ERROR_CODES.SNAPSHOT_MISMATCH, mismatch);
    assert.throws(
      () => wv.openSession("toy", { snapshot: image.memory }),
      (err) => err instanceof TypeError && err.code === ERROR_CODES.INVALID
    );
    // A catalog program starts where its catalog says; a module of the caller's own may name it.
    assert.throws(
      () => wv.run("toy", [], { entrypoint: "reactor" }),
      (err) => err.code === ERROR_CODES.INVALID
    );
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

// JavaScript's and Perl's programs start a session from a snapshot, and no run of either can. The
// store holds neither, so the refusal comes before a file is looked for.
testCase("a_js_or_perl_run_from_a_snapshot_is_refused_before_any_work", async () => {
  const store = sessionStore();
  try {
    const image = storeFront(store).makeSnapshot("toy", { code: "one;" });
    const wv = freshFront();
    for (const name of ["js", "node", "perl"]) {
      const words = `a run of '${name}' cannot start from a snapshot; open a session from it instead`;
      throwsWith(() => wv.run(name, [], { snapshot: image }), ERROR_CODES.INVALID, words);
      await assert.rejects(wv.runAsync(name, [], { snapshot: image }), { code: ERROR_CODES.INVALID, message: words });
    }
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

testCase("a_sessions_bounds_are_checked_and_default_to_idle_alone", () => {
  const store = sessionStore();
  const wv = storeFront(store);
  try {
    for (const [opts, message] of [
      [{ idleTimeoutMs: 0 }, "idleTimeoutMs must be finite and positive, or null for no limit"],
      [{ lifetimeMs: -1 }, "lifetimeMs must be finite and positive, or null for no limit"],
      [{ shutdownTimeoutMs: -1 }, "shutdownTimeoutMs must be finite and not negative"],
    ]) {
      throwsWith(() => wv.openSession("toy", opts), ERROR_CODES.INVALID, message);
    }
    const s = wv.openSession("toy", { idleTimeoutMs: null, lifetimeMs: null, shutdownTimeoutMs: 0 });
    assert.equal(s.run("one;").stdout.toString(), "one;");
    s.close();
    assert.equal(s.endedReason, "closed");
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

// A session that reaches its idle limit or its lifetime ends with no call of the caller's, and
// what the path adapter staged for its open files goes then too. The timer that sees to it holds
// neither the process nor the session.
testCase("a_session_that_ends_by_itself_lets_its_staged_bytes_go_then", async () => {
  const { dir, wv, manifestPath } = sessionPrograms({ scribe: "session_scribe" });
  try {
    for (const [label, options] of [
      ["idle", { idleTimeoutMs: 200 }],
      ["lifetime", { lifetimeMs: 400, idleTimeoutMs: null }],
      ["idle after an async turn", { idleTimeoutMs: 200 }],
    ]) {
      const mount = new Mount(emptyFolder(), "/work", { writable: true });
      const sess = wv.openSession("scribe", { mounts: [mount], ...options });
      const adapter = sess._handlers.served.get("/work");
      const done = label.includes("async") ? await sess.runAsync("n") : sess.run("n");
      assert.equal(done.exitCode, 0, label);
      assert.deepEqual([adapter.handles.size, adapter.budget.usedBytes], [1, 5], label);
      const end = performance.now() + 30_000;
      while (adapter.handles.size > 0 && performance.now() < end) await new Promise((resolve) => setTimeout(resolve, 20));
      assert.deepEqual([adapter.handles.size, adapter.budget.usedBytes], [0, 0], label);
      assert.equal(sess.endedReason, label.split(" ")[0], label);
    }
    // Each turn starts the idle time again.
    const mount = new Mount(emptyFolder(), "/work", { writable: true });
    const sess = wv.openSession("scribe", { mounts: [mount], idleTimeoutMs: 1000 });
    const adapter = sess._handlers.served.get("/work");
    for (let i = 0; i < 4; i += 1) {
      assert.equal(sess.run("n").exitCode, 0);
      await new Promise((resolve) => setTimeout(resolve, 400));
      assert.equal(adapter.handles.size, i + 1);
    }
    sess.close();
    const started = performance.now();
    runChild(
      `
      import { Wasiverse, Mount } from ${INDEX_URL};
      const wv = ${frontSource({ dir, manifestPath })};
      const missing = () => { throw Object.assign(new Error("missing"), { code: "ENOENT" }); };
      const source = { stat: (p) => (p === "/" ? { kind: "dir" } : missing()), list: () => [], read: missing, write() {}, mkdir() {}, remove() {}, rmdir() {}, rename() {} };
      const sess = wv.openSession("scribe", { mounts: [new Mount(source, "/work", { writable: true })], idleTimeoutMs: 45_000 });
      console.log(sess.run("n").exitCode);
      `,
      40_000
    );
    assert.ok(performance.now() - started < 40_000);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

await main();
