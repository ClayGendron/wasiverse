// What the library costs the process that embeds it: the bytes it copies, and how long it holds
// JavaScript's thread.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

import { MemorySource, Mount, ERROR_CODES } from "../index.mjs";
import {
  tmpWasmDir, loadWasm, freshFront, testCase, catalogEntry, catalogStore, storeFront, handleStat,
  fileHandles, keepingProvider, drivenMount, countingBuffers, main,
} from "./helpers.mjs";

// The longest time JavaScript's thread was held while `call` ran, in milliseconds, and what the
// call gave. A chain of immediates marks each turn of the event loop.
async function longestHold(call) {
  let last = performance.now();
  let longest = 0;
  let turns = 0;
  let going = true;
  const mark = () => {
    const now = performance.now();
    longest = Math.max(longest, now - last);
    last = now;
    turns += 1;
    if (going) setImmediate(mark);
  };
  setImmediate(mark);
  try {
    const value = await call();
    mark();
    return { value, longest, turns };
  } finally {
    going = false;
  }
}

// The bytes a program reads from a mount and those it writes to one cross between JavaScript and
// the engine as a Buffer beside the event, never as text or an array of numbers, which would
// copy each several times over. Every byte value arrives as it left, and so does no byte at all.
testCase("a_mount_s_bytes_cross_to_and_from_the_engine_as_buffers", async () => {
  const wv = freshFront();
  const all = Buffer.from(Array.from({ length: 256 }, (_, i) => i));
  const start = wv._startWasm.bind(wv);
  let reads;
  let writes;
  wv._startWasm = (...args) => {
    const got = start(...args);
    const { stepper } = got;
    const answer = stepper.answer.bind(stepper);
    const seen = (ev) => {
      if (ev.request?.Write) writes.push(ev.request.Write.data);
      return ev;
    };
    let last = null;
    const { stepSync, stepAsync } = stepper;
    stepper.stepSync = (...a) => (last = seen(stepSync.apply(stepper, a)));
    stepper.stepAsync = async (...a) => (last = seen(await stepAsync.apply(stepper, a)));
    stepper.answer = (kind, text, bytes, ...rest) => {
      if (last.request?.ReadAt) reads.push([text.length, bytes]);
      return answer(kind, text, bytes, ...rest);
    };
    return got;
  };
  const byPath = () => new Mount(keepingProvider(new Map([["/f", all]])), "/m");
  const byHandle = () => {
    const stat = handleStat({ size: all.length });
    const handle = fileHandles((kind, p) => {
      if (kind === "Open") return { Opened: { handle: 7, stat } };
      if (kind === "ReadAt") return { Bytes: all.subarray(p.offset) };
    });
    return new Mount({ handle }, "/m");
  };
  // The end of a file served by path is known, so the read there is not asked of JavaScript.
  const [whole, end] = [[0, 256], [0, 0]];
  for (const run of ["runWasm", "runWasmAsync"]) {
    for (const [how, mount, asked] of [["by path", byPath(), [whole]], ["by handle", byHandle(), [whole, end]]]) {
      const row = `${run}, ${how}`;
      reads = [];
      const done = await wv[run](loadWasm("read_named"), ["read", "f"], { mounts: [mount] });
      assert.equal(done.exitCode, 0, `${row}: ${JSON.stringify(done.files)}`);
      assert.deepEqual(done.stdout, all, row);
      assert.deepEqual(reads.map(([text, bytes]) => [text, bytes?.length]), asked, row);
      for (const [, bytes] of reads) assert.ok(Buffer.isBuffer(bytes), row);
    }
    writes = [];
    const files = new Map();
    const done = await wv[run](loadWasm("append_chunks"), ["append", "2"], {
      mounts: [new Mount(keepingProvider(files), "/", { writable: true })],
    });
    assert.equal(done.exitCode, 0, run);
    assert.deepEqual(writes.map((data) => [Buffer.isBuffer(data), data.length]), [[true, 65536], [true, 65536]], run);
    assert.deepEqual(files.get("/grow.bin"), Buffer.alloc(2 * 65536, "x"), run);
  }
});

const MIB = 1 << 20;

// Stdin, the memory files, the output, and a host call's request and answer cross as Buffers too.
// As text each would take a third more, and be written and read on JavaScript's thread. The text
// of the options and of each event stays small whatever the bytes are.
testCase("what_a_run_is_given_and_what_it_writes_cross_as_buffers", async () => {
  const wv = freshFront();
  const native = wv._native;
  // One line for the host, and empty ones, which the program passes over.
  const stdin = Buffer.alloc(100_000, "\n");
  stdin.write("ask");
  const file = Buffer.alloc(MIB, 2);
  for (const [run, start] of [["runWasm", "startWasm"], ["runWasmAsync", "startWasmLater"]]) {
    const sent = [];
    const events = [];
    const original = Object.getPrototypeOf(native)[start];
    native[start] = (...args) => {
      sent.push(args);
      const stepper = original.apply(native, args);
      const step = run === "runWasm" ? "stepSync" : "stepAsync";
      const { [step]: take } = stepper;
      const seen = (ev) => (events.push(ev), ev);
      stepper[step] = run === "runWasm" ? () => seen(take.call(stepper)) : async () => seen(await take.call(stepper));
      return stepper;
    };
    try {
      const mounts = [new Mount(new MemorySource({ file }), "/m")];
      const asked = [];
      const onHostCall = (request) => (asked.push(request), Buffer.from([0, 255]));
      const done = await wv[run](loadWasm("tool_frames"), ["m"], { stdin, mounts, onHostCall });
      assert.deepEqual(asked, [Buffer.from("ask")], run);
      assert.deepEqual(done.stdout, Buffer.from([0, 255, 10]), run);
    } finally {
      delete native[start];
    }
    const [[, , text, bytes]] = sent;
    assert.ok(text.length < 1000, `${run}: ${text.length} characters`);
    assert.deepEqual(bytes, [file, stdin], run);
    assert.deepEqual(events.map((ev) => ev.kind), ["raw", "done"], run);
    for (const ev of events) {
      assert.ok(ev.buffers.every((b) => Buffer.isBuffer(b)), run);
      assert.doesNotMatch(JSON.stringify({ ...ev, buffers: undefined }), /B64/, run);
    }
  }
});

// A sync hands the provider the whole file, which its `write` takes. A file the program changed
// since is copied once for it, a slice at a time, and an async run lets other work in between
// two slices. A file it did not change is neither copied nor handed over again.
testCase("a_sync_copies_a_changed_file_once_and_lets_other_work_run", async () => {
  const size = 16 * MIB;
  const files = new Map([["/big", Buffer.alloc(size, 1)]]);
  const given = [];
  const m = drivenMount(keepingProvider(files, (p, data) => given.push(data)));
  const h = m.open("/big");
  m.write(h, "!", 5);
  const sync = () => m.adapter.dispatchAsync({ Sync: { mount_id: 1, handle: h, data_only: false } });
  const counter = countingBuffers();
  let ran;
  try {
    ran = await longestHold(sync);
    assert.ok(counter.made <= size + 64 * 1024, `${counter.made} bytes made to sync a file of ${size}`);
    counter.made = 0;
    await sync();
    m.sync(h);
    assert.equal(counter.made, 0, "a file that did not change is not copied");
  } finally {
    counter.stop();
  }
  assert.ok(ran.turns >= 15, `the event loop turned ${ran.turns} times in a copy of 16 slices`);
  assert.equal(given.length, 1);
  assert.equal(given[0].length, size);
  assert.equal(given[0][5], "!".charCodeAt(0));
  assert.equal(given[0][size - 1], 1);
});

// A pair of a write past a file's end and a cut back costs what the pair touches, however large
// the file is, and so does a pair of a cut and a write that fills it again.
testCase("a_write_past_the_end_and_a_cut_never_move_the_whole_file", () => {
  const size = 4 * MIB + 100;
  const pairs = 100;
  const patterns = {
    "an append and a cut": (m, h) => {
      m.write(h, "ab");
      m.size(h, size);
    },
    "a far write and a cut": (m, h) => {
      m.write(h, "ab", size + 3 * MIB);
      m.size(h, size);
    },
    "a cut and an append": (m, h) => {
      m.size(h, size - 2);
      m.write(h, "ab");
    },
    "a longer cut and a cut": (m, h) => {
      m.size(h, size + MIB);
      m.size(h, size);
    },
  };
  for (const [what, pair] of Object.entries(patterns)) {
    const provider = keepingProvider(new Map([["/f", Buffer.alloc(size, "f")]]));
    const m = drivenMount(provider);
    const h = m.open("/f");
    const counter = countingBuffers();
    try {
      for (let i = 0; i < pairs; i += 1) pair(m, h);
      assert.ok(counter.made < MIB, `${what}: ${counter.made} bytes made by ${pairs} pairs`);
    } finally {
      counter.stop();
    }
    const want = Buffer.alloc(size, "f");
    if (what === "a cut and an append") want.write("ab", size - 2);
    assert.deepEqual(m.read(h, 0, size + 1), want, what);
  }
});

// A long listing is read a page at a time: each page checks its own entries, so no page holds
// the event loop for the whole folder. An entry that is wrong is a fault at the page that holds
// it, and the pages before it stand. The provider may change its array once it has given it.
testCase("a_listing_is_read_a_page_at_a_time", () => {
  const n = 5000;
  let read = 0;
  const wrong = new Set();
  const entries = Array.from({ length: n }, (_, i) => ({
    get name() {
      read += 1;
      return wrong.has(i) ? "a/b" : `f${i}`;
    },
    kind: "file",
  }));
  const provider = { ...keepingProvider(), stat: () => ({ kind: "dir" }), list: () => entries };
  const m = drivenMount(provider);
  const open = () =>
    m.call({ Open: { mount_id: 1, path: "/", folder_only: true, follow_symlinks: true, open_flags: {}, access: "ReadOnly", fd_flags: {} } })
      .Opened.handle;
  const page = (handle, cursor) => m.call({ ReaddirPage: { mount_id: 1, handle, cursor, max_entries: 256 } }).DirPage;
  const names = [];
  const handle = open();
  for (let cursor = null, pages = 1; ; pages += 1) {
    const got = page(handle, cursor);
    names.push(...got.entries.map((entry) => entry.name));
    assert.equal(read, Math.min(pages * 256, n), `after ${pages} pages`);
    cursor = got.next_cursor;
    if (cursor === null) break;
  }
  assert.deepEqual(names, Array.from({ length: n }, (_, i) => `f${i}`));

  wrong.add(600);
  const again = open();
  const first = page(again, null);
  const second = page(again, first.next_cursor);
  assert.equal(second.entries.length, 256);
  assert.throws(() => page(again, second.next_cursor), (err) => /a listing's entry has the name "a\/b"/.test(err.message));
  wrong.clear();
  const taken = open();
  const start = page(taken, null);
  entries.length = 0;
  assert.equal(page(taken, start.next_cursor).entries[0].name, "f256");
});

// A module of many functions, which takes a compiler a good while.
function bigModule(functions) {
  const leb = (n) => {
    const out = [];
    do {
      out.push((n & 0x7f) | (n > 0x7f ? 0x80 : 0));
      n >>>= 7;
    } while (n > 0);
    return out;
  };
  const section = (id, bytes) => Buffer.concat([Buffer.from([id, ...leb(bytes.length)]), bytes]);
  const text = (s) => [s.length, ...Buffer.from(s)];
  // Each function adds and multiplies its local, which no compiler folds away.
  const ops = Array.from({ length: 60 }, (_, i) => [0x20, 0, 0x41, i + 1, i % 2 ? 0x6a : 0x6c, 0x20, 0, 0x73, 0x21, 0]).flat();
  const body = Buffer.from([1, 1, 0x7f, ...ops, 0x0b]);
  const code = Buffer.concat([Buffer.from(leb(body.length)), body]);
  return Buffer.concat([
    Buffer.from([0, 0x61, 0x73, 0x6d, 1, 0, 0, 0]),
    section(1, Buffer.from([1, 0x60, 0, 0])),
    section(3, Buffer.from([...leb(functions), ...new Array(functions).fill(0)])),
    section(5, Buffer.from([1, 0, 1])),
    section(7, Buffer.from([2, ...text("_start"), 0, 0, ...text("memory"), 2, 0])),
    section(10, Buffer.concat([Buffer.from(leb(functions)), ...new Array(functions).fill(code)])),
  ]);
}

// An async call gives its promise back before its module is read and compiled, which a worker
// does, so a server goes on serving meanwhile. What the caller passed is read at the call: a
// change to it after changes nothing. A blocking call takes the whole compile, which says how
// long a call that compiled here would hold the thread.
testCase("an_async_call_gives_its_promise_back_before_its_module_is_compiled", async () => {
  const wasm = bigModule(4000);
  const file = path.join(tmpWasmDir, "big.wasm");
  fs.writeFileSync(file, wasm);
  const store = catalogStore("big", (dir) => [catalogEntry(dir, "big", "", false, false, "plain", wasm)]);
  const calls = {
    "runWasmAsync, bytes": (wv) => wv.runWasmAsync(wasm, ["big"]),
    "runWasmAsync, a path": (wv) => wv.runWasmAsync(file, ["big"]),
    runAsync: (wv) => wv.runAsync("big", []),
  };
  try {
    const started = performance.now();
    assert.equal(storeFront(store).run("big", []).exitCode, 0);
    const blocking = performance.now() - started;
    for (const [what, call] of Object.entries(calls)) {
      const wv = storeFront(store);
      const at = performance.now();
      let returned;
      const { value, longest } = await longestHold(() => {
        const promise = call(wv);
        returned = performance.now() - at;
        return promise;
      });
      assert.equal(value.exitCode, 0, what);
      assert.ok(returned < blocking / 4, `${what}: returned after ${returned} ms, a blocking run took ${blocking} ms`);
      assert.ok(longest < blocking / 2, `${what}: held the thread ${longest} ms, a blocking run took ${blocking} ms`);
    }
  } finally {
    fs.rmSync(store.dir, { recursive: true, force: true });
  }

  const wv = freshFront();
  const bytes = Buffer.from(loadWasm("env_print"));
  const env = { A: "1" };
  const args = ["env"];
  const run = wv.runWasmAsync(bytes, args, { env });
  bytes.fill(0);
  env.A = "2";
  args.push("more");
  assert.equal((await run).stdout.toString(), "A=1\n");
});

// A run that a worker starts is refused as one that starts here is: a module that does not
// compile, one that is over a limit, a file that is not there, and a program not in the store,
// each with its code and words, by the call's promise.
testCase("a_run_a_worker_starts_is_refused_in_the_same_words", async () => {
  const wv = freshFront();
  const missing = path.join(tmpWasmDir, "no-such.wasm");
  const good = loadWasm("exit_code");
  const rows = {
    "not a module": [["runWasm"], Buffer.from("not wasm"), ["m"]],
    "over a limit": [["runWasm"], good, ["m"], { maxWasmBytes: 8 }],
    "a missing file": [["runWasm"], missing, ["m"]],
    "a program not downloaded": [["run"], "jq", ["."]],
    "a wrong option": [["runWasm"], good, ["m"], { cwd: "relative" }],
  };
  for (const [what, [[name], ...args]] of Object.entries(rows)) {
    let here;
    assert.throws(() => wv[name](...args), (err) => {
      here = err;
      return true;
    });
    const there = await wv[`${name}Async`](...args).then(() => assert.fail(`${what}: not refused`), (err) => err);
    assert.deepEqual([there.code, there.message], [here.code, here.message], what);
    assert.equal(there.cause?.code, here.cause?.code, what);
    assert.ok(Object.values(ERROR_CODES).includes(there.code), `${what}: ${there.code}`);
  }
});

await main();
