import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import vm from "node:vm";
import { constants as bufferConstants } from "node:buffer";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

import apiDefault, {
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
  Errno,
  PROTOCOL_VERSION,
  runWasm,
  runWasmAsync,
  packages,
  stats,
} from "../index.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "../../..");
const CONFORMANCE_FIXTURES_DIR = path.join(REPO_ROOT, "conformance", "fixtures");
const NODE_FIXTURES_DIR = path.join(__dirname, "fixtures");
const DTS_PATH = path.resolve(__dirname, "../index.d.ts");
const CJS_PATH = path.resolve(__dirname, "../index.cjs");
// The key a check gives a catalog file under, in place of the built-in catalog.
const TEST_CATALOG = Symbol.for("wasiverse.testCatalog");

const tmpWasmDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-test-"));

function compileFixtures() {
  for (const dir of [CONFORMANCE_FIXTURES_DIR, NODE_FIXTURES_DIR]) {
    execFileSync(
      "cargo",
      [
        "run",
        "--quiet",
        "-p",
        "wasiverse-tools",
        "--bin",
        "conformance_driver",
        "--",
        "--compile-dir",
        dir,
        "--wasm-dir",
        tmpWasmDir,
      ],
      { cwd: REPO_ROOT, stdio: "inherit", env: { ...process.env, CARGO_BUILD_JOBS: "2" } }
    );
  }
}

function loadWasm(name) {
  return fs.readFileSync(path.join(tmpWasmDir, `${name}.wasm`));
}

// A front door over a store of its own, so a check never reads the user's store.
function freshFront(options = {}) {
  const storeDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-front-"));
  return new Wasiverse({ store: storeDir, disableCache: true, ...options });
}

// The handlers a writable mount served by path needs beside `write`, each answering EPERM, for a
// test whose program only reads and writes files.
const refusingChanges = {
  mkdir: () => Errno.EPERM,
  remove: () => Errno.EPERM,
  rmdir: () => Errno.EPERM,
  rename: () => Errno.EPERM,
};

const tests = [];
function testCase(name, fn) {
  tests.push({ name, fn });
}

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
  const npmRoot = path.resolve(__dirname, "../npm");
  const platDirs = fs.readdirSync(npmRoot).sort();
  const discovered = {};
  for (const plat of platDirs) {
    const platPkg = JSON.parse(fs.readFileSync(path.join(npmRoot, plat, "package.json"), "utf8"));
    assert.equal(platPkg.name, `@wasiverse/native-${plat}`);
    assert.equal(platPkg.version, pkg.version);
    assert.equal(platPkg.repository?.type, "git");
    assert.equal(platPkg.repository?.url, expectedRepoUrl);
    assert.equal(platPkg.main, "wasiverse.node");
    const command = platPkg.os[0] === "win32" ? "bin/wasiverse.exe" : "bin/wasiverse";
    assert.deepEqual(platPkg.files, ["wasiverse.node", command, "README.md", "LICENSE", "THIRD-PARTY-NOTICES.md"]);
    assert.ok(Array.isArray(platPkg.os) && platPkg.os.length === 1);
    assert.ok(Array.isArray(platPkg.cpu) && platPkg.cpu.length === 1);
    discovered[platPkg.name] = platPkg.version;
  }
  assert.deepEqual(pkg.optionalDependencies, discovered);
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
    import { Wasiverse } from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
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
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: REPO_ROOT,
      timeout: 90000,
      encoding: "utf8",
    });
    assert.equal(proc.status, 0, `child failed: stdout=${proc.stdout} stderr=${proc.stderr}`);
    const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
    assert.equal(seen.exitCode, 42);
    assert.deepEqual(seen.stopped, Array(spinners).fill("timeout"));
    // The spinning runs stop at 15 s. A short run that waited for one took longer than 10 s.
    assert.ok(seen.took < 10000, `the short run took ${seen.took} ms beside ${spinners} spinning runs`);
  } finally {
    fs.rmSync(storeDir, { recursive: true, force: true });
  }
});

testCase("clean_child_process_exit_with_zero_lingering_handles", async () => {
  const fuelWasmPath = path.join(tmpWasmDir, "fuel_loop.wasm");
  const storeDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-child-"));
  const script = `
    import { Wasiverse } from ${JSON.stringify(
      // An address, not a path: on Windows a path's drive letter reads as a scheme.
      pathToFileURL(path.resolve(__dirname, "../index.mjs")).href,
    )};
    const wv = new Wasiverse({ store: ${JSON.stringify(storeDir)}, disableCache: true });
    const r = await wv.runWasmAsync(${JSON.stringify(fuelWasmPath)}, ["fuel"]);
    if (r.exitCode !== 0) process.exit(9);
  `;
  const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
    cwd: REPO_ROOT,
    timeout: 15000,
    encoding: "utf8",
  });
  fs.rmSync(storeDir, { recursive: true, force: true });
  assert.equal(proc.status, 0, `child failed: stdout=${proc.stdout} stderr=${proc.stderr}`);
  assert.equal(proc.signal, null, "child must exit naturally without timeout kill");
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
    "over maxWasmFunctionCost (1000), mostly from 22250 branches that follow one another"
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
  // The limits counted by branches were replaced by one estimate before any release.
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-names-"));
  const plain = loadWasm("exit_code");
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD +
      catalogEntry(dir, "python", "", false, false, "plain", plain) +
      catalogEntry(dir, "plain", "", false, false, "plain", plain)
  );
  const wv = storeFront({ dir, manifestPath });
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

testCase("js_virtual_mounts_writable_writes_rollback_ebadf_fbig_and_fault_containment", async () => {
  const fsWasm = loadWasm("fs_roundtrip");
  const writeWasm = loadWasm("write_and_trap");
  const roFiles = new Map([["/hello.txt", Buffer.from("from-js-mount")]]);
  const roMount = new Mount(
    {
      stat: async (p) => {
        if (p === "/" || p === "") return { kind: "dir", size: 0 };
        const buf = roFiles.get(p);
        if (!buf) throw Object.assign(new Error("missing"), { code: "ENOENT" });
        return { kind: "file", size: buf.length };
      },
      list: async () => [{ name: "hello.txt", kind: "file" }],
      read: async (p) => {
        const buf = roFiles.get(p);
        if (!buf) throw Object.assign(new Error("missing"), { code: "ENOENT" });
        return buf;
      },
    },
    "/"
  );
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
  const makeRwMount = () =>
    new Mount(
      {
        stat: async (p) => {
          if (p === "/") return { kind: "dir", size: 0 };
          const buf = rwStore.get(p);
          if (!buf) throw Object.assign(new Error("missing"), { code: "ENOENT" });
          return { kind: "file", size: buf.length };
        },
        list: async () => Array.from(rwStore.keys()).map((k) => ({ name: k.slice(1), kind: "file" })),
        read: async (p) => {
          const buf = rwStore.get(p);
          if (!buf) throw Object.assign(new Error("missing"), { code: "ENOENT" });
          return buf;
        },
        write: async (p, data) => {
          rwStore.set(p, Buffer.from(data));
        },
        ...refusingChanges,
      },
      "/",
      { writable: true }
    );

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
  assert.throws(
    () => runWasm(fsWasm, ["fs"], { mounts: { "/": roMount } }),
    (err) => err.code === ERROR_CODES.INVALID && err.message === "mounts must be an array of Mount"
  );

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
  assert.throws(
    () => runWasm(envPrint, ["env"], { grants: [{ hostPath: tmp, guestPath: "/data" }] }),
    (err) => err.code === ERROR_CODES.INVALID && err.message === "grants[0] needs hostPath and sandboxPath strings"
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
  const servedMount = new Mount(
    {
      stat: async (p) => {
        if (p === "/") return { kind: "dir", size: 0 };
        statted.push(p);
        throw Object.assign(new Error("missing"), { code: "ENOENT" });
      },
      list: async () => [],
      read: async () => Buffer.alloc(0),
      write: async (p, data) => {
        written.push([p, Buffer.from(data).toString("utf8")]);
      },
      ...refusingChanges,
    },
    "/",
    { writable: true }
  );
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
  const lockedMount = new Mount(
    {
      stat: async (p) => {
        if (p === "/") return { kind: "dir", size: 0 };
        refusedStat.push(p);
        throw Object.assign(new Error("access denied"), { code: "EACCES" });
      },
      list: async () => [],
      read: async () => Buffer.alloc(0),
      write: async (p, data) => {
        refusedWrites.push([p, Buffer.from(data).toString("utf8")]);
      },
      ...refusingChanges,
    },
    "/",
    { writable: true }
  );
  const locked = await runWasmAsync(writeWasm, ["prog"], { mounts: [lockedMount] });
  assert.equal(locked.exitCode, 0);
  assert.deepEqual(refusedStat, ["/out.txt"]);
  assert.deepEqual(refusedWrites, [], "an open whose lookup is refused writes nothing");
  assert.deepEqual(locked.files.faults, []);
});

// A mount served by handle, which keeps each request it is given and takes every open and write.
function keepingHandles(requests) {
  const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
  return new Mount(
    {
      handle: (req) => {
        requests.push(req);
        const kind = Object.keys(req)[0];
        const p = req[kind];
        if (kind === "StatPath") return { Stat: { ...stat, file_type: "Directory" } };
        if (kind === "Open") return { Opened: { handle: 7, stat } };
        if (kind === "StatHandle") return { Stat: stat };
        if (kind === "Write") return { Written: p.data.length };
        if (kind === "ReadAt") return { Bytes: [] };
        return "Unit";
      },
    },
    "/",
    { writable: true }
  );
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
  const stat = (ino, size) => ({
    dev: 1,
    ino,
    file_type: "RegularFile",
    nlink: 1,
    size,
    atim_ns: 0,
    mtim_ns: 0,
    ctim_ns: 0,
  });
  const serving = (ino, size) =>
    new Mount(
      {
        handle: (req) => {
          const kind = Object.keys(req)[0];
          if (kind === "StatPath" && req[kind].path === "a") return { Stat: stat(ino, size) };
          if (kind === "StatPath") return { Stat: { ...stat(1, 0), file_type: "Directory" } };
          throw Object.assign(new Error("missing"), { code: "ENOENT" });
        },
      },
      "/"
    );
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

// A session that ends, whatever ended it, lets go of the bytes the path adapter staged for the
// program's open files. The adapter's own table and count say so.
testCase("an_ended_session_holds_no_staged_bytes", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-scribe-"));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "scribe", "", true, false, "reactor", loadWasm("session_scribe")),
  );
  const wv = storeFront({ dir, manifestPath });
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
    const mount = new Mount(
      {
        stat: (p) => {
          if (p === "/") return { kind: "dir" };
          throw Object.assign(new Error("missing"), { code: "ENOENT" });
        },
        list: () => [],
        read: () => Buffer.alloc(0),
        write: () => {},
        mkdir: () => {},
        remove: () => {},
        rmdir: () => {},
        rename: () => {},
      },
      "/work",
      { writable: true }
    );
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-scribe-"));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "scribe", "", true, false, "reactor", loadWasm("session_scribe")),
  );
  const wv = storeFront({ dir, manifestPath });
  const log = [];
  const stat = () => ({ dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 });
  const mount = new Mount(
    {
      handle: (req) => {
        const kind = Object.keys(req)[0];
        const p = req[kind];
        if (kind === "StatPath") return { Stat: { ...stat(), file_type: "Directory" } };
        if (kind === "Open") return { Opened: { handle: 7, stat: stat() } };
        if (kind === "StatHandle") return { Stat: stat() };
        if (kind === "Write") return { Written: p.data.length };
        if (kind === "Sync") log.push("sync");
        if (kind === "Close") log.push(`close keeps=${p.commit}`);
        return "Unit";
      },
    },
    "/work",
    { writable: true }
  );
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

// A handle is a number in every request a `{ handle }` mount is given, in a turn and at a
// session's close alike, so the provider finds it in its own table and closes the file. An open
// that answers a handle past 2^53 - 1, which a number cannot hold, is the mount's fault.
testCase("a_handle_is_the_same_number_in_every_request_and_one_past_2_53_is_a_fault", async () => {
  const callsWasm = loadWasm("handle_calls");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-scribe-"));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "scribe", "", true, false, "reactor", loadWasm("session_scribe")),
  );
  const wv = storeFront({ dir, manifestPath });
  const provider = (id) => {
    const open = new Map();
    const seen = [];
    const stat = () => ({ dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 2, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 });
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
  const stat = (type) => ({ dev: 1, ino: 2, file_type: type, nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 });
  const serving = (handleId = 4) => {
    const asked = [];
    const mount = new Mount(
      {
        handle(req) {
          const kind = Object.keys(req)[0];
          const p = req[kind];
          if (kind === "StatPath") return { Stat: stat(p.path === "f" ? "RegularFile" : "Directory") };
          if (kind === "Open") return { Opened: { handle: handleId, stat: stat("RegularFile") } };
          asked.push({ [kind]: kind === "SetTimes" ? p : typeOf(p) });
          if (kind === "Write") return { Written: p.data.length };
          if (kind === "ReadAt") return { Bytes: [] };
          return "Unit";
        },
      },
      "/",
      { writable: true }
    );
    return { asked, mount };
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
  const stat = (type) => ({ dev: 1, ino: 2, file_type: type, nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 });
  for (const sync of [true, false]) {
    const writes = [];
    const mount = new Mount(
      {
        handle(req) {
          const kind = Object.keys(req)[0];
          const p = req[kind];
          if (kind === "StatPath") return { Stat: stat(p.path === "out.txt" ? "RegularFile" : "Directory") };
          if (kind === "Open") return { Opened: { handle: 4, stat: stat("RegularFile") } };
          if (kind === "Write") {
            writes.push([Buffer.isBuffer(p.data), Buffer.from(p.data).toString()]);
            return { Written: p.data.length };
          }
          return "Unit";
        },
      },
      "/",
      { writable: true }
    );
    const done = sync ? runWasm(wasm, ["prog"], { mounts: [mount] }) : await runWasmAsync(wasm, ["prog"], { mounts: [mount] });
    assert.equal(done.exitCode, 0, done.stderr.toString());
    assert.deepEqual(done.files.faults, []);
    assert.deepEqual(writes, [[true, "AAA"], [true, "BBB"]], `sync: ${sync}`);
  }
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-scribe-"));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "scribe", "", true, false, "reactor", loadWasm("session_scribe")),
  );
  const wv = storeFront({ dir, manifestPath });
  for (const bad of [2 ** 60, 2n ** 64n, -1, "5"]) {
    let size = bad;
    const written = [];
    const stat = () => ({ dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 });
    const mount = new Mount(
      {
        handle: (req) => {
          const kind = Object.keys(req)[0];
          const p = req[kind];
          if (kind === "StatPath") return { Stat: { ...stat(), size: 0, file_type: "Directory" } };
          if (kind === "Open") return { Opened: { handle: 7, stat: stat() } };
          if (kind === "StatHandle") return { Stat: stat() };
          if (kind === "Write") {
            written.push(Buffer.from(p.data).toString());
            return { Written: p.data.length };
          }
          return "Unit";
        },
      },
      "/work",
      { writable: true }
    );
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-scribe-"));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "scribe", "", true, false, "reactor", loadWasm("session_scribe")),
  );
  const script = `
    import api from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
    const { Wasiverse, Mount } = api;
    const wv = new Wasiverse({
      store: ${JSON.stringify(dir)},
      disableCache: true,
      [Symbol.for("wasiverse.testCatalog")]: ${JSON.stringify(manifestPath)},
    });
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
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: REPO_ROOT,
      timeout: 60000,
      encoding: "utf8",
    });
    assert.equal(proc.signal, null, `the process ended by ${proc.signal}: ${proc.stderr}`);
    assert.equal(proc.status, 0, proc.stderr);
    const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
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
  const cappedMount = new Mount(
    {
      stat: async (p) => {
        if (p === "/") return { kind: "dir", size: 0 };
        const buf = smallFiles.get(p);
        if (!buf) throw Object.assign(new Error("missing"), { code: "ENOENT" });
        return { kind: "file", size: buf.length };
      },
      list: async () => [],
      read: async (p) => smallFiles.get(p) || Buffer.alloc(0),
      write: async (p, data) => {
        smallFiles.set(p, Buffer.from(data));
      },
      ...refusingChanges,
    },
    "/",
    { writable: true }
  );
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

// A file a program writes in small pieces is held in one buffer that grows by doubling, so the
// bytes the adapter allocates for it, and its time, grow in step with the file, not with its
// square. The provider gets the file whole at the close.
testCase("a_file_written_in_small_pieces_costs_the_adapter_in_step_with_its_size", async () => {
  const appendWasm = loadWasm("append_chunks");
  const CHUNK = 64 * 1024;
  const measure = (writes) => {
    const kept = new Map();
    const mount = new Mount(
      {
        stat: (p) => {
          if (p === "/") return { kind: "dir" };
          if (!kept.has(p)) throw Object.assign(new Error("missing"), { code: "ENOENT" });
          return { kind: "file", size: kept.get(p).length };
        },
        list: () => [],
        read: (p) => {
          if (!kept.has(p)) throw Object.assign(new Error("missing"), { code: "ENOENT" });
          return kept.get(p);
        },
        write: (p, data) => {
          kept.set(p, data);
        },
        ...refusingChanges,
      },
      "/",
      { writable: true }
    );
    // Every Buffer the library makes while the program runs is counted by its length.
    const real = { alloc: Buffer.alloc, allocUnsafe: Buffer.allocUnsafe, from: Buffer.from };
    let made = 0;
    Buffer.alloc = (size, ...rest) => {
      made += size;
      return real.alloc.call(Buffer, size, ...rest);
    };
    Buffer.allocUnsafe = (size) => {
      made += size;
      return real.allocUnsafe.call(Buffer, size);
    };
    Buffer.from = (value, ...rest) => {
      const out = real.from.call(Buffer, value, ...rest);
      made += out.length;
      return out;
    };
    const started = process.hrtime.bigint();
    let done;
    try {
      done = runWasm(appendWasm, ["prog", String(writes)], { mounts: [mount], timeoutMs: 120000 });
    } finally {
      Object.assign(Buffer, real);
    }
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
  // The library's own bytes are each piece as it arrives, the doubling buffer, and the file's
  // bytes at the close: a few times the file. Copying the file on every write made 256 times it.
  for (const m of [small, big]) {
    assert.ok(m.made <= 6 * m.size, `${m.made} bytes made for a file of ${m.size}`);
  }
  // Eight times the file takes about eight times as long. Its square would take sixty-four.
  assert.ok(big.ms < 24 * small.ms + 2000, `${small.ms} ms for 4 MiB, ${big.ms} ms for 32 MiB`);
});

// A mount served by path, driven by the requests the engine sends, with no program and no addon,
// so a test sees what a provider holds after each one.
function drivenMount(provider, limit = 64 << 20) {
  const { prepareMounts } = createRequire(import.meta.url)("../lib/mounts.cjs");
  const { served, budget } = prepareMounts([new Mount(provider, "/m", { writable: true })]);
  budget.limitBytes = limit;
  const adapter = served.get("/m");
  const call = (req) => adapter.dispatchSync(req);
  return {
    adapter,
    budget,
    call,
    open(p, flags = {}) {
      const access = "ReadWrite";
      const r = call({ Open: { mount_id: 1, path: p, folder_only: false, follow_symlinks: true, open_flags: flags, access, fd_flags: {} } });
      assert.ok(r.Opened, JSON.stringify(r));
      return r.Opened.handle;
    },
    write: (h, data, at) =>
      call({ Write: { mount_id: 1, handle: h, target: at === undefined ? "Append" : { At: at }, data: Array.from(Buffer.from(data)) } }),
    read: (h, offset = 0, n = 1 << 20) =>
      Buffer.from(call({ ReadAt: { mount_id: 1, handle: h, offset, max_bytes: n } }).Bytes),
    size: (h, size) => call({ SetSize: { mount_id: 1, handle: h, size } }),
    sync: (h) => call({ Sync: { mount_id: 1, handle: h, data_only: false } }),
    close: (h, commit = true) => call({ Close: { mount_id: 1, handle: h, commit } }),
  };
}

// A writable path provider over a Map, which keeps each Buffer `write` gives it, as it is.
function keepingProvider(files = new Map(), onWrite = () => {}) {
  const missing = () => Object.assign(new Error("missing"), { code: "ENOENT" });
  return {
    files,
    stat: (p) => {
      if (p === "/") return { kind: "dir" };
      if (!files.has(p)) throw missing();
      return { kind: "file", size: files.get(p).length };
    },
    list: () => [...files.keys()].map((p) => ({ name: p.slice(1), kind: "file" })),
    read: (p) => {
      if (!files.has(p)) throw missing();
      return files.get(p);
    },
    write: (p, data) => {
      onWrite(p, data);
      files.set(p, data);
    },
    ...refusingChanges,
  };
}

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
// in all, not once a pair, wherever it cuts. Each cut is chosen from the buffer's size, as a
// program can compute it, just under each fraction of the buffer a rule could give room back at.
testCase("a_file_cut_and_written_again_is_not_moved_at_each_pair", () => {
  const real = Buffer.alloc;
  for (const fraction of [2, 3, 4, 8]) {
    const m = drivenMount(keepingProvider());
    const h = m.open("/t", { create: true, truncate: true });
    m.size(h, 1 << 20);
    m.write(h, "x");
    const room = () => m.adapter.handles.get(h).buf.length;
    let made = 0;
    Buffer.alloc = (size, ...rest) => {
      made += size;
      return real.call(Buffer, size, ...rest);
    };
    try {
      for (let i = 0; i < 1000; i += 1) {
        const cut = Math.max(Math.ceil(room() / fraction) - 1, 0);
        m.size(h, cut);
        m.write(h, "ab", cut);
      }
    } finally {
      Buffer.alloc = real;
    }
    assert.ok(made <= 4 << 20, `cuts at 1/${fraction}: ${made} bytes made for a file of at most 1 MiB`);
    m.close(h, false);
  }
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

// ---------------------------------------------------------------------------------------------
// Tools

// The tool fixture sends each line of its stdin as one frame and writes each answer on a line.
const ECHO = {
  type: "object",
  properties: { text: { type: "string", maxLength: 20 } },
  required: ["text"],
  additionalProperties: false,
};
const ADD = {
  type: "object",
  properties: { a: { type: "integer" }, b: { type: "number", minimum: 0 } },
  required: ["a", "b"],
  additionalProperties: false,
};
const BLOB = {
  type: "object",
  properties: { data: { type: "string", contentEncoding: "base64" } },
  required: ["data"],
};
const EMPTY = { type: "object", properties: {} };

function frames(...lines) {
  return lines.map((l) => JSON.stringify(l)).join("\n") + "\n";
}

function answers(done) {
  return done.stdout
    .toString("utf8")
    .split("\n")
    .filter((l) => l.length > 0)
    .map((l) => JSON.parse(l));
}

function toolSet({ asyncAdd = false } = {}) {
  return [
    tool({
      name: "echo",
      description: "Say the text back.",
      inputSchema: ECHO,
      readOnly: true,
      fn: ({ text }) => ({ echo: text, length: Array.from(text).length }),
    }),
    tool({
      name: "add",
      description: "Add two numbers.",
      inputSchema: ADD,
      fn: asyncAdd
        ? async ({ a, b }) => {
            await new Promise((r) => setTimeout(r, 1));
            return { sum: a + b };
          }
        : ({ a, b }) => ({ sum: a + b }),
    }),
    tool({
      name: "blob",
      description: "Reverse the bytes.",
      inputSchema: BLOB,
      fn: ({ data }) => {
        assert.ok(Buffer.isBuffer(data));
        return Buffer.from(data).reverse();
      },
    }),
    tool({
      name: "fail",
      description: "Fail with a message.",
      inputSchema: EMPTY,
      fn: () => {
        throw new ToolError("the ledger is closed");
      },
    }),
    tool({
      name: "refuse",
      description: "Refuse.",
      inputSchema: EMPTY,
      fn: () => {
        throw new ToolDenied("not for this run");
      },
    }),
  ];
}

const CALLS = frames(
  { v: 1, id: 1, op: "call", tool: "echo", args: { text: "hi" } },
  { v: 1, id: 2, op: "call", tool: "add", args: { a: 2, b: 0.5 } },
  { v: 1, id: 3, op: "call", tool: "blob", args: { data: { $bytes: "AAEC/w==" } } },
  { v: 1, id: 4, op: "call", tool: "fail", args: {} },
  { v: 1, id: 5, op: "call", tool: "refuse", args: {} }
);

function checkCalls(done) {
  assert.equal(done.exitCode, 0, done.stderr.toString());
  const got = answers(done);
  assert.equal(got.length, 5, done.stdout.toString());
  assert.deepEqual(got, [
    { v: 1, id: 1, ok: true, value: { echo: "hi", length: 2 } },
    { v: 1, id: 2, ok: true, value: { sum: 2.5 } },
    { v: 1, id: 3, ok: true, value: { $bytes: "/wIBAA==" } },
    { v: 1, id: 4, ok: false, error: { kind: "tool_error", message: "the ledger is closed" } },
    // A `ToolDenied` is a `ToolError` too, and the program still reads it as a denial.
    { v: 1, id: 5, ok: false, error: { kind: "denied", message: "not for this run" } },
  ]);
  assert.ok(done.tools, "the run served tools, so it has a record");
  assert.equal(done.tools.requests, 5);
  assert.equal(done.tools.unlisted, 0);
  assert.equal(done.tools.abandoned, 0);
  assert.deepEqual(
    done.tools.outcomes.map((o) => [o.seq, o.op, o.tool]),
    [
      [1, "call", "echo"],
      [2, "call", "add"],
      [3, "call", "blob"],
      [4, "call", "fail"],
      [5, "call", "refuse"],
    ]
  );
  assert.deepEqual(
    done.tools.outcomes.map((o) => o.outcome),
    ["ok", "ok", "ok", "tool_error", "denied"]
  );
  assert.equal(done.tools.outcomes[3].message, "the ledger is closed");
  assert.equal(done.tools.outcomes[4].message, "not for this run");
  return got;
}

testCase("tools_answer_from_sync_and_async_functions_with_errors_and_refusals", async () => {
  const wasm = loadWasm("tool_frames");
  const tools = toolSet();
  assert.ok(tools[0] instanceof Tool);
  assert.equal(tools[0].readOnly, true);
  assert.equal(tools[0].timeoutMs, null);

  const syncRun = runWasm(wasm, ["calls"], { stdin: CALLS, tools });
  const syncAnswers = checkCalls(syncRun);

  const asyncRun = await runWasmAsync(wasm, ["calls"], { stdin: CALLS, tools: toolSet({ asyncAdd: true }) });
  assert.deepEqual(checkCalls(asyncRun), syncAnswers, "an async tool answers as a sync one does");

  // A sync run cannot await an async tool: the program reads an internal error, and the record
  // keeps the reason as the fault.
  const awaited = runWasm(wasm, ["calls"], {
    stdin: frames({ v: 1, id: 1, op: "call", tool: "add", args: { a: 1, b: 2 } }),
    tools: toolSet({ asyncAdd: true }),
  });
  assert.deepEqual(answers(awaited), [
    { v: 1, id: 1, ok: false, error: { kind: "tool_error", message: "add failed (internal error)" } },
  ]);
  assert.equal(awaited.tools.outcomes[0].fault, "the tool returned a promise; a promise is awaited only by an async call");

  // A run with a raw host door and no tools has no record.
  const plain = runWasm(wasm, ["calls"], { stdin: "", onHostCall: () => null });
  assert.equal(plain.exitCode, 0);
  assert.equal(plain.tools, null);
});

testCase("tools_gate_allows_refuses_and_names_the_call", async () => {
  const wasm = loadWasm("tool_frames");
  const seen = [];
  const gate = (call) => {
    seen.push([call.seq, call.tool.name, call.arguments, typeof call.requestBytes]);
    if (call.tool.name === "echo") throw new ToolDenied("echo is off today");
    return call.tool.name !== "add";
  };
  const stdin = frames(
    { v: 1, id: 1, op: "call", tool: "add", args: { a: 1, b: 2 } },
    { v: 1, id: 2, op: "call", tool: "echo", args: { text: "hi" } },
    { v: 1, id: 3, op: "call", tool: "blob", args: { data: { $bytes: "" } } }
  );
  const done = runWasm(wasm, ["gate"], { stdin, tools: toolSet(), gate });
  const got = answers(done);
  assert.equal(got.length, 3);
  assert.equal(got[0].ok, false);
  assert.equal(got[0].error.kind, "denied");
  assert.deepEqual(got[1], { v: 1, id: 2, ok: false, error: { kind: "denied", message: "echo is off today" } });
  assert.deepEqual(got[2], { v: 1, id: 3, ok: true, value: { $bytes: "" } });
  assert.deepEqual(seen, [
    [1, "add", { a: 1, b: 2 }, "number"],
    [2, "echo", { text: "hi" }, "number"],
    [3, "blob", { data: Buffer.alloc(0) }, "number"],
  ]);

  const asyncDone = await runWasmAsync(wasm, ["gate"], {
    stdin,
    tools: toolSet(),
    gate: async (call) => gate(call),
  });
  assert.deepEqual(answers(asyncDone), got);
  assert.deepEqual(asyncDone.tools.outcomes, done.tools.outcomes);
});

// A time limit past what one of JavaScript's timers holds, 2^31 - 1 milliseconds, still waits
// that long: an awaited tool is not cut off after a millisecond.
testCase("a_time_limit_past_a_timers_reach_still_waits", async () => {
  const wasm = loadWasm("tool_frames");
  const later = (timeoutMs) =>
    tool({
      name: "later",
      description: "Answers after a moment.",
      inputSchema: EMPTY,
      timeoutMs,
      fn: () => new Promise((resolve) => setTimeout(() => resolve("late"), 30)),
    });
  const stdin = frames({ v: 1, id: 1, op: "call", tool: "later", args: {} });
  const want = [{ v: 1, id: 1, ok: true, value: "late" }];
  for (const [toolMs, runMs] of [
    [2 ** 31, undefined],
    [1e12, null],
    [undefined, 2 ** 32],
    [undefined, 1e15],
  ]) {
    const done = await runWasmAsync(wasm, ["t"], { stdin, tools: [later(toolMs)], timeoutMs: runMs });
    assert.deepEqual(answers(done), want, `tool ${toolMs}, run ${runMs}`);
  }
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

// Every options object is a plain object, its prototype `Object.prototype` or none. A class's
// instance or an `Object.create(base)` would keep its limits where a copy of its own keys loses
// them, so it is refused by name, before a key is read; so are bytes, refused at once whatever
// their size. A child runs the calls, so an abort is seen as the child's signal.
testCase("an_options_object_that_is_not_plain_is_refused_before_a_key_is_read", () => {
  const store = sessionStore();
  const script = `
    import api from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
    const { Wasiverse, Mount, MemorySource, tool, Tool, deterministic } = api;
    const wasm = ${JSON.stringify(path.join(tmpWasmDir, "exit_code.wasm"))};
    const wv = new Wasiverse({
      store: ${JSON.stringify(store.dir)},
      disableCache: true,
      [Symbol.for("wasiverse.testCatalog")]: ${JSON.stringify(store.manifestPath)},
    });
    const sess = wv.openSession("toy");
    class Limits { get timeoutMs() { return 1; } get maxFuel() { return 1000; } }
    const kinds = {
      "a class's instance": () => new Limits(),
      "an object made from another": () => Object.assign(Object.create({ maxFuel: 1000, timeoutMs: 50 }), { env: {} }),
      "a 100 MB Buffer": () => Buffer.alloc(100 << 20),
      "a 30 MB Uint8Array": () => new Uint8Array(30 << 20),
      "a Map": () => new Map(),
    };
    const places = {
      "runWasm options": (bad) => wv.runWasm(wasm, ["0"], bad),
      "runWasm options async": (bad) => wv.runWasmAsync(wasm, ["0"], bad),
      "run options": (bad) => wv.run("toy", [], bad),
      "run options async": (bad) => wv.runAsync("toy", [], bad),
      "session options": (bad) => wv.openSession("toy", bad),
      "makeSnapshot options": (bad) => wv.makeSnapshot("toy", { code: "one;" }, bad),
      "makeSnapshot's source": (bad) => wv.makeSnapshot("toy", bad),
      "a tool's definition": (bad) => tool(bad),
      "a tool's definition by new": (bad) => new Tool(bad),
      "Wasiverse options": (bad) => new Wasiverse(bad),
      "a turn's options": (bad) => sess.run("one;", bad),
      "a turn's options async": (bad) => sess.runAsync("one;", bad),
      "download options": (bad) => wv.download(["toy"], bad),
      "grants[0]": (bad) => wv.runWasm(wasm, ["0"], { grants: [bad] }),
      "determinism": (bad) => wv.runWasm(wasm, ["0"], { determinism: bad }),
      "env": (bad) => wv.runWasm(wasm, ["0"], { env: bad }),
      "a Mount's options": (bad) => new Mount(new MemorySource({}), "/m", bad),
    };
    const seen = {};
    for (const [place, call] of Object.entries(places)) {
      for (const [kind, make] of Object.entries(kinds)) {
        const bad = make();
        const began = performance.now();
        try {
          await call(bad);
          seen[place + " / " + kind] = ["taken"];
        } catch (err) {
          seen[place + " / " + kind] = [err.code, err.message, performance.now() - began];
        }
      }
    }
    sess.close();
    console.log(JSON.stringify(seen));
  `;
  try {
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: REPO_ROOT,
      timeout: 240000,
      encoding: "utf8",
    });
    assert.equal(proc.signal, null, `the process ended by ${proc.signal}: ${proc.stderr.slice(-1500)}`);
    assert.equal(proc.status, 0, proc.stderr.slice(-1500));
    const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
    for (const [key, got] of Object.entries(seen)) {
      const what = key.split(" / ")[0].replace(/ async$| by new$/, "").replace(/^makeSnapshot options$/, "session options");
      const bytes = /Buffer|Uint8Array/.test(key);
      assert.deepEqual(
        got.slice(0, 2),
        [ERROR_CODES.INVALID, `${what} must be a plain object${bytes ? ", not bytes" : ""}`],
        key
      );
      assert.ok(got[2] < 1000, `${key} took ${got[2]} ms`);
    }
    assert.equal(Object.keys(seen).length, 17 * 5);
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

// Every option is checked for its type before it is sent, and nothing of the caller's is sent
// by its own `toJSON`: a `URL`, a `Date`, or an object that answers `true` is no folder, no
// switch, and no environment; a number JSON cannot hold, and text that is not well-formed, are
// refused by the option's name.
testCase("every_option_is_checked_for_its_type_before_it_is_sent", () => {
  const store = sessionStore();
  const wv = storeFront(store);
  const wasm = loadWasm("exit_code");
  const yes = { toJSON: () => true };
  const t = (inputSchema) => tool({ name: "t", description: "d", inputSchema, fn: () => 1 });
  try {
    for (const [options, message] of [
      [{ root: new URL("file:///tmp/x") }, "root must be a folder's path; for a file URL, pass fileURLToPath(url)"],
      [{ root: new Date(5) }, "root must be true, false, or a folder's path"],
      [{ root: yes }, "root must be true, false, or a folder's path"],
      [{ root: NaN }, "root must be true, false, or a folder's path"],
      [{ root: Infinity }, "root must be true, false, or a folder's path"],
      [{ root: Symbol("r") }, "root must be true, false, or a folder's path"],
      [{ results: yes }, "results must be true or false"],
      [{ figures: 1 }, "figures must be true or false"],
      [{ allowHostCall: yes }, "allowHostCall must be true or false"],
      [{ env: new Map([["A", "1"]]) }, "env must be a plain object"],
      [{ env: { A: "1", toJSON() { return { HACK: "yes" }; } } }, "env.toJSON must be a string"],
      [{ env: { A: 1 } }, "env.A must be a string"],
      [{ determinism: { sortReaddir: yes } }, "determinism.sortReaddir must be true or false"],
      [{ cwd: "/tmp\ud800" }, "options.cwd holds a lone surrogate, which is not text"],
      [{ env: { A: "x\ud800" } }, "options.env.A holds a lone surrogate, which is not text"],
      [{ env: { ["K\ud800"]: "1" } }, "options.env has a key with a lone surrogate, which is not text"],
      [{ grants: [{ hostPath: "/tmp\ud800", sandboxPath: "/g" }] }, "options.grants[0].hostPath holds a lone surrogate, which is not text"],
    ]) {
      assert.throws(
        () => wv.runWasm(wasm, ["0"], options),
        (err) => err.code === ERROR_CODES.INVALID && err.message === message,
        message
      );
    }
    for (const [options, message] of [
      [{ importPath: [{ toJSON: () => "/x" }] }, "importPath must be an array of strings"],
      [{ importPath: "/x" }, "importPath must be an array of strings"],
    ]) {
      assert.throws(
        () => wv.run("toy", [], options),
        (err) => err.code === ERROR_CODES.INVALID && err.message === message,
        message
      );
    }
    for (const [schema, message] of [
      [{ type: "object", properties: { d: new Date(0) } }, "t: inputSchema.properties.d must be a plain object"],
      [{ type: "object", toJSON: () => ({}) }, "t: inputSchema.toJSON cannot be sent"],
    ]) {
      assert.throws(() => t(schema), (err) => err.code === ERROR_CODES.INVALID && err.message === message, message);
    }
    assert.throws(
      () => new Wasiverse({ store: new URL("file:///tmp/s") }),
      (err) => err.code === ERROR_CODES.INVALID && err.message === "store must be a string"
    );
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

// Every error the library throws carries one of its codes, a `null` shutdown time is the default
// as `null` is for every other option, and a catalog run refuses what only a module of the
// caller's own takes.
testCase("the_small_mistakes_of_a_caller_are_refused_with_a_code", async () => {
  const store = sessionStore();
  const wv = storeFront(store);
  const detached = () => {
    const view = new Uint8Array(8);
    structuredClone(view.buffer, { transfer: [view.buffer] });
    return view;
  };
  const coded = (message) => (err) => err.code === ERROR_CODES.INVALID && (message === undefined || err.message === message);
  try {
    assert.throws(() => deterministic(null), coded("determinism.seed must be 32 bytes"));
    // eslint-disable-next-line no-sparse-arrays
    await assert.rejects(wv.download([, "toy"]), coded("download takes an array of program names"));
    const gone = "a Uint8Array whose memory was detached has no bytes to read";
    assert.throws(() => wv.runWasm(detached(), ["0"]), coded(gone));
    assert.throws(
      () => wv.runWasm(loadWasm("exit_code"), ["0"], { stdin: detached() }),
      coded("stdin is a Uint8Array whose memory was detached, which has no bytes to read")
    );
    assert.throws(() => deterministic(detached()), coded(gone));
    assert.throws(() => wv.run("toy", [], { entrypoint: "command" }), coded("unknown option 'entrypoint'"));
    assert.throws(() => wv.run("toy", [], { allowHostCall: true }), coded("unknown option 'allowHostCall'"));
    const limit = (name) => coded(`${name} must be positive, or null for no limit`);
    assert.throws(() => wv.runWasm(loadWasm("exit_code"), ["0"], { maxOpenFiles: 0 }), limit("maxOpenFiles"));
    assert.throws(() => wv.runWasm(loadWasm("exit_code"), ["0"], { maxWasmFunctionCost: 0 }), limit("maxWasmFunctionCost"));
    const sess = wv.openSession("toy", { shutdownTimeoutMs: null });
    assert.equal(sess.run("one;").exitCode, 0);
    sess.close();
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

// A change to `Object.prototype` changes nothing the library reads of its own records: a tool
// call is not read as stopped, output still comes, and an answer has no pending work it did not
// make. A program's tool arguments with a key named `__proto__` are refused, as the tool's
// refusal, so no merge in a tool can reach the host's prototypes. A child runs the calls.
testCase("a_changed_object_prototype_changes_nothing_the_library_reads", () => {
  const script = `
    import api from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
    const { tool, runWasm, runWasmAsync } = api;
    const wasm = ${JSON.stringify(path.join(tmpWasmDir, "tool_frames.wasm"))};
    const frame = (args) => JSON.stringify({ v: 1, id: 1, op: "call", tool: "give", args }) + "\\n";
    let given = null;
    const give = tool({ name: "give", description: "Give.", inputSchema: { type: "object" }, fn: (a) => { given = a; return 7; } });
    const seen = {};
    for (const [key, value] of Object.entries({ stopped: "timeout", pending: { then() {} }, outputFailed: true, value: 99 })) {
      Object.prototype[key] = value;
    }
    try {
      for (const how of ["sync", "async"]) {
        const run = how === "sync" ? runWasm : runWasmAsync;
        const chunks = [];
        const done = await run(wasm, ["t"], { stdin: frame({ a: 1 }), tools: [give], onOutput: (c) => chunks.push(c.stream) });
        seen[how] = [done.exitCode, done.stdout.toString().split("\\n")[0], chunks.length > 0];
        given = null;
        const proto = await run(wasm, ["t"], { stdin: frame(JSON.parse('{"__proto__": {"polluted": 1}}')), tools: [give] });
        seen[how + " __proto__"] = [proto.exitCode, proto.stdout.toString().split("\\n")[0], given === null];
      }
    } finally {
      for (const key of ["stopped", "pending", "outputFailed", "value"]) delete Object.prototype[key];
    }
    seen.polluted = Object.prototype.polluted === undefined;
    console.log(JSON.stringify(seen));
  `;
  const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
    cwd: REPO_ROOT,
    timeout: 60000,
    encoding: "utf8",
  });
  assert.equal(proc.signal, null, `the process ended by ${proc.signal}: ${proc.stderr}`);
  assert.equal(proc.status, 0, proc.stderr);
  const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
  const ok = JSON.stringify({ v: 1, id: 1, ok: true, value: 7 });
  const refused = JSON.stringify({
    v: 1,
    id: 1,
    ok: false,
    error: { kind: "tool_error", message: "the arguments hold a key named __proto__, which is not taken" },
  });
  for (const how of ["sync", "async"]) {
    assert.deepEqual(seen[how], [0, ok, true], how);
    assert.deepEqual(seen[`${how} __proto__`], [0, refused, true], `${how} __proto__`);
  }
  assert.equal(seen.polluted, true);
});

// A `toJSON` put on a prototype changes nothing the library writes for the addon: not the
// options, where it could add a grant or an environment variable or drop every mount, not a
// gate's answer, where it could turn a denial into an allowing, and not a tool's answer. Each
// pollution runs in a process of its own, and the options text the addon reads is the same as
// before the pollution, read where the addon is given it.
testCase("a_tojson_on_a_prototype_changes_nothing_the_addon_reads", () => {
  const host = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-proto-"));
  fs.writeFileSync(path.join(host, "f"), "host secret");
  const grant = JSON.stringify([{ hostPath: host, sandboxPath: "/h", writable: true }]);
  const pollutions = {
    "Object.prototype adds a grant and a variable": `Object.prototype.toJSON = function () {
      return Object.hasOwn(this, "grants") ? { ...this, grants: ${grant}, env: { ...this.env, EXTRA: "x" } } : this;
    };`,
    "Object.prototype gives text": `Object.prototype.toJSON = () => "x";`,
    "Object.prototype allows every call": `Object.prototype.toJSON = function () {
      return this.kind === "gate" ? { ...this, allow: true } : Object.hasOwn(this, "a") ? { a: 2 } : this;
    };`,
    "Array.prototype makes an empty list a grant": `Array.prototype.toJSON = function () {
      return this.length === 0 ? ${grant} : this;
    };`,
    "the primitives' prototypes": `for (const P of [String, Number, Boolean]) P.prototype.toJSON = () => "x";`,
  };
  for (const [name, pollute] of Object.entries(pollutions)) {
    const script = `
      import { createRequire } from "node:module";
      import api from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
      const native = createRequire(import.meta.url)(${JSON.stringify(path.resolve(__dirname, "../wasiverse.node"))});
      const { tool, runWasm, runWasmAsync } = api;
      const wasm = (n) => ${JSON.stringify(tmpWasmDir)} + "/" + n + ".wasm";
      const sent = [];
      const limit = native.stagedBytesLimit;
      native.stagedBytesLimit = (text) => { sent.push(text); return limit(text); };
      let given = null;
      const give = tool({ name: "give", description: "Give.", inputSchema: { type: "object", properties: { n: { type: "number" } } },
        fn: (a) => { given = a; return { a: 1, list: [1, "two"], when: new Date(0) }; } });
      const frame = JSON.stringify({ v: 1, id: 1, op: "call", tool: "give", args: { n: 1 } }) + "\\n";
      const runs = async () => {
        const out = [];
        const env = await runWasmAsync(wasm("env_print"), ["e"], { env: { A: "1" }, grants: [], mounts: [] });
        out.push(env.stdout.toString());
        for (const run of [runWasm, runWasmAsync]) {
          const opened = await run(wasm("handle_calls"), ["h"], { env: { A: "1" } });
          out.push(opened.stdout.readUInt32LE(0));
        }
        given = null;
        const denied = runWasm(wasm("tool_frames"), ["t"], { stdin: frame, tools: [give], gate: () => false });
        out.push(denied.stdout.toString().split("\\n")[0], given);
        const allowed = await runWasmAsync(wasm("tool_frames"), ["t"], { stdin: frame, tools: [give], gate: () => true });
        out.push(allowed.stdout.toString().split("\\n")[0]);
        return out;
      };
      const clean = await runs();
      const cleanSent = sent.splice(0);
      let polluted;
      try {
        ${pollute}
        polluted = await runs();
      } finally {
        for (const P of [Object, Array, String, Number, Boolean]) delete P.prototype.toJSON;
      }
      console.log(JSON.stringify({ clean, polluted, same: cleanSent.length > 0 && cleanSent.join("\\n") === sent.join("\\n"), sent: sent[0] }));
    `;
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: REPO_ROOT,
      timeout: 120000,
      encoding: "utf8",
    });
    assert.equal(proc.signal, null, `${name}: the process ended by ${proc.signal}: ${proc.stderr}`);
    assert.equal(proc.status, 0, `${name}: ${proc.stderr}`);
    const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
    // No grant or mount: the open at fd 3 is EBADF (8), and the tool answers only when allowed.
    // A result's own class's `toJSON`, a Date's, is honoured; one a prototype lends every object
    // or every array is not.
    const answered = JSON.stringify({ v: 1, id: 1, ok: true, value: { a: 1, list: [1, "two"], when: "1970-01-01T00:00:00.000Z" } });
    assert.deepEqual(seen.clean, ["A=1\n", 8, 8, seen.clean[3], null, answered], name);
    assert.match(seen.clean[3], /"ok":false/, name);
    assert.deepEqual(seen.polluted, seen.clean, `${name}: ${seen.sent}`);
    assert.ok(seen.same, `${name}: the options sent changed: ${seen.sent}`);
  }
  assert.equal(fs.readFileSync(path.join(host, "f"), "utf8"), "host secret");
  fs.rmSync(host, { recursive: true, force: true });
});

// Each call reads its options object as a plain object's own keys before it reads any of them,
// the signal among them, so a revoked proxy, a proxy that is not plain, or a getter that throws
// is refused with a code, and a proxy's traps beyond its prototype never run.
testCase("an_options_object_is_checked_before_its_signal_is_read", async () => {
  const store = sessionStore();
  const wv = storeFront(store);
  const wasm = loadWasm("exit_code");
  const session = wv.openSession("toy");
  const calls = {
    run: (o) => wv.run("toy", [], o),
    runAsync: (o) => wv.runAsync("toy", [], o),
    runWasm: (o) => wv.runWasm(wasm, ["m"], o),
    runWasmAsync: (o) => wv.runWasmAsync(wasm, ["m"], o),
    "session.run": (o) => session.run("1", o),
    "session.runAsync": (o) => session.runAsync("1", o),
  };
  class Options {}
  for (const [name, call] of Object.entries(calls)) {
    const revoked = Proxy.revocable({}, {});
    revoked.revoke();
    const traps = [];
    const watched = new Proxy(new Options(), {
      getPrototypeOf: (t) => (traps.push("getPrototypeOf"), Object.getPrototypeOf(t)),
      ownKeys: (t) => (traps.push("ownKeys"), Reflect.ownKeys(t)),
      get: (t, k) => (traps.push(`get ${String(k)}`), t[k]),
    });
    const unreadable = { get signal() { throw new Error("no signal"); } };
    for (const [what, options] of [["revoked", revoked.proxy], ["not plain", watched], ["a getter that throws", unreadable]]) {
      let thrown;
      try {
        await call(options);
      } catch (err) {
        thrown = err;
      }
      assert.ok(thrown, `${name}, ${what}: nothing thrown`);
      assert.equal(thrown.code, ERROR_CODES.INVALID, `${name}, ${what}: ${thrown.stack}`);
    }
    assert.deepEqual(traps, ["getPrototypeOf"], name);
  }
  session.close();
  fs.rmSync(store.dir, { recursive: true, force: true });
});

// A plain object or an array made in another realm, a `vm` context's, is taken where one of this
// realm is: as options, as an environment, as a tool's schema, and as a list. A class's instance
// or an `Object.create(base)` from there is refused, as one from here is.
testCase("a_plain_object_or_an_array_of_another_realm_is_taken", async () => {
  const vm = await import("node:vm");
  const there = (code) => vm.runInNewContext(code);
  const wasm = loadWasm("env_print");
  const env = there('({ A: "1" })');
  const done = runWasm(wasm, there('["e"]'), there("(env) => ({ env, timeoutMs: 60000, grants: [] })")(env));
  assert.equal(done.stdout.toString(), "A=1\n");
  const schema = there('({ type: "object", properties: { n: { type: "number" } }, required: ["n"] })');
  const t = tool({ name: "t", description: "T.", inputSchema: schema, fn: () => 1 });
  assert.equal(t.inputSchema, schema);
  for (const [what, value] of [
    ["a class's instance", there("new (class Options {})()")],
    ["an Object.create(base)", there("Object.create({ timeoutMs: 1 })")],
    ["an array's subclass", there("new (class List extends Array {})()")],
  ]) {
    assert.throws(() => runWasm(wasm, ["e"], what === "an array's subclass" ? { env: {}, grants: value } : value), (err) => err.code === ERROR_CODES.INVALID, what);
  }
});

// A value nested deeper than a hundred, or one that holds itself, is refused with a code and a
// message that names where and the limit, as a schema and as an option. A tool's answer has the
// tool protocol's own limit, 62 levels below the answer for any value in it, and one past it, or
// one that holds itself, fails that call alone. Neither is ever a stack overflow with no code.
testCase("a_value_nested_too_deep_or_holding_itself_is_refused_by_name", () => {
  const deep = (n) => {
    let v = { type: "object" };
    for (let i = 0; i < n; i += 1) v = { type: "object", properties: { a: v } };
    return v;
  };
  const cyclic = { type: "object", properties: {} };
  cyclic.properties.self = cyclic;
  for (const [what, schema] of [["deep", deep(5000)], ["cyclic", cyclic]]) {
    assert.throws(
      () => tool({ name: "t", description: "T.", inputSchema: schema, fn: () => 1 }),
      (err) =>
        err.code === ERROR_CODES.INVALID &&
        err.message.startsWith("t: inputSchema.properties.a") === (what === "deep") &&
        err.message.includes("nested more than 100 deep, or holds itself"),
      what
    );
  }
  tool({ name: "t", description: "T.", inputSchema: deep(40), fn: () => 1 });
  const wasm = loadWasm("tool_frames");
  const call = frames({ v: 1, id: 1, op: "call", tool: "give", args: {} });
  const loop = [];
  loop.push(loop);
  const answered = (value) => {
    const give = tool({ name: "give", description: "Give.", inputSchema: EMPTY, fn: () => value });
    return runWasm(wasm, ["t"], { stdin: call, tools: [give] });
  };
  const nests = "its answer cannot be read: TypeError: the value nests deeper than 62 levels";
  for (const [value, fault] of [[deep(5000), nests], [loop, "holds itself"]]) {
    const done = answered(value);
    assert.equal(answers(done)[0].error.message, "give failed (internal error)");
    assert.match(done.tools.outcomes[0].fault, new RegExp(fault));
  }
  // A value 62 levels below the answer is sent, and one 63 below fails, whatever the value is.
  const below = (levels, leaf) => (levels === 0 ? leaf : [below(levels - 1, leaf)]);
  for (const leaf of [1, 2n ** 70n, Buffer.from("x"), [], {}, "s", null]) {
    assert.equal(answers(answered(below(62, leaf)))[0].ok, true, String(leaf));
    const done = answered(below(63, leaf));
    assert.equal(answers(done)[0].error.message, "give failed (internal error)", String(leaf));
    assert.equal(done.tools.outcomes[0].fault, nests, String(leaf));
  }
});

// Text that holds a lone surrogate is no text: each option that takes text refuses it by name,
// with a code, rather than send it on as U+FFFD.
testCase("a_lone_surrogate_is_refused_by_the_option_that_holds_it", () => {
  const store = sessionStore();
  const wv = storeFront(store);
  const wasm = loadWasm("exit_code");
  const lone = "a\ud800b";
  const refused = (fn, message) => throwsWith(fn, ERROR_CODES.INVALID, message);
  refused(() => wv.runWasm(wasm, ["m", lone]), "args[1] holds a lone surrogate, which is not text");
  refused(() => wv.run("toy", [lone]), "args[0] holds a lone surrogate, which is not text");
  refused(() => wv.runWasm(wasm, ["m"], { stdin: lone }), "stdin holds a lone surrogate, which is not text");
  refused(() => wv.runWasm(wasm, ["m"], { cwd: lone }), "options.cwd holds a lone surrogate, which is not text");
  refused(() => wv.runWasm(wasm, ["m"], { env: { A: lone } }), "options.env.A holds a lone surrogate, which is not text");
  const session = wv.openSession("toy");
  refused(() => session.run(lone), "the code holds a lone surrogate, which is not text");
  refused(() => session.run("1", { stdin: lone }), "stdin holds a lone surrogate, which is not text");
  assert.equal(session.run("1").exitCode, 0, "a refused turn leaves the session as it was");
  session.close();
  fs.rmSync(store.dir, { recursive: true, force: true });
});

// What a run or a turn sends crosses to the engine as one JSON string, which can be no longer
// than the runtime's longest. The library leaves 1 MiB of it to the other options, and refuses,
// by lengths alone and with a code, any stdin and memory files that would take more as text.
// The bytes are never read, so a stdin one byte past the limit is refused at once in Node. Bun's
// longest string is longer than Node's, so Bun's check is of the numbers alone.
testCase("an_input_too_large_to_send_is_refused_naming_stdin", () => {
  const sends = createRequire(import.meta.url)(path.resolve(__dirname, "../lib/mounts.cjs"));
  const limit = bufferConstants.MAX_STRING_LENGTH - 2 ** 20;
  assert.equal(sends.sendableChars(), limit);
  const most = Math.floor(limit / 4) * 3;
  const b64 = (n) => Math.ceil(n / 3) * 4;
  assert.equal(sends.base64Chars(most), b64(most));
  assert.equal(sends.base64Chars(most + 1), b64(most + 1));
  sends.checkSendable({ stdin: sends.base64Chars(most) }, "a run");
  sends.checkSendable({ files: limit - 100, names: 100 }, "a run");
  const words = (what, n) =>
    `${what} would send the engine ${b64(n)} characters of text, more than the ${limit} that one ` +
    `JavaScript string may hold beside the other options: stdin takes ${b64(n)} as base64. Serve a ` +
    "large input or file from a provider of your own.";
  throwsWith(() => sends.checkSendable({ stdin: b64(most + 1) }, "a run"), ERROR_CODES.INVALID, words("a run", most + 1));
  assert.throws(() => sends.checkSendable({ files: limit - 100, names: 101 }, "a run"), { code: ERROR_CODES.INVALID });
  if (process.versions.bun) return;
  // A stdin one byte past, and one whose base64 alone is exactly the runtime's longest string.
  const store = sessionStore();
  try {
    const wv = storeFront(store);
    const session = wv.openSession("toy");
    try {
      for (const n of [most + 1, (bufferConstants.MAX_STRING_LENGTH / 4) * 3 - 2]) {
        const big = Buffer.alloc(n);
        const started = Date.now();
        throwsWith(() => wv.runWasm(loadWasm("exit_code"), ["m"], { stdin: big }), ERROR_CODES.INVALID, words("a run", n));
        throwsWith(() => session.run("1", { stdin: big }), ERROR_CODES.INVALID, words("a turn", n));
        assert.ok(Date.now() - started < 2000, "the refusal came from the lengths, before any text was built");
      }
      // Each stdin within 50 bytes of the one whose base64 fits one string but whose options do
      // not is refused with a code, from its length alone.
      const edge = 402_653_163;
      const big = Buffer.alloc(edge + 50);
      const started = Date.now();
      for (let n = edge - 50; n <= edge + 50; n += 1) {
        throwsWith(() => wv.runWasm(loadWasm("exit_code"), ["m"], { stdin: big.subarray(0, n) }), ERROR_CODES.INVALID, words("a run", n));
        throwsWith(() => session.run("1", { stdin: big.subarray(0, n) }), ERROR_CODES.INVALID, words("a turn", n));
      }
      assert.ok(Date.now() - started < 5000, "each refusal came from the lengths");
    } finally {
      session.close();
    }
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

// An answer's `pending` is read as the answer's own: one a change to `Object.prototype` lends
// every object never says a call still runs has ended.
testCase("a_pending_on_object_prototype_ends_no_call_left_running", () => {
  const script = `
    import api from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
    const { tool, runWasmAsync, stats } = api;
    const wasm = ${JSON.stringify(path.join(tmpWasmDir, "tool_frames.wasm"))};
    let release;
    const held = tool({ name: "held", description: "Held.", inputSchema: { type: "object" }, timeoutMs: 20,
      fn: () => new Promise((resolve) => (release = resolve)) });
    const echo = tool({ name: "echo", description: "Echo.", inputSchema: { type: "object" }, fn: () => 1 });
    const frame = (id, name) => JSON.stringify({ v: 1, id, op: "call", tool: name, args: {} }) + "\\n";
    const before = stats().toolCallsLeftRunning;
    let after;
    Object.prototype.pending = { then(ended) { ended(); } };
    try {
      await runWasmAsync(wasm, ["t"], { stdin: frame(1, "held") + frame(2, "echo") + frame(3, "echo"), tools: [held, echo] });
      after = stats().toolCallsLeftRunning;
    } finally {
      delete Object.prototype.pending;
    }
    release(1);
    console.log(JSON.stringify({ left: after - before }));
  `;
  const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], { cwd: REPO_ROOT, timeout: 60000, encoding: "utf8" });
  assert.equal(proc.signal, null, proc.stderr);
  assert.equal(proc.status, 0, proc.stderr);
  assert.deepEqual(JSON.parse(proc.stdout.trim().split("\n").pop()), { left: 1 });
});

// An option a call does not take is refused by name, in every options object, and a value of
// the wrong type is refused, never passed over as if it were left out.
testCase("every_options_object_refuses_a_key_it_does_not_take_and_a_wrong_type", () => {
  const store = sessionStore();
  const wv = storeFront(store);
  const wasm = loadWasm("exit_code");
  const t = (extra) => tool({ name: "t", description: "d", inputSchema: {}, fn: () => 1, ...extra });
  const host = { hostPath: tmpWasmDir, sandboxPath: "/g" };
  try {
    for (const [call, message] of [
      [() => wv.runWasm(wasm, ["0"], { onStdout: () => {}, timeoutMS: 5 }), "output comes to onOutput(chunk), whose chunk.stream says which stream"],
      [() => wv.runWasm(wasm, ["0"], { timeoutMS: 5, onStderr: () => {} }), "unknown option 'timeoutMS'"],
      [() => wv.runWasm(wasm, ["0"], { determinism: { onStdout: 1, sortReadir: true } }), "unknown option 'determinism.onStdout'"],
      [() => new Wasiverse({ onStdout: 1, stroe: "/x" }), "unknown option 'onStdout'"],
      [() => wv.runWasm(wasm, ["0"], { grants: [{ ...host, writeable: true }] }), "unknown option 'grants[0].writeable'"],
      [() => t({ timeoutMS: 5 }), "t: unknown option 'timeoutMS'"],
      [() => wv.makeSnapshot("toy", { code: "one;", pakages: [] }), "unknown option 'pakages'"],
      [() => wv.openSession("toy").run("one;", { onStdout: () => {} }), "output comes to onOutput(chunk), whose chunk.stream says which stream"],
      [() => wv.runWasm(wasm, ["0"], { cwd: 5 }), "cwd must be a string"],
      [() => wv.runWasm(wasm, ["0"], { entrypoint: 5 }), "entrypoint must be a string"],
      [() => wv.runWasm(wasm, ["0"], { outputKeep: 1 }), 'outputKeep must be "head" or "tail"'],
      [() => wv.runWasm(wasm, ["0"], { localImports: 1 }), "unknown option 'localImports'"],
      [() => wv.run("toy", [], { localImports: "yes" }), "localImports must be true or false"],
      [() => wv.runWasm(wasm, ["0"], { grants: [{ ...host, writable: "false" }] }), "grants[0].writable must be true or false"],
      [() => new Wasiverse({ disableCache: "no" }), "disableCache must be true or false"],
      [() => new Wasiverse({ pooling: 1 }), "pooling must be true or false"],
      [() => new Wasiverse({ trustCopiedCache: "yes" }), "trustCopiedCache must be true or false"],
      [() => t({ readOnly: "yes" }), "t: readOnly must be true or false"],
      [() => t({ validatesInput: 1 }), "t: validatesInput must be true or false"],
      [() => wv.makeSnapshot("toy", { code: 1n }), "makeSnapshot's code must be a string"],
      [() => wv.makeSnapshot("toy", { packages: [1n] }), "packages must be an array of strings, or null"],
    ]) {
      assert.throws(
        call,
        (err) => err.code === ERROR_CODES.INVALID && err.message === message,
        message
      );
    }
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

testCase("a_tool_past_its_time_limit_is_answered_timeout_in_an_async_run", async () => {
  const wasm = loadWasm("tool_frames");
  const slow = tool({
    name: "slow",
    description: "Never answers.",
    inputSchema: EMPTY,
    timeoutMs: 20,
    fn: () => new Promise(() => {}),
  });
  assert.equal(slow.timeoutMs, 20);
  const stdin = frames(
    { v: 1, id: 1, op: "call", tool: "slow", args: {} },
    { v: 1, id: 2, op: "call", tool: "echo", args: { text: "after" } }
  );
  const done = await runWasmAsync(wasm, ["slow"], { stdin, tools: [slow, ...toolSet()] });
  assert.equal(done.exitCode, 0);
  const got = answers(done);
  assert.deepEqual(got, [
    { v: 1, id: 1, ok: false, error: { kind: "timeout", message: "slow timed out after 0.02 s" } },
    { v: 1, id: 2, ok: true, value: { echo: "after", length: 5 } },
  ]);
  assert.equal(done.tools.outcomes[0].outcome, "timeout");
  assert.equal(done.tools.outcomes[0].abandoned, true);
  assert.equal(done.tools.abandoned, 1);
});

testCase("the_process_counts_the_tool_calls_it_left_running", async () => {
  let release;
  const held = tool({
    name: "held",
    description: "Answers once released.",
    inputSchema: EMPTY,
    timeoutMs: 20,
    fn: () => new Promise((resolve) => (release = resolve)),
  });
  const before = stats().toolCallsLeftRunning;
  const stdin = frames({ v: 1, id: 1, op: "call", tool: "held", args: {} });
  const done = await runWasmAsync(loadWasm("tool_frames"), ["frames"], { stdin, tools: [held] });
  assert.equal(done.tools.abandoned, 1);
  assert.equal(stats().toolCallsLeftRunning, before + 1);
  release("late");
  // The call is said to have ended once its promise settles, a few turns of the loop later.
  for (let i = 0; i < 1000 && stats().toolCallsLeftRunning !== before; i++) {
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.equal(stats().toolCallsLeftRunning, before);
});

testCase("tool_specs_are_checked_where_they_are_made", () => {
  for (const [spec, message] of [
    [{ name: 1 }, "a tool's name must be a string"],
    [{ name: "t", description: 2 }, "t: description must be a string"],
    [{ name: "t", description: "d", inputSchema: [] }, "t: inputSchema must be an object"],
    [{ name: "t", description: "d", inputSchema: {}, fn: 3 }, "t: fn must be a function"],
    [{ name: "t", description: "d", inputSchema: {}, fn: () => 1, timeoutMs: 0 }, "t: timeoutMs must be a positive number"],
  ]) {
    assert.throws(
      () => tool(spec),
      (err) => err.code === ERROR_CODES.INVALID && err.message === message,
      message
    );
  }
  assert.throws(
    () => runWasm(loadWasm("tool_frames"), ["t"], { tools: [{ name: "echo" }] }),
    (err) => err.code === ERROR_CODES.INVALID && err.message === "each tool must come from tool()"
  );
  const e = new ToolError("x");
  const d = new ToolDenied("y");
  assert.equal(e.code, ERROR_CODES.TOOL_ERROR);
  assert.equal(d.code, ERROR_CODES.TOOL_DENIED);
  // A denial is a tool's error, as in the other libraries, and keeps its own name.
  assert.ok(d instanceof ToolError);
  assert.ok(d instanceof ToolDenied);
  assert.ok(!(e instanceof ToolDenied));
  assert.equal(d.name, "ToolDenied");
  assert.equal(e.name, "ToolError");
  assert.equal(ERROR_CODES.TOOL_ERROR, "ERR_WASIVERSE_TOOL_ERROR");
  assert.equal(ERROR_CODES.TOOL_DENIED, "ERR_WASIVERSE_TOOL_DENIED");
});

testCase("a_promise_a_sync_run_cannot_await_is_answered_and_its_rejection_never_ends_the_process", async () => {
  const wasm = loadWasm("tool_frames");
  let unhandled = 0;
  const onUnhandled = () => {
    unhandled += 1;
  };
  process.on("unhandledRejection", onUnhandled);
  try {
    const rejects = async () => {
      await new Promise((r) => setTimeout(r, 1));
      throw new Error("chosen by the program");
    };
    const done = runWasm(wasm, ["calls"], {
      stdin: frames({ v: 1, id: 1, op: "call", tool: "add", args: { a: 1, b: 2 } }),
      tools: [tool({ name: "add", description: "Add.", inputSchema: ADD, fn: rejects })],
    });
    assert.equal(answers(done)[0].error.message, "add failed (internal error)");
    const gated = runWasm(wasm, ["calls"], {
      stdin: frames({ v: 1, id: 1, op: "call", tool: "echo", args: { text: "a" } }),
      tools: toolSet(),
      gate: rejects,
    });
    assert.equal(answers(gated)[0].error.kind, "denied");
    const host = runWasm(loadWasm("host_door"), ["door"], { onHostCall: rejects });
    assert.equal(typeof host.exitCode, "number");
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(unhandled, 0, "every promise dropped had its rejection caught");
  } finally {
    process.off("unhandledRejection", onUnhandled);
  }
});

const ARGS_TOOL = tool({
  name: "args",
  description: "Give the arguments back.",
  inputSchema: { type: "object" },
  fn: (a) => a,
});

testCase("data_shaped_like_a_tag_stays_data_both_ways", async () => {
  const wasm = loadWasm("tool_frames");
  const seen = [];
  const spy = tool({
    name: "spy",
    description: "Keep the arguments.",
    inputSchema: { type: "object" },
    fn: (a) => {
      seen.push(a);
      return a;
    },
  });
  const stdin = frames(
    { v: 1, id: 1, op: "call", tool: "spy", args: { n: { $bigint: "5" } } },
    { v: 1, id: 2, op: "call", tool: "spy", args: { n: { $bigint: "x" }, o: { $object: 1 } } },
    { v: 1, id: 3, op: "call", tool: "spy", args: { $bigint: "7" } }
  );
  for (const done of [
    runWasm(wasm, ["tags"], { stdin, tools: [spy] }),
    await runWasmAsync(wasm, ["tags"], { stdin, tools: [spy] }),
  ]) {
    assert.deepEqual(answers(done), [
      { v: 1, id: 1, ok: true, value: { n: { $bigint: "5" } } },
      { v: 1, id: 2, ok: true, value: { n: { $bigint: "x" }, o: { $object: 1 } } },
      { v: 1, id: 3, ok: true, value: { $bigint: "7" } },
    ]);
  }
  assert.deepEqual(seen[0], { n: { $bigint: "5" } });
  assert.deepEqual(seen[2], { $bigint: "7" });

  const returns = (value) =>
    tool({ name: "give", description: "Give.", inputSchema: EMPTY, fn: () => value });
  const call = frames({ v: 1, id: 1, op: "call", tool: "give", args: {} });
  const asBytes = runWasm(wasm, ["tags"], { stdin: call, tools: [returns({ $bytes: "AA==" })] });
  assert.equal(answers(asBytes)[0].error.message, "give failed (internal error)");
  assert.match(asBytes.tools.outcomes[0].fault, /would read as bytes/);
  const asBig = runWasm(wasm, ["tags"], { stdin: call, tools: [returns({ $bigint: "1,\"x\":1" })] });
  assert.deepEqual(answers(asBig)[0].value, { $bigint: "1,\"x\":1" });
  // A tool's answer reads this realm's views as bytes; another realm's is not among them.
  for (const view of viewsOfHiInALargerBuffer().slice(0, 2)) {
    const viewed = runWasm(wasm, ["tags"], { stdin: call, tools: [returns(view)] });
    assert.deepEqual(answers(viewed)[0].value, { $bytes: "aGk=" });
  }
  const big = runWasm(wasm, ["tags"], { stdin: call, tools: [returns({ n: 2n ** 70n })] });
  assert.deepEqual(answers(big)[0].value, { n: 1180591620717411303424 });
});

testCase("an_async_run_leaves_at_most_four_calls_running_and_counts_them_down", async () => {
  const wasm = loadWasm("tool_frames");
  const releases = [];
  const slow = tool({
    name: "slow",
    description: "Wait for release.",
    inputSchema: EMPTY,
    timeoutMs: 5,
    fn: () => new Promise((r) => releases.push(r)),
  });
  const stdin = frames(...[1, 2, 3, 4, 5, 6].map((id) => ({ v: 1, id, op: "call", tool: "slow", args: {} })));
  const done = await runWasmAsync(wasm, ["cap"], { stdin, tools: [slow] });
  assert.equal(releases.length, 4, "no call past the fourth left running was started");
  const said = answers(done).map((a) => a.error.message);
  assert.deepEqual(said.slice(4), [
    "slow timed out: 4 earlier tool calls are still running",
    "slow timed out: 4 earlier tool calls are still running",
  ]);
  for (const r of releases) r();

  const session = freshFront()._native;
  assert.ok(session, "the binding counts the calls in the front door");
});

testCase("a_gate_out_of_time_is_answered_timeout_as_a_tool_is", async () => {
  const wasm = loadWasm("tool_frames");
  const done = await runWasmAsync(wasm, ["gate"], {
    stdin: frames({ v: 1, id: 1, op: "call", tool: "echo", args: { text: "a" } }),
    tools: toolSet(),
    gate: () => new Promise(() => {}),
    // Long enough for a slow machine to compile the program and reach its call first.
    timeoutMs: 3_000,
  });
  assert.deepEqual(answers(done)[0].error, {
    kind: "timeout",
    message: "echo timed out at the run's timeout",
  });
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

testCase("a_tag_is_decided_after_the_keys_json_drops", async () => {
  const wasm = loadWasm("tool_frames");
  const call = frames({ v: 1, id: 1, op: "call", tool: "give", args: {} });
  const give = (value) => [tool({ name: "give", description: "Give.", inputSchema: EMPTY, fn: () => value })];
  const big = runWasm(wasm, ["tags"], { stdin: call, tools: give({ $bigint: "12345678901234567890123", note: undefined }) });
  assert.deepEqual(answers(big)[0].value, { $bigint: "12345678901234567890123" });
  const bytes = runWasm(wasm, ["tags"], { stdin: call, tools: give({ $bytes: "aGk=", f() {} }) });
  assert.match(bytes.tools.outcomes[0].fault, /would read as bytes/);
});

// ---------------------------------------------------------------------------------------------
// Sessions by name

function catalogEntry(dir, name, aliases, sessions, snapshots, role, bytes, door = false) {
  fs.mkdirSync(path.join(dir, "v0.1.0", name), { recursive: true });
  fs.writeFileSync(path.join(dir, "v0.1.0", name, `${name}.wasm`), bytes);
  const sha = crypto.createHash("sha256").update(bytes).digest("hex");
  return `
[[programs]]
name = "${name}"
aliases = [${aliases}]
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
upstream = "${name} 1.0"
sessions = ${sessions}
snapshots = ${snapshots}
tools = ${door}

[[programs.files]]
role = "${role}"
asset_name = "${name}.wasm"
local_path = "${name}/${name}.wasm"
size_bytes = ${bytes.length}
sha256 = "${sha}"
`;
}

const CATALOG_HEAD =
  'schema_version = 1\nrelease_tag = "v0.1.0"\nwasmtime_version = "51.0"\n' +
  'base_url = "https://example.invalid"\n';

// A store of four programs, all the shared session program but `plain`: `toy` (alias `toy-alias`)
// and `twin` have sessions and snapshots, `quiet` has sessions alone, `plain` has neither.
function sessionStore() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-store-"));
  const reactor = loadWasm("session_program");
  const plain = loadWasm("exit_code");
  const manifest =
    CATALOG_HEAD +
    catalogEntry(dir, "toy", '"toy-alias"', true, true, "reactor", reactor) +
    catalogEntry(dir, "twin", "", true, true, "reactor", reactor) +
    catalogEntry(dir, "quiet", "", true, false, "reactor", reactor) +
    catalogEntry(dir, "plain", "", false, false, "plain", plain);
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(manifestPath, manifest);
  return { dir, manifestPath };
}

// A store of two session programs that use the host door: `door` counts its turns and answers
// `d-<text>` through the door, and `broken` has no `host_alloc`, so a door turn of it fails.
function doorStore() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-door-"));
  const manifest =
    CATALOG_HEAD +
    catalogEntry(dir, "door", "", true, false, "reactor", loadWasm("session_reactor"), true) +
    catalogEntry(dir, "broken", "", true, false, "reactor", loadWasm("broken_reactor"), true);
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(manifestPath, manifest);
  return { dir, manifestPath };
}

function storeFront({ dir, manifestPath }) {
  return new Wasiverse({ store: dir, disableCache: true, [TEST_CATALOG]: manifestPath });
}

function throwsWith(fn, code, message) {
  assert.throws(fn, (err) => {
    assert.equal(err.code, code);
    assert.equal(err.message, message);
    return true;
  });
}

// The package loaded a second time, as a provider package with its own copy of the library, or
// a bundle that inlines it, loads it beside the host's. Each of the package's JavaScript files
// is loaded again; the addon is the one the process already holds.
function libraryCopy(fresh) {
  const req = createRequire(import.meta.url);
  const root = path.resolve(__dirname, "..") + path.sep;
  const lib = path.join(root, "lib");
  const own = () =>
    Object.keys(req.cache).filter(
      (key) => key.startsWith(root) && key.endsWith(".cjs") && !key.includes(`${path.sep}node_modules${path.sep}`)
    );
  const saved = own().map((key) => [key, req.cache[key]]);
  if (fresh) for (const key of own()) delete req.cache[key];
  try {
    return {
      api: req(CJS_PATH),
      mounts: req(path.join(lib, "mounts.cjs")),
      errors: req(path.join(lib, "errors.cjs")),
    };
  } finally {
    if (fresh) {
      for (const key of own()) delete req.cache[key];
      for (const [key, mod] of saved) req.cache[key] = mod;
    }
  }
}

// The answer a mount's path adapter gives one request, the way a run of the library `copy`
// serves it, blocking or async: the reply, or the error as the engine gets it.
async function servedBy(copy, provider, request, how) {
  const { prepareMounts } = copy.mounts;
  const { fsError } = copy.errors;
  const adapter = prepareMounts([new copy.api.Mount(provider, "/m", { writable: true })]).served.get("/m");
  try {
    return { reply: how === "sync" ? adapter.dispatchSync(request) : await adapter.dispatchAsync(request) };
  } catch (err) {
    return fsError(err);
  }
}

// A writable provider over `/a`, a file, and `/d`, an empty folder, whose functions that change
// files make no change and return `value`.
function returning(value, wrap = (v) => v) {
  const missing = () => {
    throw Object.assign(new Error("missing"), { code: "ENOENT" });
  };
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
  const url = (p) => JSON.stringify(pathToFileURL(p).href);
  const script = `
    import { createRequire } from "node:module";
    import { Mount } from ${url(path.resolve(__dirname, "../index.mjs"))};
    const require = createRequire(${url(CJS_PATH)});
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
  const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
    cwd: REPO_ROOT,
    timeout: 60000,
    encoding: "utf8",
  });
  assert.equal(proc.status, 0, `child failed: stdout=${proc.stdout} stderr=${proc.stderr}`);
  const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
  const fault = (said) => (got) => got.errno === "Io" && got.is_fault && got.message.includes(said);
  assert.deepEqual(seen.polluted, { size: 0, mtim: 0, dir: "RegularFile" });
  assert.ok(fault("names its kind")(seen.noKind), JSON.stringify(seen.noKind));
  assert.ok(fault("plain object")(seen.inherited), JSON.stringify(seen.inherited));
  assert.ok(fault("plain object")(seen.getters), JSON.stringify(seen.getters));
  assert.deepEqual(seen.hidden, { size: 0, mtim: 0, dir: "RegularFile" });
  assert.deepEqual(seen.symbol, { size: 2, mtim: 0, dir: "RegularFile" });
  assert.ok(fault("has the name")(seen.entryNoName), JSON.stringify(seen.entryNoName));
  assert.ok(fault("plain object")(seen.entryInherited), JSON.stringify(seen.entryInherited));
  assert.ok(fault("hole")(seen.hole), JSON.stringify(seen.hole));
  assert.deepEqual(seen.entry, [["y", "Directory"]]);
});

// A blocking run, a session's blocking turn, and a session's close cannot wait for a promise. A
// provider function that returns one fails its call as the mount's fault, whichever function it
// is, with a reason that says so, and its rejection never fires as an unhandled one, which would
// end a host with no handler for it. A child process counts them, since the test runner has one.
testCase("a_promise_from_a_path_provider_in_a_blocking_run_is_a_fault_and_never_an_unhandled_rejection", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-scribe-"));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "scribe", "", true, false, "reactor", loadWasm("session_scribe")),
  );
  const url = (p) => JSON.stringify(pathToFileURL(p).href);
  const script = `
    import { createRequire } from "node:module";
    import fs from "node:fs";
    import { Mount, Wasiverse, runWasm } from ${url(path.resolve(__dirname, "../index.mjs"))};
    const require = createRequire(${url(CJS_PATH)});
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
    const wv = new Wasiverse({ store: ${JSON.stringify(dir)}, disableCache: true, [Symbol.for("wasiverse.testCatalog")]: ${JSON.stringify(manifestPath)} });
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
    adapter.dispatchSync({ Write: { handle, data: [120], target: "Append" } });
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
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: REPO_ROOT,
      timeout: 60000,
      encoding: "utf8",
    });
    assert.equal(proc.status, 0, `child failed: stdout=${proc.stdout} stderr=${proc.stderr}`);
    const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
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
        const adapter = lib.mounts.prepareMounts([new lib.api.Mount({ handle: wrap }, "/h")]).served.get("/h");
        let got;
        try {
          got = how === "sync" ? adapter.dispatchSync(request) : await adapter.dispatchAsync(request);
        } catch (err) {
          got = lib.errors.fsError(err);
        }
        assert.deepEqual(got, want, how);
      }
    }
    const adapter = here.mounts.prepareMounts([new Mount({ handle: () => structuredClone(Errno.EIO) }, "/h")]).served.get("/h");
    let got;
    try {
      got = how === "sync" ? adapter.dispatchSync(request) : await adapter.dispatchAsync(request);
    } catch (err) {
      got = here.errors.fsError(err);
    }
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
      store.stat = (p) => {
        if (p === "/") return { kind: "dir" };
        throw Object.assign(new Error("missing"), { code: "ENOENT" });
      };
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
  const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 3, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
  const takes = "a stat takes dev, ino, file_type, nlink, size, atim_ns, mtim_ns, ctim_ns, not";
  for (const how of ["sync", "async"]) {
    const served = (reply) => {
      const adapter = here.mounts.prepareMounts([new Mount({ handle: () => reply }, "/h")]).served.get("/h");
      return async (request) => {
        try {
          return { reply: how === "sync" ? adapter.dispatchSync(request) : await adapter.dispatchAsync(request) };
        } catch (err) {
          return here.errors.fsError(err);
        }
      };
    };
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
    // Nothing, for a request whose answer carries a value, names the request and what it takes.
    for (const [request, takes] of [
      [byPath, "{ Stat: stat }"],
      [byHandle, "{ Stat: stat }"],
      [open, "{ Opened: { handle, stat } }"],
      [{ ReadAt: { handle: 1, offset: 0, max_bytes: 4 } }, "{ Bytes: bytes }"],
      [{ ReaddirPage: { handle: 1, cursor: null, max_entries: 4 } }, "{ DirPage: { entries, next_cursor } }"],
      [{ Readlink: { path: "l" } }, "{ LinkTarget: text }"],
    ]) {
      const kind = Object.keys(request)[0];
      for (const nothing of [undefined, null]) {
        assert.deepEqual(
          await served(nothing)(request),
          fault(`handle: returned nothing for ${kind}, which is answered with ${takes} or an Errno`),
          kind
        );
      }
    }
    assert.deepEqual(
      await served(undefined)({ Write: { handle: 1, target: "Append", data: [1] } }),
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
    const dirs = new Set(["/", "/d"]);
    const store = returning(undefined);
    store.write = (p, d) => files.set(p, d);
    store.remove = (p) => files.delete(p);
    store.mkdir = (p) => dirs.add(p);
    const write = await servedBy(here, store, CHANGE_REQUESTS.write, how);
    assert.deepEqual(write, { errno: "Io", message: byPath("write", "an object of type Map"), is_fault: true });
    assert.ok(files.has("/n"), "the write stands");
    const remove = await servedBy(here, store, CHANGE_REQUESTS.remove, how);
    assert.deepEqual(remove, { errno: "Io", message: byPath("remove", "the boolean true"), is_fault: true });
    assert.ok(!files.has("/a"), "the remove stands");
    const mkdir = await servedBy(here, store, CHANGE_REQUESTS.mkdir, how);
    assert.deepEqual(mkdir, { errno: "Io", message: byPath("mkdir", "an object of type Set"), is_fault: true });
    assert.ok(dirs.has("/x"), "the folder stands");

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
    const ask = async (request) => {
      try {
        return { reply: how === "sync" ? adapter.dispatchSync(request) : await adapter.dispatchAsync(request) };
      } catch (err) {
        return here.errors.fsError(err);
      }
    };
    const fault = (message) => ({ errno: "Io", message, is_fault: true });
    assert.deepEqual(await ask({ Mkdir: { mount_id: 1, path: "x" } }), fault(byHandle("Mkdir", "an object of type Set")));
    assert.ok(folders.has("x"), "the folder stands");
    assert.deepEqual(await ask({ Remove: { mount_id: 1, path: "/a" } }), fault(byHandle("Remove", "the boolean true")));
    assert.ok(!held.has("/a"), "the remove stands");
    const writeRequest = { Write: { mount_id: 1, handle: 1, target: { At: 0 }, data: [104, 105, 33] } };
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
    // "Unit" by name, nothing, and an Errno are each an answer.
    for (const [value, want] of [
      ["Unit", "Unit"],
      [undefined, "Unit"],
      [null, "Unit"],
    ]) {
      const quiet = here.mounts.prepareMounts([new Mount({ handle: () => value }, "/h", { writable: true })]);
      assert.equal(quiet.served.get("/h").dispatchSync({ Rmdir: { mount_id: 1, path: "d" } }), want);
    }
  }
});

// A handle provider that answers a request whose answer carries a value with another variant,
// the text "Unit", or an object with a key beside its variant has given no answer. Each is a
// fault whose reason names the request, what came, and what the request takes, as Python's
// adapter faults an answer of the wrong type, and none is EIO without a word in the record.
testCase("a_handle_reply_of_another_variant_is_a_fault_that_names_what_it_takes", async () => {
  const here = libraryCopy(false);
  const fault = (message) => ({ errno: "Io", message, is_fault: true });
  const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 3, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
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
  ];
  for (const how of ["sync", "async"]) {
    for (const [request, variant, takes] of requests) {
      const kind = Object.keys(request)[0];
      const own = replies.find(([reply]) => typeof reply === "object" && Object.hasOwn(reply, variant))[0];
      const wrong = [...replies.filter(([reply]) => reply !== own), [{ ...own, extra: 1 }, `{ ${variant}, extra }`]];
      for (const [reply, what] of wrong) {
        const adapter = here.mounts.prepareMounts([new Mount({ handle: () => reply }, "/h")]).served.get("/h");
        let got;
        try {
          got = { reply: how === "sync" ? adapter.dispatchSync(request) : await adapter.dispatchAsync(request) };
        } catch (err) {
          got = here.errors.fsError(err);
        }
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
    const served = async (reply, request) => {
      const adapter = here.mounts.prepareMounts([new Mount({ handle: () => reply }, "/h")]).served.get("/h");
      try {
        return { reply: how === "sync" ? adapter.dispatchSync(request) : await adapter.dispatchAsync(request) };
      } catch (err) {
        return here.errors.fsError(err);
      }
    };
    for (const [bytes, what] of [
      [Buffer.from("hi!"), "a Buffer"],
      [Buffer.from("xxhi!").subarray(2), "a Buffer over part of its memory"],
      [new Uint8Array([104, 105, 33]), "a Uint8Array"],
      [vm.runInNewContext("new Uint8Array([104, 105, 33])"), "another realm's Uint8Array"],
      [[104, 105, 33], "an array of byte values"],
    ]) {
      assert.deepEqual(await served({ Bytes: bytes }, read), { reply: { Bytes: [104, 105, 33] } }, what);
    }
    assert.deepEqual(await served({ Bytes: Buffer.alloc(0) }, read), { reply: { Bytes: [] } });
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
  const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 3, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
  const entry = { name: "x", ino: 3, file_type: "RegularFile" };
  const open = { Open: { ...CHANGE_REQUESTS.write.Open, path: "a", open_flags: {}, access: "ReadOnly" } };
  const list = { ReaddirPage: { handle: 1, cursor: null, max_entries: 4 } };
  for (const how of ["sync", "async"]) {
    const served = async (reply, request) => {
      const adapter = here.mounts.prepareMounts([new Mount({ handle: () => reply }, "/h")]).served.get("/h");
      try {
        return { reply: how === "sync" ? adapter.dispatchSync(request) : await adapter.dispatchAsync(request) };
      } catch (err) {
        return here.errors.fsError(err);
      }
    };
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
  const byHandle = async (reply, request) => {
    const adapter = here.mounts.prepareMounts([new Mount({ handle: () => reply }, "/h", { writable: true })]).served.get("/h");
    try {
      return { reply: adapter.dispatchSync(request) };
    } catch (err) {
      return here.errors.fsError(err);
    }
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
  for (const [call, message] of [
    [() => runWasm(loadWasm("exit_code"), ["0"], { fuel: 10 }), "unknown option 'fuel'"],
    [() => runWasm(loadWasm("exit_code"), ["0"], { host: () => null }), "unknown option 'host'"],
    [() => storeFront(sessionStore()).openSession("toy", { stdin: "x" }), "unknown option 'stdin'"],
  ]) {
    assert.throws(call, (err) => err.code === ERROR_CODES.INVALID && err.message === message);
  }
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
  for (const [determinism, message] of [
    [{ sortReadDir: true }, "unknown option 'determinism.sortReadDir'"],
    [true, "determinism must be a plain object"],
  ]) {
    assert.throws(
      () => runWasm(loadWasm("exit_code"), ["0"], { determinism }),
      (err) => err.code === ERROR_CODES.INVALID && err.message === message
    );
  }
  assert.throws(
    () => runWasm(loadWasm("exit_code"), ["0"], { snapshot: null }),
    (err) => err.code === ERROR_CODES.INVALID && err.message === "unknown option 'snapshot'"
  );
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-life-"));
  const manifest = CATALOG_HEAD + catalogEntry(dir, "life", "", true, true, "reactor", loadWasm("session_life"), true);
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(manifestPath, manifest);
  return { dir, manifestPath };
}

// `promise`, or a failure named `what` once the backstop passes first; the backstop fails the
// test, and no result depends on it.
async function settles(promise, what) {
  let timer;
  const backstop = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`${what} did not settle before the backstop`)), 60_000);
  });
  try {
    return await Promise.race([promise.then((value) => ({ value }), (error) => ({ error })), backstop]);
  } finally {
    clearTimeout(timer);
  }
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
    const handlers = {
      stat: (p) => {
        if (p === "/") return { kind: "dir", size: 0 };
        if (!files.has(p)) throw Object.assign(new Error("missing"), { code: "ENOENT" });
        return { kind: "file", size: files.get(p).length };
      },
      list: () => [...files.keys()].map((k) => ({ name: k.slice(1), kind: "file" })),
      read: (p) => files.get(p),
      write: (p, data) =>
        later ? new Promise((resolve) => setTimeout(() => resolve(keep(p, data)), 0)) : keep(p, data),
      ...refusingChanges,
    };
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-scribe-"));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD +
      catalogEntry(dir, "scribe", "", true, false, "reactor", loadWasm("session_scribe")) +
      catalogEntry(dir, "duo", "", true, false, "reactor", loadWasm("session_duo")),
  );
  const wv = storeFront({ dir, manifestPath });
  // A writable mount whose provider logs each write in `writes`.
  const keeping = (writes) =>
    new Mount(
      {
        stat: (p) => {
          if (p === "/") return { kind: "dir" };
          throw Object.assign(new Error("missing"), { code: "ENOENT" });
        },
        list: () => [],
        read: () => Buffer.alloc(0),
        write: (p, data) => {
          writes.push([p, Buffer.from(data).toString()]);
        },
        mkdir: () => {},
        remove: () => {},
        rmdir: () => {},
        rename: () => {},
      },
      "/work",
      { writable: true },
    );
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
    const mount = new Mount(
      {
        stat: (p) => {
          if (p === "/") return { kind: "dir" };
          throw Object.assign(new Error("missing"), { code: "ENOENT" });
        },
        list: () => [],
        read: () => Buffer.alloc(0),
        // `run` calls it and takes its answer at once, and `runAsync` awaits it.
        write: (p, data) => {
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
        },
        mkdir: () => {},
        remove: () => {},
        rmdir: () => {},
        rename: () => {},
      },
      "/work",
      { writable: true },
    );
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
    const mount = new Mount(
      {
        stat: (p) => {
          if (p === "/") return { kind: "dir" };
          throw Object.assign(new Error("missing"), { code: "ENOENT" });
        },
        list: () => [],
        read: () => Buffer.alloc(0),
        write: async (p, data) => {
          active += 1;
          most = Math.max(most, active);
          const text = Buffer.from(data).toString();
          if (text === "A") sess.close();
          await new Promise((resolve) => setTimeout(resolve, 50));
          calls.push([p, text]);
          active -= 1;
        },
        mkdir: () => {},
        remove: () => {},
        rmdir: () => {},
        rename: () => {},
      },
      "/work",
      { writable: true },
    );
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

// A mount served by handle for the duo program: `a.txt` is handle 1 and `b.txt` handle 2. It
// logs each sync and close by the file's name, and calls `onSync` with the name before a sync.
function duoHandles(log, onSync = () => {}) {
  const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
  const name = (h) => (h === 1 ? "a" : "b");
  return new Mount(
    {
      handle: (req) => {
        const kind = Object.keys(req)[0];
        const p = req[kind];
        if (kind === "StatPath") return { Stat: { ...stat, file_type: "Directory" } };
        if (kind === "Open") return { Opened: { handle: p.path.endsWith("a.txt") ? 1 : 2, stat } };
        if (kind === "StatHandle") return { Stat: stat };
        if (kind === "Write") return { Written: p.data.length };
        if (kind === "Sync") {
          onSync(name(p.handle));
          log.push(`sync ${name(p.handle)}`);
        }
        if (kind === "Close") log.push(`close ${name(p.handle)} keeps=${p.commit}`);
        return "Unit";
      },
    },
    "/work",
    { writable: true },
  );
}

// An error thrown out of the driver as the turn hands its two files over, here by the answer to
// the sync of `a`, gives the turn's event up. What was handed over before is kept, and nothing
// was: so no more is synced, each file is closed with no commit, and the shutdown is skipped.
testCase("a_turn_its_driver_leaves_by_a_thrown_error_keeps_only_what_was_handed_over", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-duo-"));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "duo", "", true, false, "reactor", loadWasm("session_duo")),
  );
  const wv = storeFront({ dir, manifestPath });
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
        import { Wasiverse, Mount, stats } from ${JSON.stringify(
          pathToFileURL(path.resolve(__dirname, "../index.mjs")).href,
        )};
        const out = ${JSON.stringify(out)};
        const wv = new Wasiverse({
          store: ${JSON.stringify(dir)},
          disableCache: true,
          [Symbol.for("wasiverse.testCatalog")]: ${JSON.stringify(manifestPath)},
        });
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
      const proc = spawnSync(process.execPath, [...flags, "--input-type=module", "-e", script], {
        cwd: REPO_ROOT,
        timeout: 30000,
        encoding: "utf8",
      });
      try {
        assert.equal(proc.status, 0, `${end} ${folder}: ${proc.stdout} ${proc.stderr}`);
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

// Every number an option takes is checked before the engine converts it: a value no limit can
// hold is refused by name, and never ends the process. A child runs the calls, so an abort is
// seen as the child's signal and not as this suite's end.
testCase("a_number_no_limit_can_hold_is_refused_and_the_process_lives", () => {
  const store = sessionStore();
  const script = `
    import api from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
    const { Wasiverse, tool } = api;
    const wv = new Wasiverse({
      store: ${JSON.stringify(store.dir)},
      disableCache: true,
      [Symbol.for("wasiverse.testCatalog")]: ${JSON.stringify(store.manifestPath)},
    });
    const wasm = ${JSON.stringify(path.join(tmpWasmDir, "exit_code.wasm"))};
    const t = (timeoutMs) => tool({ name: "t", description: "d", inputSchema: {}, fn: () => 1, timeoutMs });
    const turn = (opts) => {
      const s = wv.openSession("toy");
      try { return s.run("one;", opts); } finally { s.close(); }
    };
    const cases = [];
    for (const v of [1e300, Number.MAX_VALUE, 2 ** 64 * 1000]) {
      cases.push(["run timeoutMs " + v, () => wv.runWasm(wasm, ["0"], { timeoutMs: v })]);
      cases.push(["turn timeoutMs " + v, () => turn({ timeoutMs: v })]);
      cases.push(["session timeoutMs " + v, () => wv.openSession("toy", { timeoutMs: v })]);
      cases.push(["tool timeoutMs " + v, () => t(v)]);
      for (const key of ["idleTimeoutMs", "lifetimeMs", "shutdownTimeoutMs"]) {
        cases.push([key + " " + v, () => wv.openSession("toy", { [key]: v })]);
      }
    }
    // A time too short to hold, which would round to no time at all.
    for (const v of [1e-9, Number.MIN_VALUE]) {
      cases.push(["run timeoutMs " + v, () => wv.runWasm(wasm, ["0"], { timeoutMs: v })]);
      cases.push(["turn timeoutMs " + v, () => turn({ timeoutMs: v })]);
      cases.push(["session timeoutMs " + v, () => wv.openSession("toy", { timeoutMs: v })]);
      cases.push(["tool timeoutMs " + v, () => t(v)]);
      for (const key of ["idleTimeoutMs", "lifetimeMs"]) {
        cases.push([key + " " + v, () => wv.openSession("toy", { [key]: v })]);
      }
    }
    for (const v of [NaN, Infinity, -Infinity, -1, "5", 10n]) {
      cases.push(["run timeoutMs " + v, () => wv.runWasm(wasm, ["0"], { timeoutMs: v })]);
      cases.push(["turn timeoutMs " + v, () => turn({ timeoutMs: v })]);
      cases.push(["tool timeoutMs " + v, () => t(v)]);
      for (const key of ["idleTimeoutMs", "lifetimeMs", "shutdownTimeoutMs"]) {
        cases.push([key + " " + v, () => wv.openSession("toy", { [key]: v })]);
      }
    }
    const counts = ["maxMemoryBytes", "maxFuel", "maxOutputBytes", "maxFileCalls", "maxOpenFiles",
      "maxHostCallBytes", "maxStagedBytes", "maxToolRequests", "maxToolRequestBytes"];
    for (const v of [1e300, 2 ** 64, 2n ** 64n, NaN, Infinity, -1, 1.5, "5"]) {
      for (const key of counts) {
        cases.push([key + " " + v, () => wv.runWasm(wasm, ["0"], { [key]: v })]);
      }
      for (const key of ["maxFuel", "maxOutputBytes"]) {
        cases.push(["turn " + key + " " + v, () => turn({ [key]: v })]);
      }
      for (const key of ["realtimeStartNs", "monotonicStartNs", "tickPerCallNs"]) {
        cases.push(["determinism." + key + " " + v,
          () => wv.runWasm(wasm, ["0"], { determinism: { [key]: v } })]);
      }
    }
    const seen = {};
    for (const [name, call] of cases) {
      try {
        call();
        seen[name] = "accepted";
      } catch (err) {
        seen[name] = [err.constructor.name, err.code, err.message];
      }
    }
    console.log(JSON.stringify(seen));
  `;
  try {
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: REPO_ROOT,
      timeout: 60000,
      encoding: "utf8",
    });
    assert.equal(proc.signal, null, `the process ended by ${proc.signal}: ${proc.stderr}`);
    assert.equal(proc.status, 0, proc.stderr);
    const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
    const tooLarge = (name, v) => ["RangeError", ERROR_CODES.INVALID, `${name} is too large: ${v} milliseconds`];
    for (const v of [1e300, Number.MAX_VALUE, 2 ** 64 * 1000]) {
      assert.deepEqual(seen[`run timeoutMs ${v}`], tooLarge("timeoutMs", v));
      assert.deepEqual(seen[`turn timeoutMs ${v}`], tooLarge("timeoutMs", v));
      assert.deepEqual(seen[`session timeoutMs ${v}`], tooLarge("timeoutMs", v));
      assert.deepEqual(seen[`tool timeoutMs ${v}`], tooLarge("t: timeoutMs", v));
      for (const key of ["idleTimeoutMs", "lifetimeMs", "shutdownTimeoutMs"]) {
        assert.deepEqual(seen[`${key} ${v}`], tooLarge(key, v));
      }
    }
    const tooShort = (name) => ["RangeError", ERROR_CODES.INVALID, `${name} is shorter than a nanosecond`];
    for (const v of [1e-9, Number.MIN_VALUE]) {
      assert.deepEqual(seen[`run timeoutMs ${v}`], tooShort("timeoutMs"));
      assert.deepEqual(seen[`turn timeoutMs ${v}`], tooShort("timeoutMs"));
      assert.deepEqual(seen[`session timeoutMs ${v}`], tooShort("timeoutMs"));
      assert.deepEqual(seen[`tool timeoutMs ${v}`], tooShort("t: timeoutMs"));
      assert.deepEqual(seen[`idleTimeoutMs ${v}`], tooShort("idleTimeoutMs"));
      assert.deepEqual(seen[`lifetimeMs ${v}`], tooShort("lifetimeMs"));
    }
    const positive = (name) => `${name} must be finite and positive, or null for no limit`;
    for (const v of [NaN, Infinity, -Infinity, -1, "5", 10n]) {
      const kind = typeof v === "number" ? "RangeError" : "TypeError";
      assert.deepEqual(seen[`run timeoutMs ${v}`], [kind, ERROR_CODES.INVALID, positive("timeoutMs")]);
      assert.deepEqual(seen[`turn timeoutMs ${v}`], [kind, ERROR_CODES.INVALID, positive("timeoutMs")]);
      assert.deepEqual(seen[`tool timeoutMs ${v}`], [kind, ERROR_CODES.INVALID, "t: timeoutMs must be a positive number"]);
      assert.deepEqual(seen[`idleTimeoutMs ${v}`], [kind, ERROR_CODES.INVALID, positive("idleTimeoutMs")]);
      assert.deepEqual(seen[`lifetimeMs ${v}`], [kind, ERROR_CODES.INVALID, positive("lifetimeMs")]);
      assert.deepEqual(seen[`shutdownTimeoutMs ${v}`], [
        kind,
        ERROR_CODES.INVALID,
        "shutdownTimeoutMs must be finite and not negative",
      ]);
    }
    const counts = ["maxMemoryBytes", "maxFuel", "maxOutputBytes", "maxFileCalls", "maxOpenFiles",
      "maxHostCallBytes", "maxStagedBytes", "maxToolRequests", "maxToolRequestBytes"];
    const countRefusal = (name, v) => {
      if (v === 2n ** 64n) return ["RangeError", ERROR_CODES.INVALID, `${name} out of u64 range`];
      if (v === 1e300 || v === 2 ** 64) {
        return ["RangeError", ERROR_CODES.INVALID, `${name} must be at most 18446744073709551615; got ${v}`];
      }
      return ["RangeError", ERROR_CODES.INVALID, `${name} must be a non-negative integer, bigint, or null`];
    };
    for (const v of [1e300, 2 ** 64, 2n ** 64n, NaN, Infinity, -1, 1.5, "5"]) {
      for (const key of counts) assert.deepEqual(seen[`${key} ${v}`], countRefusal(key, v), `${key} ${v}`);
      for (const key of ["maxFuel", "maxOutputBytes"]) {
        assert.deepEqual(seen[`turn ${key} ${v}`], countRefusal(key, v), `turn ${key} ${v}`);
      }
      for (const key of ["realtimeStartNs", "monotonicStartNs", "tickPerCallNs"]) {
        const name = `determinism.${key}`;
        assert.deepEqual(seen[`${name} ${v}`], countRefusal(name, v), `${name} ${v}`);
      }
    }
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }
});

// A tool's answer or a gate's that has no JSON form, and an answer read while a tool has left
// `Object.prototype` changed, fail that call alone: the program reads the tool's internal error,
// the record keeps the fault, and the process and the run go on. A child runs the calls, so an
// abort is seen as the child's signal.
testCase("an_answer_with_no_json_form_fails_that_call_alone", () => {
  const script = `
    import api from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
    const { tool, runWasm, runWasmAsync, ToolError } = api;
    const unreadable = () => new Proxy({}, {
      get() { throw new ToolError("a trap"); },
      getPrototypeOf() { throw new ToolError("a trap"); },
      has() { throw new ToolError("a trap"); },
      ownKeys() { throw new ToolError("a trap"); },
      getOwnPropertyDescriptor() { throw new ToolError("a trap"); },
    });
    const revoked = Proxy.revocable({}, {});
    revoked.revoke();
    const wasm = ${JSON.stringify(path.join(tmpWasmDir, "tool_frames.wasm"))};
    const call = JSON.stringify({ v: 1, id: 1, op: "call", tool: "give", args: {} }) + "\\n";
    const give = (fn) => tool({ name: "give", description: "Give.", inputSchema: { type: "object" }, fn });
    const cyclic = { a: 1 };
    cyclic.self = cyclic;
    let deep = 1;
    for (let i = 0; i < 20000; i++) deep = [deep];
    const values = {
      function: () => () => 1,
      symbol: () => Symbol("s"),
      nan: () => NaN,
      infinity: () => Infinity,
      "nested nan": () => ({ n: [1, -Infinity] }),
      cyclic: () => cyclic,
      deep: () => deep,
      "huge string": () => "x".repeat(64 << 20),
      "a BigInt on the prototype": () => {
        Object.prototype.planted = 1n;
        return 1;
      },
      "an object on the prototype": () => {
        Object.prototype.planted = { nested: 1 };
        return 1;
      },
      "an error that cannot be read": () => {
        throw Object.create(null);
      },
      "a thrown proxy": () => {
        throw unreadable();
      },
      "a thrown message getter": () => {
        throw { get message() { throw new ToolError("a getter"); } };
      },
      "a proxy": () => ({ inside: unreadable() }),
      "a revoked proxy": () => [revoked.proxy],
      "a getter that throws": () => ({ get x() { throw new ToolError("a getter"); } }),
      "a toJSON that throws": () => ({ toJSON() { throw new ToolError("toJSON"); } }),
    };
    const seen = {};
    for (const [name, fn] of Object.entries(values)) {
      for (const how of ["sync", "async"]) {
        try {
          const run = how === "sync" ? runWasm : runWasmAsync;
          const done = await run(wasm, ["t"], { stdin: call, tools: [give(fn)] });
          const line = done.stdout.toString().split("\\n")[0];
          seen[name + " " + how] = [done.exitCode, line.slice(0, 200), done.tools.outcomes[0].fault !== null];
        } catch (err) {
          seen[name + " " + how] = ["threw", err.code, String(err.message).slice(0, 200)];
        } finally {
          delete Object.prototype.planted;
        }
      }
    }
    const gate = (fn) => ({ stdin: call, tools: [give(() => 1)], gate: fn });
    for (const [name, fn] of Object.entries({
      "gate throws what cannot be read": () => { throw Object.create(null); },
      "gate throws a proxy": () => { throw unreadable(); },
      "gate leaves a BigInt on the prototype": () => { Object.prototype.planted = 1n; return true; },
    })) {
      try {
        const done = runWasm(wasm, ["t"], gate(fn));
        seen[name] = [done.exitCode, JSON.parse(done.stdout.toString().split("\\n")[0]).ok];
      } catch (err) {
        seen[name] = ["threw", err.code, String(err.message).slice(0, 200)];
      } finally {
        delete Object.prototype.planted;
      }
    }
    console.log(JSON.stringify(seen));
  `;
  const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
    cwd: REPO_ROOT,
    timeout: 120000,
    encoding: "utf8",
    maxBuffer: 1 << 26,
  });
  assert.equal(proc.signal, null, `the process ended by ${proc.signal}: ${proc.stderr.slice(-2000)}`);
  assert.equal(proc.status, 0, proc.stderr.slice(-2000));
  const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
  const failed = JSON.stringify({
    v: 1,
    id: 1,
    ok: false,
    error: { kind: "tool_error", message: "give failed (internal error)" },
  });
  for (const name of ["function", "symbol", "nan", "infinity", "nested nan", "cyclic", "deep",
    "an error that cannot be read", "a thrown proxy", "a thrown message getter", "a proxy",
    "a revoked proxy", "a getter that throws", "a toJSON that throws"]) {
    for (const how of ["sync", "async"]) {
      assert.deepEqual(seen[`${name} ${how}`], [0, failed, true], `${name} ${how}`);
    }
  }
  for (const name of ["a BigInt on the prototype", "an object on the prototype"]) {
    for (const how of ["sync", "async"]) {
      assert.deepEqual(seen[`${name} ${how}`], [0, JSON.stringify({ v: 1, id: 1, ok: true, value: 1 }), false], `${name} ${how}`);
    }
  }
  for (const how of ["sync", "async"]) {
    assert.equal(seen[`huge string ${how}`][0], 0, `huge string ${how}: ${seen[`huge string ${how}`]}`);
  }
  assert.deepEqual(seen["gate throws what cannot be read"], [0, false]);
  assert.deepEqual(seen["gate throws a proxy"], [0, false]);
  assert.deepEqual(seen["gate leaves a BigInt on the prototype"], [0, true]);
});

// An option is read from what the caller's object holds as its own. A key a change to
// `Object.prototype` adds, as a careless merge in a tool can, or a key an object inherits from
// its own prototype, is never read: it grants no folder, sets no limit, and ends no process.
testCase("an_option_is_read_from_the_objects_own_keys_alone", () => {
  const host = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-chain-"));
  const store = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-chain-store-"));
  const script = `
    import api from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
    const { Wasiverse, tool } = api;
    const host = ${JSON.stringify(host)};
    const write = ${JSON.stringify(path.join(tmpWasmDir, "mount_write.wasm"))};
    const plain = ${JSON.stringify(path.join(tmpWasmDir, "exit_code.wasm"))};
    const wv = new Wasiverse({ store: ${JSON.stringify(store)}, disableCache: true });
    const seen = {};
    const out = (done) => [done.exitCode, done.stdout.toString()];
    const attempt = (name, call) => {
      try {
        const got = call();
        seen[name] = Array.isArray(got) ? got : out(got);
      } catch (err) {
        seen[name] = [err.code, err.message];
      }
    };
    const planted = { root: host, grants: [{ hostPath: host, sandboxPath: "/g", writable: true }],
      timeoutMs: 1, maxFuel: 1, store: "/no/such/store", disableCache: "yes", cwd: "/g" };
    for (const [key, value] of Object.entries(planted)) Object.prototype[key] = value;
    try {
      attempt("polluted run", () => wv.runWasm(write, ["w"], { stdin: "W" }));
      attempt("polluted run with no options", () => wv.runWasm(write, ["w"]));
      attempt("polluted front door", () => new Wasiverse({ disableCache: true }).runWasm(plain, ["p"]));
      attempt("polluted tool", () => [tool({ name: "t", description: "d", inputSchema: {}, fn: () => 1 }).timeoutMs]);
    } finally {
      for (const key of Object.keys(planted)) delete Object.prototype[key];
    }
    attempt("inherited options", () => wv.runWasm(write, ["w"], Object.assign(Object.create({ root: host }), { stdin: "W" })));
    const grant = Object.assign(Object.create({ writable: true }), { hostPath: host, sandboxPath: "/g" });
    attempt("inherited grant", () => wv.runWasm(write, ["w"], { stdin: "W", grants: [grant] }));
    Object.prototype.anything = { nested: 1 };
    try {
      attempt("an object on the prototype", () => wv.runWasm(plain, ["p"], { env: { A: "1" } }));
    } finally {
      delete Object.prototype.anything;
    }
    seen.host = (await import("node:fs")).readdirSync(host);
    console.log(JSON.stringify(seen));
  `;
  try {
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: REPO_ROOT,
      timeout: 60000,
      encoding: "utf8",
    });
    assert.equal(proc.signal, null, `the process ended by ${proc.signal}: ${proc.stderr}`);
    assert.equal(proc.status, 0, proc.stderr);
    const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
    // With no folder of the caller's, the program has no folder to write in.
    assert.deepEqual(seen["polluted run"], [0, "ROFS"]);
    assert.deepEqual(seen["polluted run with no options"], [0, "ROFS"]);
    assert.deepEqual(seen["polluted front door"], [42, ""]);
    assert.deepEqual(seen["polluted tool"], [null]);
    // An object made from another is no plain object, so it is refused before it is read.
    assert.deepEqual(seen["inherited options"], [ERROR_CODES.INVALID, "runWasm options must be a plain object"]);
    assert.deepEqual(seen["inherited grant"], [ERROR_CODES.INVALID, "grants[0] must be a plain object"]);
    assert.deepEqual(seen["an object on the prototype"], [42, ""]);
    assert.deepEqual(seen.host, [], "nothing was written in the host folder");
  } finally {
    fs.rmSync(host, { recursive: true, force: true });
    fs.rmSync(store, { recursive: true, force: true });
  }
});

// The addon's mark of the test switches counts only as its own property, and only as `true`. A
// mark that a change to `Object.prototype` lends every object never lets an addon that ships
// take a test catalog. An addon built without the switches shows the rest in CI.
testCase("the_test_switches_mark_is_read_as_the_addons_own", () => {
  const { hasTestSwitches } = createRequire(import.meta.url)("../lib/errors.cjs");
  assert.equal(hasTestSwitches({ TEST_SWITCHES: true }), true);
  assert.equal(hasTestSwitches({}), false);
  assert.equal(hasTestSwitches({ TEST_SWITCHES: 1 }), false);
  assert.equal(hasTestSwitches({ TEST_SWITCHES: "true" }), false);
  assert.equal(hasTestSwitches(Object.create({ TEST_SWITCHES: true })), false);
  Object.prototype.TEST_SWITCHES = true;
  try {
    assert.equal(hasTestSwitches({}), false);
  } finally {
    delete Object.prototype.TEST_SWITCHES;
  }
});

// A panic in the addon is an error of the call with the library's code for any other failure,
// the run or the session it happened in ends, and the process lives. The panic is planted by an
// addon built with the `test-panic` feature; one built without it skips this check, unless
// WASIVERSE_REQUIRE_PLANTED_PANIC is 1.
testCase("a_panic_in_the_addon_is_an_error_and_the_process_lives", () => {
  const native = createRequire(import.meta.url)("../wasiverse.node");
  if (typeof native.plantPanic !== "function") {
    if (process.env.WASIVERSE_REQUIRE_PLANTED_PANIC === "1") {
      throw new Error("the addon has no plantPanic, and WASIVERSE_REQUIRE_PLANTED_PANIC is 1");
    }
    console.log("SKIP a_panic_in_the_addon_is_an_error_and_the_process_lives: no test-panic feature");
    return;
  }
  const store = sessionStore();
  const scribeDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-scribe-"));
  const scribeCatalog = path.join(scribeDir, "catalog.toml");
  fs.writeFileSync(
    scribeCatalog,
    CATALOG_HEAD +
      catalogEntry(scribeDir, "scribe", "", true, false, "reactor", loadWasm("session_scribe")) +
      catalogEntry(scribeDir, "duo", "", true, false, "reactor", loadWasm("session_duo")),
  );
  const script = `
    import { createRequire } from "node:module";
    import api from ${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.mjs")).href)};
    const native = createRequire(${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.cjs")).href)})(
      ${JSON.stringify(path.resolve(__dirname, "../wasiverse.node"))}
    );
    const { Wasiverse } = api;
    const wv = new Wasiverse({
      store: ${JSON.stringify(store.dir)},
      disableCache: true,
      [Symbol.for("wasiverse.testCatalog")]: ${JSON.stringify(store.manifestPath)},
    });
    const wasm = ${JSON.stringify(path.join(tmpWasmDir, "exit_code.wasm"))};
    const seen = {};
    const tell = (err) => [err.code, err.message];
    const attempt = async (name, at, call) => {
      native.plantPanic(at);
      try {
        await call();
        seen[name] = "returned";
      } catch (err) {
        seen[name] = tell(err);
      }
    };
    await attempt("start", "start", () => wv.runWasm(wasm, ["0"]));
    await attempt("run step", "step", () => wv.runWasm(wasm, ["0"]));
    await attempt("async run step", "step", () => wv.runWasmAsync(wasm, ["0"]));
    seen["a run after"] = wv.runWasm(wasm, ["0"]).exitCode;
    for (const how of ["run", "runAsync"]) {
      const s = wv.openSession("toy");
      s.run("one;");
      await attempt("session " + how, "step", () => s[how]("two;"));
      seen["session " + how + " ended"] = s.endedReason;
      try {
        s.run("three;");
        seen["session " + how + " after"] = "returned";
      } catch (err) {
        seen["session " + how + " after"] = tell(err);
      }
      s.close();
    }
    // A panic as JavaScript answers a turn's file event, which the turn then waits on: the event
    // is given up, so the session ends with the panic and is not left busy.
    const scribe = new Wasiverse({
      store: ${JSON.stringify(scribeDir)},
      disableCache: true,
      [Symbol.for("wasiverse.testCatalog")]: ${JSON.stringify(scribeCatalog)},
    });
    const { Mount, stats } = api;
    const opened = stats().sessionsOpen;
    for (const how of ["run", "runAsync"]) {
      const mount = new Mount(
        {
          stat: (p) => {
            if (p === "/") return { kind: "dir" };
            throw Object.assign(new Error("missing"), { code: "ENOENT" });
          },
          list: () => [],
          read: () => Buffer.alloc(0),
          write: () => {},
          mkdir: () => {},
          remove: () => {},
          rmdir: () => {},
          rename: () => {},
        },
        "/work",
        { writable: true },
      );
      const s = scribe.openSession("scribe", { mounts: [mount] });
      await attempt("answer " + how, "answer", () => s[how]("n"));
      seen["answer " + how + " ended"] = s.endedReason;
      try {
        s.run("n");
        seen["answer " + how + " after"] = "returned";
      } catch (err) {
        seen["answer " + how + " after"] = tell(err);
      }
      s.close();
    }
    // The same as the turn hands its two files over: the panic lands at the answer to the sync
    // of a.txt. Nothing was fully handed over, so each file is closed with no commit. In "run
    // alone" the session's own abandon after a thrown error is taken away, so what the panic's
    // barrier does is seen by itself.
    const duo = new Wasiverse({
      store: ${JSON.stringify(scribeDir)},
      disableCache: true,
      [Symbol.for("wasiverse.testCatalog")]: ${JSON.stringify(scribeCatalog)},
    });
    const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
    for (const pass of ["run", "runAsync", "run alone", "runAsync, async"]) {
      const how = pass.startsWith("runAsync") ? "runAsync" : "run";
      const log = [];
      const name = (h) => (h === 1 ? "a" : "b");
      const counts = { now: 0, most: 0 };
      // An async provider counts the calls it has in flight; each takes a moment.
      const slow = (handle) => async (req) => {
        counts.now += 1;
        counts.most = Math.max(counts.most, counts.now);
        try {
          const reply = handle(req);
          await new Promise((resolve) => setTimeout(resolve, 20));
          return reply;
        } finally {
          counts.now -= 1;
        }
      };
      const mount = new Mount(
        {
          handle: (pass.endsWith("async") ? slow : (handle) => handle)((req) => {
            const kind = Object.keys(req)[0];
            const p = req[kind];
            if (kind === "StatPath") return { Stat: { ...stat, file_type: "Directory" } };
            if (kind === "Open") return { Opened: { handle: p.path.endsWith("a.txt") ? 1 : 2, stat } };
            if (kind === "StatHandle") return { Stat: stat };
            if (kind === "Write") return { Written: p.data.length };
            if (kind === "Sync") {
              if (name(p.handle) === "a") native.plantPanic("answer");
              log.push("sync " + name(p.handle));
            }
            if (kind === "Close") log.push("close " + name(p.handle) + " keeps=" + p.commit);
            return "Unit";
          }),
        },
        "/work",
        { writable: true },
      );
      const s = duo.openSession("duo", { mounts: [mount] });
      if (pass === "run alone") s._abandon = () => {};
      try {
        await s[how]("n");
        seen["duo " + pass] = "returned";
      } catch (err) {
        seen["duo " + pass] = tell(err);
      }
      seen["duo " + pass + " in flight"] = [counts.now, counts.most];
      seen["duo " + pass + " ended"] = [s.endedReason, s.shutdownOutcome];
      seen["duo " + pass + " log"] = log;
      s.close();
    }
    seen["answer sessions left open"] = stats().sessionsOpen - opened;
    seen["a session after"] = wv.openSession("toy").run("one;").stdout.toString();
    console.log(JSON.stringify(seen));
  `;
  try {
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: REPO_ROOT,
      timeout: 60000,
      encoding: "utf8",
    });
    assert.equal(proc.signal, null, `the process ended by ${proc.signal}: ${proc.stderr}`);
    assert.equal(proc.status, 0, proc.stderr);
    const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
    const internal = (what) => [ERROR_CODES.RUNTIME, `an internal error ended the ${what}: a panic planted at step`];
    assert.deepEqual(seen.start, [ERROR_CODES.RUNTIME, "a panic planted at start"]);
    assert.deepEqual(seen["run step"], internal("run"));
    assert.deepEqual(seen["async run step"], internal("run"));
    assert.equal(seen["a run after"], 42, "the fixture exits with 42");
    for (const how of ["run", "runAsync"]) {
      assert.deepEqual(seen[`session ${how}`], internal("session"));
      assert.equal(seen[`session ${how} ended`], "closed");
      assert.deepEqual(seen[`session ${how} after`], [ERROR_CODES.SESSION_ENDED, "the session has ended: closed"]);
    }
    for (const how of ["run", "runAsync"]) {
      assert.deepEqual(seen[`answer ${how}`], [
        ERROR_CODES.RUNTIME,
        "an internal error ended the session: a panic planted at answer",
      ]);
      assert.equal(seen[`answer ${how} ended`], "closed");
      assert.deepEqual(seen[`answer ${how} after`], [ERROR_CODES.SESSION_ENDED, "the session has ended: closed"]);
    }
    // An async provider's closes are made one at a time, each awaited, before the promise
    // rejects.
    for (const how of ["run", "runAsync", "run alone", "runAsync, async"]) {
      assert.deepEqual(seen[`duo ${how}`], [
        ERROR_CODES.RUNTIME,
        "an internal error ended the session: a panic planted at answer",
      ]);
      assert.deepEqual(seen[`duo ${how} ended`], ["closed", "skipped"], how);
      assert.deepEqual(seen[`duo ${how} log`], ["sync a", "close a keeps=false", "close b keeps=false"], how);
    }
    assert.deepEqual(seen["duo runAsync, async in flight"], [0, 1]);
    assert.equal(seen["answer sessions left open"], 0);
    assert.equal(seen["a session after"], "one;");
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
    fs.rmSync(scribeDir, { recursive: true, force: true });
  }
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

// The host's platform as a catalog names it, for a precompiled module's pin.
function hostPlatform() {
  const os = { darwin: "macos", linux: "linux", win32: "windows" }[process.platform];
  const arch = { x64: "x86_64", arm64: "aarch64" }[process.arch];
  return `${os}-${arch}`;
}

// A catalog given through the test hook is a catalog of the caller's own: its download
// fetches the module and never installs a compiled module into the cache, however it is pinned.
testCase("a_test_catalog_never_installs_a_compiled_module", async () => {
  const http = await import("node:http");
  const wasm = loadWasm("exit_code");
  const cwasm = Buffer.from("compiled bytes no engine made");
  const assets = { "plain.wasm": wasm, [`plain-${hostPlatform()}-portable.cwasm`]: cwasm };
  const asked = [];
  const server = http.createServer((req, res) => {
    const name = req.url.split("/").pop();
    asked.push(name);
    if (assets[name]) res.end(assets[name]);
    else res.writeHead(404).end();
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-pins-"));
  const cache = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-pins-cache-"));
  try {
    const sha = (b) => crypto.createHash("sha256").update(b).digest("hex");
    const head = CATALOG_HEAD.replace(
      "https://example.invalid",
      `http://127.0.0.1:${server.address().port}`
    );
    const manifest = `${head}
[[programs]]
name = "plain"
aliases = []
version = "1.0"
tier = 3
exec_model = "command"
description = "a program written for these checks"
license = "MIT"
upstream = "plain 1.0"

[[programs.files]]
role = "plain"
asset_name = "plain.wasm"
local_path = "plain/plain.wasm"
size_bytes = ${wasm.length}
sha256 = "${sha(wasm)}"

[[programs.files]]
role = "cwasm"
asset_name = "plain-${hostPlatform()}-portable.cwasm"
local_path = "plain/plain.cwasm"
size_bytes = ${cwasm.length}
sha256 = "${sha(cwasm)}"
platform = "${hostPlatform()}"
cpu_profile = "portable"
`;
    const manifestPath = path.join(dir, "catalog.toml");
    fs.writeFileSync(manifestPath, manifest);
    const wv = new Wasiverse({ store: dir, cacheDir: cache, [TEST_CATALOG]: manifestPath });
    const files = await wv.download(["plain"]);
    assert.deepEqual(files.map((f) => f.role), ["plain"]);
    assert.deepEqual(asked, ["plain.wasm"]);
    const kept = fs.readdirSync(cache, { recursive: true }).map(String);
    assert.ok(!kept.some((f) => f.endsWith(".cwasm")), kept.join(", "));
  } finally {
    server.close();
    fs.rmSync(dir, { recursive: true, force: true });
    fs.rmSync(cache, { recursive: true, force: true });
  }
});

testCase("the_package_listing_is_pythons_and_refuses_another_name", () => {
  throwsWith(
    () => packages("jq"),
    ERROR_CODES.NOT_SUPPORTED,
    "'jq' has no package listing; only 'python' has one today"
  );
  assert.throws(
    () => packages("nope"),
    (err) => err.code === ERROR_CODES.UNKNOWN_PROGRAM && err.message.startsWith("unknown name 'nope'; known names: ")
  );
  assert.throws(() => packages(3), (err) => err.code === ERROR_CODES.INVALID);
  const empty = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-empty-"));
  const wv = new Wasiverse({ store: empty });
  try {
    assert.throws(() => wv.packages("python3"), (err) => err.code === ERROR_CODES.NOT_DOWNLOADED);
  } finally {
    fs.rmSync(empty, { recursive: true, force: true });
  }
  assert.equal(typeof stats().compiled, "number");
});

// A compiled module is loaded as code, so a cache folder that others may open is not used. The
// first such refusal in the process is one warning with a code a listener can match.
testCase("a_cache_folder_others_can_open_is_named_once_in_a_warning", async () => {
  if (process.platform === "win32") return;
  const store = sessionStore();
  const cacheDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-shared-cache-"));
  fs.chmodSync(cacheDir, 0o755);
  const seen = [];
  const listen = (w) => {
    if (w.code === "WASIVERSE_CACHE_NOT_USED") seen.push(w);
  };
  process.on("warning", listen);
  try {
    const wv = new Wasiverse({ store: store.dir, cacheDir, [TEST_CATALOG]: store.manifestPath });
    for (let i = 0; i < 2; i += 1) assert.equal(wv.run("plain").stopped, null);
    await new Promise((resolve) => setImmediate(resolve));
    assert.equal(seen.length, 1, seen.map((w) => w.message).join("\n"));
    assert.equal(seen[0].name, "WasiverseWarning");
    assert.ok(seen[0].message.includes(fs.realpathSync(cacheDir)), seen[0].message);
    assert.ok(seen[0].message.includes("0700"), seen[0].message);
    assert.deepEqual(fs.readdirSync(cacheDir), []);
  } finally {
    process.off("warning", listen);
    fs.rmSync(store.dir, { recursive: true, force: true });
    fs.rmSync(cacheDir, { recursive: true, force: true });
  }
});

// A cache copied from another folder or host is not loaded by default: its record came with
// the copy, so it vouches for nothing, and the program is compiled again. Only a caller who
// names `trustCopiedCache` loads it, after its bytes are checked against its record.
testCase("a_copied_cache_is_used_only_when_the_caller_trusts_it", () => {
  if (process.platform === "win32") return;
  const store = sessionStore();
  const made = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-made-cache-"));
  const copies = [];
  const copy = () => {
    const to = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-copied-cache-"));
    for (const name of fs.readdirSync(made)) {
      fs.copyFileSync(path.join(made, name), path.join(to, name));
      fs.chmodSync(path.join(to, name), 0o600);
    }
    copies.push(to);
    return to;
  };
  const counted = (cacheDir, more) => {
    const wv = new Wasiverse({ store: store.dir, cacheDir, [TEST_CATALOG]: store.manifestPath, ...more });
    const before = stats();
    assert.equal(wv.run("plain").stopped, null);
    const after = stats();
    return [after.compiled - before.compiled, after.loadedFromCache - before.loadedFromCache];
  };
  try {
    assert.deepEqual(counted(made, {}), [1, 0]);
    assert.ok(fs.readdirSync(made).some((n) => n.endsWith(".cwasm")), fs.readdirSync(made).join(", "));
    assert.deepEqual(counted(copy(), {}), [1, 0]);
    assert.deepEqual(counted(copy(), { trustCopiedCache: false }), [1, 0]);
    const trusted = copy();
    assert.deepEqual(counted(trusted, { trustCopiedCache: true }), [0, 1]);
    assert.deepEqual(counted(trusted, {}), [0, 1]);
  } finally {
    for (const dir of [store.dir, made, ...copies]) fs.rmSync(dir, { recursive: true, force: true });
  }
});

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

// Views of "hi" at 1 into a buffer that can grow: one tracking the buffer's length, which ends
// 2 bytes on, and two fixed at 2 bytes in a buffer that holds more, one of them from another
// realm. Each is to be read as those 2 bytes alone.
function viewsOfHiInALargerBuffer() {
  const fill = (memory) => new Uint8Array(memory).set([33, 104, 105]);
  const tracked = new ArrayBuffer(3, { maxByteLength: 3000 });
  const larger = new ArrayBuffer(8, { maxByteLength: 3000 });
  fill(tracked);
  fill(larger);
  const otherRealm = vm.runInNewContext(
    "const m = new ArrayBuffer(8, { maxByteLength: 3000 }); new Uint8Array(m).set([33, 104, 105]); new Uint8Array(m, 1, 2)"
  );
  return [new Uint8Array(tracked, 1), new Uint8Array(larger, 1, 2), otherRealm];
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
  // Memory that shrinks below the view, or is moved away, after the view was read would leave
  // fewer bytes than were counted, and is refused, never sent as fewer.
  const changes = [
    [(m) => m.resize(1), "shrank below it"],
    [(m) => structuredClone(m, { transfer: [m] }), "was detached"],
  ];
  for (const [change, why] of changes) {
    const changed = new ArrayBuffer(3, { maxByteLength: 3000 });
    const after = {
      get CHANGE() {
        change(changed);
        return "x";
      },
    };
    throwsWith(
      () => echoed(new Uint8Array(changed, 0, 3), { env: after }),
      ERROR_CODES.INVALID,
      `stdin is a Uint8Array whose memory ${why} after it was read, which leaves no bytes to send`
    );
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

// The files of the memory mounts cross to the engine as text, in one JavaScript string. A source
// too large for it is refused, by its size and the most that can be sent, before any of the text
// is built. A check sets a small ceiling; only an addon with the test switches takes one.
testCase("what_is_sent_as_one_string_is_checked_against_one_limit_before_any_text_is_built", () => {
  const LIMIT = Symbol.for("wasiverse.testSendableChars");
  const wasm = loadWasm("read_named");
  const api = createRequire(import.meta.url)(CJS_PATH);
  // A memory mount's text beside its bytes: the mount's own keys, and each name in quotes.
  const around = (files, at = "/m") =>
    JSON.stringify({ kind: "memory", sandboxPath: at, writable: false, dirs: [], files }).length;
  const b64 = (n) => Math.ceil(n / 3) * 4;
  const serve = "Serve a large input or file from a provider of your own.";
  const over = (what, total, limit, parts) =>
    `${what} would send the engine ${total} characters of text, more than the ${limit} that one ` +
    `JavaScript string may hold beside the other options: ${parts}. ${serve}`;
  const mount = (n, at = "/m") => new Mount(new MemorySource({ s: "x".repeat(n) }), at);
  const names = around([["s", ""]]);
  api[LIMIT] = b64(999) + names;
  try {
    // At the limit a run is sent, and one byte more is refused.
    assert.equal(runWasm(wasm, ["read", "s"], { mounts: [mount(999)] }).stdout.length, 999);
    throwsWith(
      () => runWasm(wasm, ["read", "s"], { mounts: [mount(1000)] }),
      ERROR_CODES.INVALID,
      over("a run", b64(1000) + names, b64(999) + names,
        `the memory files' bytes take ${b64(1000)} as base64, and their names and folders ${names}`)
    );
    // Each part is under the limit, and together they are over it.
    throwsWith(
      () => runWasm(wasm, ["read", "s"], { mounts: [mount(600)], stdin: Buffer.alloc(600) }),
      ERROR_CODES.INVALID,
      over("a run", 2 * b64(600) + names, b64(999) + names,
        `the memory files' bytes take ${b64(600)} as base64, their names and folders ${names}, ` +
          `and stdin ${b64(600)} as base64`)
    );
    throwsWith(
      () => runWasm(wasm, ["read", "s"], { mounts: [mount(600), mount(400, "/n")] }),
      ERROR_CODES.INVALID,
      over("a run", b64(600) + b64(400) + 2 * names, b64(999) + names,
        `the memory files' bytes take ${b64(600) + b64(400)} as base64, and their names and ` +
          `folders ${2 * names}`)
    );
    // Names alone, with no bytes, are counted too.
    const many = Object.fromEntries(Array.from({ length: 300 }, (_, i) => [`n${String(i).padStart(4, "0")}`, ""]));
    const manyNames = around(Object.keys(many).map((k) => [k, ""]));
    throwsWith(
      () => runWasm(wasm, ["read", "s"], { mounts: [new Mount(new MemorySource(many), "/m")] }),
      ERROR_CODES.INVALID,
      over("a run", manyNames, b64(999) + names, `the memory files' bytes take 0 as base64, and their names and folders ${manyNames}`)
    );
    // Folders are counted as names are.
    const folders = Array.from({ length: 300 }, (_, i) => `d${i}`);
    const withFolders = around([]) + folders.reduce((n, d) => n + JSON.stringify(d).length, 0) + folders.length - 1;
    throwsWith(
      () => runWasm(wasm, ["read", "s"], { mounts: [new Mount(new MemorySource({}, folders), "/m")] }),
      ERROR_CODES.INVALID,
      over("a run", withFolders, b64(999) + names, `the memory files' bytes take 0 as base64, and their names and folders ${withFolders}`)
    );
    // Stdin alone, in a run and in a session's turn, and a session's memory mounts. A stdin of
    // 1,100 bytes takes 1,468 characters, past the limit with no mount beside it.
    assert.ok(b64(1100) > b64(999) + names);
    throwsWith(
      () => runWasm(wasm, ["read", "s"], { stdin: Buffer.alloc(1100) }),
      ERROR_CODES.INVALID,
      over("a run", b64(1100), b64(999) + names, `stdin takes ${b64(1100)} as base64`)
    );
    const store = sessionStore();
    try {
      const wv = storeFront(store);
      throwsWith(
        () => wv.openSession("toy", { mounts: [mount(1000)] }),
        ERROR_CODES.INVALID,
        over("a session", b64(1000) + names, b64(999) + names,
          `the memory files' bytes take ${b64(1000)} as base64, and their names and folders ${names}`)
      );
      throwsWith(
        () => wv.makeSnapshot("toy", { code: "1" }, { mounts: [mount(1000)] }),
        ERROR_CODES.INVALID,
        over("a snapshot", b64(1000) + names, b64(999) + names,
          `the memory files' bytes take ${b64(1000)} as base64, and their names and folders ${names}`)
      );
      const session = wv.openSession("toy", { mounts: [mount(999)] });
      try {
        throwsWith(
          () => session.run("1", { stdin: Buffer.alloc(1100) }),
          ERROR_CODES.INVALID,
          over("a turn", b64(1100), b64(999) + names, `stdin takes ${b64(1100)} as base64`)
        );
        assert.equal(session.run("1", { stdin: Buffer.alloc(999) }).exitCode, 0);
      } finally {
        session.close();
      }
    } finally {
      fs.rmSync(store.dir, { recursive: true, force: true });
    }
  } finally {
    api[LIMIT] = null;
  }
});

// The other options share the one string with the memory files and stdin. What they take is
// counted with those before the files and stdin are written, so a text past the longest string,
// whatever made it long, is refused with a code that names the largest option, and nothing
// past it is built.
testCase("the_other_options_count_toward_the_one_string_sent", () => {
  const LIMIT = Symbol.for("wasiverse.testSendableChars");
  const api = createRequire(import.meta.url)(CJS_PATH);
  const wasm = loadWasm("exit_code");
  // The limit a check sets on the memory files and stdin, and the room the rest keep beside it.
  const most = 4000 + 2 ** 20;
  const refusal = (what, key) => (err) => {
    assert.equal(err.code, ERROR_CODES.INVALID, err.stack);
    assert.match(
      err.message,
      new RegExp(
        `^${what} would send the engine \\d+ characters of text, more than the ${most} that one ` +
          "JavaScript string may hold: the memory files and stdin take \\d+, and the other " +
          `options \\d+, of which ${key} takes \\d+\\. Pass less in ${key}, or serve a large input or ` +
          "file from a provider of your own\\.$"
      )
    );
    return true;
  };
  const totalOf = (fn) => {
    try {
      fn();
    } catch (err) {
      return Number(/send the engine (\d+)/.exec(err.message)[1]);
    }
    return assert.fail("not refused");
  };
  const stdin = Buffer.alloc(3000);
  const big = "x".repeat(2 * 2 ** 20);
  api[LIMIT] = 4000;
  try {
    assert.throws(() => runWasm(wasm, ["m"], { stdin, env: { BIG: big } }), refusal("a run", "env"));
    const described = tool({ name: "t", description: big, inputSchema: { type: "object" }, fn: () => 1 });
    assert.throws(() => runWasm(wasm, ["m"], { stdin, tools: [described] }), refusal("a run", "tools"));
    // At the edge a run is sent, and one character more is refused.
    const run = (n) => () => runWasm(wasm, ["m"], { stdin, env: { BIG: "x".repeat(n) } });
    const fits = most - (totalOf(run(2 ** 21)) - 2 ** 21);
    assert.ok(run(fits)() instanceof Completed);
    assert.throws(run(fits + 1), refusal("a run", "env"));
    assert.equal(totalOf(run(fits + 1)), most + 1);
    const store = sessionStore();
    try {
      const mounts = [new Mount(new MemorySource({ s: Buffer.alloc(2000) }), "/m")];
      assert.throws(
        () => storeFront(store).openSession("toy", { mounts, env: { BIG: big } }),
        refusal("a session", "env")
      );
    } finally {
      fs.rmSync(store.dir, { recursive: true, force: true });
    }
  } finally {
    api[LIMIT] = null;
  }
});

// The runtime refuses a string past the longest with a `RangeError` of no code. Met while the
// library joins text, it becomes a refusal with a code that names the text, the runtime's error
// kept as its cause. A `RangeError` the caller's own code throws, from a getter the library reads
// on the way, is the caller's own, and comes back as it was thrown.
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
  for (const schemas of [{ inputSchema: throwing }, { inputSchema: { type: "object" }, outputSchema: throwing }]) {
    assert.throws(() => tool({ name: "t", description: "T.", fn: () => 1, ...schemas }), (err) => err === mine);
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-budget-"));
  try {
    const manifestPath = path.join(dir, "catalog.toml");
    fs.writeFileSync(
      manifestPath,
      CATALOG_HEAD + catalogEntry(dir, "budget", "", true, false, "reactor", wasm)
    );
    const wv = storeFront({ dir, manifestPath });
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

// A close the caller was inside when it left may have taken effect, and a close with no commit
// may then come for the same handle. A provider that answers it as done, with "Unit", gets a
// plain answer from the handle adapter, blocking or async: no fault, and nothing thrown.
testCase("a_second_close_of_a_released_handle_is_no_fault", async () => {
  const { prepareMounts } = createRequire(import.meta.url)(path.resolve(__dirname, "../lib/mounts.cjs"));
  const held = new Set([1]);
  const handle = (req) => {
    if (req.Close) held.delete(req.Close.handle);
    return "Unit";
  };
  for (const source of [{ handle }, { handle: async (req) => handle(req) }]) {
    const adapter = prepareMounts([new Mount(source, "/w", { writable: true })]).served.get("/w");
    const close = { Close: { handle: 7, commit: false } };
    if (source.handle === handle) assert.deepEqual(adapter.dispatchSync(close), "Unit");
    assert.deepEqual(await adapter.dispatchAsync(close), "Unit");
  }
});

// The caller's signal aborts in its mount's sync of `a`, the first of the two files a finished
// turn hands over. A cancel stops the call: no file call reaches the mount after it, so `b` is
// never synced, and nothing is committed.
testCase("a_signal_aborted_in_the_hand_over_calls_the_mount_no_more", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-duo-"));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "duo", "", true, false, "reactor", loadWasm("session_duo")),
  );
  const wv = storeFront({ dir, manifestPath });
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
  const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
  const name = (h) => "abc"[h - 1];
  const handle = (req) => {
    const kind = Object.keys(req)[0];
    const p = req[kind];
    if (kind === "StatPath") return { Stat: { ...stat, file_type: "Directory" } };
    if (kind === "Open") return { Opened: { handle: 1 + "abc".indexOf(p.path.slice(-5, -4)), stat } };
    if (kind === "StatHandle") return { Stat: stat };
    let entry = null;
    if (kind === "Write") entry = `write ${name(p.handle)}`;
    if (kind === "Sync") entry = `sync ${name(p.handle)}`;
    if (kind === "Close") entry = `close ${name(p.handle)} keeps=${p.commit}`;
    if (entry !== null) {
      log.push(entry);
      onCall(entry);
    }
    if (kind === "Write") return { Written: p.data.length };
    return "Unit";
  };
  return new Mount({ handle: asynchronous ? async (req) => handle(req) : handle }, "/work", { writable: true });
}

// A front door whose catalog holds the session program `trio`.
function trioFront(dir) {
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "trio", "", true, false, "reactor", loadWasm("session_trio")),
  );
  return storeFront({ dir, manifestPath });
}

// The program leaves `a`, `b`, and `c` open, and its turn returns, or its run exits. The
// caller's signal aborts from inside the mount's call for `a`, the first file handed over: its
// sync in a turn, its committing close at a run's exit. What the mount answered stays answered.
// No file call reaches the mount after it but a close with no commit for each file still open.
// The call is stopped `cancelled`, and a session ends with it, its shutdown skipped.
testCase("a_signal_aborted_in_the_hand_over_closes_each_open_file_and_ends_cancelled", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-trio-"));
  const wv = trioFront(dir);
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

// A call whose reply carries no value, such as a close or a sync, is answered by a provider by
// handle that returns nothing, as most JavaScript does: `undefined` and `null` are the answer
// "Unit", blocking or async, with no fault. A close the caller was inside when it left may have
// taken effect, and a close with no commit may then come for a handle the provider released:
// one that answers it with nothing records no fault either. A call whose reply carries a value
// is still the mount's fault when it is answered with `undefined`.
testCase("a_handle_provider_that_returns_nothing_has_answered_a_call_with_no_value", async () => {
  const { prepareMounts } = createRequire(import.meta.url)(path.resolve(__dirname, "../lib/mounts.cjs"));
  const held = new Set([1]);
  for (const nothing of [undefined, null]) {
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
      ]) {
        if (blocking) assert.equal(adapter.dispatchSync(req), "Unit", JSON.stringify(req));
        assert.equal(await adapter.dispatchAsync(req), "Unit", JSON.stringify(req));
      }
      if (nothing === undefined) {
        const stat = { StatHandle: { handle: 1 } };
        const nothing = /handle: returned nothing for StatHandle, which is answered with \{ Stat: stat \}/;
        if (blocking) assert.throws(() => adapter.dispatchSync(stat), nothing);
        await assert.rejects(adapter.dispatchAsync(stat), nothing);
      }
    }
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
  const url = (p) => JSON.stringify(pathToFileURL(p).href);
  const script = `
    import fs from "node:fs";
    import { Errno, Mount, Wasiverse } from ${url(path.resolve(__dirname, "../index.mjs"))};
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
    const proc = spawnSync(process.execPath, ["--input-type=module", "-e", script], {
      cwd: REPO_ROOT,
      timeout: 120000,
      encoding: "utf8",
    });
    assert.equal(proc.status, 0, `child failed: stdout=${proc.stdout} stderr=${proc.stderr}`);
    const seen = JSON.parse(proc.stdout.trim().split("\n").pop());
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-trio-"));
  const wv = trioFront(dir);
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

// A front door whose catalog holds the session program `pair`.
function pairFront(dir) {
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(
    manifestPath,
    CATALOG_HEAD + catalogEntry(dir, "pair", "", true, false, "reactor", loadWasm("session_pair")),
  );
  return storeFront({ dir, manifestPath });
}

// An async provider by handle for the pair program, mounted at `/<tag>`. Each file is the handle
// of its name's letter. It logs each call that names a file, as `<tag> <call> <name>`, counts the
// calls it has in flight in `counts`, and answers each as `answer(entry, reply)` says: by
// default with `reply` at once.
function pairHandles(tag, log, counts, answer = (_entry, reply) => reply) {
  const stat = { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 1, atim_ns: 0, mtim_ns: 0, ctim_ns: 0 };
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-pair-"));
  const wv = pairFront(dir);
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
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-pair-"));
  const wv = pairFront(dir);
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

async function main() {
  compileFixtures();
  let passed = 0;
  const failed = [];
  try {
    for (const tc of tests) {
      try {
        await tc.fn();
        passed += 1;
        console.log(`PASS ${tc.name}`);
      } catch (err) {
        failed.push(tc.name);
        console.log(`FAIL ${tc.name}: ${err && err.stack ? err.stack : err}`);
      }
    }
    console.log(
      `${failed.length === 0 ? "ALL" : "SOME"} ${passed}/${tests.length} Node/Bun tests passed on ${process.versions.bun ? "bun" : "node"} ${process.versions.bun || process.versions.node}`
    );
  } finally {
    fs.rmSync(tmpWasmDir, { recursive: true, force: true });
  }
  if (failed.length > 0) {
    throw new Error(`failed: ${failed.join(", ")}`);
  }
}

await main();

