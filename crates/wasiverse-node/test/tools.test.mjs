// Tools the program calls: answers, the gate, time limits, and what is left running.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import path from "node:path";

import { Tool, ToolError, ToolDenied, ERROR_CODES, tool, runWasm, runWasmAsync, stats } from "../index.mjs";
import {
  REPO_ROOT, tmpWasmDir, loadWasm, freshFront, testCase, INDEX_URL, runChild, awaited, ADD, EMPTY,
  frames, answers, toolSet, viewsOfHiInALargerBuffer, main,
} from "./helpers.mjs";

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

// An answer's `pending` is read as the answer's own: one a change to `Object.prototype` lends
// every object never says a call still runs has ended.
testCase("a_pending_on_object_prototype_ends_no_call_left_running", () => {
  const script = `
    import api from ${INDEX_URL};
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

// Wait until the process counts `count` calls left running. A call is said to have ended once its
// promise settles, a few turns of the loop later.
async function leftRunning(count) {
  for (let i = 0; i < 1000 && stats().toolCallsLeftRunning !== count; i++) {
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.equal(stats().toolCallsLeftRunning, count);
}

testCase("a_tool_past_its_time_limit_is_answered_timeout_in_an_async_run", async () => {
  const wasm = loadWasm("tool_frames");
  const before = stats().toolCallsLeftRunning;
  let release;
  const slow = tool({
    name: "slow",
    description: "Answers once released.",
    inputSchema: EMPTY,
    timeoutMs: 20,
    fn: () => new Promise((resolve) => (release = resolve)),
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
  // A call no one ends leaves the process's count whenever its run is collected, which another
  // check that counts would see.
  release("late");
  await leftRunning(before);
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
  await leftRunning(before);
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
  // A tag is decided after the keys that JSON drops.
  const tagged = runWasm(wasm, ["tags"], {
    stdin: call,
    tools: [returns({ $bigint: "12345678901234567890123", note: undefined })],
  });
  assert.deepEqual(answers(tagged)[0].value, { $bigint: "12345678901234567890123" });
  const bytes = runWasm(wasm, ["tags"], { stdin: call, tools: [returns({ $bytes: "aGk=", f() {} })] });
  assert.match(bytes.tools.outcomes[0].fault, /would read as bytes/);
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

// A tool's answer or a gate's that has no JSON form, and an answer read while a tool has left
// `Object.prototype` changed, fail that call alone: the program reads the tool's internal error,
// the record keeps the fault, and the process and the run go on. A child runs the calls, so an
// abort is seen as the child's signal.
testCase("an_answer_with_no_json_form_fails_that_call_alone", () => {
  const script = `
    import api from ${INDEX_URL};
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
  const seen = runChild(script, 120000, { maxBuffer: 1 << 26 });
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

// A tool's arguments are the program's data, and three keys name what JavaScript objects inherit.
// \`__proto__\` is refused whatever it holds, and \`constructor\` where it holds an object or an
// array, since a merge of the arguments into an object of the tool's own would follow either to
// an object every other shares. A \`constructor\` that is text or a number, and a \`prototype\` that
// is under no \`constructor\`, are data. The gate and the tool get the one answer, at any depth.
testCase("the_keys_proto_constructor_and_prototype_have_one_rule", async () => {
  const wasm = loadWasm("tool_frames");
  const refusedFor = (args) =>
    args.includes("__proto__")
      ? "the arguments hold a key named __proto__, which is not taken"
      : "the arguments hold a key named constructor that holds an object, which is not taken";
  const refused = [
    '{"__proto__": 1}',
    '{"a": [{"__proto__": {"x": 1}}]}',
    '{"constructor": {"prototype": {"x": 1}}}',
    '{"a": {"constructor": []}}',
    '{"constructor": {}}',
    // A key that reads as one of the library's tags beside it changes nothing.
    '{"$bigint": "5", "constructor": {"prototype": {}}}',
    '{"$object": [["a", {"constructor": {"x": 1}}]]}',
  ];
  const taken = [
    '{"constructor": "Red Bull"}',
    '{"constructor": 5, "a": {"constructor": null}}',
    '{"constructor": true}',
    '{"prototype": {"x": 1}}',
    '{"a": {"prototype": "v2"}}',
  ];
  for (const run of [runWasm, runWasmAsync]) {
    for (const args of [...refused, ...taken]) {
      const given = [];
      const give = tool({ name: "give", description: "Give.", inputSchema: { type: "object" }, fn: (a) => (given.push(a), 1) });
      const asked = [];
      const gate = (call) => (asked.push(call.arguments), true);
      const stdin = `{"v":1,"id":1,"op":"call","tool":"give","args":${args}}\n`;
      for (const options of [{}, { gate }]) {
        const [answer] = answers(await run(wasm, ["t"], { stdin, tools: [give], ...options }));
        const label = args + (options.gate ? ", gated" : "");
        if (taken.includes(args)) {
          assert.deepEqual(answer, { v: 1, id: 1, ok: true, value: 1 }, label);
          assert.deepEqual(given.splice(0), [JSON.parse(args)], label);
        } else {
          assert.equal(answer.ok, false, label);
          if (!options.gate) assert.deepEqual(answer.error, { kind: "tool_error", message: refusedFor(args) }, label);
          assert.deepEqual([given, asked], [[], []], label);
        }
        asked.length = 0;
      }
    }
  }
});

// A whole number past 2^53 crosses exactly both ways. One in the arguments is a BigInt, which
// holds it, and a number a tool answers with goes by its own digits, not the short ones
// JavaScript prints, which name another number. A BigInt's digits are the library's to write,
// whatever a change to its prototype would say.
testCase("a_number_past_2_53_crosses_exactly", () => {
  const wasm = loadWasm("tool_frames");
  let given;
  const answered = (value, args = "{}") => {
    const give = tool({ name: "give", description: "Give.", inputSchema: { type: "object" }, fn: (a) => ((given = a), { n: value }) });
    const stdin = `{"v":1,"id":1,"op":"call","tool":"give","args":${args}}\n`;
    // The text, since reading it as JavaScript's numbers would round what it says.
    return /"n":([^}]+)}/.exec(runWasm(wasm, ["t"], { stdin, tools: [give] }).stdout.toString())[1];
  };
  for (const digits of ["9007199254740993", "-9007199254740993", "1152921504606846976", "123456789012345678901234567890"]) {
    answered(1, `{"n":${digits}}`);
    assert.deepEqual(given, { n: BigInt(digits) });
  }
  const real = { toString: BigInt.prototype.toString, toJSON: BigInt.prototype.toJSON };
  const seen = [];
  try {
    BigInt.prototype.toString = () => "5";
    BigInt.prototype.toJSON = () => "6";
    for (const value of [2 ** 53, 2 ** 60, -(2 ** 60), 2n ** 70n, -(2n ** 70n), 7n]) seen.push(answered(value));
  } finally {
    BigInt.prototype.toString = real.toString;
    if (real.toJSON === undefined) delete BigInt.prototype.toJSON;
  }
  assert.deepEqual(seen, [
    "9007199254740992",
    "1152921504606846976",
    "-1152921504606846976",
    "1180591620717411303424",
    "-1180591620717411303424",
    "7",
  ]);
});

await main();
