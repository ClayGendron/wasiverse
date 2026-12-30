// Runs of a module of the caller's own: limits, stops, grants, and what comes back.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { Worker } from "node:worker_threads";

import apiDefault, {
  Wasiverse, Session, Snapshot, Completed, Display, MemorySource, Mount, Tool, ToolError, ToolDenied,
  ERROR_CODES, tool, deterministic, Errno, PROTOCOL_VERSION, runWasm, runWasmAsync, packages, stats,
} from "../index.mjs";
import {
  __dirname, DTS_PATH, CJS_PATH, TEST_CATALOG, tmpWasmDir, loadWasm, freshFront, refusingChanges,
  testCase, INDEX_URL, runChild, missing, emptyFolder, awaited, keepingProvider, frames, answers,
  toolSet, catalogEntry, catalogStore, sessionStore, storeFront, sessionPrograms, throwsWith, main,
} from "./helpers.mjs";

testCase("cjs_esm_and_dts_export_parity", async () => {
  const require = createRequire(import.meta.url);
  const cjsApi = require(CJS_PATH);
  const runtimeKeys = Object.keys(cjsApi).sort();
  assert.deepEqual(Object.keys(apiDefault).sort(), runtimeKeys);
  assert.deepEqual(runtimeKeys, [
    "Completed",
    "Display",
    "ERROR_CODES",
    "Errno",
    "MemorySource",
    "Mount",
    "PROTOCOL_VERSION",
    "Session",
    "Snapshot",
    "Tool",
    "ToolDenied",
    "ToolError",
    "Wasiverse",
    "catalog",
    "deterministic",
    "download",
    "makeSnapshot",
    "manual",
    "openSession",
    "packages",
    "run",
    "runAsync",
    "runWasm",
    "runWasmAsync",
    "stats",
    "tool",
  ]);

  const dtsText = fs.readFileSync(DTS_PATH, "utf8");
  for (const key of runtimeKeys) {
    const declRe = new RegExp(`export\\s+declare\\s+(?:class|function|const)\\s+${key}\\b`);
    assert.ok(declRe.test(dtsText), `index.d.ts missing export declaration for '${key}'`);
    assert.match(dtsText, new RegExp(`^\\s+${key}: typeof ${key};$`, "m"), `default export lacks '${key}'`);
  }
  for (const gone of ["Engine", "StepMachine", "HandleMount", "startWasm", "setWarningHandler", "resetStatsForTest"]) {
    assert.ok(!(gone in cjsApi), `'${gone}' must not be exported`);
    assert.doesNotMatch(dtsText, new RegExp(`\\b${gone}\\b`), `index.d.ts still names '${gone}'`);
  }
  const pkg = JSON.parse(fs.readFileSync(path.resolve(__dirname, "../package.json"), "utf8"));
  assert.deepEqual(pkg.dependencies || {}, {}, "package.json must have zero runtime dependencies");
  const expectedRepoUrl = "https://github.com/ClayGendron/wasiverse.git";
  assert.equal(pkg.repository?.type, "git");
  assert.equal(pkg.repository?.url, expectedRepoUrl);
  assert.ok(!pkg.files.includes("wasiverse.node"), "root package must not bundle a single-platform .node binary");
});

testCase("twelve_concurrent_suspended_calls_complete_without_libuv_deadlock", async () => {
  const doorWasm = loadWasm("host_door");
  const wv = freshFront({ pooling: true });
  const total = 12;
  let arrived = 0;
  let releaseBarrier;
  const barrier = new Promise((resolve) => {
    releaseBarrier = resolve;
  });

  const promises = [];
  for (let i = 0; i < total; i += 1) {
    promises.push(
      wv.runWasmAsync(doorWasm, ["door"], {
        onHostCall: async (frame) => {
          arrived += 1;
          if (arrived === total) releaseBarrier();
          await barrier;
          return Buffer.concat([Buffer.from(`ok-${i}:`), frame]);
        },
      })
    );
  }

  const results = await Promise.all(promises);
  assert.equal(arrived, total);
  for (let i = 0; i < total; i += 1) {
    assert.ok(results[i] instanceof Completed);
    assert.equal(results[i].exitCode, 0);
    assert.equal(results[i].stopped, null);
    assert.equal(results[i].stdout.toString("utf8"), `ok-${i}:ping`);
    assert.ok(typeof results[i].fuelUsed === "number" && results[i].fuelUsed > 0);
  }
});

// A promise's run starts a worker of its own while fewer than the pool's limit are busy. Runs
// that spin are started together beside one sleeping worker, and a short run started after them
// ends at once, not when a spinning one is stopped. A fresh process has a pool of its own.
testCase("a_short_run_beside_spinning_ones_starts_while_a_worker_is_free", async () => {
  const spinPath = path.join(tmpWasmDir, "spin_infinite.wasm");
  const emptyPath = path.join(tmpWasmDir, "exit_code.wasm");
  const storeDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-child-"));
  // The pool holds as many workers as the machine has threads, from 2 to 16. One is left for
  // the short run.
  const limit = Math.min(16, Math.max(2, os.availableParallelism()));
  const spinners = Math.min(3, limit - 1);
  const script = `
    import { Wasiverse } from ${INDEX_URL};
    const wv = new Wasiverse({ store: ${JSON.stringify(storeDir)}, disableCache: true });
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const spin = ${JSON.stringify(spinPath)};
    const empty = ${JSON.stringify(emptyPath)};
    // One run first, so one worker is asleep when the spinning runs start.
    await wv.runWasmAsync(empty, ["prog"]);
    await sleep(300);
    const spinning = Array.from({ length: ${spinners} }, () => wv.runWasmAsync(spin, ["prog"], { timeoutMs: 15000 }));
    await sleep(300);
    const started = Date.now();
    const quick = await wv.runWasmAsync(empty, ["prog"]);
    const took = Date.now() - started;
    const stopped = (await Promise.all(spinning)).map((r) => r.stopped);
    console.log(JSON.stringify({ took, exitCode: quick.exitCode, stopped }));
  `;
  try {
    const seen = runChild(script, 90000);
    assert.equal(seen.exitCode, 42);
    assert.deepEqual(seen.stopped, Array(spinners).fill("timeout"));
    // The spinning runs stop at 15 s. A short run that waited for one took longer than 10 s.
    assert.ok(seen.took < 10000, `the short run took ${seen.took} ms beside ${spinners} spinning runs`);
  } finally {
    fs.rmSync(storeDir, { recursive: true, force: true });
  }
});

// The most programs that hold a thread at once: one for each processor, from 2 to 16, and as many
// again for programs that run for long.
const PLACES = Math.min(16, Math.max(2, os.availableParallelism()));

// Runs that spin take every place, and leave them once they have run for long, so a short run
// started after them ends while each still spins.
testCase("a_short_run_ends_beside_long_ones_that_hold_every_place", async () => {
  const wv = freshFront();
  const [spin, empty] = [loadWasm("spin_infinite"), loadWasm("exit_code")];
  await wv.runWasmAsync(empty, ["prog"]);
  const ac = new AbortController();
  let ended = 0;
  const spinning = Array.from({ length: PLACES }, () =>
    wv.runWasmAsync(spin, ["prog"], { timeoutMs: 20000, signal: ac.signal }).finally(() => { ended += 1; }));
  await new Promise((r) => setTimeout(r, 200));
  const quick = await wv.runWasmAsync(empty, ["prog"]);
  const stillSpun = PLACES - ended;
  ac.abort();
  const stopped = (await Promise.all(spinning)).map((r) => r.stopped);
  assert.deepEqual([quick.exitCode, stillSpun], [42, PLACES]);
  assert.deepEqual(stopped, Array(PLACES).fill("cancelled"));
});

// A signal reaches a call that no thread has started yet, a run's or a turn's: it ends cancelled
// while the programs that hold every thread still spin.
testCase("a_signal_ends_a_call_that_waits_to_start", async () => {
  const { dir, wv } = sessionPrograms({ duo: "session_duo" });
  const session = wv.openSession("duo");
  try {
    const [spin, empty] = [loadWasm("spin_infinite"), loadWasm("exit_code")];
    await wv.runWasmAsync(empty, ["prog"]);
    const all = new AbortController();
    let ended = 0;
    const spinning = Array.from({ length: 2 * PLACES }, () =>
      wv.runWasmAsync(spin, ["prog"], { timeoutMs: 20000, signal: all.signal }).finally(() => { ended += 1; }));
    await new Promise((r) => setTimeout(r, 500));
    const waits = [
      wv.runWasmAsync(empty, ["prog"], { signal: AbortSignal.timeout(50) }),
      session.runAsync("n", { signal: AbortSignal.timeout(50) }),
    ];
    const answers = (await Promise.all(waits)).map((r) => [r.stopped, r.stdout.length]);
    const stillSpun = 2 * PLACES - ended;
    all.abort();
    await Promise.all(spinning);
    assert.deepEqual(answers, [["cancelled", 0], ["cancelled", 0]]);
    assert.equal(stillSpun, 2 * PLACES);
  } finally {
    session.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// Start as many runs that spin as may start at once, and wait until they hold every thread that
// starts calls. `still` says how many spin still, and `end` stops them.
async function everyThreadHeld(wv) {
  const all = new AbortController();
  const count = 2 * PLACES;
  let ended = 0;
  const spinning = Array.from({ length: count }, () =>
    wv.runWasmAsync(loadWasm("spin_infinite"), ["prog"], { timeoutMs: 30000, signal: all.signal })
      .finally(() => { ended += 1; }));
  await new Promise((r) => setTimeout(r, 500));
  return { count, still: () => count - ended, end: () => { all.abort(); return Promise.all(spinning); } };
}

// A program that began and then slept goes on when it wakes, whatever holds the threads that
// start calls: it stops at its own time limit, and at its signal.
testCase("a_program_that_wakes_goes_on_beside_any_number_of_long_ones", async () => {
  const wv = freshFront();
  const sleeper = loadWasm("sleep_10s");
  const stop = new AbortController();
  const asleep = [
    wv.runWasmAsync(sleeper, ["s"], { timeoutMs: 1500 }),
    wv.runWasmAsync(sleeper, ["s"], { signal: stop.signal }),
  ];
  await new Promise((r) => setTimeout(r, 200));
  const held = await everyThreadHeld(wv);
  setTimeout(() => stop.abort(), 1500);
  const stopped = (await Promise.all(asleep)).map((done) => done.stopped);
  const still = held.still();
  await held.end();
  assert.deepEqual([stopped, still], [["timeout", "cancelled"], held.count]);
});

// The end of a worker thread waits for its own calls to stop, and not for those of other threads.
testCase("a_worker_thread_ends_beside_long_runs_of_another", async () => {
  const wv = freshFront();
  const held = await everyThreadHeld(wv);
  const worker = new Worker(`
    const { parentPort, workerData } = require("node:worker_threads");
    import(workerData.index).then(({ runWasmAsync }) => {
      runWasmAsync(Buffer.from(workerData.wasm), ["prog"]);
      parentPort.postMessage("it waits");
    });`, { eval: true, workerData: { index: JSON.parse(INDEX_URL), wasm: loadWasm("exit_code") } });
  await new Promise((resolve, reject) => { worker.once("message", resolve); worker.once("error", reject); });
  const started = performance.now();
  await worker.terminate();
  const took = performance.now() - started;
  const still = held.still();
  await held.end();
  assert.equal(still, held.count);
  assert.ok(took < 2500, `the end took ${took} ms`);
});

// A turn that waits for a thread has not begun, so its time limit does not run yet.
testCase("a_turns_time_limit_does_not_count_its_wait", async () => {
  const store = sessionStore();
  const wv = storeFront(store);
  const session = wv.openSession("toy");
  try {
    const held = await everyThreadHeld(wv);
    const turn = session.runAsync("n", { timeoutMs: 1000 });
    await new Promise((r) => setTimeout(r, 1500));
    await held.end();
    assert.equal((await turn).stopped, null);
    assert.equal(session.endedReason, null);
  } finally {
    session.close();
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

// Nothing stops a compile once it starts, so none starts for a call that was cancelled before.
testCase("a_call_cancelled_before_it_starts_compiles_nothing", async () => {
  const wv = freshFront();
  // A section of its own makes the file one that no other test compiled.
  const mark = crypto.randomBytes(16);
  const wasm = Buffer.concat([loadWasm("exit_code"), Buffer.from([0, 18, 1, 0x6d]), mark]);
  const before = stats().compiled;
  const done = await wv.runWasmAsync(wasm, ["prog"], { signal: AbortSignal.abort() });
  assert.deepEqual([done.stopped, done.exitCode, stats().compiled - before], ["cancelled", null, 0]);
  assert.equal((await wv.runWasmAsync(wasm, ["prog"])).exitCode, 42);
  assert.equal(stats().compiled - before, 1);
});

testCase("clean_child_process_exit_with_zero_lingering_handles", async () => {
  const fuelWasmPath = path.join(tmpWasmDir, "fuel_loop.wasm");
  const storeDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-child-"));
  const script = `
    import { Wasiverse } from ${INDEX_URL};
    const wv = new Wasiverse({ store: ${JSON.stringify(storeDir)}, disableCache: true });
    const r = await wv.runWasmAsync(${JSON.stringify(fuelWasmPath)}, ["fuel"]);
    if (r.exitCode !== 0) process.exit(9);
  `;
  // A process that lingered is killed at the time limit, which fails the check.
  runChild(script, 15000);
  fs.rmSync(storeDir, { recursive: true, force: true });
});

// One `_start` with `locals` i64 locals and `loops` empty loops. The compiler's work on it grows
// with its loops times its locals.
function loopsAndLocals(locals, loops) {
  const leb = (n) => {
    const out = [];
    do {
      let byte = n & 0x7f;
      n >>>= 7;
      if (n !== 0) byte |= 0x80;
      out.push(byte);
    } while (n !== 0);
    return out;
  };
  const section = (id, body) => [id, ...leb(body.length), ...body];
  const body = [1, ...leb(locals), 0x7e];
  for (let i = 0; i < loops; i += 1) body.push(0x03, 0x40, 0x41, 0x00, 0x0d, 0x00, 0x0b);
  body.push(0x0b);
  const exports = [0x02, 0x06, ...Buffer.from("_start"), 0x00, 0x00, 0x06, ...Buffer.from("memory"), 0x02, 0x00];
  return Buffer.from([
    0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00,
    ...section(1, [0x01, 0x60, 0x00, 0x00]),
    ...section(3, [0x01, 0x00]),
    ...section(5, [0x01, 0x00, 0x01]),
    ...section(7, exports),
    ...section(10, [0x01, ...leb(body.length), ...body]),
  ]);
}

testCase("a_file_over_a_compile_limit_is_refused_before_it_is_compiled", async () => {
  const wv = freshFront();
  const refused = (wasm, options, words) =>
    assert.throws(
      () => wv.runWasm(wasm, ["m"], options),
      (err) => err.code === "ERR_WASIVERSE_INVALID" && err.message.includes(words)
    );
  const started = Date.now();
  refused(
    loopsAndLocals(3000, 3000),
    {},
    "over maxWasmFunctionCost (1000), mostly from 1496 branches across 3000 locals"
  );
  refused(
    loopsAndLocals(0, 12501),
    {},
    "over maxWasmFunctionCost (1000), mostly from 20617 branches that follow one another"
  );
  assert.ok(Date.now() - started < 10000, "a refusal came after a compile");
  const small = loopsAndLocals(10, 1000);
  refused(small, { maxWasmBytes: 100 }, "over maxWasmBytes (100)");
  refused(small, { maxWasmFunctionCost: 1 }, "over maxWasmFunctionCost (1)");
  refused(small, { maxWasmFunctionCost: 0 }, "maxWasmFunctionCost must be positive");
  // A limit takes a bigint as well as a number, and the types say so.
  refused(small, { maxWasmFunctionCost: 1n }, "over maxWasmFunctionCost (1)");
  refused(small, { maxWasmBytes: 100n }, "over maxWasmBytes (100)");
  // A negative limit is told what a limit takes: zero is refused too.
  for (const key of ["maxWasmBytes", "maxWasmFunctionCost"]) {
    for (const value of [-1, -1n]) {
      refused(small, { [key]: value }, `${key} must be positive, or null for no limit`);
    }
  }
  const dts = fs.readFileSync(DTS_PATH, "utf8");
  for (const key of ["maxWasmBytes", "maxWasmFunctionCost"]) {
    assert.ok(dts.includes(`${key}?: number | bigint | null;`), `index.d.ts types ${key} as Node takes it`);
  }
  // Every message names an option as Node spells it.
  const t = tool({ name: "t", description: "T.", inputSchema: { type: "object" }, fn: () => 1 });
  refused(small, { tools: [t], onHostCall: () => null }, "tools and onHostCall cannot be passed together");
  await assert.rejects(
    wv.runWasmAsync(small, ["m"], { maxWasmFunctionCost: 1 }),
    (err) => err.code === "ERR_WASIVERSE_INVALID"
  );
  assert.throws(() => wv.run("python", [], { maxWasmBytes: 1 }), /unknown option 'maxWasmBytes'/);
  // No limit counted by branches is an option.
  for (const old of ["maxWasmBranches", "maxWasmBranchLocals", "maxWasmBranchValues", "maxWasmBlocks"]) {
    assert.throws(() => wv.runWasm(small, ["m"], { [old]: 10 }), new RegExp(`unknown option '${old}'`));
  }
  const lifted = wv.runWasm(small, ["m"], {
    maxWasmBytes: small.length,
    maxWasmFunctionCost: null,
  });
  assert.equal(lifted.exitCode, 0);
});

// Each message the engine writes with an option's name names it as Node spells it, and the
// caller's own text in the message, a path, a key, or a schema's keyword, comes back as it was
// given, whatever option names, quotes, or apostrophes it holds.
testCase("a_message_names_options_as_node_spells_them_and_keeps_the_callers_text", () => {
  const plain = loadWasm("exit_code");
  const store = catalogStore("names", (dir) => [
    catalogEntry(dir, "python", "", false, false, "plain", plain),
    catalogEntry(dir, "plain", "", false, false, "plain", plain),
  ]);
  const wv = storeFront(store);
  const python = (args, options) => () => wv.run("python", args, options);
  const notPython = (options) => () => wv.run("plain", [], options);
  const wasm = (options) => () => wv.runWasm(plain, ["m"], options);
  const tmp = os.tmpdir();
  const withSchema = (name, inputSchema) => ({
    tools: [tool({ name, description: "T.", inputSchema, fn: () => 1 })],
  });
  const own = "the runner checks; pass validatesInput: true if the tool checks its own input";
  for (const [refused, message] of [
    [python([], { importPath: ["/it's/max_memory_bytes"] }), "importPath[0] '/it's/max_memory_bytes': no grant serves it"],
    [python([], { importPath: ["it's/import_path"] }), "importPath[0]: must be absolute, got 'it's/import_path'"],
    [
      python([], { importPath: ["/lib/a'b", "/lib/a'b"], grants: [{ hostPath: tmp, sandboxPath: "/lib" }] }),
      "importPath[1]: duplicate importPath '/lib/a'b'",
    ],
    [
      python(["-Xhost-local-imports"], {}),
      "argv may not begin with -Xhost-local-imports: pass localImports: true instead",
    ],
    [python(["-Xhost-results"], {}), "argv may not pass -Xhost-results before the program: pass results: true instead"],
    [
      python([], { results: true, onHostCall: () => null }),
      "results and onHostCall cannot be used together: the displays come through the import that " +
        "onHostCall answers; pass one",
    ],
    [wasm({ results: true }), "results is for the Python program alone, not a WebAssembly file of your own"],
    [notPython({ importPath: ["/lib"] }), "importPath is for the Python program alone, not 'plain'"],
    [
      notPython({ localImports: true }),
      "localImports is for the Python program alone: other programs reach the files beside them by their own rules",
    ],
    [notPython({ results: true }), "results is for the Python program alone, not 'plain'"],
    [
      wasm({ grants: [{ hostPath: tmp, sandboxPath: "it's/max_memory_bytes" }] }),
      "grants[0]: sandboxPath must be absolute, got 'it's/max_memory_bytes'",
    ],
    [
      wasm({ mounts: [new Mount(new MemorySource({}), "it's/sandbox_path")] }),
      "mounts[0]: sandboxPath must be absolute, got 'it's/sandbox_path'",
    ],
    [wasm({ env: { "it's max_memory_bytes=": "v" } }), "invalid env key 'it's max_memory_bytes='"],
    [
      wasm({ env: { "it's_max_memory_bytes": "a\0'max_wasm_bytes'" } }),
      "env['it's_max_memory_bytes'] must not contain a NUL character",
    ],
    [
      wasm(withSchema("t", { type: "object", properties: { a: { type: "string", "it's max_memory_bytes'": 1 } } })),
      `t: input schema: #/properties/a: the keyword 'it's max_memory_bytes'' is outside the subset ${own}`,
    ],
    [
      wasm(withSchema("max_memory_bytes", { type: "object", properties: { a: { type: "string", pattern: "x" } } })),
      `max_memory_bytes: input schema: #/properties/a: the keyword 'pattern' is outside the subset ${own} ` +
        "(pattern stays refused: a regular expression run on a program's text can backtrack without end)",
    ],
    [
      wasm(withSchema("t", { type: "object", properties: { a: { type: "number", multipleOf: -1 } } })),
      "t: input schema: #/properties/a: multipleOf must be a positive integer for the runner to check it; " +
        "pass validatesInput: true if the tool checks it",
    ],
    [
      wasm({ mounts: [new Mount(new MemorySource({ s: "xx" }), "/it's/max_staged_bytes")], maxStagedBytes: 1 }),
      "mounts[0] at '/it's/max_staged_bytes': its starting files hold 2 bytes, more than the 1 that " +
        "maxStagedBytes allows",
    ],
  ]) {
    throwsWith(refused, ERROR_CODES.INVALID, message);
  }
  // A Python set built without local imports falls short of the option, named as Node spells it.
  throwsWith(
    python([], { localImports: true }),
    ERROR_CODES.NOT_DOWNLOADED,
    "program download or verification failed: the Python set's MANIFEST does not name local-imports on its " +
      "x-host-features line; localImports needs a Python set built with it"
  );
});

testCase("a_front_door_recovers_after_trap_fuel_exhaustion_and_abort_cancel", async () => {
  const wv = freshFront();
  const trapWasm = loadWasm("trap_unreachable");
  const fuelWasm = loadWasm("fuel_loop");
  const spinWasm = loadWasm("spin_infinite");

  const rTrap = await wv.runWasmAsync(trapWasm, ["trap"]);
  assert.equal(rTrap.exitCode, null);
  assert.ok(rTrap.stopped && rTrap.stopped.length > 0);

  const rFuel = await wv.runWasmAsync(fuelWasm, ["fuel"], { maxFuel: 200n });
  assert.equal(rFuel.exitCode, null);
  assert.equal(rFuel.stopped, "out of fuel");

  const ac = new AbortController();
  ac.abort();
  const rPreAborted = await wv.runWasmAsync(spinWasm, ["spin"], { signal: ac.signal });
  assert.equal(rPreAborted.exitCode, null);
  assert.equal(rPreAborted.stopped, "cancelled");
  assert.equal(rPreAborted.fuelUsed, null, "cancelled run must report null fuelUsed");

  const ac2 = new AbortController();
  const doorWasm = loadWasm("host_door");
  const rMidAbort = await wv.runWasmAsync(doorWasm, ["door"], {
    signal: ac2.signal,
    onHostCall: async (frame) => {
      ac2.abort();
      return frame;
    },
  });
  assert.equal(rMidAbort.exitCode, null);
  assert.equal(rMidAbort.stopped, "cancelled");
  assert.equal(rMidAbort.fuelUsed, null);

  const rHealthy = await wv.runWasmAsync(fuelWasm, ["fuel"]);
  assert.equal(rHealthy.exitCode, 0);
  assert.equal(rHealthy.stopped, null);
  assert.equal(rHealthy.stdout.readUInt32LE(0), 19900);
});

testCase("host_door_sync_async_thrown_error_and_explicit_null_limit_override", async () => {
  const doorWasm = loadWasm("host_door");
  const bigDoorWasm = loadWasm("big_door");

  const syncRes = runWasm(doorWasm, ["door"], {
    onHostCall: (frame) => Buffer.concat([Buffer.from("sync:"), frame]),
  });
  assert.equal(syncRes.exitCode, 0);
  assert.equal(syncRes.stdout.toString("utf8"), "sync:ping");

  const throwRes = await runWasmAsync(doorWasm, ["door"], {
    onHostCall: async () => {
      throw new Error("host boom");
    },
  });
  assert.equal(throwRes.exitCode, 0);
  assert.equal(throwRes.stdout.toString("utf8"), "HOST_FAULT");

  // A sync run cannot await a host that returns a promise: the program reads a fault.
  const promised = runWasm(doorWasm, ["door"], { onHostCall: async (frame) => frame });
  assert.equal(promised.exitCode, 0);
  assert.equal(promised.stdout.toString("utf8"), "HOST_FAULT");

  // Default 1 MiB cap refuses a 1.5 MiB Host Door frame with -2 (DOOR_HOST_FAULT).
  const capped = await runWasmAsync(bigDoorWasm, ["big"], { onHostCall: () => Buffer.from("ok") });
  assert.equal(capped.exitCode, 0);
  assert.equal(capped.stdout.readInt32LE(0), -2);

  // Explicit `maxHostCallBytes: null` lifts the cap so the 1.5 MiB frame succeeds (rc === 0).
  let seenBytes = 0;
  const uncapped = await runWasmAsync(bigDoorWasm, ["big"], {
    maxHostCallBytes: null,
    onHostCall: (frame) => {
      seenBytes = frame.length;
      return Buffer.from("ok");
    },
  });
  assert.equal(uncapped.exitCode, 0);
  assert.equal(uncapped.stdout.readInt32LE(0), 0);
  assert.equal(seenBytes, 1500000);
});

testCase("deterministic_replay_produces_identical_bytes_and_fuel", async () => {
  const detWasm = loadWasm("determinism");
  const detOpts = {
    determinism: {
      seed: Buffer.from("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef", "hex"),
      realtimeStartNs: 1767225600000000000n,
      monotonicStartNs: 1000000,
      tickPerCallNs: 5000,
      advanceOnPollSleep: true,
    },
  };
  const a = await runWasmAsync(detWasm, ["det"], detOpts);
  const b = await runWasmAsync(detWasm, ["det"], detOpts);
  assert.equal(a.exitCode, 0);
  assert.equal(a.stdout.length, 32);
  assert.deepEqual(a.stdout, b.stdout);
  assert.equal(a.fuelUsed, b.fuelUsed);
  assert.ok(typeof JSON.stringify(a) === "string");
  const nan = await runWasmAsync(detWasm, ["det"], {
    determinism: { ...detOpts.determinism, canonicalizeNans: true },
  });
  assert.deepEqual(nan.stdout, a.stdout);
  const preset = deterministic(Buffer.alloc(32, 7));
  assert.deepEqual(Object.keys(preset).sort(), [
    "advanceOnPollSleep",
    "canonicalizeNans",
    "monotonicStartNs",
    "normalizeFilestat",
    "realtimeStartNs",
    "seed",
    "sortReaddir",
    "tickPerCallNs",
  ]);
  assert.equal(preset.realtimeStartNs, 1767225600000000000n);
  assert.equal(preset.canonicalizeNans, true);
  const c = await runWasmAsync(detWasm, ["det"], { determinism: preset });
  const d = await runWasmAsync(detWasm, ["det"], { determinism: preset });
  assert.deepEqual(c.stdout, d.stdout);
  assert.throws(() => deterministic("00"), (err) => err.message === "determinism.seed must be 32 bytes");
  assert.throws(
    () => runWasm(detWasm, ["det"], { determinism: { sortReaddir: 1 } }),
    (err) => err.message === "determinism.sortReaddir must be true or false"
  );
});

testCase("cwd_sets_pwd_and_a_refused_cwd_throws_before_the_guest_starts", async () => {
  const envPrint = loadWasm("env_print");
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-cwd-"));
  fs.mkdirSync(path.join(tmp, "work"));
  const grants = [{ hostPath: tmp, sandboxPath: "/data", writable: false }];
  const res = await runWasmAsync(envPrint, ["env"], { env: { FOO: "1" }, grants, cwd: "/data/work" });
  assert.equal(res.exitCode, 0);
  assert.equal(res.stdout.toString("utf8"), "FOO=1\nPWD=/data/work\n");
  const unset = runWasm(envPrint, ["env"], { env: { FOO: "1" }, grants });
  assert.equal(unset.stdout.toString("utf8"), "FOO=1\n");
  for (const opts of [
    { grants, cwd: "data/work" },
    { grants, cwd: "/data/../data" },
    { grants, cwd: "/elsewhere" },
    { grants, env: { PWD: "/data" } },
  ]) {
    assert.throws(
      () => runWasm(envPrint, ["env"], opts),
      (err) => err instanceof Error && err.code === ERROR_CODES.INVALID_GRANT,
      JSON.stringify(opts)
    );
  }
  throwsWith(
    () => runWasm(envPrint, ["env"], { grants: [{ hostPath: tmp, guestPath: "/data" }] }),
    ERROR_CODES.INVALID,
    "grants[0] needs hostPath and sandboxPath strings"
  );
  fs.rmSync(tmp, { recursive: true, force: true });
});

testCase("a_wrong_grant_or_limit_is_refused_by_name_before_the_module_is_compiled", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-refused-"));
  // Bytes that are not WebAssembly: a refusal made after compiling would say so instead.
  const notWasm = Buffer.from("not a module");
  for (const [opts, code, message] of [
    [
      { grants: [{ hostPath: tmp, sandboxPath: "lib" }] },
      ERROR_CODES.INVALID,
      "grants[0]: sandboxPath must be absolute, got 'lib'",
    ],
    [
      {
        grants: [
          { hostPath: tmp, sandboxPath: "/data" },
          { hostPath: tmp, sandboxPath: "/data" },
        ],
      },
      ERROR_CODES.INVALID,
      "grants[1]: '/data' is already granted by grants[0]",
    ],
    [
      { maxMemoryBytes: 4 * 1024 ** 3 + 1 },
      ERROR_CODES.INVALID,
      "maxMemoryBytes cannot exceed 4 GiB (4294967296)",
    ],
  ]) {
    assert.throws(
      () => runWasm(notWasm, ["mine"], opts),
      (err) => err instanceof Error && err.code === code && err.message === message,
      JSON.stringify(opts)
    );
  }
  fs.rmSync(tmp, { recursive: true, force: true });
});

testCase("typed_error_codes_and_a_protected_cache", async () => {
  const badImportWasm = loadWasm("bad_import");
  assert.throws(
    () => runWasm(badImportWasm, ["bad"]),
    (err) => err instanceof Error && err.code === ERROR_CODES.DISALLOWED_IMPORT
  );

  const cacheDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-cache-"));
  const storeDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-store-"));
  const wv = new Wasiverse({ store: storeDir, cacheDir });
  const fuelWasm = loadWasm("fuel_loop");
  for (const hostPath of [cacheDir, storeDir]) {
    assert.throws(
      () => wv.runWasm(fuelWasm, ["fuel"], { grants: [{ hostPath, sandboxPath: "/work", writable: true }] }),
      (err) => err instanceof Error && err.code === ERROR_CODES.INVALID_GRANT,
      hostPath
    );
  }
  const s = wv.stats();
  for (const key of ["compiled", "loadedFromCache", "writtenToCache", "snapshotsMade", "snapshotStarts", "sessionsOpen"]) {
    assert.equal(typeof s[key], "number", key);
  }
  assert.deepEqual(Object.keys(s).sort(), [
    "compiled",
    "loadedFromCache",
    "sessionsOpen",
    "snapshotStarts",
    "snapshotsMade",
    "toolCallsLeftRunning",
    "toolThreadsRunning",
    "writtenToCache",
  ]);
  fs.rmSync(cacheDir, { recursive: true, force: true });
  fs.rmSync(storeDir, { recursive: true, force: true });
});

testCase("sleep_deadline_stuck_host_abort_bigint_addon_guard_and_stat_error_propagation", async () => {
  const sleepWasm = loadWasm("sleep_10s");
  const syncSleep = runWasm(sleepWasm, ["sleep"], { timeoutMs: 80 });
  assert.equal(syncSleep.exitCode, null);
  assert.equal(syncSleep.stopped, "timeout");

  const asyncSleep = await runWasmAsync(sleepWasm, ["sleep"], { timeoutMs: 80 });
  assert.equal(asyncSleep.exitCode, null);
  assert.equal(asyncSleep.stopped, "timeout");

  // Stuck async host callback MUST not hang once AbortSignal fires.
  const doorWasm = loadWasm("host_door");
  const ac = new AbortController();
  const stuckPromise = runWasmAsync(doorWasm, ["door"], {
    signal: ac.signal,
    onHostCall: async () => new Promise(() => {}),
  });
  setTimeout(() => ac.abort(), 30);
  const stuckRes = await stuckPromise;
  assert.equal(stuckRes.exitCode, null);
  assert.equal(stuckRes.stopped, "cancelled");

  // Nor past the time limit, where the program is told nothing: told there is no host, this one
  // would write and exit 0 in the time that is left.
  for (let i = 0; i < 20; i++) {
    const late = await runWasmAsync(doorWasm, ["door"], {
      timeoutMs: 60,
      onHostCall: async () => new Promise(() => {}),
    });
    assert.deepEqual([late.exitCode, late.stopped, late.stdout.toString()], [null, "timeout", ""]);
  }

  // 64-bit BigInt maxFuel above u32::MAX must work without truncation or error.
  const fuelWasm = loadWasm("fuel_loop");
  const bigFuelRes = runWasm(fuelWasm, ["fuel"], { maxFuel: 10_000_000_000_000n });
  assert.equal(bigFuelRes.exitCode, 0);
  assert.equal(bigFuelRes.stopped, null);

  // Writable grant covering the Node addon directory MUST be refused.
  assert.throws(
    () =>
      runWasm(fuelWasm, ["fuel"], {
        grants: [{ hostPath: path.dirname(CJS_PATH), sandboxPath: "/addon", writable: true }],
      }),
    (err) => err instanceof Error && err.code === ERROR_CODES.INVALID_GRANT
  );

  // An open with O_CREAT and O_TRUNC asks `stat` of the file alone, since a folder there is
  // EISDIR and its own folder is the mount's root. It writes the empty file at the open, and
  // the program's bytes at the close.
  const statted = [];
  const written = [];
  const writeWasm = loadWasm("write_and_trap");
  const recording = awaited(
    emptyFolder({
      ...refusingChanges,
      stat: (p) => {
        if (p === "/") return { kind: "dir" };
        statted.push(p);
        return missing();
      },
      write: (p, data) => {
        written.push([p, Buffer.from(data).toString("utf8")]);
      },
    })
  );
  const servedMount = new Mount(recording, "/", { writable: true });
  await runWasmAsync(writeWasm, ["prog"], { mounts: [servedMount] });

  // A stat's size past 32 bits reaches the program exactly, up to the largest integer a number
  // holds, in a blocking run and an async one. The inode number is the adapter's, the low 53
  // bits of the SHA-256 of the path, as in Python: a stat names a kind, a size, and a time, and
  // the adapter makes the rest.
  const statWasm = loadWasm("stat_inode");
  const wide = new Mount(
    {
      stat: (p) =>
        p === "/"
          ? { kind: "dir" }
          : { kind: "file", size: 2 ** 40 + 3 },
      list: () => [{ name: "a", kind: "file" }],
      read: () => Buffer.alloc(0),
    },
    "/"
  );
  const digest = crypto.createHash("sha256").update("/a").digest();
  const pathIno = digest.readBigUInt64LE(0) & (2n ** 53n - 1n);
  for (const done of [
    runWasm(statWasm, ["stat"], { mounts: [wide] }),
    await runWasmAsync(statWasm, ["stat"], { mounts: [wide] }),
  ]) {
    assert.equal(done.exitCode, 0);
    assert.deepEqual(
      [done.stdout.readBigUInt64LE(0), done.stdout.readBigUInt64LE(8)],
      [pathIno, 2n ** 40n + 3n]
    );
  }
  assert.deepEqual(statted, ["/out.txt"], "an open that empties the file asks stat of it alone");
  assert.deepEqual(written, [
    ["/out.txt", ""],
    ["/out.txt", "AAABBB"],
  ]);

  // A lookup the provider refuses fails the open with its errno, and nothing is written, as
  // Linux fails an open of a path it may not look up. The program returns when its open fails.
  const refusedStat = [];
  const refusedWrites = [];
  const locking = awaited(
    emptyFolder({
      ...refusingChanges,
      stat: (p) => {
        if (p === "/") return { kind: "dir" };
        refusedStat.push(p);
        throw Object.assign(new Error("access denied"), { code: "EACCES" });
      },
      write: (p, data) => {
        refusedWrites.push([p, Buffer.from(data).toString("utf8")]);
      },
    })
  );
  const lockedMount = new Mount(locking, "/", { writable: true });
  const locked = await runWasmAsync(writeWasm, ["prog"], { mounts: [lockedMount] });
  assert.equal(locked.exitCode, 0);
  assert.deepEqual(refusedStat, ["/out.txt"]);
  assert.deepEqual(refusedWrites, [], "an open whose lookup is refused writes nothing");
  assert.deepEqual(locked.files.faults, []);
});

testCase("bigint_options_hung_onStdout_and_staging_cap", async () => {
  const fuelWasm = loadWasm("fuel_loop");

  // 1. Every option a BigInt cannot be is refused with a catchable TypeError, never an abort.
  const badCalls = [
    () => runWasm(fuelWasm, ["fuel"], { timeoutMs: 10n }),
    () => runWasm(fuelWasm, [1n]),
    () => runWasm(fuelWasm, ["fuel"], { env: { A: 1n } }),
    () => runWasm(fuelWasm, ["fuel"], { grants: [{ hostPath: 1n, sandboxPath: "/g" }] }),
    () => runWasm(fuelWasm, ["fuel"], { grants: [{ hostPath: tmpWasmDir, sandboxPath: 1n }] }),
    () => runWasm(fuelWasm, ["fuel"], { outputKeep: 1n }),
    () => runWasm(fuelWasm, ["fuel"], { entrypoint: 1n }),
    () => new Wasiverse({ store: 1n }),
  ];
  for (const fn of badCalls) {
    assert.throws(fn, (err) => err instanceof TypeError && err.code === ERROR_CODES.INVALID);
  }

  // 2. Hung async onOutput callback must terminate cleanly on AbortSignal (never hang).
  const acOut = new AbortController();
  const hungOutPromise = runWasmAsync(fuelWasm, ["fuel"], {
    signal: acOut.signal,
    onOutput: () => new Promise(() => {}),
  });
  setTimeout(() => acOut.abort(), 30);
  const hungOutRes = await hungOutPromise;
  assert.equal(hungOutRes.exitCode, null);
  assert.equal(hungOutRes.stopped, "cancelled");

  // 3. Run-wide JS Mount staging cap: opening multiple handles under a small maxStagedBytes
  //    shares one budget and refuses aggregate growth past the cap with WASI EFBIG (22).
  const stageWasm = loadWasm("stage_overflow");
  const smallFiles = new Map();
  const cappedMount = new Mount(awaited(keepingProvider(smallFiles)), "/", { writable: true });
  // The default bound is the library's: the smaller of the memory limit and 64 MiB, and `null`
  // means that default, never no bound.
  const capRes = await runWasmAsync(stageWasm, ["stage"], {
    maxMemoryBytes: 64 * 1024,
    mounts: [cappedMount],
  });
  const nullRes = await runWasmAsync(stageWasm, ["stage"], {
    maxMemoryBytes: 64 * 1024,
    maxStagedBytes: null,
    mounts: [cappedMount],
  });
  assert.deepEqual(nullRes.stdout, capRes.stdout);
  assert.equal(capRes.exitCode, 0);
  assert.equal(capRes.stdout.length, 8);
  assert.equal(capRes.stdout.readUInt32LE(0), 0, "first 40 KiB handle must fit in 64 KiB budget");
  assert.equal(
    capRes.stdout.readUInt32LE(4),
    22,
    "second 40 KiB handle must fail with WASI EFBIG (22) when aggregate exceeds 64 KiB budget"
  );
});

testCase("worker_threads_terminate_and_exit_mid_run_never_abort_process", async () => {
  if (process.versions.bun) {
    console.log("NOTE: worker_threads N-API teardown test verified on Node 22 (skipped on Bun)");
    return;
  }
  const { Worker } = await import("node:worker_threads");
  const spinPath = path.join(tmpWasmDir, "spin_infinite.wasm");
  const sleepWasm = loadWasm("sleep_10s");

  // Hold an active run on the main thread concurrently while workers terminate mid-run.
  const mainRun = runWasmAsync(sleepWasm, ["sleep"], { timeoutMs: 220 });

  // 1. Worker running runWasmAsync terminated mid-flight via worker.terminate().
  const w1 = new Worker(
    `
    const { parentPort, workerData } = require("node:worker_threads");
    const wasiverse = require(workerData.cjsPath);
    parentPort.postMessage("started");
    wasiverse.runWasmAsync(workerData.spinPath, ["spin"]).catch(() => {});
    `,
    { eval: true, workerData: { cjsPath: CJS_PATH, spinPath } }
  );
  await new Promise((resolve) => w1.once("message", resolve));
  await new Promise((r) => setTimeout(r, 30));
  await w1.terminate();

  // 2. Worker calling process.exit(0) while runWasmAsync is active.
  const w2 = new Worker(
    `
    const { workerData } = require("node:worker_threads");
    const wasiverse = require(workerData.cjsPath);
    wasiverse.runWasmAsync(workerData.spinPath, ["spin"]).catch(() => {});
    setTimeout(() => process.exit(0), 30);
    `,
    { eval: true, workerData: { cjsPath: CJS_PATH, spinPath } }
  );
  const code = await new Promise((resolve) => w2.once("exit", resolve));
  assert.equal(code, 0);

  // Concurrent main-thread run must finish cleanly despite worker teardowns.
  const mainRes = await mainRun;
  assert.equal(mainRes.exitCode, null);
  assert.equal(mainRes.stopped, "timeout");

  // Parent process must remain completely healthy and able to execute further runs.
  const fuelWasm = loadWasm("fuel_loop");
  const after = await runWasmAsync(fuelWasm, ["fuel"]);
  assert.equal(after.exitCode, 0);
  assert.equal(after.stdout.readUInt32LE(0), 19900);
});

// A worker that ends waits five seconds for what it has under way, and a compile can take longer.
// The answer then comes with no JavaScript left to give it to, and the process lives.
testCase("a_step_that_outlasts_its_worker_by_far_never_aborts_the_process", () => {
  if (process.versions.bun) return;
  const native = createRequire(import.meta.url)("../wasiverse.node");
  if (typeof native.plantWait !== "function") {
    assert.notEqual(process.env.WASIVERSE_REQUIRE_PLANTED_PANIC, "1", "the addon has no plantWait");
    return;
  }
  const script = `
    import { createRequire } from "node:module";
    import { Worker } from "node:worker_threads";
    const require = createRequire(${JSON.stringify(CJS_PATH)});
    const wasm = ${JSON.stringify(path.join(tmpWasmDir, "exit_code.wasm"))};
    const { runWasmAsync } = require(${JSON.stringify(CJS_PATH)});
    // The pool of workers belongs to the process, and this run keeps it.
    await runWasmAsync(wasm, ["0"]);
    const worker = new Worker(
      \`const [cjs, wasm] = require("node:worker_threads").workerData;
      const { runWasmAsync } = require(cjs);
      require("node:module").createRequire(cjs)("./wasiverse.node").plantWait("step", 6500);
      runWasmAsync(wasm, ["0"]);
      setTimeout(() => process.exit(5), 100);\`,
      { eval: true, execArgv: [], workerData: [${JSON.stringify(CJS_PATH)}, wasm] }
    );
    const code = await new Promise((resolve) => worker.once("exit", resolve));
    await new Promise((resolve) => setTimeout(resolve, 3000));
    const after = await runWasmAsync(wasm, ["0"]);
    console.log(JSON.stringify([code, after.exitCode]));
  `;
  assert.deepEqual(runChild(script, 60_000), [5, 42]);
});

// A worker may end by its own `process.exit` just as its run is answered. The answer is then given
// to an environment that is closing, and the process lives.
testCase("a_worker_that_exits_as_its_run_is_answered_never_aborts_the_process", () => {
  if (process.versions.bun) return;
  const script = `
    import { createRequire } from "node:module";
    import { Worker } from "node:worker_threads";
    const require = createRequire(${JSON.stringify(CJS_PATH)});
    const wasm = ${JSON.stringify(path.join(tmpWasmDir, "exit_code.wasm"))};
    const { runWasmAsync } = require(${JSON.stringify(CJS_PATH)});
    await runWasmAsync(wasm, ["0"]);
    const codes = new Set();
    const one = async (after) => {
      const worker = new Worker(
        \`const [cjs, wasm, after] = require("node:worker_threads").workerData;
        const { runWasmAsync } = require(cjs);
        (async () => { for (;;) await Promise.all([1, 2, 3].map(() => runWasmAsync(wasm, ["0"]))); })();
        setTimeout(() => process.exit(5), after);\`,
        { eval: true, execArgv: [], workerData: [${JSON.stringify(CJS_PATH)}, wasm, after] }
      );
      codes.add(await new Promise((resolve) => worker.once("exit", resolve)));
    };
    for (let i = 0; i < 40; i += 1) await Promise.all([one(5 + i), one(20 + i), one(35 + i)]);
    const last = await runWasmAsync(wasm, ["0"]);
    console.log(JSON.stringify([[...codes], last.exitCode]));
  `;
  assert.deepEqual(runChild(script, 120_000), [[5], 42]);
});

// A module's path that cannot be read is refused with the library's code, as a catalog file that
// cannot be read is, and the system's error is kept as its cause.
testCase("a_module_path_that_cannot_be_read_is_refused_with_a_code", async () => {
  const missing = path.join(tmpWasmDir, "no-such-module.wasm");
  const refused = (err) =>
    err.code === ERROR_CODES.INVALID &&
    err.message.startsWith(`cannot read the WebAssembly file ${missing}: `) &&
    err.cause?.code === "ENOENT";
  assert.throws(() => runWasm(missing, []), refused);
  await assert.rejects(runWasmAsync(missing, []), refused);
  assert.throws(() => runWasm(tmpWasmDir, []), (err) => err.code === ERROR_CODES.INVALID && err.cause?.code === "EISDIR");
});

testCase("an_async_method_called_off_its_object_rejects_and_does_not_throw", async () => {
  const { runAsync, runWasmAsync } = new Wasiverse();
  for (const call of [() => runAsync("jq"), () => runWasmAsync(Buffer.alloc(8))]) {
    await assert.rejects(call(), TypeError);
  }
});

testCase("a_step_after_the_end_is_answered_as_the_library_answers", () => {
  const { stepper } = freshFront()._startWasm(loadWasm("exit_code"), ["0"], {});
  let ev = stepper.stepSync();
  while (ev.kind !== "done") ev = stepper.stepSync();
  assert.throws(
    () => stepper.stepSync(),
    (err) => /^\[ERR_WASIVERSE_INVALID_STATE\] the run has ended$/.test(err.message)
  );
});

testCase("a_run_with_no_deadline_named_waits_the_libraries_sixty_seconds", async () => {
  const wv = freshFront();
  const stdin = frames({ v: 1, id: 1, op: "call", tool: "echo", args: { text: "a" } });
  for (const [options, low, high] of [
    [{}, 59_000, 60_000],
    [{ timeoutMs: 5_000 }, 4_000, 5_000],
  ]) {
    const { stepper } = wv._startWasm(loadWasm("tool_frames"), ["d"], { stdin, tools: toolSet(), ...options });
    let ev = stepper.stepSync();
    while (ev.kind === "output") ev = stepper.stepSync();
    assert.equal(ev.kind, "tool");
    assert.ok(stepper.waitMs > low && stepper.waitMs < high, `${stepper.waitMs}`);
    stepper.close();
  }
});

testCase("a_snapshots_deadline_is_the_one_its_caller_named", () => {
  // Making a snapshot waits ten minutes when its caller names no deadline, and exactly what the
  // caller named otherwise, a session's own minute included.
  const native = createRequire(import.meta.url)("../wasiverse.node");
  assert.equal(native.snapshotDeadlineMs(JSON.stringify({})), 600_000);
  assert.equal(native.snapshotDeadlineMs(JSON.stringify({ timeoutMs: undefined })), 600_000);
  assert.equal(native.snapshotDeadlineMs(JSON.stringify({ timeoutMs: 60_000 })), 60_000);
  assert.equal(native.snapshotDeadlineMs(JSON.stringify({ timeoutMs: 5_000 })), 5_000);
  assert.equal(native.snapshotDeadlineMs(JSON.stringify({ timeoutMs: null })), null);
});

testCase("the_library_s_protocol_counters_folder_download_and_raw_callback_switch", async () => {
  const native = createRequire(import.meta.url)("../wasiverse.node");
  assert.equal(PROTOCOL_VERSION, native.PROTOCOL_VERSION);
  assert.equal(Object.keys(Errno).length, 23);
  // An errno is one frozen value, compared by identity, whose string form is its name. Only the
  // library makes one, so no other value is taken for it.
  assert.equal(String(Errno.EXDEV), "EXDEV");
  assert.equal(Errno.EXDEV.name, "EXDEV");
  assert.ok(Object.isFrozen(Errno.EXDEV) && Object.isFrozen(Errno));
  assert.notEqual(Errno.EXDEV, "EXDEV");
  assert.throws(() => new Errno({}, "EXDEV"), (err) => err instanceof TypeError);
  assert.equal(typeof stats().toolThreadsRunning, "number");
  const wv = freshFront();
  await assert.rejects(
    wv.download(["jq"], { fromDir: path.join(os.tmpdir(), "wasiverse-no-such-folder") }),
    (err) => typeof err.code === "string" && err.code.startsWith("ERR_WASIVERSE_")
  );
  for (const options of [{ fromDir: 1 }, { fromDir: "" }, { fromdir: "/mirror" }]) {
    await assert.rejects(wv.download(["jq"], options), (err) => err.code === ERROR_CODES.INVALID);
  }
  // A release's files in a folder install a program into an empty store, with no network.
  const staged = sessionStore();
  const release = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-release-"));
  fs.renameSync(path.join(staged.dir, "v0.1.0", "plain", "plain.wasm"), path.join(release, "plain.wasm"));
  const fresh = new Wasiverse({ store: staged.dir, [TEST_CATALOG]: staged.manifestPath });
  assert.throws(() => fresh.run("plain"), (err) => err.code === ERROR_CODES.NOT_DOWNLOADED);
  const got = await fresh.download(["plain"], { fromDir: release });
  assert.equal(got.length, 1);
  assert.equal(fresh.run("plain").stopped, null);
  assert.throws(() => new Wasiverse({ storeDir: "x" }), (err) => err.message === "unknown option 'storeDir'");
  const door = loadWasm("host_door");
  assert.throws(() => runWasm(door, ["x"]), (err) => typeof err.code === "string");
  const told = runWasm(door, ["x"], { allowHostCall: true });
  assert.equal(typeof told.exitCode, "number");
  assert.throws(() => runWasm(door, ["x"], { allowHostCall: 1 }), (err) => err.code === ERROR_CODES.INVALID);
});

testCase("on_output_says_the_stream_and_where_it_was_cut", () => {
  const chunks = [];
  const done = runWasm(loadWasm("stderr_burst"), [], {
    maxOutputBytes: 8,
    onOutput: (chunk) => chunks.push([chunk.stream, chunk.data.toString("utf8"), chunk.truncated]),
  });
  assert.equal(done.stderr.toString("utf8"), "01234567");
  assert.deepEqual(chunks, [["stderr", "01234567", true]]);
});

testCase("results_are_python_s_and_figures_come_with_them", () => {
  const wasm = loadWasm("exit_code");
  const plain = runWasm(wasm, ["0"]);
  assert.equal(plain.value, null);
  assert.deepEqual(plain.displays, []);
  assert.ok(Object.isFrozen(plain.displays));
  assert.equal(plain.displaysTruncated, false);
  throwsWith(
    () => runWasm(wasm, ["0"], { figures: true }),
    ERROR_CODES.INVALID,
    "figures without results sends nothing: pass results: true too"
  );
  throwsWith(() => runWasm(wasm, ["0"], { results: 1 }), ERROR_CODES.INVALID, "results must be true or false");
  assert.throws(
    () => runWasm(wasm, ["0"], { results: true }),
    (err) => err.code === ERROR_CODES.INVALID && /Python program alone/.test(err.message)
  );
  assert.equal(typeof Display, "function");
});

testCase("a_module_of_the_callers_own_starts_at_the_entry_point_it_names", () => {
  const sessWasm = loadWasm("broken_reactor");
  // This reactor has no `_start`: a command entry is refused by the engine, a missing
  // export names itself, and an empty name is refused before the module is read.
  throwsWith(() => runWasm(sessWasm, ["r"]), ERROR_CODES.RUNTIME, "the program lacks the export `_start`");
  throwsWith(
    () => runWasm(sessWasm, ["r"], { entrypoint: "no_such_export" }),
    ERROR_CODES.RUNTIME,
    "the program lacks the export `no_such_export`"
  );
  throwsWith(
    () => runWasm(sessWasm, ["r"], { entrypoint: "reactor" }),
    ERROR_CODES.RUNTIME,
    "the program lacks the export `run`"
  );
  throwsWith(() => runWasm(Buffer.from("not a module"), ["r"], { entrypoint: "" }), ERROR_CODES.INVALID, "entrypoint must not be empty");
  const exitCode = loadWasm("exit_code");
  assert.equal(runWasm(exitCode, ["x"], { entrypoint: "command" }).exitCode, 42);
  assert.equal(runWasm(exitCode, ["x"], { entrypoint: "_start" }).exitCode, 42);
});

// A program that sleeps holds no worker, so more sleepers than the pool has workers leave room for
// a run that has work to do. They stop where they are told to while they sleep.
testCase("a_run_goes_ahead_while_more_programs_sleep_than_there_are_workers", async () => {
  const sleeper = loadWasm("sleep_10s");
  const started = performance.now();
  const stop = new AbortController();
  const asleep = Array.from({ length: 20 }, () => runWasmAsync(sleeper, ["s"], { signal: stop.signal }));
  const timed = runWasmAsync(sleeper, ["s"], { timeoutMs: 500 });
  await new Promise((resolve) => setTimeout(resolve, 300));
  assert.equal((await runWasmAsync(loadWasm("exit_code"), ["x"])).exitCode, 42);
  assert.equal((await timed).stopped, "timeout");
  stop.abort();
  const stopped = (await Promise.all(asleep)).map((done) => done.stopped);
  assert.deepEqual(stopped, Array(20).fill("cancelled"));
  const ms = performance.now() - started;
  assert.ok(ms >= 500 && ms < 8000, `it took ${ms} ms`);
});

// The package's JavaScript and its addon are made for each other, so an addon of another version
// is refused by name before anything of it is called, whether or not it says which it is.
testCase("an_addon_of_another_version_is_refused_by_name", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-version-"));
  const pkg = path.resolve(__dirname, "..");
  const { version } = JSON.parse(fs.readFileSync(path.join(pkg, "package.json"), "utf8"));
  try {
    for (const file of ["index.cjs", "lib"]) fs.cpSync(path.join(pkg, file), path.join(dir, file), { recursive: true });
    fs.symlinkSync(path.join(pkg, "wasiverse.node"), path.join(dir, "wasiverse.node"));
    const load = (named, setup = "") => {
      fs.writeFileSync(path.join(dir, "package.json"), JSON.stringify({ name: "wasiverse", version: named }));
      return runChild(
        `
        import { createRequire } from "node:module";
        const require = createRequire(${JSON.stringify(path.join(dir, "index.cjs"))});
        ${setup}
        let seen;
        try {
          seen = [typeof require("./index.cjs").PROTOCOL_VERSION, new (require("./index.cjs").Wasiverse)({ disableCache: true }) !== null];
        } catch (err) {
          seen = [err.code, err.message];
        }
        console.log(JSON.stringify(seen));
        `,
        60_000
      );
    };
    assert.deepEqual(load(version), ["number", true]);
    const refused = (which) => [
      ERROR_CODES.RUNTIME,
      "the native wasiverse addon in " + dir + " is " + which + ", and this package is version 0.0.9: install both at one version",
    ];
    assert.deepEqual(load("0.0.9"), refused("version " + version));
    const addon = JSON.stringify(path.join(dir, "wasiverse.node"));
    const real = JSON.stringify(path.join(pkg, "wasiverse.node"));
    // An addon made before it said its version.
    const silent = `for (const id of [${addon}, ${real}]) require.cache[id] = { id, filename: id, loaded: true, exports: {} };`;
    assert.deepEqual(load("0.0.9", silent), refused("another version, which it does not name"));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

await main();
