#!/usr/bin/env node
"use strict";

// The `wasiverse` command for npm and Bun installs: it starts the native binary from this
// machine's platform package with the same arguments and streams, and ends as the binary ended,
// with its exit status or by the signal that stopped it. It reads no stream and prints nothing of
// its own, except why the binary could not be started.

const { spawn } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { nativePackageDir } = require("../lib/platform.cjs");

let command = null;
// Ctrl-C reaches the binary too, which decides what it means; this process waits for it. The other
// two reach this process alone when a supervisor sends them, so they are passed on. Without that
// the binary would run on with nobody waiting for it.
const handlers = { SIGINT: () => {} };
if (process.platform !== "win32") {
  for (const signal of ["SIGTERM", "SIGHUP"]) handlers[signal] = () => command?.kill(signal);
}

function commandFile() {
  const name = process.platform === "win32" ? "wasiverse.exe" : "wasiverse";
  return path.join(nativePackageDir(), "bin", name);
}

function start(file, args) {
  return new Promise((resolve) => {
    try {
      command = spawn(file, args, { stdio: "inherit", windowsHide: false });
    } catch (error) {
      resolve({ error });
      return;
    }
    command.once("error", (error) => resolve({ error }));
    command.once("exit", (status, signal) => resolve({ status, signal }));
  });
}

async function main() {
  let file;
  try {
    file = commandFile();
  } catch (err) {
    process.stderr.write(`${err.message}\n`);
    return 1;
  }
  for (const [signal, handler] of Object.entries(handlers)) process.on(signal, handler);
  const args = process.argv.slice(2);
  let result = await start(file, args);
  if (result.error && result.error.code === "EACCES") {
    // A package manager that dropped the executable bit: restore it once and try again.
    try {
      fs.chmodSync(file, 0o755);
      result = await start(file, args);
    } catch {
      // Keep the first error.
    }
  }
  for (const [signal, handler] of Object.entries(handlers)) process.removeListener(signal, handler);
  if (result.error) {
    process.stderr.write(`wasiverse: could not start ${file}: ${result.error.message}\n`);
    return 1;
  }
  if (result.signal) {
    process.kill(process.pid, result.signal);
    // A signal this runtime catches or ignores (SIGPIPE in Node) did not end it: exit as a shell
    // reports a death by that signal.
    return 128 + (os.constants.signals[result.signal] || 0);
  }
  return result.status === null ? 1 : result.status;
}

main().then((status) => {
  process.exitCode = status;
});
