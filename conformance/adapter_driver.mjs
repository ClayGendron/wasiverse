// Run each case of `adapters.json` through Node's path adapter, over the in-memory provider the
// Python side builds the same way, and print what the program saw and what the provider was
// asked, one row for each case, as JSON.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Mount, run, runAsync } from "../crates/wasiverse-node/index.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const cases = JSON.parse(fs.readFileSync(path.join(here, "adapters.json"), "utf8")).cases;

function fail(code, message = code) {
  return Object.assign(new Error(message), { code });
}

function parentOf(p) {
  const at = p.lastIndexOf("/");
  return at <= 0 ? "/" : p.slice(0, at);
}

// A folder tree in memory that logs each call it answers, and aborts `controller` when it is
// asked the call `cancelOn` names.
class Tree {
  constructor(c, controller) {
    this.fileBytes = new Map(Object.entries(c.files).map(([p, text]) => [p, Buffer.from(text)]));
    this.denied = new Set(c.denied || []);
    this.raises = c.raises || {};
    this.folders = new Set(["/"]);
    for (const p of this.fileBytes.keys()) {
      for (let d = parentOf(p); d !== "/"; d = parentOf(d)) this.folders.add(d);
    }
    this.log = [];
    this.cancelOn = c.cancel_on;
    this.controller = controller;
  }

  // Log the call, and throw the trouble the case sets for its path: EACCES for a denied path,
  // or the error it raises.
  asked(entry) {
    this.log.push(entry);
    if (this.cancelOn && entry[0] === this.cancelOn[0] && entry[1] === this.cancelOn[1]) {
      this.controller.abort();
    }
    const trouble = this.raises[entry[1]];
    if (trouble) throw trouble[0] === "EIO" ? fail("EIO", trouble[1]) : new TypeError(trouble[1]);
    if (this.denied.has(entry[1])) throw fail("EACCES");
  }

  children(p) {
    const prefix = p === "/" ? "/" : `${p}/`;
    const out = [];
    for (const f of this.fileBytes.keys()) {
      const rest = f.slice(prefix.length);
      if (f.startsWith(prefix) && rest && !rest.includes("/")) out.push([rest, "file"]);
    }
    for (const d of this.folders) {
      const rest = d.slice(prefix.length);
      if (d !== p && d.startsWith(prefix) && rest && !rest.includes("/")) out.push([rest, "dir"]);
    }
    return out.sort((a, b) => (a[0] < b[0] ? -1 : 1));
  }

  stat(p) {
    this.asked(["stat", p]);
    if (this.folders.has(p)) return { kind: "dir" };
    if (this.fileBytes.has(p)) return { kind: "file", size: this.fileBytes.get(p).length };
    throw fail("ENOENT");
  }

  list(p) {
    this.asked(["list", p]);
    if (this.fileBytes.has(p)) throw fail("ENOTDIR");
    if (!this.folders.has(p)) throw fail("ENOENT");
    return this.children(p).map(([name, kind]) => ({ name, kind }));
  }

  read(p) {
    this.asked(["read", p]);
    if (this.folders.has(p)) throw fail("EISDIR");
    if (!this.fileBytes.has(p)) throw fail("ENOENT");
    return this.fileBytes.get(p);
  }

  write(p, data) {
    this.asked(["write", p, Buffer.from(data).toString("latin1")]);
    if (this.folders.has(p)) throw fail("EISDIR");
    if (!this.folders.has(parentOf(p))) throw fail("ENOENT");
    this.fileBytes.set(p, Buffer.from(data));
  }

  mkdir(p) {
    this.asked(["mkdir", p]);
    if (this.folders.has(p) || this.fileBytes.has(p)) throw fail("EEXIST");
    if (!this.folders.has(parentOf(p))) throw fail("ENOENT");
    this.folders.add(p);
  }

  remove(p) {
    this.asked(["remove", p]);
    if (this.folders.has(p)) throw fail("EISDIR");
    if (!this.fileBytes.delete(p)) throw fail("ENOENT");
  }

  rmdir(p) {
    this.asked(["rmdir", p]);
    if (this.fileBytes.has(p)) throw fail("ENOTDIR");
    if (!this.folders.has(p)) throw fail("ENOENT");
    if (this.children(p).length) throw fail("ENOTEMPTY");
    this.folders.delete(p);
  }

  rename(a, b) {
    this.asked(["rename", a, b]);
    if (!this.fileBytes.has(a)) throw fail("ENOENT");
    this.fileBytes.set(b, this.fileBytes.get(a));
    this.fileBytes.delete(a);
  }

  tree() {
    const out = {};
    for (const [p, data] of [...this.fileBytes.entries()].sort()) out[p] = data.toString("latin1");
    return { files: out, dirs: [...this.folders].sort() };
  }
}

const rows = [];
for (const c of cases) {
  const controller = new AbortController();
  const tree = new Tree(c, controller);
  const o = c.options || {};
  const options = { mounts: [new Mount(tree, "/w", { writable: true })] };
  if (o.max_staged_bytes !== undefined) options.maxStagedBytes = o.max_staged_bytes;
  if (o.max_fuel !== undefined) options.maxFuel = o.max_fuel;
  let done;
  if (c.cancel_on) {
    options.signal = controller.signal;
    done = await runAsync("python", ["-c", c.code], options);
  } else {
    done = run("python", ["-c", c.code], options);
  }
  rows.push({
    id: c.id,
    exit_code: done.exitCode,
    stopped: done.stopped,
    stdout: done.stdout.toString("utf8"),
    stderr: done.stderr.toString("utf8"),
    asked: tree.log,
    tree: tree.tree(),
    calls: done.files.calls,
    refused: done.files.refused.map((r) => [r.mount, r.method, r.paths, r.errno, r.at, r.cause]),
    faults: done.files.faults.map((f) => [f.method, f.path, f.error]),
  });
}
process.stdout.write(JSON.stringify(rows));
