// Run each case of `adapters.json` through Node's path adapter, over the in-memory providers the
// Python side builds the same way, writable at `/w` and read-only at `/r`, and print what the
// program saw and what each provider was asked, as JSON. Each case runs three ways: `run`,
// `runAsync` over a provider whose functions return promises, and `runAsync` over one whose
// functions do not. A case that cancels runs through `runAsync` alone, since only it takes a
// signal.
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Errno, Mount, run, runAsync } from "../crates/wasiverse-node/index.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const cases = JSON.parse(fs.readFileSync(path.join(here, "adapters.json"), "utf8")).cases;

function fail(code, message = code) {
  return Object.assign(new Error(message), { code });
}

// The provider's methods that change what it holds.
const CHANGING = ["write", "mkdir", "remove", "rmdir", "rename"];

function parentOf(p) {
  const at = p.lastIndexOf("/");
  return at <= 0 ? "/" : p.slice(0, at);
}

// A folder tree in memory that logs each call it answers, and aborts `controller` when it is
// asked the call `cancelOn` names.
class Tree {
  constructor(c, files, controller) {
    this.fileBytes = new Map(Object.entries(files).map(([p, text]) => [p, Buffer.from(text, "latin1")]));
    // A folder of many empty files, `[folder, count]`, named by number, too many to list.
    if (c.many) {
      const [folder, count] = c.many;
      for (let i = 0; i < count; i++) this.fileBytes.set(`${folder}/f${String(i).padStart(4, "0")}`, Buffer.alloc(0));
    }
    this.denied = new Set(c.denied || []);
    this.refusesChanges = new Set(c.refuses_changes || []);
    this.raises = c.raises || {};
    this.folders = new Set(["/"]);
    for (const p of this.fileBytes.keys()) {
      for (let d = parentOf(p); d !== "/"; d = parentOf(d)) this.folders.add(d);
    }
    this.log = [];
    this.cancelOn = c.cancel_on;
    this.controller = controller;
    this.writeReturns = c.write_returns;
    // The value each function that changes files returns in place of nothing, by function and
    // path, once it has made its change.
    this.changeReturns = c.change_returns || {};
    this.rootIsFile = Boolean(c.root_is_file);
    // The time each `stat` gives, in nanoseconds, a BigInt since it is past 2^53.
    this.time = c.mtime_ns === undefined ? {} : { mtimeNs: BigInt(c.mtime_ns) };
    // Whether `read` gives a file's text as a string, as JavaScript code often holds it.
    this.readAsText = Boolean(c.read_as_text);
    // The answer each call gives in place of its own, by method and path, such as a stat with
    // no kind or a listing with a name `..`, each a fault in both libraries.
    this.answers = c.answers || {};
    // The errno each lookup returns, rather than throws, by method and path.
    this.returns = new Map((c.returns || []).map(([m, p, name]) => [`${m} ${p}`, Errno[name]]));
  }

  // Log the call, and throw the trouble the case sets for its path: EACCES for a denied path,
  // EACCES for a change to a path whose changes it refuses, or the error it raises: one whose
  // code is the errno it names, or a `TypeError`.
  asked(entry) {
    this.log.push(entry);
    if (this.cancelOn && entry[0] === this.cancelOn[0] && entry[1] === this.cancelOn[1]) {
      this.controller.abort();
    }
    const trouble = this.raises[entry[1]];
    if (trouble) throw trouble[0] === "TypeError" ? new TypeError(trouble[1]) : fail(trouble[0], trouble[1]);
    if (CHANGING.includes(entry[0]) && this.refusesChanges.has(entry[1])) throw fail("EACCES");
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
    if (Object.hasOwn(this.answers, `stat ${p}`)) return badAnswer(this.answers[`stat ${p}`]);
    if (this.returns.has(`stat ${p}`)) return this.returns.get(`stat ${p}`);
    if (p === "/" && this.rootIsFile) return { kind: "file", ...this.time };
    if (this.folders.has(p)) return { kind: "dir", ...this.time };
    if (this.fileBytes.has(p)) return { kind: "file", size: this.fileBytes.get(p).length, ...this.time };
    throw fail("ENOENT");
  }

  list(p) {
    this.asked(["list", p]);
    if (Object.hasOwn(this.answers, `list ${p}`)) return badAnswer(this.answers[`list ${p}`]);
    if (this.returns.has(`list ${p}`)) return this.returns.get(`list ${p}`);
    if (this.fileBytes.has(p)) throw fail("ENOTDIR");
    if (!this.folders.has(p)) throw fail("ENOENT");
    return this.children(p).map(([name, kind]) => ({ name, kind }));
  }

  read(p) {
    this.asked(["read", p]);
    if (this.returns.has(`read ${p}`)) return this.returns.get(`read ${p}`);
    if (this.folders.has(p)) throw fail("EISDIR");
    if (!this.fileBytes.has(p)) throw fail("ENOENT");
    return this.readAsText ? this.fileBytes.get(p).toString("latin1") : this.fileBytes.get(p);
  }

  write(p, data) {
    this.asked(["write", p, Buffer.from(data).toString("latin1")]);
    if (this.folders.has(p)) throw fail("EISDIR");
    if (!this.folders.has(parentOf(p))) throw fail("ENOENT");
    const answer = this.writeReturns;
    // A case may have each write answer an errno, which keeps nothing.
    if (answer && typeof answer === "object") return Errno[answer.errno];
    this.fileBytes.set(p, Buffer.from(data));
    return this.returned("write", p, answer);
  }

  mkdir(p) {
    this.asked(["mkdir", p]);
    if (this.folders.has(p) || this.fileBytes.has(p)) throw fail("EEXIST");
    if (!this.folders.has(parentOf(p))) throw fail("ENOENT");
    this.folders.add(p);
    return this.returned("mkdir", p);
  }

  remove(p) {
    this.asked(["remove", p]);
    if (this.folders.has(p)) throw fail("EISDIR");
    if (!this.fileBytes.delete(p)) throw fail("ENOENT");
    return this.returned("remove", p);
  }

  rmdir(p) {
    this.asked(["rmdir", p]);
    if (this.fileBytes.has(p)) throw fail("ENOTDIR");
    if (!this.folders.has(p)) throw fail("ENOENT");
    if (this.children(p).length) throw fail("ENOTEMPTY");
    this.folders.delete(p);
    return this.returned("rmdir", p);
  }

  rename(a, b) {
    this.asked(["rename", a, b]);
    if (this.folders.has(a)) {
      const moved = (q) => (q === a || q.startsWith(`${a}/`) ? b + q.slice(a.length) : q);
      this.folders = new Set([...this.folders].map(moved));
      this.fileBytes = new Map([...this.fileBytes].map(([q, data]) => [moved(q), data]));
      return this.returned("rename", a);
    }
    if (!this.fileBytes.has(a)) throw fail("ENOENT");
    this.fileBytes.set(b, this.fileBytes.get(a));
    this.fileBytes.delete(a);
    return this.returned("rename", a);
  }

  // What the function `method` returns for `p` once it has made its change.
  returned(method, p, otherwise = undefined) {
    const key = `${method} ${p}`;
    return Object.hasOwn(this.changeReturns, key) ? this.changeReturns[key] : otherwise;
  }

  tree() {
    const out = {};
    for (const [p, data] of [...this.fileBytes.entries()].sort()) out[p] = data.toString("latin1");
    return { files: out, dirs: [...this.folders].sort() };
  }
}

// The same tree, whose every function returns a promise.
class AsyncTree extends Tree {}
for (const name of ["stat", "list", "read", "write", "mkdir", "remove", "rmdir", "rename"]) {
  AsyncTree.prototype[name] = async function (...args) {
    return Tree.prototype[name].apply(this, args);
  };
}

// The answer a case sets for one call, as Node spells it: `null` stays null, a stat is an object
// of `kind`, `size`, and `mtimeNs`, with `$absent` for a key left out and `extra` for an `inode`,
// and a listing is entries `{ name, kind }`, with a third item for an `inode`.
function badAnswer(spec) {
  if (spec === null) return null;
  if (Array.isArray(spec)) {
    return spec.map(([name, kind, extra]) => (extra === undefined ? { name, kind } : { name, kind, inode: 5 }));
  }
  const out = {};
  if (spec.kind !== "$absent") out.kind = spec.kind;
  if (Object.hasOwn(spec, "size")) out.size = typeof spec.size === "number" && spec.size >= 2 ** 53 ? BigInt(spec.size) : spec.size;
  if (Object.hasOwn(spec, "mtime")) out.mtimeNs = spec.mtime;
  if (spec.extra) out.inode = 5;
  return out;
}

// Make each call a case names, by function and path, log itself and return a promise that
// rejects later, as a provider written for `runAsync` does in a run that blocks. Python's test
// returns a coroutine that would fail.
function neverAwaited(tree, awaits) {
  for (const method of new Set(awaits.map((call) => call.split(" ")[0]))) {
    const plain = tree[method].bind(tree);
    tree[method] = (p, ...rest) => {
      if (!awaits.includes(`${method} ${p}`)) return plain(p, ...rest);
      tree.log.push([method, p]);
      return new Promise((_, reject) => setTimeout(() => reject(fail("ENOSPC", "full")), 1));
    };
  }
}

// A provider that serves by handle, at `/h`, which logs each request's kind and paths and finds
// nothing, as Python's does.
function handleProvider(log) {
  const at = (q) => `/${String(q).replace(/^\/+|\/+$/g, "")}`;
  return {
    handle: (req) => {
      const kind = Object.keys(req)[0];
      const p = req[kind];
      const entry = [kind.replace(/[A-Z]/g, (c, i) => (i ? "_" : "") + c.toLowerCase())];
      for (const key of ["path", "old_path", "new_path", "link_path"]) {
        if (typeof p[key] === "string") entry.push(at(p[key]));
      }
      log.push(entry);
      throw fail("ENOENT");
    },
  };
}

// The case that raises each errno must raise every one Node's `Errno` names.
const everyErrno = cases.find((c) => c.id === "every_errno_a_provider_raises_is_the_programs_answer");
const raised = Object.keys(everyErrno.raises).map((p) => p.slice(1)).sort();
if (JSON.stringify(raised) !== JSON.stringify(Object.keys(Errno).sort())) {
  throw new Error(`the errno case raises ${raised}, and Errno names ${Object.keys(Errno).sort()}`);
}

const rows = [];
for (const mode of ["sync", "async", "async_sync"]) {
  for (const c of cases) {
    const controller = new AbortController();
    // A case that holds what a run that blocks does runs blocking each way.
    const Kind = mode === "async" && !c.blocking ? AsyncTree : Tree;
    const tree = new Kind(c, c.files, controller);
    const readOnly = new Kind(c, c.read_only_files || {}, controller);
    neverAwaited(tree, c.awaits || []);
    const o = c.options || {};
    const options = { mounts: [new Mount(tree, "/w", { writable: true }), new Mount(readOnly, "/r")] };
    const handleAsked = [];
    if (c.handle_mount) {
      options.mounts.push(new Mount(handleProvider(handleAsked), "/h", { writable: true }));
    }
    if (o.max_staged_bytes !== undefined) options.maxStagedBytes = o.max_staged_bytes;
    if (o.max_fuel !== undefined) options.maxFuel = o.max_fuel;
    if (c.cancel_on) options.signal = controller.signal;
    const done =
      (mode === "sync" || c.blocking) && !c.cancel_on
        ? run("python", ["-c", c.code], options)
        : await runAsync("python", ["-c", c.code], options);
    rows.push({
      mode,
      id: c.id,
      exit_code: done.exitCode,
      stopped: done.stopped,
      stdout: done.stdout.toString("utf8"),
      stderr: done.stderr.toString("utf8"),
      asked: tree.log,
      read_only_asked: readOnly.log,
      handle_asked: handleAsked,
      tree: tree.tree(),
      read_only_tree: readOnly.tree(),
      calls: done.files.calls,
      refused: done.files.refused.map((r) => [r.mount, r.method, r.paths, r.errno, r.at, r.cause]),
      refused_total: done.files.refusedTotal,
      faults: done.files.faults.map((f) => (c.faults_by_place ? [f.method, f.path] : [f.method, f.path, f.error])),
    });
  }
}
process.stdout.write(JSON.stringify(rows));
