# Node and Bun

The `wasiverse` package runs the catalog's programs from Node and Bun. The catalog is the list of programs built into the package. This page goes from installing it to tools and sessions, then lists every name the package offers. The general pages explain the ideas. This one shows the JavaScript for them.

## Install

```sh
npm install wasiverse
```

The package needs Node 22 or later, or Bun 1.2 or later. npm installs one platform package beside it, which holds the native addon and the `wasiverse` command for your machine. No install script runs. On a platform with no package, loading the addon throws an error whose code is `ERR_WASIVERSE_UNSUPPORTED_PLATFORM` and whose message lists the supported platforms.

The package works the same in Node and in Bun, and it carries its own TypeScript types.

## Download, Then Run

A program is downloaded once and kept in the store, the folder where wasiverse keeps programs. `download` fetches programs, checks every file against the SHA-256 its release pins, and makes no request for a file already checked. `run` and `runAsync` never download.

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

`onOutput` receives each piece of output while the program runs, as `{ stream, data, truncated }`. `stream` is `"stdout"` or `"stderr"`, `data` is a `Buffer`, and `truncated` is `true` where the stream reached its limit. `signal` takes an `AbortSignal`. A run it stops reports `stopped` as `"cancelled"`. `run`, `runWasm`, and a session's `run` hold JavaScript's thread until they return. While they run, only your own code can abort the signal, inside a call the library makes to it, such as a mount's function. The run sees that abort once your call returns, and then makes no call to your mounts but a close with `commit` false for each file still open. A signal aborted any other way, such as by a timer, cannot fire until the run has returned, and does not stop it. In `runAsync`, a call that the signal or the time limit cuts short is awaited for at most one second, as [Sessions and Snapshots](sessions.md#when-a-session-ends) says. A mount whose call does not settle by then is called no more.

## Grants and Limits

`grants` gives a program folders from your machine. Each grant names the folder on your machine, `hostPath`, and where the program sees it, `sandboxPath`. It is read-only unless `writable` is `true`. Every limit is an option of the call. In this example, `data/sales.csv` holds a header line and two rows, `east,165` and `west,80`.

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

`timeoutMs` is a time limit in milliseconds, `maxFuel` a compute limit in instructions, and `maxMemoryBytes` a memory limit. `cwd` names the folder the program starts in. [The Sandbox](sandbox.md) shows what a program sees at each limit.

## Mounts

A mount is a folder whose files come from your code. `new Mount(source, sandboxPath)` serves one at the path where the program sees it. A path source is an object with three functions.

- `stat(path)` returns `{ kind, size, mtimeNs }`, where `kind` is `"file"` or `"dir"`. The size and the time are 0 when left out. Any other key, a `null` size or time, or a size of 2^63 or more, is your mount's fault, as Python's `Stat` refuses them. The stat is a plain object, read by the keys it holds as its own, as JSON would carry it. An object that is not plain, such as a class's, is your mount's fault, and a key that is a symbol or is not enumerable is ignored. A key its prototype or a change to `Object.prototype` gives is never read.
- `list(path)` returns the folder's entries, an array of `{ name, kind }`, each read as a stat is. A name is the file's own, once in the listing. One that is empty, `.`, `..`, holds a `/` or a NUL, holds a lone surrogate, which is not text, or is past 255 bytes, is your mount's fault, and so is `null` for the listing, or an array with a hole.
- `read(path)` returns the file's bytes, as a `Buffer` or a string. A string is always the file's text.

Paths are relative to the mount and begin with `/`. A function that returns an `Errno`, or throws an error whose `code` is one or its name, gives the program that error. Each `Errno` is a value of its own, so a string you return is never taken for one. `Errno.ENOENT` is a missing file, and any other error reaches it as `EIO`. A `code` that is a number, such as 13, names no errno and is your mount's fault, where Python's `OSError(13, ...)` is EACCES. An `Errno` from another copy of the library in the same process, such as one a provider package or a bundle carries, is that error too. A structured clone of one, or an object that looks like one, is not, and is your mount's fault, with a reason that says so. A JSON copy of one is the text of its name: from `read` it is the file's text, and from any other function it is your mount's fault, with a reason that says it is not an `Errno`. Where an errno may have crossed such a copy, throw an error whose `code` is its name, which works from any copy. `stat` answers `"dir"` for every folder your paths imply, even where a flat store keeps no entry for it. Otherwise a program's `..` and `chdir` there fail.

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

A writable mount, `new Mount(source, path, { writable: true })`, also takes `write`, `mkdir`, `remove`, `rmdir`, and `rename`. A call that Linux refuses, such as a file made under a file or a folder renamed onto a file, reaches none of them, and the program gets Linux's errno. Each call first asks `stat`, and `list` where a folder must be empty, as [Mounts](sandbox.md#mounts) lists. An open that creates or empties a file writes the empty file at once. The program's other writes are held in your process's memory, up to `maxStagedBytes`. They reach `write` when the program closes the file, and those to a file still open reach it when the program exits. While a file grows, the memory that holds it may be up to twice its size. A file cut short keeps its memory until it is less than a quarter of it. Each sync the program makes hands `write` the whole file again, so a loop that writes a little and syncs each time copies the whole file at every pass. A program that loops so over a growing file spends time and memory on each copy, and it may reach its time limit long before `maxStagedBytes`. `write` is given the file's bytes as a `Buffer` of its own, which the library does not change afterwards, so you may keep it. Each `Buffer` the library gives your code, from a mount, a tool, a host call, or the output, holds those bytes alone and shows no other memory. Do not change it yourself, since until the program closes the file it may still read those bytes. A stop at a limit throws those away, and leaves an emptied or new file empty. `write`, `mkdir`, `remove`, `rmdir`, and `rename` return nothing, `undefined` or `null`, or an `Errno`. Any other value is your mount's fault, and the program gets `EIO`, so it is never told of a change your store may not have made. Your change may still stand in your store, though the program was told it failed, and the fault's reason says so. An arrow function whose body is the change, such as `(p, d) => files.set(p, d)`, returns what the change returns, here the `Map`: give it a block body. A writable mount takes its source as a `WritableFileProvider`, so TypeScript refuses a class whose `write` returns that `Map` where the mount is made. A store that cannot rename, such as an object store, returns `Errno.EXDEV` from `rename`, as across two disks. A program's `os.rename` then fails with EXDEV, and Python's `shutil.move` copies the file instead. [Mounts](sandbox.md#mounts) gives every rule, the same in Python. The functions may return promises in `runAsync`. `run`, a session's `run`, and `close()` cannot wait for one. There a function that returns a promise fails its call as your mount's fault, whichever function it is, and the library catches the promise's rejection, so it never ends your process. Any other object with a `then` function fails its call the same way, and its `then` is never called. The result's `files` records the run's file calls, the calls your functions failed, and the writes that did not reach them, as [the file record](sandbox.md#the-file-record) says.

Two other sources need no functions of this shape. `new MemorySource(files, dirs)` serves files from memory, by path, with empty folders. `files` is a plain object, each of its own string keys a file whether or not it is enumerable, or a `Map` whose keys are strings, and `dirs` is any iterable of paths but a string. Anything else is refused by name, and so is a `Uint8Array` with no bytes to read: one whose memory was detached, or one past the end of a resizable buffer that shrank. An object of yours is never taken for one, whatever its properties. A name the mount would lose is refused when the source is made, and so is text or a name with a lone surrogate. A name whose path is too long for a program to open is refused when a run or a session starts with it mounted. The bytes are copied when the source is made, and the files count against `maxStagedBytes`, as [Memory Sources](sandbox.md#memory-sources) says. A run's options reach wasiverse as one string of text. Its memory files, their names and folders, and its stdin may take all of that string but 1 MiB, so in Node together they may hold about 383 MiB, and in Bun more. The other options, such as `env` and `tools`, share what is left, which is at least that 1 MiB. A run, a session, a snapshot, or a turn past either is refused with `ERR_WASIVERSE_INVALID` before its memory files and stdin are written as text. `{ handle(request) }` answers every file call by open handle, for code that keeps its own file table. It answers a request that carries a value back with that request's one variant, or an `Errno`, as `HandleFileProvider` in the library's types lists them. A read answers `{ Bytes: bytes }`, the bytes a `Buffer`, a `Uint8Array`, or an array of byte values, and a link's target and a listing's names are text. Another variant, or a key that a stat, an `Opened`, a `DirPage`, or a listing's entry does not take, is your mount's fault, whose reason names what came.

Every number your mount answers with is a count from 0 to 2^64 - 1: a stat's `size` and `mtimeNs`, an open's handle, a write's length, and a listing's inode numbers. Give a whole number up to 2^53 - 1, or a `BigInt` up to 2^64 - 1. A time in nanoseconds since 1970 is past 2^53, so give it as a `BigInt`. An open's handle is a number up to 2^53 - 1, since every later request names the file by it. A `BigInt` handle is your mount's fault, with a message that says a handle must be a number. Each field of a request a `{ handle }` mount receives has one type whatever its size, the same in a turn and at a session's close. A time is always a `BigInt`. A handle, an offset, a size, a length, and a count of entries are always numbers. A read past 2^53 - 1 reads nothing, and a write or a cut past it fails with `EFBIG`, before your mount is called. `FileRequest` in the library's types lists every request and the type of each field. Any other value, such as a fraction, `NaN`, a string, or a whole number past 2^53 - 1 that a number cannot hold exactly, is your mount's fault. So is an array of bytes with a hole, which is no byte, not a zero, and any answer or thrown error the library cannot read, such as a getter or a proxy that throws. The call it answered fails with EIO and is recorded as a fault, and the run or the session goes on.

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

Throw `ToolError` to give the program a message as the tool's error, and `ToolDenied` to deny the call. `timeoutMs` in a tool's spec limits one call in an async run. A call past it is answered as timed out. While four calls are left running past their limits, the run refuses further calls until one ends. [Tools](tools.md) covers the gate, the record, and the pattern of one program that calls several tools.

Code in each of the three programs with tools calls them in its own language.

| Program | The call |
|---|---|
| `python` | `from host import tools`, then `tools.list_invoices("EMEA")` |
| `js` | `const { tools } = require("wasiverse:host")`, then `tools.list_invoices({ region: "EMEA" })` |
| `perl` | `use Host::Tools;`, then `Host::Tools->list_invoices(region => "EMEA")` |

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

The displays share the room `maxOutputBytes` gives, apart from the output streams. A display that does not fit is cut to the room left, and `displaysTruncated` is then `true`. With `maxOutputBytes: null` the displays have no limit either, and each is kept whole, as large as the program's memory can hold. Only the `python` program takes these options.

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

In a JavaScript session, a turn is a global script that may use top-level `await`. `let`, `const`, `class`, and `function` declarations carry to later turns, and the last expression's value prints as `console.log` prints it. A static `import` is refused. Write `const fs = await import("node:fs")` instead.

`makeSnapshot` makes a snapshot without a session of your own. It runs `{ code }` in a new session. For `python` it can instead import `{ packages }`, a list of names, or every package when the list is `null`.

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

A session ends when you close it, after `idleTimeoutMs` with no turn (15 minutes by default), or after `lifetimeMs` (no limit by default). `null` turns off either limit. A timer ends a session at its idle limit or its lifetime, with no call from you, and its memory goes back then. `session.close()` does not wait for a running turn. A turn that throws while your mount serves its files, as a fault inside the library does, ends the session at once, and your mount keeps only what it had answered, as [Sessions and Snapshots](sessions.md#when-a-session-ends) says. A turn that was waiting on a tool or a gate then rejects with `ERR_WASIVERSE_SESSION_ENDED`. A turn or a snapshot asked while a turn is running throws an error whose code is `ERR_WASIVERSE_SESSION_BUSY`. A turn on an ended session throws an error whose code is `ERR_WASIVERSE_SESSION_ENDED`, and `session.endedReason` says why it ended. A session whose working directory cannot be entered runs no code. Its first turn ends it, with the program's message as the reason.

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

[Sessions and Snapshots](sessions.md) shows the pattern of one session per conversation.

## A WebAssembly File of Your Own

`runWasm` and `runWasmAsync` run a WebAssembly file of your own, from its bytes or its path. The file is trusted to compile, as [The Sandbox](sandbox.md#limits) explains. It starts at `_start` unless `entrypoint` names another place. `"reactor"` calls its `run` export, and any other name calls the export of that name.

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

The functions above use the default store, `$WASIVERSE_STORE` or your platform's folder for it, and the default cache of compiled code. `Wasiverse` holds a store and a cache of your choosing, and offers every function above as a method.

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

`new Wasiverse()` takes `store`, `cacheDir`, `disableCache`, `pooling`, and `trustCopiedCache`. A pooled `Wasiverse` keeps instances ready for many runs at once. `trustCopiedCache: true` loads a cache copied from another folder or host, which is otherwise compiled again. Copy only a cache you made, as [Running in Production](production.md#two-folders) explains. A cache folder that others can open is not used, and the first such refusal emits one `WasiverseWarning` with the code `WASIVERSE_CACHE_NOT_USED`.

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
| `ERR_WASIVERSE_INVALID` | A wrong argument or option |
| `ERR_WASIVERSE_INVALID_STATE` | A call at the wrong moment, such as a step of a run that has ended |
| `ERR_WASIVERSE_INVALID_GRANT` | A grant, a mount, or a working directory that is refused |
| `ERR_WASIVERSE_DISALLOWED_IMPORT` | A WebAssembly file that imports what the sandbox does not offer |
| `ERR_WASIVERSE_POOL_EXHAUSTED` | A pooled `Wasiverse` with every slot in use |
| `ERR_WASIVERSE_PROTOCOL` | A program that broke the protocol with its host |
| `ERR_WASIVERSE_RUNTIME` | Any other failure |
| `ERR_WASIVERSE_UNSUPPORTED_PLATFORM` | A platform with no native package |
| `ERR_WASIVERSE_NATIVE_PACKAGE_MISSING` | A platform package that is not installed |

A fault inside the library throws `ERR_WASIVERSE_RUNTIME` and ends the run or the session it happened in. Your process goes on. A call also fails with `ERR_WASIVERSE_RUNTIME`, and runs no program code, when your process put its own handler on a signal such as `SIGSEGV` after the engine started. A fault in a program could reach that handler and end or hang the process. The engine starts at `new Wasiverse()`, or at the first call such as `catalog()` of the functions the package exports. Install your handler before that, and the engine passes it every fault that is not a program's.

`ToolError` and `ToolDenied` carry the codes `ERR_WASIVERSE_TOOL_ERROR` and `ERR_WASIVERSE_TOOL_DENIED`. A `ToolDenied` is a `ToolError` that the program reads as a denial. Your tool or gate throws them. The program receives them, and the call does not fail.

An error of `SESSION_ENDED` also has `reason`, why the session ended, such as `closed`, `idle`, or `quit`. An error of `SNAPSHOT_FAILED` also has `reason` and `completed`, the output of the code that ran for the snapshot, or `null` when no code ran. A program that fails is not an error of the call. Its exit code, output, and `stopped` are in the `Completed`. [The Sandbox](sandbox.md#every-value-of-stopped) lists every value of `stopped`.

## Reference

### Functions

| Function | What it does |
|---|---|
| `download(names, { fromDir })` | Downloads programs and checks each file, and resolves to the files. With `fromDir`, it reads a release's files from that folder |
| `run(program, args, options)` | Runs a program and returns a `Completed` |
| `runAsync(program, args, options)` | The same, off the JavaScript thread, as a promise |
| `runWasm(wasm, args, options)` | Runs a WebAssembly file of your own, from its bytes or its path |
| `runWasmAsync(wasm, args, options)` | The same, as a promise |
| `openSession(program, options)` | Opens a session |
| `makeSnapshot(program, from, options)` | Makes a `Snapshot` from `{ code }` or `{ packages }` |
| `tool(spec)` | Makes a tool |
| `packages(program)` | Lists a program's packages. Only `python` has a listing |
| `catalog()` | Lists every program |
| `manual(name)` | Returns a program's manual, or `null` for an unknown name |
| `stats()` | Returns the process's counters, `toolThreadsRunning` and `toolCallsLeftRunning` among them |

### Options of a Run

| Option | What it does | Default |
|---|---|---|
| `stdin` | What the program reads on standard input, a `Buffer`, a `Uint8Array`, or a string | none |
| `env` | The program's environment | empty |
| `grants` | Folders of your machine, each `{ hostPath, sandboxPath, writable }` | none |
| `mounts` | Folders served from memory or by your code, each a `Mount` | none |
| `cwd` | The folder the program starts in | `/` |
| `root` | A writable folder the program sees as `/`, `true` for a private one, as [The Sandbox](sandbox.md#a-folder-as) explains | `false` |
| `timeoutMs` | Time limit, in milliseconds, or `null` for none | 60,000 |
| `maxFuel` | Compute limit, in instructions | none |
| `maxMemoryBytes` | Memory limit | 1 GiB |
| `maxOutputBytes` | Bytes kept of each output stream | 16 MiB |
| `outputKeep` | Keep the `"head"` or the `"tail"` of long output | `"head"` |
| `maxFileCalls` | File-call limit | 10,000 |
| `maxOpenFiles` | Limit on files open at once | 1,024 |
| `maxStagedBytes` | Bytes the memory mounts hold together, and apart, the bytes your path handlers' open files hold in your process's memory | 64 MiB, or `maxMemoryBytes` if smaller |
| `tools` | Tools the program may call | none |
| `gate` | Your function that sees each tool call first | none |
| `maxToolRequests` | Tool-call limit | 1,000 |
| `maxToolRequestBytes` | Limit on the bytes of all tool requests in a run | 16 MiB |
| `onHostCall` | Your function that answers each host call. It takes the request the program sends through its import as a `Buffer` and returns the answer, as [the tool protocol](tool-protocol.md#one-import-two-layers) describes | none |
| `maxHostCallBytes` | Size limit of one request to `onHostCall` | 1 MiB |
| `onOutput` | Receives each piece of output as it is written | none |
| `signal` | An `AbortSignal` that stops the run | none |
| `snapshot` | A `Snapshot` to start from | none |
| `determinism` | Seeds random bytes and fixes clocks for repeatable runs | none |
| `results` | Keep Python's last value and its displays in the `Completed` | `false` |
| `figures` | With `results`, add a display for each figure shown | `false` |
| `importPath` | Folders the Python program imports from | none |
| `localImports` | Let a Python script import the files beside it | `false` |

An option the call does not take is refused, by name, with `ERR_WASIVERSE_INVALID`. So is a key a grant, a tool, `determinism`, or `makeSnapshot`'s source does not take. A switch, such as `writable` or `disableCache`, takes `true` or `false` alone. Each options object, grant, and tool is read by the keys it holds as its own. A key it inherits, from its prototype or from `Object.prototype`, is ignored.

An options object is a plain object, whose prototype is `Object.prototype` or `null`. One made in another realm, such as a `vm` context, is taken as one made here, and so is an array. A class's instance is refused. The library reads each object's own keys, and never a `toJSON`, so a change to a prototype changes nothing it sends. An option nested more than 100 deep, or one that holds itself, is refused with `ERR_WASIVERSE_INVALID` and its path. So is a string that holds a lone surrogate, in `args`, `stdin`, `env`, `cwd`, or a turn's code, since such a string is no text. A `stdin` too large to send as one string, about 400 MB under Node, is refused too, so serve such an input from a mount. A `Uint8Array` given as `stdin` is read as a memory file's is, and sends the bytes it showed when the options were read. One whose memory shrank below it or was detached before they were sent is refused. So are options that together are too long for that string, whatever makes them long, in words that name the largest. `null` means no limit for the limits above, except `maxStagedBytes`, where it gives the default. A count above 2^64 - 1, a time above 2^64 seconds, and a time that is not a finite number are refused with `ERR_WASIVERSE_INVALID`. A `maxStagedBytes` you name is not bounded by `maxMemoryBytes`, since the staged files are held in your process's memory.

`runWasm` also takes `entrypoint`, `allowHostCall`, and two limits on the file it compiles. `allowHostCall` lets a WebAssembly file that imports the host call start with no `onHostCall` and no `tools`. `maxWasmBytes` and `maxWasmFunctionCost` take a number, a bigint, or `null` for no limit. They refuse a file before it is compiled, with `ERR_WASIVERSE_INVALID` and a message that names the limit, as in `function 12 of the WebAssembly file has an estimated compile cost of at least 1001, over maxWasmFunctionCost (1000), mostly from 22250 branches that follow one another`. A large function of generated code may be refused. Raise `maxWasmFunctionCost` for a file you trust. Every message gives your own text, such as a path, as you wrote it. Every message names an option as you write it in Node but one. A writable grant over the folder a read-only grant serves an `importPath` entry from is refused in words that name the entry as Python writes it, such as `import_path[0]`. The file is trusted to compile, since no other limit stops the compile, as [The Sandbox](sandbox.md#limits) explains. `openSession` takes the same options, apart from `stdin`, `outputKeep`, `onOutput`, and `signal`, and three of its own, `idleTimeoutMs`, `lifetimeMs`, and `shutdownTimeoutMs`. The last is the time the program's own shutdown may take at a close, 5,000 by default. The shutdown calls none of your tools, gates, or host functions, as [Sessions and Snapshots](sessions.md#when-a-session-ends) says. `close()` serves your mounts during the shutdown, as `run` does, so a function that returns a promise cannot be awaited there. A session that garbage collection or the process's exit closes still runs its shutdown, but cannot call your JavaScript, so its file calls to a mount you serve fail with `ENOSYS`. A turn that quits runs the shutdown too. `session.run` serves your mounts there, as `close()` does. `session.runAsync` runs it off JavaScript's thread, so there too a mount you serve gets none of the shutdown's file calls. The turn hands its own writes to your mount before the shutdown runs. What the shutdown prints is dropped. A turn, `session.run(code, options)`, takes `stdin`, `timeoutMs`, `maxFuel`, `maxOutputBytes`, `outputKeep`, `onOutput`, and `signal`. A turn's limit you leave out is the session's.

A one-shot run your code leaves by an error is left as a session's turn is. What your code answered stays answered, each file still open is closed with `commit` false, and nothing more is written. In `runAsync` and `runWasmAsync` those closes are made one at a time, each awaited, before the promise rejects. A provider by handle answers a call that carries no value, such as `close` or `sync`, by returning nothing, `"Unit"`, or an `Errno`, and any other value is a fault whose change may stand. It answers a write with `{ Written: n }`, from 0 to the bytes it was given. Nothing, for a request whose answer carries a value, is a fault whose reason names the answer the request takes. A stat it gives holds the keys of the engine's `FileStat` alone, and any other key, such as `kind` or `mtimeNs`, is a fault that names it. In a blocking call a promise from any provider is that call's fault, and its rejection is caught.

`determinism` takes `seed`, `realtimeStartNs`, `monotonicStartNs`, `tickPerCallNs`, `advanceOnPollSleep`, `sortReaddir`, `normalizeFilestat`, and `canonicalizeNans`, the fields Python and Rust name. A field left out changes nothing. `deterministic(seed)` returns them all fixed, the same preset the other libraries give.

### Mounts

`new Mount(source, sandboxPath, { writable })` serves a folder the program sees at `sandboxPath`. `writable` is `true` or `false`, and `false` when left out. Any other value, or any other key, is refused. A writable mount served by path needs `write`, `mkdir`, `remove`, `rmdir`, and `rename`, and one left out is refused here. The source is one of three kinds.

| Source | What it serves |
|---|---|
| `new MemorySource(files, dirs)` | Files from memory, by path, and empty folders |
| `{ stat, list, read }` | Files your code serves by path, a `FileProvider`. A `Stat`'s `kind` is `"file"` or `"dir"`. A `WritableFileProvider` adds `write`, `mkdir`, `remove`, `rmdir`, and `rename` |
| `{ handle(request) }` | Every file call, answered by your code, a `HandleFileProvider` |

### Types

| Type | What it holds |
|---|---|
| `Completed` | `exitCode`, `stdout`, `stderr`, `stopped`, `fuelUsed`, `truncated`, `snapshotMemorySha256`, `files`, `tools`, `value`, `displays`, `displaysTruncated`, and `peakMemoryBytes` |
| `Display` | `data`, the content by MIME type, `truncated`, the types cut to fit, and `stdoutAt` and `stderrAt`, the bytes of each stream written before it |
| `FileRecord`, `FileFault`, `RefusedWrite` | `files`, [the file record](sandbox.md#the-file-record) of a run or a turn |
| `Session` | `run`, `runAsync`, `snapshot`, `close`, `program`, `endedReason`, and `shutdownOutcome` |
| `Snapshot` | `check()`, `save(path)`, `Snapshot.load(path)`, `memory`, and `origin`, which names the program that made it |
| `Tool` | What `tool` made, with its name, description, schemas, and `timeoutMs` |
| `ToolError`, `ToolDenied` | The errors a tool throws to fail a call or to deny it |
| `Program` | `name`, `aliases`, `version`, `license`, `description`, `downloaded`, and whether it has `sessions`, `snapshots`, `tools`, and `packages` |
| `Package` | `name`, `version`, `imports`, and `toString()`, the package as one line |
| `Wasiverse` | A store and a cache, with every function above as a method |

`ERROR_CODES` holds the error codes by name. `Errno` holds the errors a mount's function may return, each a frozen value such as `Errno.ENOENT`, whose `name` and string form are its name, the `code` a thrown error may carry. `PROTOCOL_VERSION` is the version of the tool protocol, 1. `deterministic(seed)` returns the fixed `determinism` preset.
