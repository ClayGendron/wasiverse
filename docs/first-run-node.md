# Your First Run in Node and Bun

In this tutorial you run Python in a sandbox from a JavaScript script. You install wasiverse and download Python. You run one line, give the program a folder to read and one to write, and see the sandbox refuse what you did not grant. You stop a loop that never ends, and you learn to check a result. You need no Python of your own.

This lesson is also written for [Python](first-run.md) and [Rust](first-run-rust.md).

You need Node 22 or later, or Bun 1.2 or later, and a network connection for the one download. [Install](#install) installs wasiverse with `npm install wasiverse`. The first step downloads Python with `await download(["python"])`.

## Install

Make a folder for the tutorial, and install the package in it.

```sh
mkdir first-run
cd first-run
npm install wasiverse
```

With Bun, run `bun add wasiverse` in place of the last line.

Make a file named `first-run.mjs` in the folder. Each step below adds code to the end of that file. Run it after each step with `node first-run.mjs`, or with `bun first-run.mjs`. The script runs from the start each time. The output under each step is what that step adds.

## Run One Line

wasiverse runs programs built as WebAssembly, and the package holds none of them. `download` fetches a program once into the store, a folder on your machine. It checks each file against the hash its release pins. A later call finds the files there and fetches nothing.

`run` takes the program's name and its arguments. Here the arguments are `-c` and one line of Python. `run` waits for the program to end and returns its result.

```js
import { download, run } from "wasiverse";

// fetch Python once, then run one line of it
await download(["python"]);
const first = run("python", ["-c", "print(6 * 7)"]);
process.stdout.write(first.stdout);
console.log("exit code:", first.exitCode);
```

```text
42
exit code: 0
```

The line ran inside the sandbox. It could reach none of your files and no network. `stdout` holds what the program printed, and `exitCode` its exit status.

## Give the Program Folders

A program sees none of your files until you grant it a folder. A grant names your folder, `hostPath`, and the path where the program sees it, `sandboxPath`. A grant is read-only unless it says `writable: true`.

This step makes a folder `data` that holds a CSV of sales, and a folder `out` for the result. The program reads the CSV, totals it, prints the total, and writes it to `/out/total.txt`. Then your script reads the file the program wrote.

```js
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";

// a file to read, and a folder to write in
mkdirSync("data", { recursive: true });
writeFileSync("data/sales.csv", "region,amount\neast,165\nwest,80\n");
mkdirSync("out", { recursive: true });

const code = `
import csv
rows = list(csv.DictReader(open("/data/sales.csv")))
total = sum(int(row["amount"]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print("total", total)
`;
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

## See What It Cannot Do

Now ask for two things you did not give. The first is a write to `/data`, which the program may only read. The second is `/etc/passwd`, a path outside every grant.

```js
// a write to a read-only folder, and a file no grant holds
for (const line of ["open('/data/sales.csv', 'w')", "open('/etc/passwd')"]) {
  const refused = run("python", ["-c", line], { grants });
  console.log(refused.stderr.toString().trim().split("\n").at(-1));
}
```

```text
PermissionError: [Errno 63] Operation not permitted: '/data/sales.csv'
FileNotFoundError: [Errno 44] No such file or directory: '/etc/passwd'
```

Each program raised an error and printed it on its standard error, `stderr`. The write was refused, and your file is unchanged. `/etc/passwd` is not hidden from the program. For the program it does not exist, because no grant holds it.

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

## Check the Result

A program that fails does not make `run` throw. Its result says what went wrong, in three fields.

- `stopped` is `null` when nothing stopped the program.
- `exitCode` is 0 when the program exited without an error.
- `truncated` is empty when no output passed its limit.

Check all three before you trust what a program printed. This step runs three programs. The first goes well. The second raises an error. The third prints more than a limit of 10 bytes, set with `maxOutputBytes`.

```js
// a run went well when nothing stopped it, it exited 0, and no output was cut
const wentWell = (done) =>
  done.stopped === null && done.exitCode === 0 && done.truncated.length === 0;

const fine = run("python", ["-c", "print('done')"]);
const raised = run("python", ["-c", "1 / 0"]);
const cut = run("python", ["-c", "print('x' * 100)"], { maxOutputBytes: 10 });
for (const [name, done] of Object.entries({ fine, raised, cut })) {
  const { stopped, exitCode, truncated } = done;
  console.log(`${name}:`, wentWell(done), stopped, exitCode, JSON.stringify(truncated));
}
```

```text
fine: true null 0 []
raised: false null 1 []
cut: false null 0 ["stdout"]
```

The second program raised `ZeroDivisionError`, so Python exited with status 1. The third exited with status 0, and yet its output was cut. An exit status alone would have missed it.

## What You Did

You downloaded Python once and ran it in a sandbox. You granted it one folder to read and one to write. You saw it refused a write to the read-only folder and a file outside every grant. You stopped a loop with a fuel limit. You checked a fine run, a raised error, and a cut run on their three fields.

[Build an Agent Loop in Node and Bun](agent-loop-node.md) puts a model in the loop. [Node and Bun](node.md) lists every option of `run`, and [Grants and Limits](sandbox.md#limits) gives each limit's default.

## In One Line

Download a program once, run it with only the folders it needs and a fuel limit, and trust a result only when `stopped` is `null`, `exitCode` is 0, and `truncated` is empty.
