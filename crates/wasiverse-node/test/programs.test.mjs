// Catalog programs from Node and Bun: download, run and runAsync by name, catalog and manual.
// Each check runs the package in a child process of the same runtime, with its own store and a
// loopback server that serves the guests this tree built and counts every request, so nothing
// reaches another host. Runs under `node --test` and `bun run`.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PKG_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(PKG_DIR, "../..");
const GUESTS_DIR = path.join(REPO_ROOT, "build", "guests");
const MANIFEST = path.join(REPO_ROOT, "crates", "wasiverse-catalog", "artifacts.toml");
const TEST_CACHE = path.join(REPO_ROOT, "build", "wasiverse-test-cache");
const JQ_FILES = ["jq.wasm.zst", "jq-notices.zip"];
const ARTIFACTS_DIR = path.join(REPO_ROOT, "build", "artifacts");
// Where the Python set is staged, as in CI's conformance job, a check that needs it fails
// instead of skipping when it is absent.
const REQUIRE_PYTHON_SET = process.env.WASIVERSE_REQUIRE_TREE_PYTHON_SET === "1";
// Where the store keeps each file of the Python set this tree staged under build/artifacts.
const PYTHON_SET = {
  "python/python-snapshot.wasm": "python-snapshot.wasm",
  "python/python.wasm": "python.wasm",
  "python/python-stdlib.zip": "python-stdlib.zip",
  "python/MANIFEST": "MANIFEST",
  "python/SHA256SUMS": "SHA256SUMS",
};
const FIELDS = [
  "name",
  "aliases",
  "version",
  "license",
  "description",
  "downloaded",
  "sessions",
  "snapshots",
  "tools",
  "packages",
];

fs.mkdirSync(TEST_CACHE, { recursive: true, mode: 0o700 });

// The release each program's files come from, and the path the catalog looks for each file at.
const releaseTags = {};
const releasePaths = new Set();
{
  const [head, ...programs] = fs.readFileSync(MANIFEST, "utf8").split(/^\[\[programs\]\]$/m);
  const tagIn = (text) => /^release_tag = "([^"]+)"$/m.exec(text)?.[1];
  for (const program of programs) {
    const tag = tagIn(program) ?? tagIn(head);
    releaseTags[/^name = "([^"]+)"$/m.exec(program)[1]] = tag;
    for (const [, asset] of program.matchAll(/^asset_name = "([^"]+)"$/gm)) {
      releasePaths.add(`/${tag}/${asset}`);
    }
  }
}

// Each program's own keys as the manifest writes them, read line by line: the values the
// catalog's fields come from are JSON as well as TOML (strings, numbers, booleans, arrays).
// A program's tier orders the list; only Python lists its packages.
function manifestPrograms() {
  const keys = {
    name: "name",
    aliases: "aliases",
    tier: "tier",
    version: "version",
    license: "license",
    description: "description",
    tools: "tools",
    sessions: "sessions",
    snapshots: "snapshots",
  };
  const programs = [];
  let current = null;
  for (const line of fs.readFileSync(MANIFEST, "utf8").split("\n")) {
    if (line.startsWith("[")) {
      current = null;
      if (line.trim() === "[[programs]]") {
        current = {
          aliases: [],
          tools: false,
          sessions: false,
          snapshots: false,
          downloaded: false,
        };
        programs.push(current);
      }
      continue;
    }
    const m = /^([a-z_]+) = (.*)$/.exec(line);
    if (current && m && keys[m[1]]) current[keys[m[1]]] = JSON.parse(m[2]);
  }
  return programs;
}
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-programs-test-"));

function serveGuests() {
  const server = { hits: 0, paths: [] };
  server.http = http.createServer((req, res) => {
    server.hits += 1;
    server.paths.push(req.url);
    const file = path.join(GUESTS_DIR, path.posix.basename(req.url));
    if (!releasePaths.has(req.url) || !fs.existsSync(file)) {
      res.writeHead(404, { "Content-Length": 0 });
      res.end();
      return;
    }
    const body = fs.readFileSync(file);
    res.writeHead(200, { "Content-Length": body.length });
    res.end(body);
  });
  return new Promise((resolve) => {
    server.http.listen(0, "127.0.0.1", () => {
      server.url = `http://127.0.0.1:${server.http.address().port}`;
      resolve(server);
    });
  });
}

let scriptCount = 0;

// Run `body` as a module in a child of this runtime, with `api` bound to the package, in an
// environment that names only `store` and `baseUrl`; resolve with what it printed as JSON.
function child(body, { store, baseUrl }) {
  scriptCount += 1;
  const file = path.join(scratch, `child-${scriptCount}.mjs`);
  // An address, not a path: on Windows a path's drive letter reads as a scheme.
  const entry = JSON.stringify(pathToFileURL(path.join(PKG_DIR, "index.mjs")).href);
  fs.writeFileSync(
    file,
    `import * as api from ${entry};\n` +
      `const out = await (async () => {\n${body}\n})();\n` +
      `process.stdout.write(JSON.stringify(out));\n`
  );
  const env = { ...process.env, WASIVERSE_STORE: store, WASIVERSE_BASE_URL: baseUrl };
  env.WASIVERSE_CACHE = TEST_CACHE;
  delete env.WASIVERSE_NO_DOWNLOAD;
  return new Promise((resolve, reject) => {
    const proc = spawn(process.execPath, [file], { env, stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    proc.stdout.on("data", (d) => (stdout += d));
    proc.stderr.on("data", (d) => (stderr += d));
    proc.on("close", (code) => {
      if (code !== 0) reject(new Error(`child exited ${code}: ${stderr}`));
      else resolve(JSON.parse(stdout));
    });
  });
}

function freshStore() {
  return fs.mkdtempSync(path.join(scratch, "store-"));
}

const tests = [];
function testCase(name, fn) {
  tests.push({ name, fn });
}

const FUNCTIONS = [
  "download",
  "run",
  "runAsync",
  "runWasm",
  "runWasmAsync",
  "openSession",
  "makeSnapshot",
  "packages",
  "catalog",
  "manual",
  "stats",
];

testCase("the_module_functions_are_exported_from_cjs_and_esm", async (server) => {
  const out = await child(
    `const { createRequire } = await import("node:module");
     const cjs = createRequire(import.meta.url)(${JSON.stringify(path.join(PKG_DIR, "index.cjs"))});
     return ${JSON.stringify(FUNCTIONS)}.map(
       (k) => [k, typeof api[k], typeof cjs[k], typeof api.default[k], typeof api.Wasiverse.prototype[k]]);`,
    { store: freshStore(), baseUrl: server.url }
  );
  for (const [name, esm, cjs, dflt, method] of out) {
    assert.deepEqual([esm, cjs, dflt, method], ["function", "function", "function", "function"], name);
  }
});

testCase("catalog_has_ten_fields_and_manual_answers_to_an_alias", async (server) => {
  const out = await child(
    `const list = api.catalog();
     return { list, jq: api.manual("jq"), jaq: api.manual("jaq"), none: api.manual("nosuch") };`,
    { store: freshStore(), baseUrl: server.url }
  );
  assert.ok(out.list.length >= 9);
  for (const p of out.list) assert.deepEqual(Object.keys(p).sort(), [...FIELDS].sort(), p.name);
  const manifest = manifestPrograms();
  const sorted = [...manifest].sort(
    (a, b) => a.tier - b.tier || (a.name < b.name ? -1 : a.name > b.name ? 1 : 0)
  );
  assert.deepEqual(
    out.list.map((p) => p.name),
    sorted.map((p) => p.name)
  );
  for (const [i, p] of out.list.entries()) {
    const { tier, ...want } = sorted[i];
    assert.deepEqual(p, { ...want, packages: p.name === "python" }, p.name);
  }
  const jq = out.list.find((p) => p.name === "jq");
  assert.deepEqual(jq.aliases, ["jaq"]);
  assert.equal(jq.downloaded, false);
  assert.ok(out.jq.startsWith("NAME\n"));
  assert.equal(out.jaq, out.jq);
  assert.equal(out.none, null);
  assert.equal(server.hits, 0);
});

testCase("an_unknown_name_throws_naming_the_catalog", async (server) => {
  const out = await child(
    `const caught = [];
     for (const call of [() => api.run("nosuch", []), () => api.runAsync("nosuch", [])]) {
       try { await call(); caught.push(null); } catch (e) { caught.push([e.code, e.message]); }
     }
     try { await api.download([]); caught.push(null); } catch (e) { caught.push([e.code, e.message]); }
     return caught;`,
    { store: freshStore(), baseUrl: server.url }
  );
  for (const [code, message] of out.slice(0, 2)) {
    assert.equal(code, "ERR_WASIVERSE_UNKNOWN_PROGRAM");
    assert.match(message, /nosuch/);
    assert.match(message, /\bjq\b/);
    assert.match(message, /\bpython\b/);
  }
  assert.equal(out[2][0], "ERR_WASIVERSE_UNKNOWN_PROGRAM");
  assert.match(out[2][1], /\bjq\b/);
  assert.equal(server.hits, 0);
});

testCase("a_program_not_downloaded_throws_not_installed_and_makes_no_request", async (server) => {
  const store = freshStore();
  const out = await child(
    `const caught = [];
     for (const call of [() => api.run("jq", ["-n", "1"]), () => api.runAsync("jaq", ["-n", "1"])]) {
       try { await call(); caught.push(null); } catch (e) { caught.push([e.code, e.message]); }
     }
     return caught;`,
    { store, baseUrl: server.url }
  );
  for (const [code, message] of out) {
    assert.equal(code, "ERR_WASIVERSE_NOT_DOWNLOADED");
    assert.match(message, /wasiverse download jq/);
  }
  assert.equal(server.hits, 0);
  assert.deepEqual(fs.readdirSync(store), []);
});

testCase("a_download_that_cannot_reach_its_file_throws_download_failed", async () => {
  const empty = fs.mkdtempSync(path.join(scratch, "empty-"));
  const closed = http.createServer();
  await new Promise((resolve) => closed.listen(0, "127.0.0.1", resolve));
  const port = closed.address().port;
  await new Promise((resolve) => closed.close(resolve));
  const store = freshStore();
  const out = await child(
    `const caught = [];
     for (const call of [() => api.download(["jq"], { fromDir: ${JSON.stringify(empty)} }),
                         () => api.download(["jq"])]) {
       try { await call(); caught.push(null); } catch (e) { caught.push([e.code, e.message]); }
     }
     return [caught, api.ERROR_CODES.DOWNLOAD_FAILED];`,
    { store, baseUrl: `http://127.0.0.1:${port}/base?token=hidden` }
  );
  const [caught, named] = out;
  assert.equal(named, "ERR_WASIVERSE_DOWNLOAD_FAILED");
  assert.equal(caught.length, 2);
  for (const [code, message] of caught) {
    assert.equal(code, "ERR_WASIVERSE_DOWNLOAD_FAILED");
    assert.match(message, /^downloading jq failed: /);
    assert.match(message, /'jq\.wasm/);
    assert.doesNotMatch(message, /hidden/);
  }
});

testCase("download_then_run_and_runAsync_print_3", async (server) => {
  const missing = JQ_FILES.filter((f) => !fs.existsSync(path.join(GUESTS_DIR, f)));
  if (missing.length) {
    console.log(`SKIP the jq guest is not built: ${missing.join(", ")} absent under build/guests/`);
    return "skipped";
  }
  const store = freshStore();
  const out = await child(
    `const files = await api.download(["jq"]);
     const done = await api.runAsync("jq", ["-n", "[1,2]|add"]);
     const sync = api.run("jaq", [".a"], { stdin: '{"a":1}' });
     const jq = api.catalog().find((p) => p.name === "jq");
     return {
       files: files.map((f) => [f.program, f.role, typeof f.path, f.sha256.length, typeof f.sizeBytes]),
       done: [done.exitCode, done.stdout.toString(), done.stderr.toString()],
       sync: [sync.exitCode, sync.stdout.toString()],
       downloaded: jq.downloaded,
     };`,
    { store, baseUrl: server.url }
  );
  assert.deepEqual(out.done, [0, "3\n", ""]);
  assert.deepEqual(out.sync, [0, "1\n"]);
  assert.equal(out.downloaded, true);
  assert.deepEqual(
    out.files.map((f) => f[1]).sort(),
    ["notices", "plain"]
  );
  for (const f of out.files) assert.deepEqual([f[0], f[2], f[3], f[4]], ["jq", "string", 64, "number"]);
  assert.equal(server.hits, 2);
  // A second download finds the files in place and makes no request.
  await child(`await api.download(["jq"]); return null;`, { store, baseUrl: server.url });
  assert.equal(server.hits, 2);
});

// A fresh store holding the Python set this tree staged, or null when it is not staged here.
function pythonStore() {
  const missing = Object.values(PYTHON_SET).filter((f) => !fs.existsSync(path.join(ARTIFACTS_DIR, f)));
  if (missing.length) {
    const why = `the python set is not staged: ${missing.join(", ")} absent under build/artifacts/`;
    if (REQUIRE_PYTHON_SET) throw new Error(`${why}, and WASIVERSE_REQUIRE_TREE_PYTHON_SET is 1`);
    console.log(`SKIP ${why}`);
    return null;
  }
  const store = freshStore();
  for (const [local, staged] of Object.entries(PYTHON_SET)) {
    const target = path.join(store, releaseTags.python, local);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    // A hard link: the store's files are opened without following a symbolic link.
    fs.linkSync(path.join(ARTIFACTS_DIR, staged), target);
  }
  return store;
}

testCase("a_mount_over_pythons_library_is_refused_as_a_grant_there_is", async (server) => {
  const store = pythonStore();
  if (store === null) return "skipped";
  const host = fs.mkdtempSync(path.join(scratch, "grant-"));
  const out = await child(
    `const caught = [];
     const tries = [
       { mounts: [new api.Mount(new api.MemorySource({}), "/usr/local/lib")] },
       { mounts: [new api.Mount(new api.MemorySource({}), "/usr/local/lib/site")] },
       { grants: [{ hostPath: ${JSON.stringify(host)}, sandboxPath: "/usr/local/lib" }] },
     ];
     for (const options of tries) {
       try { api.run("python", ["-c", "pass"], options); caught.push(null); }
       catch (e) { caught.push([e.code, e.message]); }
     }
     return caught;`,
    { store, baseUrl: server.url }
  );
  const [byMount, byMountBelow, byGrant] = out;
  assert.equal(byGrant[0], "ERR_WASIVERSE_INVALID_GRANT");
  assert.match(byGrant[1], /reserved for Python's library/);
  assert.deepEqual(byMount, byGrant);
  assert.equal(byMountBelow[0], "ERR_WASIVERSE_INVALID_GRANT");
  assert.match(byMountBelow[1], /'\/usr\/local\/lib\/site' is reserved for Python's library/);
  assert.equal(server.hits, 0);
});

// A writable grant over the folder that serves an entry of the import path is refused in words
// that name the entry as Node writes the option, with the caller's own paths as they are.
testCase("a_grant_over_an_import_path_entry_is_named_as_node_writes_it", async (server) => {
  const store = pythonStore();
  if (store === null) return "skipped";
  const host = fs.mkdtempSync(path.join(scratch, "import_path[0]-"));
  fs.mkdirSync(path.join(host, "lib"));
  const [code, message] = await child(
    `try {
       api.run("python", ["-c", "pass"], {
         importPath: ["/lib"],
         grants: [
           { hostPath: ${JSON.stringify(path.join(host, "lib"))}, sandboxPath: "/lib" },
           { hostPath: ${JSON.stringify(host)}, sandboxPath: "/work", writable: true },
         ],
       });
     } catch (e) { return [e.code, e.message]; }`,
    { store, baseUrl: server.url }
  );
  assert.equal(code, "ERR_WASIVERSE_INVALID_GRANT");
  assert.equal(
    message,
    "invalid grant or mount configuration: writable grant '" + host + "' overlaps importPath[0] '/lib' (served by grants[0], whose folder holds it)"
  );
});

testCase("a_python_session_by_name_forks_from_its_checkpoint", async (server) => {
  const store = pythonStore();
  if (store === null) return "skipped";
  const saved = fs.mkdtempSync(path.join(scratch, "saved-"));
  const out = await child(
    `const base = api.openSession("python3");
     const set = base.run("import json\\nseen = [1]");
     const image = base.snapshot();
     base.run("seen.append(2)");
     const fork = api.openSession("python", { snapshot: image });
     const forked = fork.run("print(json.dumps(seen))");
     const file = ${JSON.stringify(path.join(saved, "base.wpsnap"))};
     image.save(file);
     const again = api.openSession("python", { snapshot: api.Snapshot.load(file) });
     const loaded = (await again.runAsync("print(len(seen))")).stdout.toString();
     const packages = api.packages("python").map((p) => p.name);
     for (const s of [base, fork, again]) s.close();
     return {
       set: set.exitCode,
       program: image.origin.program,
       madeFrom: image.origin.madeFrom,
       forked: forked.stdout.toString(),
       loaded,
       numpy: packages.includes("numpy"),
     };`,
    { store, baseUrl: server.url }
  );
  assert.deepEqual(out, {
    set: 0,
    program: "python",
    madeFrom: "session",
    forked: "[1]\n",
    loaded: "1\n",
    numpy: true,
  });
  assert.equal(server.hits, 0);
});

testCase("each_display_and_the_value_have_their_own_bytes", async (server) => {
  const store = pythonStore();
  if (store === null) return "skipped";
  const out = await child(
    `const code = [
       "class P:",
       "    def __init__(s, b): s.b = b",
       "    def _repr_png_(s): return s.b",
       "display(P(b'first')); display('text'); display(P(b'second'))",
       "P(b'value')",
     ].join("\\n");
     const shown = (d) => [d.data["image/png"], d.data["text/plain"]].map((v) => (Buffer.isBuffer(v) ? v.toString() : typeof v));
     const all = (done) => [...done.displays, done.value].map(shown);
     const session = api.openSession("python", { results: true });
     const turn = session.run(code);
     session.close();
     const ran = api.run("python", ["-c", code], { results: true });
     return [ran, await api.runAsync("python", ["-c", code], { results: true }), turn].map(all);`,
    { store, baseUrl: server.url }
  );
  const shown = [["first", "string"], ["undefined", "string"], ["second", "string"], ["value", "string"]];
  assert.deepEqual(out, [shown, shown, shown]);
});

async function main() {
  let passed = 0;
  let skipped = 0;
  try {
    for (const tc of tests) {
      const server = await serveGuests();
      try {
        const verdict = await tc.fn(server);
        if (verdict === "skipped") skipped += 1;
        else passed += 1;
        console.log(`${verdict === "skipped" ? "SKIP" : "PASS"} ${tc.name}`);
      } finally {
        await new Promise((resolve) => server.http.close(resolve));
      }
    }
    const runtime = process.versions.bun ? `bun ${process.versions.bun}` : `node ${process.versions.node}`;
    console.log(`ALL ${passed}/${tests.length} programs tests passed (${skipped} skipped) on ${runtime}`);
  } finally {
    fs.rmSync(scratch, { recursive: true, force: true });
  }
}

await main();
