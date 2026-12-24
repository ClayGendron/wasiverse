# Node and Bun

This is the reference for `wasiverse` in Node and Bun, the package that runs [the catalog's programs](programs.md) and WebAssembly files of your own. Each section shows one part of the package with a tested example, and the tables at the end list every name it exports.

## Install

`npm install wasiverse` installs the package, with its own TypeScript types, as [Install](install.md#node-and-bun) shows. It works the same in Node and in Bun.

## Download, Then Run

A program is downloaded once and kept in [the store](store.md#the-store). `download` fetches programs, checks every file against the SHA-256 its release pins, and makes no request for a file already checked. `run` and `runAsync` never download.

```js
import { download, runAsync } from "wasiverse";

await download(["jq"]);
const done = await runAsync("jq", ["-n", "[1,2]|add"]);
process.stdout.write(done.stdout);
```

```text
3
```

`runAsync` takes the program's name, its arguments, and an options object. It runs the program off the JavaScript thread and resolves to a `Completed`, the result of a finished run. `run` is the same call, and it blocks.

A program that is not downloaded throws an error whose code is `ERR_WASIVERSE_NOT_DOWNLOADED`. Its message names the command that fetches it. A download that cannot reach a file, or cannot write it to the store, throws an error whose code is `ERR_WASIVERSE_DOWNLOAD_FAILED`. Its message names the file and the reason.

A program reads standard input from `stdin`, a string, a `Buffer`, or a `Uint8Array`, and its environment from `env`.

```js
import { run } from "wasiverse";

// run blocks, and runAsync does not
const code = "import sys\nfor line in sys.stdin:\n    print(line.strip().upper())";
const done = run("python", ["-c", code], { stdin: "east\nwest\n" });
process.stdout.write(done.stdout);
```

```text
EAST
WEST
```

`onOutput` receives each piece of output while the program runs, as `{ stream, data, truncated }`. `stream` is `"stdout"` or `"stderr"`, `data` is a `Buffer`, and `truncated` is `true` where the stream reached its limit. An `onOutput` that throws does not fail the run, and nothing tells you of the throw. It is called no more, and the result holds the output as ever. Catch what your callback may throw inside it. `signal` takes an `AbortSignal`. A run it stops reports `stopped` as `"cancelled"`, one of [every value of `stopped`](results.md#every-value-of-stopped). A blocking `run`, `runWasm`, or session `run` stops at once for a signal already aborted. `run`, `runWasm`, and a session's `run` hold JavaScript's thread until they return. While they run, only your own code can abort the signal, inside a call the library makes to it, such as a mount's function. The run sees that abort once your call returns, and then makes no call to your mounts but a close with `commit` false for each file still open. A signal aborted any other way, such as by a timer, cannot fire until the run has returned, and does not stop it. Use the async call for that. In `runAsync`, a call that the signal or the time limit cuts short is awaited for a second more, as [When a Session Ends](results.md#when-a-session-ends) says. A mount whose call does not settle by then is called no more.

## Grants and Limits

`grants` gives a program folders from your machine, as [Grants](sandbox.md#grants) explains. Each grant names the folder on your machine, `hostPath`, and where the program sees it, `sandboxPath`. It is read-only unless `writable` is `true`. Every limit is an option of the call. In this example, `data/sales.csv` holds a header line and two rows, `east,165` and `west,80`.

```js
import { runAsync } from "wasiverse";

const code = `
rows = open("/data/sales.csv").read().splitlines()[1:]
total = sum(int(row.split(",")[1]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print(total)
`;
// data is read-only, out is writable
const grants = [
  { hostPath: "data", sandboxPath: "/data" },
  { hostPath: "out", sandboxPath: "/out", writable: true },
];
const limits = { timeoutMs: 10_000, maxFuel: 5_000_000_000, maxMemoryBytes: 512 << 20 };
const done = await runAsync("python", ["-c", code], { grants, ...limits });
process.stdout.write(done.stdout);
```

```text
245
```

`timeoutMs` is a time limit in milliseconds, `maxFuel` a compute limit in instructions, and `maxMemoryBytes` a memory limit. `cwd` names the folder the program starts in. [Limits](sandbox.md#limits) gives each default and what a program sees at each limit.

## Mounts

A mount is a folder whose files come from your code. `new Mount(source, sandboxPath)` serves one at the path where the program sees it. Its `source` is the mount's provider. A provider that serves by path is an object with three functions.

- `stat(path)` returns a `Stat`, `{ kind, size, mtimeNs }`, where `kind` is `"file"` or `"dir"` and must be given. The size and the time are 0 when left out. Any other key, a `null` size or time, or a size of 2^63 or more, is your mount's fault, as Python's `Stat` refuses them. So is a `stat` that returns `null`. The stat is a plain object, read by the keys it holds as its own, as JSON would carry it. An object that is not plain, such as a class's, is your mount's fault, and a key that is a symbol or is not enumerable is ignored. A key its prototype or a change to `Object.prototype` gives is never read.
- `list(path)` returns the folder's entries, an array of `{ name, kind }`, each read as a stat is, with no other key. A name is the file's own, once in the listing. One that is empty, `.`, `..`, holds a `/` or a NUL, holds a lone surrogate, which is not text, or is past 255 bytes, is your mount's fault, and so is `null` for the listing, or an array with a hole. The library reads the array when you return it, and checks its entries as the program reads the folder, so a bad entry far into a long listing is the fault of a later read.
- `read(path)` returns the file's bytes, as a `Buffer` or a string. A string is always the file's text. A `Buffer` is read where it is and not copied. So do not change or transfer one while a program may have the file open, or return a copy.

Paths are relative to the mount and begin with `/`. A function that returns an `Errno`, or throws an error whose `code` is one or its name, gives the program that error, so `Errno.ENOENT` is a missing file. Each `Errno` is a value of its own, so a string you return is never taken for one. Any other error is a fault. The program gets `EIO`, and the result's `files` records the fault. A `code` that is a number, such as 13, names no errno and is your mount's fault, where Python's `OSError(13, ...)` is EACCES. An `Errno` from another copy of the library in the same process, such as one a provider package or a bundle carries, is that error too. A structured clone of one, or an object that looks like one, is not, and is your mount's fault, with a reason that says so. A JSON copy of one is the text of its name. From `read` it is the file's text, and from any other function it is your mount's fault, with a reason that says it is not an `Errno`. Where an errno may have crossed such a copy, throw an error whose `code` is its name, which works from any copy. `stat` answers `"dir"` for every folder your paths imply, even where a flat store keeps no entry for it. Otherwise a program's `..` and `chdir` there fail.

```js
import { Errno, Mount, run } from "wasiverse";

const REPORTS = { "/q1.txt": "revenue 3632\n", "/q2.txt": "revenue 3606\n" };

// a read-only folder served from an object
const reports = {
  stat(path) {
    if (path === "/") return { kind: "dir" };
    if (!(path in REPORTS)) throw Object.assign(new Error(path), { code: Errno.ENOENT });
    return { kind: "file", size: Buffer.byteLength(REPORTS[path]) };
  },
  list(path) {
    return Object.keys(REPORTS).map((key) => ({ name: key.slice(1), kind: "file" }));
  },
  read(path) {
    return REPORTS[path];
  },
};

const code = `
import os
for name in sorted(os.listdir("/reports")):
    print(name, open("/reports/" + name).read().strip())
`;
const done = run("python", ["-c", code], { mounts: [new Mount(reports, "/reports")] });
process.stdout.write(done.stdout);
```

```text
q1.txt revenue 3632
q2.txt revenue 3606
```

A writable mount, `new Mount(source, path, { writable: true })`, also takes `write`, `mkdir`, `remove`, `rmdir`, and `rename`. One without them all is refused when the `Mount` is made, with `ERR_WASIVERSE_INVALID`. `write`, `mkdir`, `remove`, `rmdir`, and `rename` return nothing, `undefined` or `null`, or an `Errno`. Any other value is your mount's fault, and the program gets `EIO`, so it is never told of a change your store may not have made. Your change may still stand in your store, though the program was told it failed, and the fault's reason says so. An arrow function whose body is the change, such as `(p, d) => files.set(p, d)`, returns what the change returns, here the `Map`. Give it a block body. A writable mount takes its source as a `WritableFileProvider`, so TypeScript refuses a class whose `write` returns that `Map` where the mount is made. A store that cannot rename, such as an object store, returns `Errno.EXDEV` from `rename`, as across two disks. A program's `os.rename` then fails with EXDEV, and Python's `shutil.move` copies the file and removes the old one instead. A call that Linux refuses, such as a file made under a file or a folder renamed onto a file, reaches none of them, and the program gets Linux's errno. To learn it, each call first asks `stat`, and `list` where a folder must be empty. An open that creates or empties a file writes the empty file at once. The program's other writes are held in your process's memory, up to `maxStagedBytes`. They reach `write` when the program closes or syncs the file. Those to a file still open reach it when the program exits or a session's turn ends. A write or a cut costs the parts of the file it touches, in pieces of 64 KiB, whatever the file's size. A file the program changes may take up to twice its size, since the bytes it had stay in memory beside the parts written since. A file cut to less than half its size gives the rest of that memory back. Each sync the program makes hands `write` the whole file. A sync after a change copies the file at most once, and one with no change since the last copies nothing. In an async run the copy is made a mebibyte at a time, and the event loop runs in between. A program that loops over a growing file, and writes a little and syncs each time, still pays a copy at every pass, and it may reach its time limit long before `maxStagedBytes`. `write` is given the file's bytes as a `Buffer` of its own, which the library does not change afterwards, so you may keep it. Each `Buffer` the library gives your code, from a mount, a tool, a host call, or the output, holds those bytes alone and shows no other memory. Do not change it yourself, since until the program closes the file it may still read those bytes. If you transfer it to another thread before then, the next call that needs the bytes is your mount's fault, with a reason that names the file. A stop at a limit throws those away, and leaves an emptied or new file empty. [Mounts](sandbox.md#mounts) gives every rule, the same in Python. The functions may return promises in `runAsync`. `run`, a session's `run`, and `close()` cannot wait for one. There a function that returns a promise fails its call as your mount's fault, whichever function it is, and the library catches the promise's rejection, so it never ends your process. Any other object with a `then` function fails its call the same way, and its `then` is never called. In `run` and a session's `run` the time limit does not stop a function of yours that is still answering. The program is stopped once it returns, so a function's own time is yours to bound. In `runAsync`, a call whose promise has not settled when the `signal` aborts or the time limit passes is awaited for a second more. An answer that comes within that second is kept, and the record says what your mount took. A mount whose call does not settle by then is called no more, as [When a Session Ends](results.md#when-a-session-ends) says. So a mount is not asked for its next call while an earlier one is pending. A time limit that passes, or a signal that aborts, as a session's turn hands its open files over stops the turn too, and the session ends `timeout` or `cancelled`. A call that does not settle within the second is a fault in the record. Its promise may still settle later and the write reach your provider, so treat such a call as one that may have finished. The result's `files` records the run's file calls, the calls your functions failed, and the writes that did not reach them, as [the file record](sandbox.md#the-file-record) says.

Two other providers need no functions of this shape. `new MemorySource(files, dirs)` serves files from memory, by path, with empty folders. `files` is a plain object, each of its own string keys a file whether or not it is enumerable, or a `Map` whose keys are strings, and `dirs` is any iterable of paths but a string. Anything else is refused by name, and so is a `Uint8Array` with no bytes to read: one whose memory was detached, or one past the end of a resizable buffer that shrank. An object of yours is never taken for one, whatever its properties. A name the mount would lose is refused when the source is made, and so is text or a name with a lone surrogate. A name whose path is too long for a program to open is refused when a run or a session starts with it mounted. The bytes are copied when the source is made, and the files count against `maxStagedBytes`, as [Memory Sources](sandbox.md#memory-sources) says. `{ handle(request) }` answers every file call by open handle, for code that keeps its own file table.

A handle provider gets each request in the form Rust's `FsRequest` takes in JSON. [Provider Requests](provider-requests.md) lists every request with its fields and its answers. The request is an object with one key, the operation's name, such as `Open`, `ReadAt`, `Write`, `Close`, `StatPath`, or `ReaddirPage`. Its value holds the operation's fields by their Rust names, such as `{ ReadAt: { mount_id, handle, offset, max_bytes } }`. A write's bytes, the `data` of `Write`, come as a `Buffer` of its own. The function returns the matching [`FsReply`](https://docs.rs/wasiverse/latest/wasiverse/enum.FsReply.html) in the same form, such as `{ Opened: { handle, stat } }`. A provider by handle answers a call that carries no value, such as `close` or `sync`, by returning nothing, `"Unit"`, or an `Errno`, and any other value is a fault whose change may stand. It answers a write with `{ Written: n }`, from 0 to the bytes it was given. Nothing, for a request whose answer carries a value, is a fault whose reason names the answer the request takes. A stat it gives holds the keys of the engine's `FileStat` alone, and any other key, such as `kind` or `mtimeNs`, is a fault that names it. It answers a request that carries a value back with that request's one variant, or an `Errno`, as `HandleFileProvider` in the library's types lists them. A read answers `{ Bytes: bytes }`, the bytes a `Buffer`, a `Uint8Array`, or an array of byte values, and a link's target and a listing's names are text. Another variant, or a key that a stat, an `Opened`, a `DirPage`, or a listing's entry does not take, is your mount's fault, whose reason names what came. It may return a promise in `runAsync`. In a blocking call a promise from any provider is that call's fault, and its rejection is caught. To fail a request, return an `Errno`, or throw an `Error` whose `code` names an errno, such as `"ENOENT"`. Any other error reaches the program as `EIO`, and the file record counts it as a fault. The handle form is for code that keeps its own file table. A provider by path suits most code.

Every number your provider answers with is a count from 0 to 2^64 - 1. These are a stat's `size` and `mtimeNs`, the numbers of a handle provider's `FileStat`, an open's handle, a write's length, and a listing's inode numbers. Give a whole number up to 2^53 - 1, or a `BigInt` up to 2^64 - 1. A time in nanoseconds since 1970 is past 2^53, so give it as a `BigInt`. An open's handle is a number up to 2^53 - 1, since every later request names the file by it. A `BigInt` handle is your provider's fault, with a message that says a handle must be a number. Each field of a request a handle provider receives has one type whatever its size, the same in a turn and at a session's close. A time is always a `BigInt`. A handle, an offset, a size, a length, and a count of entries are always numbers. A read past 2^53 - 1 reads nothing, and a write or a cut past it fails with `EFBIG`, before your provider is called. `FileRequest` in the library's types lists every request and the type of each field. Any other value, such as a fraction, `NaN`, a string, or a whole number past 2^53 - 1 that a number cannot hold exactly, is your provider's fault, whose reason names the field and what came. So is an array of bytes with a hole, which is no byte, not a zero, and any answer or thrown error the library cannot read, such as a getter or a proxy that throws. The call it answered fails with EIO and is recorded as a fault, and the run or the session goes on.

## Tools

A tool is a function of your application that code in the program can call by name. `tool` makes one from its name, a description, the JSON Schema of its arguments, and the function. Pass tools in `tools`. A `gate` function sees each call first, and returning `false` denies it.

```js
import { runAsync, tool } from "wasiverse";

const INVOICES = [
  { region: "EMEA", amount: 1200, overdue: true },
  { region: "EMEA", amount: 800, overdue: false },
  { region: "APAC", amount: 450, overdue: true },
  { region: "EMEA", amount: 300, overdue: true },
];

const listInvoices = tool({
  name: "list_invoices",
  description: "List the invoices of a region.",
  inputSchema: {
    type: "object",
    properties: { region: { type: "string", description: "The region's name." } },
    required: ["region"],
  },
  fn: ({ region }) => INVOICES.filter((row) => row.region === region),
});

const code = `
from host import tools

overdue = [row for row in tools.list_invoices("EMEA") if row["overdue"]]
print(len(overdue), "overdue,", sum(row["amount"] for row in overdue), "owed")
`;

// the gate sees each call first and may deny it
const gate = (call) => call.tool.name === "list_invoices";
const done = await runAsync("python", ["-c", code], { tools: [listInvoices], gate });
process.stdout.write(done.stdout);
for (const o of done.tools.outcomes) console.log(o.op, o.tool, o.outcome);
```

```text
2 overdue, 1500 owed
list null ok
call list_invoices ok
```

wasiverse checks every call's arguments against the schema before your function runs. The function may return a value or a promise. A sync run such as `run` cannot wait for a promise, and the program reads the call as failed. The result's `tools` records every call the program made, including the listing of the tools.

An argument arrives as JSON does, with two additions. An integer too large for a JavaScript number arrives as a `BigInt`, and bytes arrive as a `Buffer`. Return a `BigInt` or a `Buffer` to send them back. A value JSON cannot carry, such as `NaN`, a function, an object that holds itself, or one that holds a value more than 62 levels below it, fails the call, as an error the tool throws does. The 62 levels are the most the [tool protocol](tool-protocol.md) carries, in a result as in a call's `args`. A value's own `toJSON`, or its class's, such as a `Date`'s, gives the value sent. A `toJSON` that every object or every array inherits is never called. A whole-number float such as `2.0` arrives as the number `2`. JavaScript has one number type, and it keeps no mark of a float.

Throw `ToolError` to give the program a message as the tool's error, and `ToolDenied` to deny the call. A call whose arguments hold a key named `__proto__`, or one named `constructor` that holds an object or an array, fails as a `ToolError` before your gate or your function is called. A merge of the arguments in your function could change a prototype that every object shares by either. A `constructor` that is text or a number, and a key named `prototype`, are data and arrive as they are. `timeoutMs` in a tool's spec limits one call in an async run. A call past it is answered as timed out. While four calls are left running past their limits, the run refuses further calls until one ends. [Offer Tools](tools.md) covers the gate, the record, and the pattern of one program that calls several tools. [Calling Tools From a Program](programs.md#calling-tools-from-a-program) shows the call in each program that has tools.

## Results and Figures

`results: true` keeps Python's results in the `Completed`. `value` is the value of the last expression, and `displays` holds what each `display()` showed. Each is a `Display`, whose `data` maps a MIME type to its content. With it, `figures: true` adds a display for each figure shown. An `image/png` is a `Buffer`, and every other type is a string.

```js
import { run } from "wasiverse";

const code = "display('east')\n165 + 80";
const done = run("python", ["-c", code], { results: true });
console.log(done.value.data["text/plain"]);
console.log(done.displays.map((d) => d.data["text/plain"]));
```

```text
245
[ "'east'" ]
```

The displays share the room `maxOutputBytes` gives, apart from the output streams. A display that does not fit is cut to the room left, and `displaysTruncated` is then `true`. With `maxOutputBytes: null` the displays have no limit either, and each is kept whole, as large as the program's memory can hold. Only the `python` program takes these options. [Get Values and Figures Back](values-and-figures.md) shows them at work.

## Sessions and Snapshots

`openSession` opens a session, one interpreter kept alive across turns. A turn is one piece of code run in the session. `session.run(code)` runs a turn, and `await session.runAsync(code)` runs one without blocking. `session.snapshot()` saves the session's memory, and `openSession(program, { snapshot })` starts a new session from it. Call `session.close()` when you are done. `session[Symbol.dispose]()` closes it too.

```js
import { openSession } from "wasiverse";

// load once, then start each session from the snapshot
const base = openSession("js");
base.run("let total = 40");
const snapshot = base.snapshot();
base.close();

const session = openSession("js", { snapshot });
process.stdout.write(session.run("total + 2").stdout);
session.close();
console.log(session.endedReason);
```

```text
42
closed
```

[A JavaScript session](programs.md#a-javascript-session) gives the rules of a turn in `js`.

`makeSnapshot` makes a snapshot without a session of your own. It runs `{ code }` in a new session. For `python` it can instead import `{ packages }`, a list of names, or every package when the list is `null`. The code cannot call your tools, your `onHostCall`, or a mount you serve, since JavaScript's thread waits for it. A session opened from the snapshot calls the ones it was opened with.

`snapshot.check()` checks that the program that made a snapshot is still in the store with the same files. It checks the store of the `Wasiverse` that made it, and the default store for a snapshot loaded from a file.

```js
import { makeSnapshot, openSession } from "wasiverse";

// run the setup once, in a session of its own
const snapshot = makeSnapshot("js", { code: "const greeting = 'hello'" });
snapshot.check();
console.log(snapshot.origin.program);

const session = openSession("js", { snapshot });
process.stdout.write(session.run("greeting.toUpperCase()").stdout);
session.close();
```

```text
js
HELLO
```

`snapshot.save(path)` writes a snapshot to a file, and `Snapshot.load(path)` reads it back.

A session ends for the reasons [Why a Session Ends](results.md#why-a-session-ends) lists, and [Handle an Ended Session](sessions.md#handle-an-ended-session) shows how to plan for them. `session.close()` does not wait for a running turn. It stops that turn and skips the program's shutdown. A turn that throws while your mount serves its files, as a fault inside the library does, ends the session at once, and your mount keeps only what it had answered, as [When a Session Ends](results.md#when-a-session-ends) says. A turn that was waiting on a tool or a gate rejects with `ERR_WASIVERSE_SESSION_ENDED`. A session with no turn running runs its shutdown at the close, as [Options of a Session](#options-of-a-session) says.

A session whose working directory cannot be entered runs no code. Its first turn ends it, with the program's message as the reason.

```js
import { openSession } from "wasiverse";

const grants = [{ hostPath: ".", sandboxPath: "/work" }];
const session = openSession("js", { grants, cwd: "/work/nowhere" });
try {
  session.run("console.log('ran')");
} catch (err) {
  console.log(err.code);
  console.log(session.endedReason);
}
```

```text
ERR_WASIVERSE_SESSION_ENDED
wasiverse: cannot enter working directory /work/nowhere: No such file or directory
```

[One Session per Conversation](sessions.md#one-session-per-conversation) shows the pattern for an agent.

## Many Calls at Once

`runAsync`, `runWasmAsync`, and a session's `runAsync` share the worker threads of your process. Their programs run in places, one for each processor, at least 2 and at most 16. A program that has computed for 20 milliseconds in one go leaves its place to the next call and goes on beside it, so a few long programs do not hold up the short ones. A call starts only while fewer than twice as many programs as places are at work. One under way waits for a place alone, so it never waits for a long program to end. A call reads its options and returns its promise at once. A worker starts the program, and compiles it where the cache does not hold it, so neither holds JavaScript's thread. Reading the options does hold it, and copies a run's memory files once and its stdin twice. A path provider's file is copied only as the program asks for it. A program that sleeps holds no place. A call waits for a place when it starts, and again after each sleep and each call of a function of yours. `timeoutMs` does not count the wait before the start, of a run or of a session's turn. To bound the whole call, pass `signal: AbortSignal.timeout(ms)`, which ends a call that still waits too, and then compiles nothing for it. A call under way goes ahead of those yet to start. At most 256 calls wait to start at once. One more fails with `ERR_WASIVERSE_RUNTIME`, whose message says the queue is full. Put a limit of your own in front of the calls, such as a fixed number of workers that take the requests in turn. A program that sleeps or waits for a function of yours holds its memory and no place, so the limit can be much higher than the number of processors where many do. A pooled `Wasiverse` also keeps 16 slots, so keep the limit at 16 or fewer with `pooling`. An open session holds its slot between its turns too, so there the limit must count open sessions and not calls.

```js
import { runAsync } from "wasiverse";

// twenty requests, and at most four programs run at once
const requests = Array.from({ length: 20 }, (_, n) => n);
const answers = [];
const limits = { maxMemoryBytes: 256 << 20 };
async function worker() {
  for (let n = requests.shift(); n !== undefined; n = requests.shift()) {
    const done = await runAsync("python", ["-c", `print(${n} * ${n})`], limits);
    answers[n] = done.stdout.toString().trim();
  }
}
await Promise.all(Array.from({ length: 4 }, worker));
console.log(answers.length, "answers, the last", answers[19]);
```

```text
20 answers, the last 361
```

## A WebAssembly File of Your Own

`runWasm` and `runWasmAsync` run a WebAssembly file of your own, from its bytes or its path. The file is trusted to compile, as [The Sandbox](sandbox.md#limits) explains. It starts at `_start` unless `entrypoint` names another place. `"reactor"` calls its `run` export, and any other name calls the export of that name. Neither `signal` nor `timeoutMs` ends the read of a file given by its path, so give a path on a disk, and not a named pipe or a slow network share.

```js
import { runWasm } from "wasiverse";

// start the program at its export named greet
const done = runWasm("greet.wasm", [], { entrypoint: "greet" });
process.stdout.write(done.stdout);
console.log(done.exitCode);
```

```text
hello from greet
0
```

An empty `entrypoint` is refused before the file is read. A catalog program starts where its catalog says, and refuses `entrypoint`.

## A Store of Your Own

The functions above use the default store, `$WASIVERSE_STORE` or your platform's folder for it, and the default compile cache, as [The Store and the Cache](store.md#the-store) says. `Wasiverse` holds a store and a cache of your choosing, and offers every function above as a method.

```js
import { Wasiverse } from "wasiverse";

// this application's programs and compiled code, in folders of its own
const wv = new Wasiverse({ store: "programs", cacheDir: "cache" });
await wv.download(["jq"]);
const done = await wv.runAsync("jq", ["-n", "[3,4]|add"]);
process.stdout.write(done.stdout);
```

```text
7
```

`new Wasiverse()` takes `store`, `cacheDir`, `disableCache`, `pooling`, and `trustCopiedCache`. A pooled `Wasiverse` keeps 16 slots ready, each for a run or an open session of at most 1 GiB. `trustCopiedCache: true` loads a cache copied from another folder or host, which is otherwise compiled again. Copy only a cache you made, as [Run in Production](production.md#the-store-and-the-cache) explains. A cache folder that others can open is not used, and the first such refusal emits one `WasiverseWarning` with the code `WASIVERSE_CACHE_NOT_USED`.

## Errors

Every error the package throws has a `code`, and its message is the library's own. `ERROR_CODES` holds the codes by name.

```js
import { ERROR_CODES, run } from "wasiverse";

try {
  run("nope");
} catch (err) {
  console.log(err.code);
  console.log(err.code === ERROR_CODES.UNKNOWN_PROGRAM);
}
```

```text
ERR_WASIVERSE_UNKNOWN_PROGRAM
true
```

| Code | When |
|---|---|
| `ERR_WASIVERSE_UNKNOWN_PROGRAM` | No program in the catalog has the name |
| `ERR_WASIVERSE_NOT_DOWNLOADED` | The program is in the catalog and not in the store, or its files do not match their pins |
| `ERR_WASIVERSE_DOWNLOAD_FAILED` | A download could not reach a program's file, or could not write it to the store |
| `ERR_WASIVERSE_NOT_SUPPORTED` | The program has no sessions, snapshots, tools, or package listing |
| `ERR_WASIVERSE_SESSION_ENDED` | A turn on a session that has ended |
| `ERR_WASIVERSE_SESSION_BUSY` | A turn or a snapshot asked of a session while a turn is running or a snapshot is being made. Once a close is under way, the session throws `ERR_WASIVERSE_SESSION_ENDED` instead |
| `ERR_WASIVERSE_SNAPSHOT_MISMATCH` | A snapshot given to another program, or to a program whose files changed |
| `ERR_WASIVERSE_SNAPSHOT_FAILED` | A snapshot the program could not take |
| `ERR_WASIVERSE_TOOL_ERROR` | Thrown by your tool or gate as a `ToolError`. The program reads it, and the call does not fail |
| `ERR_WASIVERSE_TOOL_DENIED` | Thrown by your tool or gate as a `ToolDenied`. The program reads it as a denial, and the call does not fail |
| `ERR_WASIVERSE_INVALID` | A wrong argument or option |
| `ERR_WASIVERSE_INVALID_STATE` | A call at the wrong moment, such as a step of a run that has ended |
| `ERR_WASIVERSE_INVALID_GRANT` | A grant, a mount, or a working directory that is refused |
| `ERR_WASIVERSE_DISALLOWED_IMPORT` | A WebAssembly file that imports what the sandbox does not offer |
| `ERR_WASIVERSE_POOL_EXHAUSTED` | A pooled `Wasiverse` with every slot in use |
| `ERR_WASIVERSE_PROTOCOL` | A program that broke the protocol with its host |
| `ERR_WASIVERSE_RUNTIME` | Any other failure |
| `ERR_WASIVERSE_UNSUPPORTED_PLATFORM` | Loading the package on a platform with no native package. The message lists the supported platforms |
| `ERR_WASIVERSE_NATIVE_PACKAGE_MISSING` | A platform package that is not installed |

The package and its platform package go together, at one version. Loading the package beside a platform package of another version throws `ERR_WASIVERSE_RUNTIME`, in words that name both versions.

A fault inside the library throws `ERR_WASIVERSE_RUNTIME` and ends the run or the session it happened in. Your process goes on. A call also fails with `ERR_WASIVERSE_RUNTIME`, and runs no program code, when your process put its own handler on a signal such as `SIGSEGV` after the engine started. A fault in a program could reach that handler and end or hang the process. The engine starts at `new Wasiverse()`, or at the first call such as `catalog()` of the functions the package exports. Install your handler before that, and the engine passes it every fault that is not a program's.

`ToolError` and `ToolDenied` carry the codes `ERR_WASIVERSE_TOOL_ERROR` and `ERR_WASIVERSE_TOOL_DENIED`. A `ToolDenied` is a `ToolError` that the program reads as a denial. Your tool or gate throws them. The program receives them, and the call does not fail.

An error of `SESSION_ENDED` also has `reason`, why the session ended, such as `closed`, `idle`, or `quit`. An error of `SNAPSHOT_FAILED` also has `reason` and `completed`, the output of the code that ran for the snapshot, or `null` when no code ran. [The Result](results.md#the-result) says how to read a program that fails, since its failure is not an error. [Errors in Every Library](results.md#errors-in-every-library) gives these codes beside the other libraries' errors.

## Reference

### Functions

| Function | What it does |
|---|---|
| `download(names, { fromDir })` | Downloads programs and checks each file, and resolves to a `DownloadedFile` for each. With `fromDir`, it reads a release's files from that folder |
| `run(program, args, options)` | Runs a program and returns a `Completed` |
| `runAsync(program, args, options)` | The same, off the JavaScript thread, as a promise |
| `runWasm(wasm, args, options)` | Runs a WebAssembly file of your own, from its bytes or its path |
| `runWasmAsync(wasm, args, options)` | The same, as a promise |
| `openSession(program, options)` | Opens a session |
| `makeSnapshot(program, from, options)` | Makes a `Snapshot` from a `SnapshotFrom`, in a session of its own that takes the options of a session |
| `tool(spec)` | Makes a `Tool` from a `ToolSpec` |
| `packages(program)` | Lists a program's packages. Only `python` has a listing |
| `catalog()` | Lists every program |
| `manual(name)` | Returns a program's manual, or `null` for an unknown name |
| `stats()` | Returns the process's counters, as `Stats` |
| `deterministic(seed)` | Returns every field of `determinism` fixed for a 32-byte seed, the same preset the other libraries give |

### Options of a Run

`run` and `runAsync` take these options, a `RunOptions`. The last two columns say which of them `openSession` and `runWasm` take too.

| Option | What it does | Default | Session | `runWasm` |
|---|---|---|---|---|
| `stdin` | What the program reads on standard input, a `Buffer`, a `Uint8Array`, or a string | none | no | yes |
| `env` | The program's environment | empty | yes | yes |
| `grants` | Folders of your machine, each a `Grant` | none | yes | yes |
| `mounts` | Folders served from memory or by your code, each a `Mount` | none | yes | yes |
| `cwd` | The folder the program starts in | `/` | yes | yes |
| `root` | A writable folder the program sees as `/`, given as its path, or `true` for a private one, as [A Folder as `/`](sandbox.md#a-folder-as) explains. For a file URL, pass `fileURLToPath(url)` | `false` | yes | yes |
| `timeoutMs` | Time limit, in milliseconds, or `null` for none | 60,000 | yes | yes |
| `maxFuel` | Compute limit, in instructions | none | yes | yes |
| `maxMemoryBytes` | Memory limit | 1 GiB | yes | yes |
| `maxOutputBytes` | Bytes kept of each output stream | 16 MiB | yes | yes |
| `outputKeep` | Keep the `"head"` or the `"tail"` of long output | `"head"` | no | yes |
| `maxFileCalls` | File-call limit | 10,000 | yes | yes |
| `maxOpenFiles` | Limit on files open at once | 1,024 | yes | yes |
| `maxStagedBytes` | Bytes the memory mounts hold together, and apart, the bytes your path handlers' open files hold in your process's memory | 64 MiB, or `maxMemoryBytes` if smaller | yes | yes |
| `tools` | Tools the program may call | none | yes | yes |
| `gate` | Your function that sees each tool call first, as a `ToolCall` | none | yes | yes |
| `maxToolRequests` | Limit on tool requests | 1,000 | yes | yes |
| `maxToolRequestBytes` | Limit on the bytes of all tool requests in a run | 16 MiB | yes | yes |
| `onHostCall` | Your function that answers each host call. It takes the request the program sends through its import as a `Buffer` and returns the answer, as [the tool protocol](tool-protocol.md#one-import-two-layers) describes. In `runAsync` it may return a promise, and one that has not settled at the time limit stops the run `timeout` | none | yes | yes |
| `maxHostCallBytes` | Size limit of one request to `onHostCall` | 1 MiB | yes | yes |
| `onOutput` | Receives each piece of output as it is written, as an `OutputChunk` | none | no | yes |
| `signal` | An `AbortSignal` that stops the run. One aborted before the run starts stops it before any of its code runs. `run` and `runWasm` hold JavaScript's thread, so while they run only your own code, in a call the library makes to it, can abort it. `runAsync` and `runWasmAsync` see any abort | none | no | yes |
| `snapshot` | A `Snapshot` to start from, and [a run can start from one of `python` alone](run-or-session.md) | none | yes | no |
| `determinism` | Seeds random bytes and fixes clocks for repeatable runs, as `Determinism` | none | yes | yes |
| `results` | Keep Python's last value and its displays in the `Completed` | `false` | yes | yes |
| `figures` | With `results`, add a display for each figure shown | `false` | yes | yes |
| `importPath` | Folders the Python program imports from | none | yes | no |
| `localImports` | Let a Python script import the files beside it | `false` | yes | no |

Every options object, and every one inside it, must be a plain object, made with `{}` or with no prototype. A class's instance, an object made from another, a `Map`, or bytes are refused by name, with `ERR_WASIVERSE_INVALID`. One made in another realm, such as a `vm` context, is taken as one made here, and so is an array. An option the call does not take is refused, by name, with `ERR_WASIVERSE_INVALID`. So is a key a grant, a tool, `determinism`, or `makeSnapshot`'s source does not take. `run` and `openSession` refuse `entrypoint` and `allowHostCall` this way, since only a WebAssembly file of your own takes them. A switch, such as `writable` or `disableCache`, takes `true` or `false` alone. Each options object, grant, and tool is read by the keys it holds as its own, and never by a `toJSON`, so a key added to `Object.prototype` changes nothing. A `Proxy` is read by its traps, and is taken for what they say it is. An error that a trap, a getter, or an iterator of yours throws as an option is read is refused with `ERR_WASIVERSE_INVALID`, in words that name the option, and your error is its `cause`. An array is copied once as it is read, so a later change to it changes nothing. An option nested more than 100 deep, or one that holds itself, is refused with `ERR_WASIVERSE_INVALID` and its path. So is a string that holds a lone surrogate, in `args`, `stdin`, `env`, `cwd`, a tool's name or description, a mount's path, or a turn's code, since such a string is no text. A `Uint8Array` given as `stdin` is read as a memory file's is, and sends the bytes it showed when the options were read. One whose memory shrank below it or was detached before then is refused. So is an option too long for one JavaScript string, by its name, and so are options that are too long together. The bytes of `stdin` and of memory files count toward neither.

`null` means no limit for the limits above, except `maxStagedBytes`, where it gives the default. A limit that cannot be 0, such as `timeoutMs`, `maxMemoryBytes`, or `maxOpenFiles`, is refused at 0 with `ERR_WASIVERSE_INVALID`. Its message names the option as you wrote it. A count above 2^64 - 1, a time above 2^64 seconds, and a time that is not a finite number are refused with `ERR_WASIVERSE_INVALID`. So is a time shorter than a nanosecond, such as `1e-9`, in words such as `timeoutMs is shorter than a nanosecond`, since the engine would hold it as no time at all. Every message names an option as you write it in Node, and gives your own text, such as a path, as you wrote it. A time limit past 2^31 - 1 milliseconds, the longest a Node timer waits, still waits as long as it says. A `maxStagedBytes` you name is not bounded by `maxMemoryBytes`, since the staged files are held in your process's memory.

### Options of a WebAssembly File

`runWasm` and `runWasmAsync` also take these, in a `WasmRunOptions`.

| Option | What it does | Default |
|---|---|---|
| `entrypoint` | Where the file starts. `"command"` is its `_start`, `"reactor"` calls `_initialize` and then its `run` export, and any other name calls the export of that name | `"command"` |
| `allowHostCall` | Lets a WebAssembly file that imports the host call start with no `onHostCall` and no `tools`. Its requests are then told there is no host | `false` |
| `maxWasmBytes` | The largest file compiled | 128 MiB |
| `maxWasmFunctionCost` | The highest estimated compile cost of one function of the file, as [Limits](sandbox.md#limits) says | 1,000 |

`maxWasmBytes` and `maxWasmFunctionCost` take a number or a bigint, and `null` lifts the limit. A file over one of the two is refused before it is compiled, with `ERR_WASIVERSE_INVALID` and a message that names the limit, as in `function 12 of the WebAssembly file has an estimated compile cost of at least 1001, over maxWasmFunctionCost (1000), mostly from 22250 branches that follow one another`. A large function of generated code may be refused. Raise `maxWasmFunctionCost` for a file you trust. The file is trusted to compile, since no other limit stops the compile, as [Limits](sandbox.md#limits) explains. A path that cannot be read is refused with `ERR_WASIVERSE_INVALID`, and the message "cannot read the WebAssembly file", the path, and the reason.

### Options of a Session

`openSession` and `makeSnapshot` also take these three, in a `SessionOptions`.

| Option | What it does | Default |
|---|---|---|
| `idleTimeoutMs` | How long the session may go with no turn before it ends, or `null` for no limit | 900,000, which is 15 minutes |
| `lifetimeMs` | How long the session may live from its opening, or `null` for no limit | none |
| `shutdownTimeoutMs` | How long the program's own shutdown may take at a close. `null` gives the default | 5,000 |

The shutdown calls none of your tools, gates, or host functions, as [When a Session Ends](results.md#when-a-session-ends) says. `close()` serves your mounts during the shutdown, as `run` does, so a function that returns a promise cannot be awaited there. The shutdown runs on JavaScript's thread, so one close can hold that thread for up to `shutdownTimeoutMs`. Garbage collection or the process's exit may close a session. Its shutdown still runs. It cannot call your JavaScript, so each file call to a mount you serve fails with `ENOSYS`, and a handle provider is not told of the files it closes. A turn that quits runs the shutdown too. `session.run` serves your mounts there, as `close()` does. `session.runAsync` runs it off JavaScript's thread, so there too a mount you serve gets none of the shutdown's file calls. The turn hands its own writes to your mount before the shutdown runs. Where a handle provider's file was still open then, the turn's record names its close, refused with `ENOSYS`.

### Options of a Turn

`session.run(code, options)` and `session.runAsync(code, options)` take these, a `TurnOptions`. A limit you leave out is the session's, and `null` lifts it for the turn.

| Option | What it does | Default |
|---|---|---|
| `stdin` | What the turn reads on standard input, a `Buffer`, a `Uint8Array`, or a string | none |
| `timeoutMs` | Time limit, in milliseconds | the session's |
| `maxFuel` | Compute limit, in instructions | the session's |
| `maxOutputBytes` | Bytes kept of each output stream | the session's |
| `outputKeep` | Keep the `"head"` or the `"tail"` of long output | `"head"` |
| `onOutput` | Receives each piece of output as it is written | none |
| `signal` | An `AbortSignal` that stops the turn. A cancelled turn ends the session, as any stopped turn does. One aborted before the turn stops it before any of its code runs, in `session.run` and `session.runAsync`. While `session.run` runs, only your own code, in a call the library makes to it, can abort it. `session.runAsync` sees any abort. The next turn throws `ERR_WASIVERSE_SESSION_ENDED` with the reason `cancelled` | none |

### Options of a Store

`new Wasiverse(options)` takes these, a `WasiverseOptions`.

| Option | What it does | Default |
|---|---|---|
| `store` | The folder of [the store](store.md#the-store) | `$WASIVERSE_STORE`, or your platform's folder |
| `cacheDir` | The folder of [the cache](store.md#the-cache) of compiled programs | the default cache |
| `disableCache` | Keep no compiled programs | `false` |
| `pooling` | Keep 16 slots ready, each for a run or an open session of at most 1 GiB | `false` |
| `trustCopiedCache` | Load a cache copied from another folder or host, which is otherwise compiled again, as [A copied cache](security.md#downloads-and-the-cache) says | `false` |

### Types of a Result

| Type | What it holds |
|---|---|
| `Completed` | `exitCode`, `stdout`, `stderr`, `stopped`, `fuelUsed`, `truncated`, `snapshotMemorySha256`, `files`, a `FileRecord`, `tools`, a `ToolRecord` or `null` when no tools were served, with `results` the `value`, `displays`, and `displaysTruncated`, and `peakMemoryBytes`, the most memory the program held. [The Result](results.md#the-result) gives the meaning of each field |
| `Display` | `data`, the content by MIME type, `truncated`, the types cut to fit, and `stdoutAt` and `stderrAt`, the bytes of each stream written before it |
| `OutputChunk` | What `onOutput` receives. `stream` is `"stdout"` or `"stderr"`, `data` is a `Buffer`, and `truncated` is `true` where the stream reached its limit |
| `FileRecord` | [The file record](sandbox.md#the-file-record) of a run or a turn. `calls` counts the program's file calls by name, `faults` lists each `FileFault`, `refused` lists each `RefusedWrite`, and `refusedTotal` counts every refused write |
| `FileFault` | A call your code answered wrongly. `method` is the call, `path` the path in the sandbox, and `error` the reason |
| `RefusedWrite` | A write that did not reach its folder. `mount` is the path of the mount or grant, `method` the call, `paths` the paths in the sandbox, `errno` the error, such as `"EPERM"`, `at` where it was refused, and `cause` why |
| `ToolRecord` | The record of a run's tool requests. `requests` counts them all, `outcomes` lists the first 1,000, each a `ToolOutcome`, `unlisted` counts those past the first 1,000, and `abandoned` counts every call answered while its tool ran on |
| `ToolOutcome` | One request. `seq` is its number, from 1, and `op` is `"list"`, `"call"`, or `null` when the request was not read. `tool` is the tool's name, `outcome` is `"ok"` or the kind of failure the program was told, and `message` what it was told. `requestBytes` and `responseBytes` are the sizes, `fault` is the first line of an error not meant for the program, and `abandoned` says whether the tool still ran when the program was answered |

### Types of a Mount

| Type | What it holds |
|---|---|
| `Grant` | A folder of your machine. `hostPath` names it, `sandboxPath` is where the program sees it, and `writable` lets the program write there |
| `Mount` | `new Mount(source, sandboxPath, { writable })` serves a folder the program sees at `sandboxPath`. `writable` is `true` or `false`, and `false` when left out. Any other value, or any other key, is refused. A writable mount served by path needs `write`, `mkdir`, `remove`, `rmdir`, and `rename`, and one left out is refused here. It keeps `source`, `sandboxPath`, `writable`, and `kind`, which is `"memory"` for a `MemorySource`, `"paths"` for a `FileProvider`, and `"handles"` for a `HandleFileProvider` |
| `MemorySource` | `new MemorySource(files, dirs)` serves files from memory. `files`, a plain object or a Map, maps each path to its content, a `Buffer`, a `Uint8Array`, or a string, and `dirs` lists the empty folders |
| `FileProvider` | A folder your code serves by path. `stat(path)` returns a `Stat`, `list(path)` returns the folder's entries, each a `PathListEntry`, and `read(path)` returns the file's bytes |
| `WritableFileProvider` | A `FileProvider` that also keeps the program's writes, with `write(path, data)`, `mkdir(path)`, `remove(path)`, `rmdir(path)`, and `rename(oldPath, newPath)`. Each returns nothing or an `Errno`, and any other value is a fault |
| `HandleFileProvider` | `handle(request)` answers every file call by open handle, for code that keeps its own file table. Each request and its answer take the JSON form of the Rust crate's, as [Mounts](#mounts) says. `FileRequest` lists the requests. A call that carries no value is answered with nothing, `"Unit"`, or an `Errno`, and a write with `{ Written: n }` |
| `FileRequest` | A request a `HandleFileProvider` answers, an object with one key, the operation's name, whose value holds its fields by their Rust names. Each field has one type whatever its size, as [Mounts](#mounts) says |
| `OpenFlags` | What an open asks for beyond reading and writing, `create`, `exclusive`, and `truncate` |
| `FdFlags` | How the program asked an open file to be written, `append`, `dsync`, `nonblock`, `rsync`, and `sync` |
| `TimeSpec` | One time a request to set a file's times asks for, `"Omit"`, `"Now"`, or `{ TimestampNs }`, a `BigInt` of nanoseconds since 1970 |
| `Errno` | The errors a mount's function may give a file call, each a frozen value of its own: `EACCES`, `EBADF`, `EBUSY`, `ECANCELED`, `EDQUOT`, `EEXIST`, `EFBIG`, `EINVAL`, `EIO`, `EISDIR`, `ELOOP`, `ENAMETOOLONG`, `ENOENT`, `ENOSPC`, `ENOSYS`, `ENOTDIR`, `ENOTEMPTY`, `ENOTSUP`, `EPERM`, `EROFS`, `ESTALE`, `ETIMEDOUT`, and `EXDEV`. Return one from any method, or throw an error whose `code` is one or its name. Any other error is `EIO`. A thrown EOPNOTSUPP is read as `ENOTSUP`. `name`, `toString()`, and `toJSON()` give its name, so `Errno.ENOENT.name` is `"ENOENT"`. A string a mount returns is never one. One from another copy of the library in the same process is that error too, and a structured clone, a JSON copy, or a look-alike is a fault |
| `ErrnoName` | The name of an `Errno`, as a thrown error's `code` and the file record spell it, a union of strings |
| `Stat` | What `stat` returns. `kind` is `"file"` or `"dir"`, and a stat with none is a fault. `size` is the file's size, and `mtimeNs` the time it was changed, in nanoseconds since 1970. Each is 0 when left out |
| `PathListEntry` | One entry of a folder. `name` is its name, and `kind` is `"file"` or `"dir"` |

### Types of a Tool

| Type | What it holds |
|---|---|
| `ToolSpec` | What `tool` takes. `name` is a letter, then up to 63 letters, digits, or underscores. `description` tells the program what the tool does. `inputSchema` is the JSON Schema of the arguments, and `outputSchema` that of the value. `fn` answers a call, and `timeoutMs` limits how long an async run waits for it. `validatesInput` says that `fn` checks its own arguments, so the schema is not checked. `readOnly`, `destructive`, `idempotent`, and `openWorld` are labels that describe the tool to the program, and they grant nothing |
| `Tool` | What `tool` makes. It keeps the spec's `name`, `description`, `inputSchema`, `outputSchema`, `timeoutMs`, `validatesInput`, `readOnly`, `destructive`, `idempotent`, and `openWorld` |
| `ToolCall` | One call, as the gate sees it. `seq` is its number, `tool` the `Tool`, `arguments` the arguments, and `requestBytes` the size of the request |
| `ToolError` | `new ToolError(message)` fails a call, and the program reads the message as the tool's error. Its `code` is `ERR_WASIVERSE_TOOL_ERROR` |
| `ToolDenied` | `new ToolDenied(message)` denies a call. It is a `ToolError` that the program reads as a denial, and its `code` is `ERR_WASIVERSE_TOOL_DENIED` |

### Types of a Session and a Snapshot

| Type | What it holds |
|---|---|
| `Session` | `run(code, options)` runs a turn, and `runAsync(code, options)` runs one without blocking. `snapshot()` saves the session's memory. `close()` and `session[Symbol.dispose]()` end it. `program` names the program, `endedReason` says why the session ended, or is `null` while it lives, and `shutdownOutcome` says how the program's shutdown went, `"finished"`, `"stopped"`, or `"skipped"`, or is `null` before the end |
| `Snapshot` | A session's memory. `origin` is its `SnapshotOrigin`, and `memory` the program's memory as a `Buffer`. `save(path)` writes it to a file with owner-only permissions, and `Snapshot.load(path)` reads it back. `check()` checks that the program that made it is still in the store with the same files |
| `SnapshotOrigin` | Where a snapshot came from. `program` made it, and `madeFrom` is `"session"` for a session's memory between turns or `"code"` for code run once. `code` and `codeSha256` are that code, and `codeFuelUsed` the instructions it ran. `memoryBytes` and `memorySha256` describe the memory. `home`, `sandboxPaths`, and `envNames` are the program's home folder, the paths of its folders, and the names of its environment variables. `wasmSha256` and `librarySha256` name the program's files, and `wasiverseVersion` the engine. `madeAt` is when, and `parentMemorySha256` names the snapshot it started from, or is `null` |
| `SnapshotFrom` | What `makeSnapshot` takes, `{ code }` to run, or `{ packages }` to import, a list of names or `null` for every package |

### Other Types

| Type | What it holds |
|---|---|
| `Wasiverse` | `new Wasiverse(options)` holds a store and a cache, as the options of a store say. Its methods are the functions above: `download`, `run`, `runAsync`, `runWasm`, `runWasmAsync`, `openSession`, `makeSnapshot`, `packages`, `catalog`, `manual`, and `stats` |
| `WasiverseError` | The `Error` the package throws. `code` is its `ErrorCode`, and `reason` and `completed` come with some codes, as [Errors](#errors) says |
| `ErrorCode` | A code of the errors table, as a string |
| `Program` | `name`, `aliases`, `version`, `license`, `description`, `downloaded`, and whether it has `sessions`, `snapshots`, `tools`, and `packages` |
| `Package` | `name`, `version`, `imports`, and `toString()`, the package as one line |
| `DownloadedFile` | One file `download` checked and keeps. `program` and `role` say whose file it is and what for, `path` is where the store keeps it, and `sha256` and `sizeBytes` describe it |
| `Stats` | What `stats` returns. `compiled`, `loadedFromCache`, and `writtenToCache` count compiled programs, `snapshotsMade` and `snapshotStarts` count snapshots, and `sessionsOpen` counts open sessions. `toolThreadsRunning` counts the threads running a tool call, and is 0 for your tools, which run on JavaScript's own thread. `toolCallsLeftRunning` counts the calls answered as timed out or cancelled that have not ended |
| `Determinism` | `seed`, `realtimeStartNs`, `monotonicStartNs`, `tickPerCallNs`, `advanceOnPollSleep`, `sortReaddir`, `normalizeFilestat`, and `canonicalizeNans`, the fields Python and Rust name. A field left out changes nothing |
| `CommonOptions` | The options a run and a session share, those the Session column marks apart from `snapshot` |
| `StopReason` | The words of `stopped`, a union of strings. It takes any other string as well, a trap's text. [Every value of `stopped`](results.md#every-value-of-stopped) gives each word's meaning |
| `SessionEnd` | The words of `endedReason`, a union of strings, the words of `StopReason` among them. It takes any other string as well, the program's line. [Why a session ends](results.md#why-a-session-ends) gives each word's meaning |
| `ShutdownOutcome` | The words of `shutdownOutcome`, `"finished"`, `"stopped"`, or `"skipped"`, as [When a Session Ends](results.md#when-a-session-ends) says |
| `RefusedAt` | The words of a refused write's `at`, `"call"`, `"close"`, `"sync"`, or `"end"`, as [the file record](sandbox.md#the-file-record) says |
| `RefusedCause` | The words of a refused write's `cause`, `"read-only"`, `"denied"`, `"fault"`, `"limit"`, or `"stopped"`, as [the file record](sandbox.md#the-file-record) says |

### Constants

| Constant | What it holds |
|---|---|
| `ERROR_CODES` | The error codes by name, such as `ERROR_CODES.UNKNOWN_PROGRAM` |
| `PROTOCOL_VERSION` | The version of the tool protocol, 1 |
