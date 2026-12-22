// Downloads, the store, and the cache of compiled programs.
import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { Wasiverse, ERROR_CODES, packages, stats } from "../index.mjs";
import {
  TEST_CATALOG, loadWasm, testCase, CATALOG_HEAD, sessionStore, throwsWith, main,
} from "./helpers.mjs";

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

await main();
