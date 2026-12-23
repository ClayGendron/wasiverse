// What the library takes as an option, and what it refuses before anything runs.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import { spawnSync } from "node:child_process";
import path from "node:path";
import vm from "node:vm";
import { constants as bufferConstants } from "node:buffer";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";

import {
  Wasiverse, MemorySource, Mount, Tool, ERROR_CODES, tool, deterministic, runWasm, runWasmAsync,
  packages, stats,
} from "../index.mjs";
import {
  __dirname, tmpWasmDir, loadWasm, testCase, INDEX_URL, runChild, frontSource, sessionPrograms,
  missing, EMPTY, frames, answers, freshFront, sessionStore, storeFront, throwsWith, main,
} from "./helpers.mjs";

// Every options object is a plain object, its prototype `Object.prototype` or none. A class's
// instance or an `Object.create(base)` would keep its limits where a copy of its own keys loses
// them, so it is refused by name, before a key is read; so are bytes, refused at once whatever
// their size. A child runs the calls, so an abort is seen as the child's signal.
testCase("an_options_object_that_is_not_plain_is_refused_before_a_key_is_read", () => {
  const store = sessionStore();
  const script = `
    import api from ${INDEX_URL};
    const { Wasiverse, Mount, MemorySource, tool, Tool, deterministic } = api;
    const wasm = ${JSON.stringify(path.join(tmpWasmDir, "exit_code.wasm"))};
    const wv = ${frontSource(store)};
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
    const seen = runChild(script, 240000);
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
      throwsWith(() => wv.runWasm(wasm, ["0"], options), ERROR_CODES.INVALID, message);
    }
    for (const [options, message] of [
      [{ importPath: [{ toJSON: () => "/x" }] }, "importPath must be an array of strings"],
      [{ importPath: "/x" }, "importPath must be an array of strings"],
    ]) {
      throwsWith(() => wv.run("toy", [], options), ERROR_CODES.INVALID, message);
    }
    for (const [schema, message] of [
      [{ type: "object", properties: { d: new Date(0) } }, "t: inputSchema.properties.d must be a plain object"],
      [{ type: "object", toJSON: () => ({}) }, "t: inputSchema.toJSON cannot be sent"],
    ]) {
      throwsWith(() => t(schema), ERROR_CODES.INVALID, message);
    }
    throwsWith(() => new Wasiverse({ store: new URL("file:///tmp/s") }), ERROR_CODES.INVALID, "store must be a string");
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
    // Another key makes up for the hole in the count of keys, and still the hole is refused.
    // eslint-disable-next-line no-sparse-arrays
    const holed = Object.assign([, "x"], { note: 1 });
    assert.throws(() => wv.run("toy", holed), coded("args must be an array of strings"));
    assert.throws(() => wv.run("toy", [], { importPath: holed }), coded("importPath must be an array of strings"));
    await assert.rejects(wv.download(holed), coded("download takes an array of program names"));
    const gone = "a Uint8Array whose memory was detached has no bytes to read";
    assert.throws(() => wv.runWasm(detached(), ["0"]), coded(gone));
    assert.throws(
      () => wv.runWasm(loadWasm("exit_code"), ["0"], { stdin: detached() }),
      coded("stdin is a Uint8Array whose memory was detached, which has no bytes to read")
    );
    assert.throws(() => deterministic(detached()), coded("determinism.seed is a Uint8Array whose memory was detached, which has no bytes to read"));
    // An object that only claims to be a Buffer holds no bytes, and the addon never sees it.
    for (const claims of [Object.create(Buffer.prototype), new Proxy(Buffer.from("x"), {})]) {
      assert.throws(() => wv.runWasm(claims, ["0"]), coded("wasm must be a Buffer, a Uint8Array, or a file's path"));
      await assert.rejects(wv.runWasmAsync(claims, ["0"]), coded("wasm must be a Buffer, a Uint8Array, or a file's path"));
    }
    // A Buffer with no bytes left to read is refused as any other view of them is.
    const buffer = Buffer.from(new Uint8Array(8).buffer);
    structuredClone(buffer.buffer, { transfer: [buffer.buffer] });
    assert.throws(() => wv.runWasm(buffer, ["0"]), coded(gone));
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
    import api from ${INDEX_URL};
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
  const seen = runChild(script, 60000);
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
      import api from ${INDEX_URL};
      const native = createRequire(import.meta.url)(${JSON.stringify(path.resolve(__dirname, "../wasiverse.node"))});
      const { tool, runWasm, runWasmAsync } = api;
      const wasm = (n) => ${JSON.stringify(tmpWasmDir)} + "/" + n + ".wasm";
      const sent = [];
      const starts = native.NativeWasiverse.prototype;
      for (const name of ["startWasm", "startWasmLater"]) {
        const start = starts[name];
        starts[name] = function (...args) {
          sent.push(args.flat().join(" "));
          return start.apply(this, args);
        };
      }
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
      console.log(JSON.stringify({ clean, polluted, same: cleanSent.length > 0 && cleanSent.join("\\n") === sent.join("\\n"), sent: sent[0], count: cleanSent.length }));
    `;
    const seen = runChild(script, 120000, { label: name });
    // No grant or mount: the open at fd 3 is EBADF (8), and the tool answers only when allowed.
    // A result's own class's `toJSON`, a Date's, is honoured; one a prototype lends every object
    // or every array is not.
    const answered = JSON.stringify({ v: 1, id: 1, ok: true, value: { a: 1, list: [1, "two"], when: "1970-01-01T00:00:00.000Z" } });
    assert.deepEqual(seen.clean, ["A=1\n", 8, 8, seen.clean[3], null, answered], name);
    assert.match(seen.clean[3], /"ok":false/, name);
    assert.deepEqual(seen.polluted, seen.clean, `${name}: ${seen.sent}`);
    assert.equal(seen.count, 5, `${name}: every run's options were seen`);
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

// A seed's bytes are told by what holds them, as a module's are, so one of another realm is taken.
// One whose memory was moved to another thread reads as empty, and the refusal says what happened.
testCase("a_seed_of_another_realm_is_taken_and_a_detached_one_is_named", () => {
  const seed = vm.runInNewContext("new Uint8Array(32).fill(7)");
  assert.ok(!(seed instanceof Uint8Array));
  const wasm = loadWasm("fuel_loop");
  assert.equal(runWasm(wasm, ["f"], { determinism: { seed } }).exitCode, 0);
  assert.deepEqual(deterministic(seed), deterministic(Buffer.alloc(32, 7)));
  const gone = new Uint8Array(32);
  structuredClone(gone.buffer, { transfer: [gone.buffer] });
  for (const call of [() => deterministic(gone), () => runWasm(wasm, ["f"], { determinism: { seed: gone } })]) {
    throwsWith(call, ERROR_CODES.INVALID, "determinism.seed is a Uint8Array whose memory was detached, which has no bytes to read");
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
  const definition = { name: "t", description: "T.", inputSchema: EMPTY, fn: () => 1 };
  refused(() => tool({ ...definition, name: lone }), "a tool's name holds a lone surrogate, which is not text");
  refused(() => tool({ ...definition, description: lone }), "t: description holds a lone surrogate, which is not text");
  refused(
    () => new Mount(new MemorySource({}), `/${lone}`),
    "a Mount's sandboxPath holds a lone surrogate, which is not text"
  );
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
      [() => wv.openSession("toy", { stdin: "x" }), "unknown option 'stdin'"],
      [() => wv.runWasm(wasm, ["0"], { snapshot: null }), "unknown option 'snapshot'"],
      [() => wv.runWasm(wasm, ["0"], { determinism: true }), "determinism must be a plain object"],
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
      throwsWith(call, ERROR_CODES.INVALID, message);
    }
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
    import api from ${INDEX_URL};
    const { Wasiverse, tool } = api;
    const wv = ${frontSource(store)};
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
    const seen = runChild(script, 60000);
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

// An option is read from what the caller's object holds as its own. A key a change to
// `Object.prototype` adds, as a careless merge in a tool can, or a key an object inherits from
// its own prototype, is never read: it grants no folder, sets no limit, and ends no process.
testCase("an_option_is_read_from_the_objects_own_keys_alone", () => {
  const host = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-chain-"));
  const store = fs.mkdtempSync(path.join(os.tmpdir(), "wasiverse-node-chain-store-"));
  const script = `
    import api from ${INDEX_URL};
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
    const seen = runChild(script, 60000);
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
  const programs = sessionPrograms({ scribe: "session_scribe", duo: "session_duo" });
  const script = `
    import { createRequire } from "node:module";
    import api from ${INDEX_URL};
    const native = createRequire(${JSON.stringify(pathToFileURL(path.resolve(__dirname, "../index.cjs")).href)})(
      ${JSON.stringify(path.resolve(__dirname, "../wasiverse.node"))}
    );
    const { Wasiverse } = api;
    const wv = ${frontSource(store)};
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
    const scribe = ${frontSource(programs)};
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
    const duo = ${frontSource(programs)};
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
    const seen = runChild(script, 60000);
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
    fs.rmSync(programs.dir, { recursive: true, force: true });
  }
});

// The caller's own code can run as the library reads an option: an iterator, a getter, or a trap
// of a Proxy. What it throws comes back as a refusal with the library's code that names the
// option, with the caller's error as its cause. A Proxy is read by its traps, so one that says it
// holds what an option takes is taken.
testCase("a_throw_from_the_caller_s_code_is_a_refusal_that_names_the_option", async () => {
  const mine = new Error("mine");
  const throws = () => {
    throw mine;
  };
  const trapped = (target, ...traps) => new Proxy(target, Object.fromEntries(traps.map((trap) => [trap, throws])));
  const wasm = loadWasm("exit_code");
  const wv = freshFront();
  const run = (options, args = ["m"]) => () => runWasm(wasm, args, options);
  const paths = { stat() {}, list() {}, read() {} };
  const definition = { name: "t", description: "T.", fn: () => 1 };
  for (const [named, call] of [
    ["a MemorySource's dirs", () => new MemorySource({}, { [Symbol.iterator]: throws })],
    ["a MemorySource's dirs", () => new MemorySource({}, { [Symbol.iterator]: () => ({ next: throws }) })],
    ["a MemorySource's dirs", () => new MemorySource({}, trapped([], "get"))],
    ['a MemorySource\'s file "f"', () => new MemorySource({ get f() { throw mine; } })],
    ["a MemorySource's files", () => new MemorySource(trapped({}, "ownKeys"))],
    ["a Mount's source", () => new Mount({ get stat() { throw mine; } }, "/m")],
    ["a Mount's source", () => new Mount(trapped(paths, "getPrototypeOf"), "/m")],
    ["args", run({}, trapped(["m"], "get"))],
    ["args", run({}, trapped(["m"], "ownKeys"))],
    ["grants", run({ grants: trapped([], "getPrototypeOf") })],
    ["mounts", run({ mounts: trapped([], "get") })],
    ["mounts", run({ mounts: [trapped({}, "getPrototypeOf")] })],
    ["tools", run({ tools: trapped([], "get") })],
    ["signal", run({ signal: { get aborted() { throw mine; } } })],
    ["root", run({ root: trapped({}, "getPrototypeOf") })],
    ["importPath", () => wv.run("python", [], { importPath: trapped(["/x"], "get") })],
    ["packages", () => wv.makeSnapshot("python", { packages: trapped(["x"], "get") })],
    ["snapshot", () => wv.run("python", [], { snapshot: trapped({}, "get", "getPrototypeOf") })],
    ["download's names", () => wv.download(trapped(["jq"], "get"))],
    ["t: inputSchema", () => tool({ ...definition, inputSchema: { get type() { throw mine; } } })],
    ["t: outputSchema", () => tool({ ...definition, inputSchema: {}, outputSchema: { a: trapped([], "get") } })],
  ]) {
    const err = await (async () => call())().then(() => assert.fail(named + ": not refused"), (e) => e);
    assert.deepEqual([err.code, err.message], [ERROR_CODES.INVALID, named + " cannot be read: Error: mine"]);
    assert.equal(err.cause, mine, named);
  }
  // A module is told by what holds its bytes, which asks nothing of the caller's object, so no
  // trap runs and nothing is thrown.
  throwsWith(
    () => runWasm(trapped(new Uint8Array(8), "getPrototypeOf", "get", "has"), ["m"]),
    ERROR_CODES.INVALID,
    "wasm must be a Buffer, a Uint8Array, or a file's path"
  );
  throwsWith(
    run({ determinism: { seed: trapped(new Uint8Array(32), "getPrototypeOf", "get", "has") } }),
    ERROR_CODES.INVALID,
    "determinism.seed must be 32 bytes"
  );
  // A Proxy whose traps answer for an array is that array.
  const told = new Proxy([], {
    get: (_, key) => (key === "length" ? 1 : key === "0" ? "m" : undefined),
    ownKeys: () => ["0", "length"],
    has: () => true,
    getOwnPropertyDescriptor: (target, key) =>
      key === "length"
        ? Reflect.getOwnPropertyDescriptor(target, key)
        : { value: "m", writable: true, enumerable: true, configurable: true },
  });
  assert.ok(runWasm(wasm, told).exitCode !== null);
});

// An array the caller passes is copied by index with its length read once, and the copy is what
// is checked and what is sent. So an item cannot change between the check and the use, and an
// array that grows as it is read cannot hold the thread.
testCase("an_array_s_length_and_items_are_read_once", () => {
  const env = loadWasm("env_print");
  const reads = new Map();
  const counted = (what, items) =>
    new Proxy(items, {
      get(target, key, receiver) {
        if (typeof key === "string") reads.set(what + "." + key, (reads.get(what + "." + key) ?? 0) + 1);
        return Reflect.get(target, key, receiver);
      },
    });
  const give = tool({
    name: "give",
    description: "Give.",
    inputSchema: { type: "object", properties: {}, required: counted("schema", []) },
    fn: () => ({ list: counted("answer", [1, 2]) }),
  });
  const stat = (p) => (p === "/" ? { kind: "dir" } : missing());
  const mount = new Mount({ stat, list: () => [], read: missing }, "/m");
  const call = frames({ v: 1, id: 1, op: "call", tool: "give", args: {} });
  const done = runWasm(loadWasm("tool_frames"), counted("args", ["t", "x"]), {
    stdin: call,
    tools: counted("tools", [give]),
    mounts: counted("mounts", [mount]),
    grants: counted("grants", []),
  });
  assert.deepEqual(answers(done)[0].value, { list: [1, 2] });
  for (const what of ["schema", "answer", "args", "tools", "mounts", "grants"]) {
    assert.equal(reads.get(what + ".length"), 1, what + "'s length");
  }
  for (const item of ["args.0", "args.1", "answer.0", "answer.1", "tools.0", "mounts.0"]) assert.equal(reads.get(item), 1, item);

  // An argument that is text when it is checked is the text the program gets.
  let asked = 0;
  const shifty = new Proxy(["e"], { get: (t, key) => (key === "0" ? ["e", 5, "changed"][asked++] : Reflect.get(t, key)) });
  assert.equal(runWasm(env, shifty, { env: { A: "1" } }).stdout.toString(), "A=1\n");
  assert.equal(asked, 1);

  // An array each of whose items adds another as it is read ends at the length it had.
  const growing = () => {
    const list = [];
    const grow = () =>
      Object.defineProperty(list, list.length, {
        enumerable: true,
        configurable: true,
        get() {
          if (list.length < 100_000) grow();
          return 1;
        },
      });
    grow();
    return list;
  };
  const grown = tool({ name: "give", description: "Give.", inputSchema: EMPTY, fn: growing });
  assert.deepEqual(answers(runWasm(loadWasm("tool_frames"), ["t"], { stdin: call, tools: [grown] }))[0].value, [1]);
});

// A memory source reads a Map by the walk Map had when the library loaded. A change to Map's
// methods after can neither hide a file from it nor add one.
testCase("a_memory_source_reads_a_map_by_its_own_walk", () => {
  const steps = Object.getPrototypeOf(new Map().entries());
  const real = { entries: Map.prototype.entries, walk: Map.prototype[Symbol.iterator], next: steps.next };
  const files = new Map([["a", "1"], ["b", "2"]]);
  const seen = {};
  try {
    Map.prototype.entries = function () {
      return real.entries.call(this === files ? new Map([["c", "3"]]) : this);
    };
    seen.entries = new MemorySource(files);
    Map.prototype.entries = real.entries;
    steps.next = function () {
      let step = real.next.call(this);
      if (step.value?.[1] === "2") step = real.next.call(this);
      return step;
    };
    seen.next = new MemorySource(files);
  } finally {
    Map.prototype.entries = real.entries;
    steps.next = real.next;
  }
  for (const [what, source] of Object.entries(seen)) {
    assert.deepEqual(Object.entries(source.files).map(([name, data]) => [name, data.toString()]), [["a", "1"], ["b", "2"]], what);
  }
});

// A panic's words are in the error the caller gets, and nowhere else: a server's log does not
// fill with what its code has caught. A one-shot run that ends in one lets go at once of the
// files the program held open and the bytes staged for them.
testCase("a_panic_s_words_are_in_its_error_alone_and_its_run_holds_nothing", () => {
  const native = createRequire(import.meta.url)("../wasiverse.node");
  if (typeof native.plantPanic !== "function") {
    assert.notEqual(process.env.WASIVERSE_REQUIRE_PLANTED_PANIC, "1", "the addon has no plantPanic");
    console.log("SKIP a_panic_s_words_are_in_its_error_alone_and_its_run_holds_nothing: no test-panic feature");
    return;
  }
  const script = `
    import { createRequire } from "node:module";
    import api from ${INDEX_URL};
    const native = createRequire(import.meta.url)(${JSON.stringify(path.resolve(__dirname, "../wasiverse.node"))});
    const { Mount, Wasiverse, runWasm, runWasmAsync } = api;
    const wasm = (name) => ${JSON.stringify(tmpWasmDir)} + "/" + name + ".wasm";
    const wv = new Wasiverse({ disableCache: true });
    const start = wv._startWasm.bind(wv);
    let held;
    wv._startWasm = (...args) => {
      const got = start(...args);
      held = got.handlers.served.get("/work");
      return got;
    };
    const seen = {};
    for (const how of ["runWasm", "runWasmAsync"]) {
      const written = [];
      const mount = new Mount(
        {
          stat: (p) => {
            if (p === "/") return { kind: "dir" };
            throw Object.assign(new Error("missing"), { code: "ENOENT" });
          },
          list: () => [],
          read: () => Buffer.alloc(0),
          write: (p) => {
            written.push(p);
            // Two files are open by then, a byte written to each.
            if (p === "/c.txt") {
              native.plantPanic("step");
              seen[how + " held"] = [held.handles.size, held.budget.usedBytes];
            }
          },
          mkdir() {}, remove() {}, rmdir() {}, rename() {},
        },
        "/work",
        { writable: true },
      );
      try {
        await wv[how](wasm("run_trio"), ["trio"], { mounts: [mount] });
        seen[how] = "returned";
      } catch (err) {
        seen[how] = err.message;
      }
      seen[how + " after"] = [held.handles.size, held.budget.usedBytes];
    }
    console.log(JSON.stringify(seen));
  `;
  const child = spawnSync(process.execPath, ["--input-type=module", "-e", script], { cwd: __dirname, encoding: "utf8", timeout: 60_000 });
  assert.equal(child.status, 0, child.stderr);
  const seen = JSON.parse(child.stdout);
  for (const how of ["runWasm", "runWasmAsync"]) {
    assert.equal(seen[how], "an internal error ended the run: a panic planted at step", how);
    assert.deepEqual(seen[how + " held"], [2, 2], how);
    assert.deepEqual(seen[how + " after"], [0, 0], how);
  }
  assert.doesNotMatch(child.stderr, /panic/, "the panic is told once, by the error");
});

await main();
