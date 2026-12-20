# Programs

wasiverse ships nine programs. Each is a command-line tool you may know, compiled from its own pinned source to WebAssembly. Each runs in the same sandbox, with the same grants and limits. This page says what each program is for and how it differs from the tool on your machine.

| Program | Also answers to | What it is | Version | License |
|---|---|---|---|---|
| `python` | `python3` | CPython with NumPy, pandas, SciPy, scikit-learn, statsmodels, Matplotlib, and more | 3.15.2 | PSF-2.0 and the packages' own |
| `js` | `node`, `bun`, `qjs` | JavaScript and TypeScript on QuickJS-ng, with SQLite | 0.1.0 | MIT, Apache-2.0, and public domain |
| `perl` | | Perl with its core modules and a CSV and JSON bundle | 5.42.3 | Artistic-1.0-Perl and Apache-2.0 |
| `jq` | `jaq` | jaq, for JSON, YAML, TOML, XML, CSV, and more | 3.2.0 | MIT |
| `awk` | | POSIX AWK with CSV, from onetrueawk | 20261106 | Lucent and MIT |
| `utils` | 16 command names | 16 POSIX text and file utilities in one program | 0.1.0 | Apache-2.0 |
| `sqlite3` | | The SQLite shell | 3.54.1 | Public domain |
| `rg` | `ripgrep` | ripgrep, a fast text search | 16.0.0 | MIT or Unlicense |
| `sed` | | FreeBSD's sed | 14.2.0 | BSD-3-Clause |

Every program is pinned by its SHA-256 in the catalog, the list of programs built into each wasiverse package. A download is checked against that pin before it is kept, and each program carries the licenses of the code compiled into it.

## What Every Program Has in Common

Every program reads and writes only the folders granted to its run. None opens a network connection, starts another process, or starts a thread. When a program's own feature needs one of those, such as awk's `system()` or sed's `e` command, the program reports an error, as the tool would on any other failure. No program crashes on a refused call.

Every program has one thread. A tool that would run several threads natively, such as ripgrep, runs on one.

Three programs, `python`, `js`, and `perl`, keep an interpreter alive across calls in a [session](sessions.md), and code in each can call your [tools](tools.md). The other six start fresh on every run. They hold no state between calls, and a file in a granted folder carries anything one run leaves for the next.

## Python

`python` is CPython 3.15.2 with its standard library and 90 packages. NumPy, pandas, SciPy, scikit-learn, statsmodels, and Matplotlib are compiled into the program. Use it for data work, calculation, charts, and documents. It starts from a snapshot, the program's memory saved after the interpreter has started. Each run begins there and skips the start-up work.

It differs from CPython on your machine in four ways.

- It has one thread. Starting a thread raises `RuntimeError`.
- Processes, sockets, loading compiled code at run time, and mapping memory raise `OSError`. A module that needs them may be missing.
- NumPy's default integer is 32-bit.
- Only the compiled packages built in are available. A pure-Python package in a granted folder can be imported.

[Python and Its Packages](python-packages.md) covers the packages and how to add your own code.

## JavaScript

`js` runs JavaScript and TypeScript on QuickJS-ng 0.18.0. It transpiles TypeScript and JSX with OXC before it runs them, and it includes SQLite 3.54.1. It also answers to `node`, `bun`, and `qjs`. Use it when a model writes JavaScript or TypeScript more readily than Python, or for JSON-heavy work.

It is not Node.js, V8, or Bun. It provides a curated set of their interfaces.

- **Provided.** `node:fs`, `node:path`, `node:buffer`, `node:crypto`, `node:zlib`, `node:url`, `node:util`, `node:assert`, `node:events`, `node:querystring`, `node:os`, `bun:sqlite`, `bun:test`, and the `Bun` utilities.
- **Refused.** `node:child_process`, `node:net`, `Bun.spawn`, `Bun.serve`, and `fetch`. Each throws an error that names the sandbox, or is not defined. `fetch` returns a promise that rejects with such an error.

There is no npm and no lookup of a package by name in `node_modules`. A script imports other files by path.

### A JavaScript Session

A JavaScript turn is a global script, and it may use top-level `await`. `let`, `const`, `class`, and `function` declarations carry to later turns. The last expression's value prints as `console.log` prints it, and a declaration prints nothing. Timers and promises finish inside the turn.

A static `import` is refused, with a message that says to write `const m = await import("node:fs")` instead.

A turn's exit status follows Node's rules.

- An uncaught error or an unhandled rejection gives the turn status 1, and the session goes on.
- `process.exitCode` set in a turn is that turn's status.
- A timer that throws prints its error and gives the turn status 1. The turn's other timers still run.
- `process.exit(n)` ends the session.
- A top-level `await` that never settles ends the session too, with status 13.

A turn reads its own standard input with `require("fs").readFileSync(0, "utf8")` or `process.stdin.readAllSync()`.

Open the session as `bun` to run TypeScript turns, where `const n: number = 6; n * 7` prints `42`.

## Perl

`perl` is Perl 5.42.3 with its core modules and core XS extensions, plus `Cpanel::JSON::XS`, `JSON::MaybeXS`, `Text::CSV_XS`, `Text::CSV`, `MIME::Base64`, and `Algorithm::Diff`. One-liners with `-n`, `-p`, `-l`, `-a`, and `-0` work as they do natively. Use it for text processing and for scripts a model already knows in Perl.

It refuses processes, signals, and timers. `fork`, `exec`, `system`, backticks, pipe opens, and `%SIG` handlers die with an error that names the sandbox. It cannot load compiled extensions at run time. Only the XS modules built in are available. It never loads a `.pmc` file in place of a module's `.pm` source.

### A Perl Session

A Perl turn is code in package `main`, as with `perl -e`. Subs, `our` variables, package variables, loaded modules, and open handles carry to later turns. A top-level `my` lasts one turn, and so does a `package` statement. Use `our` or a package variable to keep a value. Nothing is echoed. Print what you want to see.

`strict` and `warnings` are off unless a turn turns them on. `die` prints its error and gives Perl's exit status, 255 by default, and the session goes on. `exit` ends the session, and `END` blocks run when the session closes.

## jq

`jq` is jaq 3.2.0, a Rust reimplementation of jq. It reads and writes JSON, YAML, TOML, XML, CBOR, CSV, TSV, raw text, and raw0. Use it to query and reshape structured data.

It is not the C jq. Its regular expressions use Rust's regex syntax. It has no interactive mode and no history, and its output is not coloured unless `-C` asks for it.

## awk

`awk` is the One True AWK, onetrueawk 20261106, with `--csv` for CSV input. Use it for column sums, filters, and reports over text and CSV.

It is not GNU gawk. It has no `gensub`, `strftime`, `systime`, `asort`, `BEGINFILE`, or in-place editing. `system()` returns -1, and command pipes fail, each with a message on standard error.

## utils

`utils` is one small program with sixteen POSIX file and text commands, `base64`, `cmp`, `column`, `comm`, `df`, `diff`, `du`, `less`, `ln`, `md5sum`, `paste`, `readlink`, `realpath`, `rev`, `sha256sum`, and `yes`. Each command is also a catalog name of its own. Running `diff` and running `utils` with `diff` as its first argument do the same thing.

## sqlite3

`sqlite3` is the SQLite 3.54.1 shell, with FTS5, JSON1, R-Tree, the math functions, and `STRICT` tables. Use it to query a database file in a granted folder, or to load CSV and answer questions with SQL.

It has no file locking. Two runs must not write one database at the same time. A database in a read-only folder can be read and not written. `.shell`, `.system`, and output pipes fail with a message that names the sandbox, and it cannot load extensions. There is no home folder. It reads no `~/.sqliterc` and says so on standard error.

## rg

`rg` is ripgrep 16.0.0. It searches folders, honours `.gitignore`, and writes `--json`. Use it to find text across a granted tree.

It searches with one thread, whatever `-j` says. It has no PCRE2 (`-P`). `--pre`, `-z`, and `--search-zip` need another process, and each fails with an error that names the sandbox.

## sed

`sed` is FreeBSD's sed 14.2.0, with POSIX and extended (`-E`) regular expressions. Use it for line edits, in a stream or in a granted file.

It is not GNU sed. `-i` takes an optional suffix as GNU sed's does, and GNU extensions such as `-z` and `--version` are not accepted. The `e` command and the `e` flag of `s` fail with an error that names the sandbox.

## The Working Directory

A program on your machine starts in a working directory that the operating system keeps for it. WASI keeps none. A WebAssembly program knows only the folders it was given, and it tracks its own working directory itself. wasiverse cannot set it from outside. It passes the run's `cwd` in the `PWD` variable instead, and each program in the catalog changes into that folder before anything else.

That step costs one file call, which checks the folder. A `cwd` of `/` costs none. A folder the program cannot enter ends the run with exit status 125 and the line `wasiverse: cannot enter working directory <path>: <reason>`. No program loads code from that folder as it starts.

A WebAssembly file is one `.wasm` file. One of your own, run with `run_wasm`, gets `PWD` and nothing more. It starts in that folder only if it reads `PWD` and changes to it itself, as the catalog's programs do.

## Files Beside a Program

A program loads the files beside it by its own language's rule, through any grant or mount. wasiverse adds no search path. The same program runs the same way on another machine. Each row is the line a program at `/work/main` writes to load `helper` from the same folder.

| Program | The line in the program | It loads |
|---|---|---|
| `python`, with `local_imports=True` | `import helper` | `/work/helper.py` |
| `node`, `bun` | `import { f } from "./helper.mjs";` | `/work/helper.mjs` |
| `node`, `bun` (CommonJS) | `const h = require("./helper.cjs");` | `/work/helper.cjs` |
| `bun` (TypeScript) | `import { f } from "./helper";` | `/work/helper.ts` |
| `perl` | `use FindBin; use lib $FindBin::Bin; use Helper;` | `/work/Helper.pm` |
| `jq -f` | `import "helper" as h {search: "./"};` | `/work/helper.jq` |

**JavaScript.** A relative import works as it does in Node. It resolves from the file that holds it. A bare name such as `lodash` fails with `Cannot find module`, because there is no npm and no `node_modules` to look in. Only the built-in modules answer to a bare name. The rules in full:

- A name that begins with `./`, `../`, or `/`, or is `.` or `..` alone, is a path.
- Code given with `-e` resolves from the working directory.
- A name with no extension tries `.ts`, `.tsx`, `.js`, `.mjs`, `.cjs`, and `.json`, then `index.ts` and `index.js` in a folder of that name.
- A name that ends in `/`, and `.` or `..` alone, tries only the folder's index files.
- A name that matches two of these files is refused. Name the file with its extension instead.
- A `.js` name does not load a `.ts` file.
- An imported `.json` file is parsed as data, with or without `with { type: "json" }`, and a leading byte-order mark is dropped first.

**Perl.** `-I <folder>`, `PERL5LIB`, and `use lib` with a path name a folder. `-I.`, `use lib '.'`, `require "./x.pl"`, and `do "./x.pl"` mean the working directory, and they need `cwd`.

**jq.** jq looks for a module only in the folders it is told to search. An import's `search` key names one, and `-L` names more. Without either, jq falls back to a folder under `HOME`. Pass `-L` or the `search` key to be sure which folder it reads. The rules in full:

- The `search` key resolves from the file that holds the import, or from the working directory in a filter given on the command line.
- `-L <folder>` adds a folder that every import searches after its `search` key.
- A path such as `"./helper"` with no `search` key is looked for in those folders, not beside the file.
- With no `-L`, jq also looks in `$HOME/.jq`, or, with no `HOME`, in a folder named `~/.jq` under the working directory.

## Calling Tools From a Program

Code in the Python, JavaScript, and Perl programs can call tools. Each calls them in its own language, with the same checks, the same gate, and the same record.

| Program | Import the tools | Call one | List them |
|---|---|---|---|
| `python` | `from host import tools` | `tools.list_invoices("EMEA")` | `help(tools)` |
| `js` | `const { tools } = require("wasiverse:host")` | `tools.list_invoices({ region: "EMEA" })` | `tools.help()` |
| `perl` | `use Host::Tools;` | `Host::Tools->list_invoices(region => "EMEA")` | `Host::Tools->help` |

In JavaScript, a call is synchronous and returns the tool's value. A failure throws a `ToolError` with a `.kind`, and a call the gate denies throws `ToolDenied`. Both come from `wasiverse:host`. In Perl, a call returns the value, such as a hash reference, and a failure dies with a `Host::Tools::Error` object that has `->kind` and `->message`.

The tools object has a few names of its own, such as `help` and `call`. A tool may share one of them. `tools.help()` and `Host::Tools->help` still list the tools. `call` reaches any tool by its name, as `tools.call("help", { topic: "x" })` in JavaScript or `Host::Tools->call("help", topic => "x")` in Perl.

- In JavaScript the object keeps `help`, `call`, `then`, `toJSON`, and the names every object has.
- In Perl the package keeps `help`, `call`, and its other subs, which `manual("perl")` lists.

Python, Node, Bun, and Rust can each offer tools, in their own style. [Tools](tools.md) shows how, and the [Python](python.md), [Node and Bun](node.md), and [Rust](rust.md) pages list the names.

## Manuals

Every catalog name has a manual. It says what that name does in the sandbox, the options this build accepts, how it differs from the native tool, its exit status, and examples. Read one with `wasiverse manual <name>` or `manual(name)` in any library. Names that behave alike share a text. The 31 names have 27 manuals.

A manual has seven sections, `NAME`, `SYNOPSIS`, `DESCRIPTION`, `OPTIONS`, `DIFFERENCES`, `EXIT STATUS`, and `EXAMPLES`, in that order. It is at most 8,192 bytes, small enough to put in a prompt.

Every example in a manual is run in the project's checks, against files in a fixed read-only folder at `/examples`. An example looks like this.

```text
    $ printf 'hello\n' | rev
    olleh
    [exit 0]
```

The `$` line is a shell command, and a leading `printf '...' |` gives the standard input. The lines after it are the exact standard output, and the bracket line is the exit status. A program that writes without end, such as `yes`, ends with `[stopped after N bytes]` instead.

## Compiled Ahead of Time

Each release compiles every program to native code for six platforms, Linux, macOS, and Windows, each on x86-64 and aarch64. The compiled programs are pinned in the catalog beside the programs. On those platforms, a download includes the compiled program, and the first run compiles nothing. On another platform, which only the Rust crate and `cargo install` reach, the first run compiles the program and keeps the result in a private cache. `wasiverse download --compile` does that work at download time instead.

## In One Line

Nine command-line programs, each the tool you know compiled to WebAssembly, each with the same sandbox, and three of them with sessions and tools.
