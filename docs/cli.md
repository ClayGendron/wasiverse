# The Command

`wasiverse` is a command that runs the catalog's programs in the sandbox from your shell. It also downloads and checks programs, lists them, and prints their manuals. It is one native binary with nothing else to install. `pip`, `uv tool`, `pipx`, `cargo install`, and the install script put `wasiverse` on your path. With npm, run it as `npx wasiverse`. [Install](install.md) lists the routes.

```sh
wasiverse run jq -c '.a + 1' <<< '{"a": 41}'
```

```text
42
```

The first time you run a program, the command downloads it, checks every file against the SHA-256 the release pins, and keeps it for later runs. The libraries never download during a run. The command does, because a person at a shell expects it to.

## Subcommands

| Subcommand | What it does |
|---|---|
| `run` | Runs a program in the sandbox |
| `download` | Downloads programs and checks them against their pins |
| `catalog` | Lists the programs, their aliases, and their sizes |
| `manual` | Prints a program's manual |
| `packages` | Lists the packages a program carries. Only `python` has a listing |
| `compile` | Compiles a program to native code ahead of time |
| `verify` | Checks downloaded programs against their pins |

`wasiverse --help` and `wasiverse <subcommand> --help` print help on standard output. A usage error prints it on standard error and exits 2. `wasiverse --version` prints the version, the build's platform, and the catalog's release.

## Run

`wasiverse run` takes options for itself, then the program's name, then the program's own arguments. Every word after the name goes to the program, options included.

```sh
# read a granted folder, and write in another
wasiverse run --grant ./data:/data python -c 'import os; print(os.listdir("/data"))'
wasiverse run --grant-writable ./work:/work sed -i 's/draft/final/g' /work/notes.txt
```

Standard input is passed to the program when it is a pipe or a file.

| Option | What it does | Default |
|---|---|---|
| `--grant <host>:<sandbox>` | Grants a folder from your machine, read-only, at a path in the sandbox | none |
| `--grant-writable <host>:<sandbox>` | Grants a folder the program may write | none |
| `--root <folder>` | Gives the program a folder from your machine as its `/`, writable | none |
| `--cwd <path>` | Starts the program in this sandbox folder, which a grant or the root must serve | `/` |
| `--env <KEY>=<VALUE>` | Gives the program one environment variable; repeat it for more. The program sees only the variables named here | none |
| `--entrypoint <name>` | With `--wasm`, starts the WebAssembly file at this export, or `command` or `reactor` | `command` |
| `--timeout-s <seconds>` | Time limit, in seconds | 60 |
| `--max-fuel <n>` | Compute limit, in instructions | none |
| `--max-memory-bytes <n>` | Memory limit, from 1 byte to 4 GiB | 1 GiB |
| `--max-output-bytes <n>` | Bytes kept of standard output and of standard error | 16 MiB |
| `--max-stdin-bytes <n>` | Bytes read from standard input | 64 MiB |
| `--max-file-calls <n>` | File-call limit | 10,000 |
| `--max-open-files <n>` | Limit on files open at once | 1,024 |
| `--max-wasm-bytes <n>` | With `--wasm`, the largest file compiled, or `none` | 128 MiB |
| `--max-wasm-function-cost <n>` | With `--wasm`, the highest estimated compile cost of one function, or `none` | 1,000 |
| `--seed <64 hex digits>` | Seeds the random bytes the program reads | your system's random source |
| `--virtual-clock` | Gives the program a clock that only it moves | your machine's clocks |
| `--no-download` | Runs only a program already downloaded | off |
| `--wasm <path>` | Runs a WebAssembly file of your own instead of a catalog program. The file is trusted to compile, as [The Sandbox](sandbox.md#limits) explains | none |
| `--store <path>` | Runs from another store. `WASIVERSE_STORE` does the same | your platform's folder |
| `--catalog <path>` | Runs a program of a catalog file of your own instead of the built-in one. Its programs are compiled with no compile limit, so name only a catalog you trust | the built-in catalog |
| `--cache-dir <path>` | Keeps compiled programs in another folder. `WASIVERSE_CACHE` does the same | your platform's folder |
| `--trust-copied-cache` | Loads compiled programs from a cache copied from another folder or host. A compiled program is native code, so copy only a cache you made, from a place only you can write | off |
| `--json` | Prints one JSON object with the output and the counters | off |

`--seed` and `--virtual-clock` make a run repeatable. Either one also sorts folder listings, gives every file the same times, and makes NaN values the same on every processor.

A program that is not downloaded is fetched first. The command prints one line on standard error before the first request and one when the files are checked. With `--no-download`, or `WASIVERSE_NO_DOWNLOAD=1`, a missing program exits 3 and says how to get it.

The cache folder must be yours alone. The command makes it that way when it creates it. A folder that others can write is not used, and on Linux and macOS neither is one that others can read. Each program is then compiled again in memory, and the command prints one warning line on standard error that names the folder. A cache copied from another folder or host is not used either, unless you pass `--trust-copied-cache`. The program is compiled again, and the warning line says that the copy was refused.

A WebAssembly file over `--max-wasm-bytes` or `--max-wasm-function-cost` is refused before the command reads standard input, and the command exits 1. The refusal names the function by its index in the file, its estimate, the flag, and what most of the estimate comes from, as in `error: function 12 of the WebAssembly file has an estimated compile cost of at least 1001, over --max-wasm-function-cost (1000), mostly from 22250 branches that follow one another`. A large function of generated code may be refused. For a file you trust, raise `--max-wasm-function-cost`, or pass `none`.

When the command cannot write the program's output, it says so and exits 1. A closed pipe ends it quietly with status 1.

### Exit Status

The command exits with the program's own exit status. A program stopped at a limit, or one that could not enter its working directory, exits 125, and one line on standard error says why, such as `wasiverse: the program was stopped (out of fuel)`. A grant the command cannot open, or a `--cwd` that no grant serves, is refused before the program starts, with exit status 1.

### JSON Output

`--json` prints the run as one object. `stdout` and `stderr` hold the program's output, and `stopped` says why the program was stopped, or is `null`. `fuel_used` and `peak_memory_bytes` measure the run, and `stats` holds the process's counters. This run is a first one, which compiles jq and writes it to the cache. A later run loads it from the cache instead, and its `stats` says so.

```sh
# the run and its counters as one object
wasiverse run --json jq -n '[1,2]|add'
```

```text
{
  "program": "jq",
  "exit_code": 0,
  "stopped": null,
  "stdout": "3\n",
  "stderr": "",
  "fuel_used": 4550500,
  "peak_memory_bytes": 1716736,
  "stats": {
    "compiled": 1,
    "loaded_from_cache": 0,
    "written_to_cache": 1,
    "snapshots_made": 0,
    "snapshot_starts": 0,
    "sessions_open": 0,
    "tool_threads_running": 0,
    "tool_calls_left_running": 0
  }
}
```

## Download

`wasiverse download` fetches programs ahead of time and checks every file against its pin before it keeps it. A program already downloaded and checked costs no request.

```sh
# fetch three programs now, or every one
wasiverse download python jq rg
wasiverse download --all
```

With no program named, it lists the catalog on standard error and exits 2.

| Option | What it does |
|---|---|
| `--all` | Downloads every program |
| `--from <folder>` | Reads the release's files from a folder and opens no connection |
| `--base-url <url>` | Downloads from a mirror. `WASIVERSE_BASE_URL` does the same |
| `--store <path>` | Keeps the programs in another store. `WASIVERSE_STORE` does the same |
| `--cache-dir <path>` | Keeps compiled programs in another folder. `WASIVERSE_CACHE` does the same |
| `--compile` | Compiles each program into the cache when the release has no compiled program for this platform |
| `--json` | Prints the files it checked as JSON |

A download that cannot reach a file, or cannot write it to the store, names the file and the reason and exits 1. A file that arrives and does not match its pin is refused, and the store keeps nothing of it.

A mirror must be `https://`, or `http://` on a loopback address. A release has compiled programs for Linux, macOS, and Windows on x86-64 and aarch64. On those platforms, a download includes the compiled program, and the first run compiles nothing.

## Catalog, Manual, and Packages

`wasiverse catalog` lists every program, its aliases, and its download size. `--json` prints the list as JSON.

`wasiverse manual <name>` prints the manual of a program or an alias, whether or not it is downloaded. Each manual says how the program differs from the tool you know. An unknown name lists every name on standard error and exits 2.

`wasiverse packages python` lists the packages the Python program carries, one per line, with its version and the names it is imported by. `--json` prints them as JSON. Another program exits 2 with one line that says it has no listing.

```sh
# read jq's manual and list Python's packages
wasiverse manual jq
wasiverse packages python --json
```

## Compile and Verify

`wasiverse compile --program <name>` compiles a downloaded program into the cache. With `--target <triple>` and `--out <path>`, it compiles a WebAssembly file for another platform. Such a file, from `--wasm <path>`, is held to `--max-wasm-bytes` and `--max-wasm-function-cost` before it is compiled, as `run --wasm` holds one. The `--out` path may not be inside a cache folder: the platform's, the one `WASIVERSE_CACHE` names, or the one `--cache-dir` names.

`wasiverse verify --all` checks every program in the catalog against its SHA-256 digests, and `--programs jq,python` checks the ones named. A program that is not downloaded counts as missing. It prints one line per program and exits non-zero on any missing or changed byte. With neither option, it exits 2.

## The Store

The store is the folder where downloaded programs are kept. The command, Python, Node, Bun, and Rust share one store. A program one of them downloaded is found by the others with no request. `WASIVERSE_STORE` or `--store` names another one. [Running in Production](production.md) covers where to put it on a server.

## In One Line

`wasiverse run` runs a program from your shell with the same grants and limits as the libraries, and downloads it on first use.
