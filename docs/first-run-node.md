# Your First Run in Node and Bun

In this tutorial you run Python in a sandbox from a JavaScript script. You install wasiverse and download Python. You run one line, give the program a folder to read and one to write, and see the sandbox refuse a write. You stop a loop that never ends, and you learn to check a result. You need Node 22 or later, or Bun 1.2 or later. You need no Python of your own.

## Install

Make a folder for the tutorial, and install the package in it.

```sh
mkdir first-run
cd first-run
npm install wasiverse
```

With Bun, run `bun add wasiverse` in place of the last line.

Make a file named `first-run.mjs` in the folder. Each step below adds code to the end of that file. Run it after each step with `node first-run.mjs`, or with `bun first-run.mjs`. The script runs from the start each time. The output under each step is what that step adds.

## Download Python

wasiverse runs programs built as WebAssembly, and the package holds none of them. `download` fetches a program once into the store, a folder on your machine. It checks each file against the hash its release pins. A later call finds the files there and fetches nothing.

```js
import { catalog, download } from "wasiverse";

// fetch Python once, checking every file against the hash its release pins
await download(["python"]);
const python = catalog().find((program) => program.name === "python");
console.log("downloaded:", python.downloaded);
```

```text
downloaded: true
```

`catalog` lists every program wasiverse can run. Python is now in the store, so it is downloaded.

## Run One Line

`run` takes the program's name and its arguments. Here the arguments are `-c` and one line of Python. `run` waits for the program to end and returns its result. `stdout` holds what the program printed, and `exitCode` its exit status.

```js
import { run } from "wasiverse";

// run one line of Python and read what it printed
const first = run("python", ["-c", "print(6 * 7)"]);
process.stdout.write(first.stdout);
console.log("exit code:", first.exitCode);
```

```text
42
exit code: 0
```

The line ran inside the sandbox. It could reach none of your files and no network.

## Give the Program Folders

A program sees none of your files until you grant it a folder. A grant names your folder, `hostPath`, and the path where the program sees it, `sandboxPath`. A grant is read-only unless it says `writable: true`.

This step makes a folder `data` that holds a CSV of sales, and a folder `out` for the result. The program reads the CSV, totals it, prints the total, and writes it to `/out/total.txt`. Then your script reads the file the program wrote.

```js
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";

mkdirSync("data", { recursive: true });
mkdirSync("out", { recursive: true });
writeFileSync("data/sales.csv", "region,amount\neast,165\nwest,80\n");

const code = `
rows = open("/data/sales.csv").read().splitlines()[1:]
total = sum(int(row.split(",")[1]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print("total", total)
`;
// data is read-only, and out is writable
const grants = [
  { hostPath: "data", sandboxPath: "/data" },
  { hostPath: "out", sandboxPath: "/out", writable: true },
];
const totaled = run("python", ["-c", code], { grants });
process.stdout.write(totaled.stdout);
console.log("out/total.txt holds", readFileSync("out/total.txt", "utf8"));
```

```text
total 245
out/total.txt holds 245
```

The program saw your `data` folder as `/data`, and your `out` folder as `/out`. What it wrote to `/out` is in your `out` folder.

## See a Write Refused

Now the program tries to write a file in `/data`, which it may only read.

```js
import { existsSync } from "node:fs";

// data is read-only, so this write is refused
const refused = run("python", ["-c", "open('/data/notes.txt', 'w')"], { grants });
console.log("exit code:", refused.exitCode);
console.log(refused.stderr.toString().trim().split("\n").at(-1));
console.log("data/notes.txt exists:", existsSync("data/notes.txt"));
```

```text
exit code: 1
PermissionError: [Errno 63] Operation not permitted: '/data/notes.txt'
data/notes.txt exists: false
```

Python raised a `PermissionError`, as it would for a file your account may not write. The program ended with exit status 1, and printed the error on its standard error, `stderr`. No file reached your `data` folder.

## Stop a Loop That Never Ends

A program can run forever. `maxFuel` limits the instructions a program may run. A billion is enough to start Python and run a short script. The loop below uses up the rest, and the sandbox stops the program where it stands.

```js
// a loop that never ends, stopped after a billion instructions
const runaway = run("python", ["-c", "while True: pass"], { maxFuel: 1_000_000_000 });
console.log("stopped:", runaway.stopped);
console.log("exit code:", runaway.exitCode);
```

```text
stopped: out of fuel
exit code: null
```

`stopped` says why the sandbox stopped the program. `exitCode` is `null`, because the program never exited. Fuel counts instructions, not time, so the loop stops at the same point on a fast machine and a slow one.

## Check a Result

A program that fails does not make `run` throw. Its result says what went wrong, in three fields.

- `stopped` is `null` when nothing stopped the program.
- `exitCode` is 0 when the program exited without an error.
- `truncated` is empty when no output passed its limit.

Check all three before you trust what a program printed. This step runs a program whose output passes a limit of 10 bytes, set with `maxOutputBytes`. Then it checks each result so far.

```js
// a run went well when nothing stopped it, it exited 0, and no output was cut
const wentWell = (done) =>
  done.stopped === null && done.exitCode === 0 && done.truncated.length === 0;

const long = run("python", ["-c", "print('x' * 100)"], { maxOutputBytes: 10 });
console.log("cut:", long.truncated.join(", "), "and exit code:", long.exitCode);
for (const [name, done] of Object.entries({ first, totaled, refused, runaway, long })) {
  console.log(name, wentWell(done));
}
```

```text
cut: stdout and exit code: 0
first true
totaled true
refused false
runaway false
long false
```

The last program exited with status 0, and yet its output was cut. An exit status alone would have missed it.

## What You Have Done

You downloaded Python once and ran it in a sandbox. You granted it one folder to read and one to write, and saw it refused a write outside them. You stopped a loop with a fuel limit, and checked each result on its three fields.

[Build an Agent Loop in Node and Bun](agent-loop-node.md) puts a model in the loop. [Node and Bun](node.md) lists every option of `run`, and [Grants and Limits](sandbox.md#limits) gives each limit's default.

## In One Line

Download a program once, run it with only the folders it needs and a fuel limit, and trust a result only when `stopped` is `null`, `exitCode` is 0, and `truncated` is empty.
