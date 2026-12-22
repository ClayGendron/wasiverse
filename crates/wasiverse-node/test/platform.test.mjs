// The native package each platform resolves to, and the one message a machine gets when its
// package cannot be loaded. Runs under `node --test` and `bun run`.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const platform = require("../lib/platform.cjs");
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PKG_DIR = path.resolve(__dirname, "..");

const SUPPORTED =
  "Supported: Linux x86-64 (glibc), Linux aarch64 (glibc), " +
  "macOS x86-64, macOS aarch64, Windows x86-64, Windows aarch64. " +
  "See https://claygendron.github.io/wasiverse/install/";

const ROWS = [
  [{ platform: "linux", arch: "x64", libc: "glibc" }, "linux-x86_64", "Linux x86-64 (glibc)"],
  [{ platform: "linux", arch: "arm64", libc: "glibc" }, "linux-aarch64", "Linux aarch64 (glibc)"],
  [{ platform: "darwin", arch: "x64", libc: "libSystem" }, "macos-x86_64", "macOS x86-64"],
  [{ platform: "darwin", arch: "arm64", libc: "libSystem" }, "macos-aarch64", "macOS aarch64"],
  [{ platform: "win32", arch: "x64", libc: "MSVC runtime" }, "windows-x86_64", "Windows x86-64"],
  [{ platform: "win32", arch: "arm64", libc: "MSVC runtime" }, "windows-aarch64", "Windows aarch64"],
];

const OUT_OF_CONTRACT = [
  [{ platform: "linux", arch: "x64", libc: "unknown libc" }, "Linux x86-64 (unknown libc)"],
  [{ platform: "linux", arch: "ia32", libc: "glibc" }, "Linux ia32 (glibc)"],
  // musl Linux has no package in this release. It is told what is supported, as the others are.
  [{ platform: "linux", arch: "x64", libc: "musl" }, "Linux x86-64 (musl)"],
  [{ platform: "linux", arch: "arm64", libc: "musl" }, "Linux aarch64 (musl)"],
  [{ platform: "linux", arch: "riscv64", libc: "musl" }, "Linux riscv64 (musl)"],
  [{ platform: "win32", arch: "ia32", libc: "MSVC runtime" }, "Windows ia32 (MSVC runtime)"],
  // Android has no package in this release. It is told what is supported, as the others are.
  [{ platform: "android", arch: "x64", libc: "Bionic" }, "Android x86-64 (Bionic)"],
  [{ platform: "android", arch: "arm64", libc: "Bionic" }, "Android aarch64 (Bionic)"],
  [{ platform: "android", arch: "arm", libc: "Bionic" }, "Android arm (Bionic)"],
  [{ platform: "freebsd", arch: "x64", libc: "unknown libc" }, "freebsd x86-64 (unknown libc)"],
  [{ platform: "sunos", arch: "x64", libc: "unknown libc" }, "sunos x86-64 (unknown libc)"],
  [{ platform: "aix", arch: "ppc64", libc: "unknown libc" }, "aix ppc64 (unknown libc)"],
];

const tests = [];
function testCase(name, fn) {
  tests.push({ name, fn });
}

testCase("every_published_row_names_its_package_when_it_is_missing", () => {
  assert.equal(platform.PLATFORMS.length, ROWS.length);
  for (const [p, key, label] of ROWS) {
    const problem = platform.nativePackageProblem(p);
    const pkg = `@wasiverse/native-${key}`;
    assert.equal(problem.code, "ERR_WASIVERSE_NATIVE_PACKAGE_MISSING");
    assert.equal(
      problem.message,
      `wasiverse needs ${pkg} on ${label}, and it is not installed. ` +
        `Install it with 'npm install ${pkg}', or reinstall wasiverse with optional dependencies. ` +
        "See https://claygendron.github.io/wasiverse/install/"
    );
    const missing = () => {
      throw Object.assign(new Error("not found"), { code: "MODULE_NOT_FOUND" });
    };
    assert.throws(
      () => platform.nativePackageDir(p, missing),
      (err) => err.code === problem.code && err.message === problem.message
    );
    const found = platform.nativePackageDir(p, (spec) => `/x/node_modules/${spec}`);
    assert.equal(found, `/x/node_modules/${pkg}`);
  }
});

testCase("every_out_of_contract_platform_is_told_what_is_supported", () => {
  for (const [p, label] of OUT_OF_CONTRACT) {
    const problem = platform.nativePackageProblem(p);
    assert.equal(problem.code, "ERR_WASIVERSE_UNSUPPORTED_PLATFORM");
    assert.equal(problem.message, `wasiverse has no native package for ${label}. ${SUPPORTED}`);
    assert.throws(
      () => platform.nativePackageDir(p, () => assert.fail("no package is looked up")),
      (err) => err.code === problem.code && err.message === problem.message
    );
  }
});

testCase("both_loader_codes_are_exported_and_typed", () => {
  const { ERROR_CODES } = require("../index.cjs");
  assert.equal(ERROR_CODES.UNSUPPORTED_PLATFORM, "ERR_WASIVERSE_UNSUPPORTED_PLATFORM");
  assert.equal(ERROR_CODES.NATIVE_PACKAGE_MISSING, "ERR_WASIVERSE_NATIVE_PACKAGE_MISSING");
  assert.equal(platform.UNSUPPORTED, ERROR_CODES.UNSUPPORTED_PLATFORM);
  assert.equal(platform.MISSING, ERROR_CODES.NATIVE_PACKAGE_MISSING);
  const dts = fs.readFileSync(path.join(PKG_DIR, "index.d.ts"), "utf8");
  for (const [key, code] of Object.entries(ERROR_CODES)) {
    assert.ok(dts.includes(`${key}: "${code}";`), `index.d.ts misses ${key}`);
    assert.ok(dts.includes(`| "${code}"`), `index.d.ts's code union misses ${code}`);
  }
});

testCase("the_c_library_is_read_from_the_report_then_from_musls_loader", () => {
  const probe = (glibc, files) => ({
    glibcVersion: () => glibc,
    exists: (file) => files.includes(file),
  });
  assert.equal(platform.detectLibc("linux", "x64", probe("2.39", [])), "glibc");
  assert.equal(
    platform.detectLibc("linux", "x64", probe(null, ["/lib/ld-musl-x86_64.so.1"])),
    "musl"
  );
  assert.equal(
    platform.detectLibc("linux", "arm64", probe(null, ["/lib/ld-musl-aarch64.so.1"])),
    "musl"
  );
  assert.equal(
    platform.detectLibc("linux", "arm64", probe(null, ["/lib/ld-musl-x86_64.so.1"])),
    "unknown libc"
  );
  assert.equal(platform.detectLibc("darwin", "arm64", probe(null, [])), "libSystem");
  assert.equal(platform.detectLibc("android", "arm64", probe(null, [])), "Bionic");
  // This machine is one of the rows the tests run on.
  assert.notEqual(platform.rowFor(platform.currentPlatform()), null);
});

testCase("every_platform_package_states_its_os_cpu_and_contents", () => {
  const root = JSON.parse(fs.readFileSync(path.join(PKG_DIR, "package.json"), "utf8"));
  assert.deepEqual(root.bin, { wasiverse: "bin/wasiverse.cjs" });
  assert.equal(root.scripts, undefined, "the root package runs no install script");
  const names = Object.keys(root.optionalDependencies).sort();
  assert.deepEqual(names, ROWS.map(([, key]) => `@wasiverse/native-${key}`).sort());
  for (const [p, key] of ROWS) {
    const dir = path.join(PKG_DIR, "npm", key);
    const pkg = JSON.parse(fs.readFileSync(path.join(dir, "package.json"), "utf8"));
    assert.equal(pkg.name, `@wasiverse/native-${key}`);
    assert.equal(pkg.version, root.version);
    assert.equal(pkg.repository?.type, "git");
    assert.equal(pkg.repository?.url, "https://github.com/ClayGendron/wasiverse.git");
    assert.equal(pkg.main, "wasiverse.node");
    assert.equal(root.optionalDependencies[pkg.name], root.version);
    assert.deepEqual(pkg.os, [p.platform]);
    assert.deepEqual(pkg.cpu, [p.arch]);
    assert.deepEqual(pkg.libc, p.platform === "linux" ? [p.libc] : undefined);
    assert.equal(pkg.preferUnplugged, true);
    assert.equal(pkg.scripts, undefined);
    const exe = p.platform === "win32" ? "bin/wasiverse.exe" : "bin/wasiverse";
    assert.deepEqual(pkg.files, ["wasiverse.node", exe, "README.md", "LICENSE", "THIRD-PARTY-NOTICES.md"]);
  }
});

testCase("the_shim_without_its_platform_package_says_which_to_install", () => {
  const runtime = process.execPath;
  // Bun fetches a package it cannot find from the registry by itself, and this case is about
  // the package being absent: once the name is on the registry, Bun would find it there.
  const flags = process.versions.bun ? ["--no-install"] : [];
  const shim = path.join(PKG_DIR, "bin", "wasiverse.cjs");
  const done = spawnSync(runtime, [...flags, shim, "--version"], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
  const problem = platform.nativePackageProblem(platform.currentPlatform());
  assert.equal(done.status, 1);
  assert.equal(done.stdout, "");
  assert.equal(done.stderr, `${problem.message}\n`);
});

function alive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

async function until(what, holds) {
  for (let i = 0; i < 2000; i += 1) {
    if (holds()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  assert.fail(`waited 10 seconds for ${what}`);
}

// A supervisor stops the process it started, which is the shim. The command must not run on.
testCase("a_signal_that_stops_the_shim_stops_the_command", async () => {
  if (process.platform === "win32") return; // Windows has no such signals.
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-shim-"));
  const shim = path.join(root, "node_modules", "wasiverse");
  for (const folder of ["bin", "lib"]) {
    fs.cpSync(path.join(PKG_DIR, folder), path.join(shim, folder), { recursive: true });
  }
  const [name] = platform.nativePackageProblem(platform.currentPlatform()).message.match(/@wasiverse\/[\w-]+/);
  const native = path.join(root, "node_modules", name);
  fs.mkdirSync(path.join(native, "bin"), { recursive: true });
  fs.writeFileSync(path.join(native, "package.json"), JSON.stringify({ name, version: "0.0.0" }));
  const stand_in = '#!/bin/sh\necho $$ > "$1.new" && mv "$1.new" "$1"\nexec sleep 60\n';
  fs.writeFileSync(path.join(native, "bin", "wasiverse"), stand_in, { mode: 0o755 });
  for (const signal of ["SIGTERM", "SIGHUP"]) {
    const noted = path.join(root, signal);
    const started = spawn(process.execPath, [path.join(shim, "bin", "wasiverse.cjs"), noted], {
      stdio: "ignore",
    });
    const ended = once(started, "exit");
    await until("the command to start", () => fs.existsSync(noted));
    const command = Number(fs.readFileSync(noted, "utf8"));
    try {
      started.kill(signal);
      assert.deepEqual(await ended, [null, signal]);
      await until(`${signal} to end the command`, () => !alive(command));
    } finally {
      if (alive(command)) process.kill(command, "SIGKILL");
    }
  }
  fs.rmSync(root, { recursive: true });
});

async function main() {
  let passed = 0;
  for (const tc of tests) {
    await tc.fn();
    passed += 1;
    console.log(`PASS ${tc.name}`);
  }
  const runtime = process.versions.bun ? `bun ${process.versions.bun}` : `node ${process.versions.node}`;
  console.log(`ALL ${passed}/${tests.length} platform tests passed on ${runtime}`);
}

await main();
