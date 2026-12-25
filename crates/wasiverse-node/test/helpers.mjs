// What the package's tests share: compiled fixtures, stores, providers, and a runner that Node
// and Bun both take.
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import vm from "node:vm";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

import { Wasiverse, Mount, ToolError, ToolDenied, tool, Errno } from "../index.mjs";

export const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(__dirname, "../../..");
export const CONFORMANCE_FIXTURES_DIR = path.join(REPO_ROOT, "conformance", "fixtures");
export const NODE_FIXTURES_DIR = path.join(__dirname, "fixtures");
export const DTS_PATH = path.resolve(__dirname, "../index.d.ts");
export const CJS_PATH = path.resolve(__dirname, "../index.cjs");

// The key a check gives a catalog file under, in place of the built-in catalog.
export const TEST_CATALOG = Symbol.for("wasiverse.testCatalog");

export const tmpWasmDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-test-"));

export function compileFixtures() {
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

export function loadWasm(name) {
  return fs.readFileSync(path.join(tmpWasmDir, `${name}.wasm`));
}

// A front door over a store of its own, so a check never reads the user's store.
export function freshFront(options = {}) {
  const storeDir = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-front-"));
  return new Wasiverse({ store: storeDir, disableCache: true, ...options });
}

// The handlers a writable mount served by path needs beside `write`, each answering EPERM, for a
// test whose program only reads and writes files.
export const refusingChanges = {
  mkdir: () => Errno.EPERM,
  remove: () => Errno.EPERM,
  rmdir: () => Errno.EPERM,
  rename: () => Errno.EPERM,
};

const tests = [];

export function testCase(name, fn) {
  tests.push({ name, fn });
}

// A module's address as script source. An address, not a path: on Windows a path's drive letter
// reads as a scheme.
export const moduleUrl = (file) => JSON.stringify(pathToFileURL(file).href);
export const INDEX_URL = moduleUrl(path.resolve(__dirname, "../index.mjs"));

// Run `script`, a module, in a process of its own, so that an abort is seen as that process's
// signal and a change to a prototype stays there. Returns the JSON it printed last, if any.
export function runChild(script, timeout, { flags = [], label = "", maxBuffer = 1 << 20 } = {}) {
  const proc = spawnSync(process.execPath, [...flags, "--input-type=module", "-e", script], {
    cwd: REPO_ROOT,
    timeout,
    encoding: "utf8",
    maxBuffer,
  });
  assert.equal(proc.signal, null, `${label} ended by ${proc.signal}: ${proc.stderr.slice(-2000)}`);
  assert.equal(proc.status, 0, `${label} failed: stdout=${proc.stdout} stderr=${proc.stderr.slice(-2000)}`);
  const last = proc.stdout.trim().split("\n").pop();
  return last ? JSON.parse(last) : undefined;
}

// The source that opens a front door over a check's store in such a script.
export function frontSource({ dir, manifestPath }) {
  return `new Wasiverse({ store: ${JSON.stringify(dir)}, disableCache: true, [Symbol.for("wasiverse.testCatalog")]: ${JSON.stringify(manifestPath)} })`;
}

// A store of its own with the catalog `entries(dir)` writes.
export function catalogStore(label, entries) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), `wasiverse-node-${label}-`));
  const manifestPath = path.join(dir, "catalog.toml");
  fs.writeFileSync(manifestPath, CATALOG_HEAD + entries(dir).join(""));
  return { dir, manifestPath };
}

// A store of these session programs, each running the fixture or the module given for it, and
// a front door over it.
export function sessionPrograms(programs) {
  const store = catalogStore("programs", (dir) =>
    Object.entries(programs).map(([name, wasm]) =>
      catalogEntry(dir, name, "", true, false, "reactor", typeof wasm === "string" ? loadWasm(wasm) : wasm)
    )
  );
  return { ...store, wv: storeFront(store) };
}

// The stat a mount served by handle answers with, a file's unless `fields` say otherwise.
export function handleStat(fields = {}) {
  return { dev: 1, ino: 2, file_type: "RegularFile", nlink: 1, size: 0, atim_ns: 0, mtim_ns: 0, ctim_ns: 0, ...fields };
}

// A handle method over one folder, whose every path opens as a file under handle 7. `told` hears
// each request first, and what it returns, if anything, is the answer.
export function fileHandles(told = () => {}) {
  return (req) => {
    const kind = Object.keys(req)[0];
    const p = req[kind];
    const own = told(kind, p, req);
    if (own !== undefined) return own;
    if (kind === "StatPath") return { Stat: handleStat({ file_type: "Directory" }) };
    if (kind === "Open") return { Opened: { handle: 7, stat: handleStat() } };
    if (kind === "StatHandle") return { Stat: handleStat() };
    if (kind === "Write") return { Written: p.data.length };
    return "Unit";
  };
}

export function missing() {
  throw Object.assign(new Error("missing"), { code: "ENOENT" });
}

// A writable path provider over an empty folder, whose changes all succeed and keep nothing.
export function emptyFolder(handlers = {}) {
  return {
    stat: (p) => (p === "/" ? { kind: "dir" } : missing()),
    list: () => [],
    read: () => Buffer.alloc(0),
    write: () => {},
    mkdir: () => {},
    remove: () => {},
    rmdir: () => {},
    rename: () => {},
    ...handlers,
  };
}

// The same provider with every function returning a promise.
export function awaited(provider) {
  const later = ([name, fn]) => [name, typeof fn === "function" ? async (...args) => fn(...args) : fn];
  return Object.fromEntries(Object.entries(provider).map(later));
}

// A writable path provider over a Map, which keeps each Buffer `write` gives it, as it is.
export function keepingProvider(files = new Map(), onWrite = () => {}) {
  return {
    files,
    stat: (p) => {
      if (p === "/") return { kind: "dir" };
      if (!files.has(p)) missing();
      return { kind: "file", size: files.get(p).length };
    },
    list: () => [...files.keys()].map((p) => ({ name: p.slice(1), kind: "file" })),
    read: (p) => {
      if (!files.has(p)) missing();
      return files.get(p);
    },
    write: (p, data) => {
      onWrite(p, data);
      files.set(p, data);
    },
    ...refusingChanges,
  };
}

// The tool fixture sends each line of its stdin as one frame and writes each answer on a line.
export const ECHO = {
  type: "object",
  properties: { text: { type: "string", maxLength: 20 } },
  required: ["text"],
  additionalProperties: false,
};

export const ADD = {
  type: "object",
  properties: { a: { type: "integer" }, b: { type: "number", minimum: 0 } },
  required: ["a", "b"],
  additionalProperties: false,
};

export const BLOB = {
  type: "object",
  properties: { data: { type: "string", contentEncoding: "base64" } },
  required: ["data"],
};

export const EMPTY = { type: "object", properties: {} };

export function frames(...lines) {
  return lines.map((l) => JSON.stringify(l)).join("\n") + "\n";
}

export function answers(done) {
  return done.stdout
    .toString("utf8")
    .split("\n")
    .filter((l) => l.length > 0)
    .map((l) => JSON.parse(l));
}

export function toolSet({ asyncAdd = false } = {}) {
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

export function catalogEntry(dir, name, aliases, sessions, snapshots, role, bytes, door = false) {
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

export const CATALOG_HEAD =
  'schema_version = 1\nrelease_tag = "v0.1.0"\nwasmtime_version = "51.0"\n' +
  'base_url = "https://example.invalid"\n';

// A store of four programs, all the shared session program but `plain`: `toy` (alias `toy-alias`)
// and `twin` have sessions and snapshots, `quiet` has sessions alone, `plain` has neither.
export function sessionStore() {
  return catalogStore("store", (dir) => {
    const reactor = loadWasm("session_program");
    return [
      catalogEntry(dir, "toy", '"toy-alias"', true, true, "reactor", reactor),
      catalogEntry(dir, "twin", "", true, true, "reactor", reactor),
      catalogEntry(dir, "quiet", "", true, false, "reactor", reactor),
      catalogEntry(dir, "plain", "", false, false, "plain", loadWasm("exit_code")),
    ];
  });
}

export function storeFront({ dir, manifestPath }) {
  return new Wasiverse({ store: dir, disableCache: true, [TEST_CATALOG]: manifestPath });
}

export function throwsWith(fn, code, message) {
  assert.throws(fn, (err) => {
    assert.equal(err.code, code);
    assert.equal(err.message, message);
    return true;
  });
}

// The package loaded a second time, as a provider package with its own copy of the library, or
// a bundle that inlines it, loads it beside the host's. Each of the package's JavaScript files
// is loaded again; the addon is the one the process already holds.
export function libraryCopy(fresh) {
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

// Counts the bytes of every Buffer made from now until `stop`, by each Buffer's length.
export function countingBuffers() {
  const { alloc, allocUnsafe, allocUnsafeSlow, from } = Buffer;
  const real = { alloc, allocUnsafe, allocUnsafeSlow, from };
  const counter = { made: 0, stop: () => Object.assign(Buffer, real) };
  for (const [name, make] of Object.entries(real)) {
    Buffer[name] = (...args) => {
      const out = make.apply(Buffer, args);
      counter.made += out.length;
      return out;
    };
  }
  return counter;
}

// A mount served by path, driven by the requests the engine sends, with no program and no addon,
// so a test sees what a provider holds after each one.
export function drivenMount(provider, limit = 64 << 20) {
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
      call({ Write: { mount_id: 1, handle: h, target: at === undefined ? "Append" : { At: at }, data: Buffer.from(data) } }),
    read: (h, offset = 0, n = 1 << 20) =>
      Buffer.from(call({ ReadAt: { mount_id: 1, handle: h, offset, max_bytes: n } }).Bytes),
    size: (h, size) => call({ SetSize: { mount_id: 1, handle: h, size } }),
    sync: (h) => call({ Sync: { mount_id: 1, handle: h, data_only: false } }),
    close: (h, commit = true) => call({ Close: { mount_id: 1, handle: h, commit } }),
  };
}

// `promise`, or a failure named `what` once the backstop passes first; the backstop fails the
// test, and no result depends on it.
export async function settles(promise, what) {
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

// Views of "hi" at 1 into a buffer that can grow: one tracking the buffer's length, which ends
// 2 bytes on, and two fixed at 2 bytes in a buffer that holds more, one of them from another
// realm. Each is to be read as those 2 bytes alone.
export function viewsOfHiInALargerBuffer() {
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

export async function main() {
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
