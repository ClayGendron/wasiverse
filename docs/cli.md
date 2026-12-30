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
| `verify` | Checks downloaded programs against their pins, and the compile cache against its digests |

`wasiverse --help` and `wasiverse <subcommand> --help` print help on standard output. A usage error prints it on standard error and exits 2. `wasiverse --version` prints the version, the build's platform, and the catalog's release.

Four options mean the same in every subcommand that takes them.

| Option | What it does | Default |
|---|---|---|
| `--store <path>` | Uses another store. `WASIVERSE_STORE` does the same | your platform's folder |
| `--cache-dir <path>` | Keeps compiled programs in another folder. `WASIVERSE_CACHE` does the same | your platform's folder |
| `--system-cache` | Uses the system's shared compile cache, `/usr/local/share/wasiverse/cache` on Linux and macOS, and `%ProgramData%\wasiverse\cache` on Windows. An administrator fills it, and others may read it. `--cache-dir` wins over it | off |
| `--catalog <path>` | Reads the programs from a catalog file of your own in place of the built-in one. Such a catalog installs no compiled program into the default cache or the system cache. Its programs are held to the [compile limits](sandbox.md#limits), which do not bound every compile, so name only a catalog you trust. A catalog file, `artifacts.toml`, is for the version of wasiverse that made it, and its format is not a promise between versions | the built-in catalog |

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
| `--wasm <path>` | Runs a WebAssembly file of your own instead of a catalog program. The file is trusted to compile, as [Limits](sandbox.md#limits) explains | none |
| `--entrypoint <name>` | With `--wasm`, starts the WebAssembly file at this export, or `command` or `reactor` | `command` |
| `--max-wasm-bytes <n>` | With `--wasm` or `--catalog`, the largest file compiled, or `none` | 128 MiB |
| `--max-wasm-function-cost <n>` | With `--wasm` or `--catalog`, the highest estimated compile cost of one function, as [Limits](sandbox.md#limits) says, or `none` | 1,000 |
| `--timeout-s <seconds>` | Time limit, in seconds | 60 |
| `--max-fuel <n>` | Compute limit, in instructions | none |
| `--max-memory-bytes <n>` | Memory limit, from 1 byte to 4 GiB | 1 GiB |
| `--max-output-bytes <n>` | Bytes kept of standard output and of standard error | 16 MiB |
| `--max-stdin-bytes <n>` | Bytes read from standard input | 64 MiB |
| `--max-file-calls <n>` | File-call limit | 10,000 |
| `--max-open-files <n>` | Limit on files open at once | 1,024 |
| `--seed <64 hex digits>` | Seeds the random bytes the program reads | your system's random source |
| `--virtual-clock` | Gives the program a clock that only it moves | your machine's clocks |
| `--no-download` | Runs only a program already downloaded | off |
| `--cpu-profile <profile>` | Compiles for any processor of your platform's kind, `portable`, or for this machine's processor alone, `native`. The profile is part of the compiled program's name in the cache | `portable` |
| `--trust-copied-cache` | Loads compiled programs from a cache copied from another folder or host. A compiled program is native code, so copy only a cache you made, from a place only you can write | off |
| `--store`, `--cache-dir`, `--system-cache`, `--catalog` | As [above](#subcommands) | |
| `--json` | Prints one JSON object with the output and the counters | off |

`--seed` and `--virtual-clock` make a run repeatable. Either one also sorts folder listings, gives every file the same times, and makes NaN values the same on every processor.

A program that is not downloaded is fetched first. The command prints one line on standard error before the first request and one when the files are checked. With `--no-download`, or `WASIVERSE_NO_DOWNLOAD=1`, a missing program exits 3 and says how to get it.

The cache folder must be yours alone. The command makes it that way when it creates it. A folder that others can write is not used, and on Linux and macOS neither is one that others can read. Each program is then compiled again in memory, and the command prints one warning line on standard error that names the folder. A cache copied from another folder or host is not used either, unless you pass `--trust-copied-cache`. The program is compiled again, and the warning line says that the copy was refused.

A WebAssembly file over `--max-wasm-bytes` or `--max-wasm-function-cost` is refused before the command reads standard input, and the command exits 1. The refusal names the function by its index in the file, its estimate, the flag, and what most of the estimate comes from, as in `error: function 12 of the WebAssembly file has an estimated compile cost of at least 1001, over --max-wasm-function-cost (1000), mostly from 22250 branches that follow one another`. A large function of generated code may be refused. For a file you trust, raise `--max-wasm-function-cost`, or pass `none`. A program from a catalog of your own is held to the same two limits when a run is about to compile it.

When the command cannot write the program's output, it says so and exits 1. A closed pipe ends it quietly with status 1.

### Exit Status

The command exits with the program's own exit status. A program stopped at a limit, or one that could not enter its working directory, exits 125, and one line on standard error says why, such as `wasiverse: the program was stopped (out of fuel)`. A grant the command cannot open, or a `--cwd` that no grant serves, is refused before the program starts, with exit status 1. So is a `--wasm` file over one of its compile limits. An option the command cannot take, such as an unknown one or a `--timeout-s` too long to hold, exits 2.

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
| `--compile` | Compiles each program into the cache when the release has no compiled program for this platform. A program from a catalog of your own is held to the default compile limits first |
| `--cpu-profile <profile>` | With `--compile`, compiles for `portable` or `native`, as `run` does |
| `--store`, `--cache-dir`, `--system-cache`, `--catalog` | As [above](#subcommands) |
| `--json` | Prints the files it checked as JSON |

A download that cannot reach a file, or cannot write it to the store, names the file and the reason and exits 1. A file that arrives and does not match its pin is refused, and the store keeps nothing of it.

A mirror must be `https://`, or `http://` on a loopback address. A release has compiled programs for Linux, macOS, and Windows on x86-64 and aarch64. On those platforms, a download includes the compiled program, and the first run compiles nothing.

## Catalog

`wasiverse catalog` lists every program, its aliases, and its download size. `--json` prints the list as JSON. `--catalog` lists a catalog of your own.

## Manual

`wasiverse manual <name>` prints the manual of a program or an alias, whether or not it is downloaded. Each manual says how the program differs from the tool you know. An unknown name lists every name on standard error and exits 2. It takes no option.

## Packages

`wasiverse packages python` lists the packages the Python program carries, one per line, with its version and the names it is imported by. `--json` prints them as JSON. `--store` and `--catalog` name another store and another catalog, as [above](#subcommands). Another program exits 2 with one line that says it has no listing.

```sh
# read jq's manual and list Python's packages
wasiverse manual jq
wasiverse packages python --json
```

## Compile

`wasiverse compile --program <name>` compiles a downloaded program into the cache. `--wasm <path>` compiles a WebAssembly file of your own instead. Such a file is held to `--max-wasm-bytes` and `--max-wasm-function-cost` before it is compiled, as `run --wasm` holds one. So is a program from a catalog of your own. Once compiled into the cache, a program is not held to the limits again, so this is how to accept one that a run, a session, or a download refuses. Pass `--max-wasm-function-cost none` for a program you trust.

| Option | What it does |
|---|---|
| `--program <name>` | Compiles a downloaded program |
| `--wasm <path>` | Compiles a WebAssembly file of your own |
| `--max-wasm-bytes <n>`, `--max-wasm-function-cost <n>` | With `--wasm` or `--catalog`, the two compile limits, as `run` takes them |
| `--target <triple>` | Compiles for another platform, such as `aarch64-unknown-linux-gnu` |
| `--out <path>` | Writes the compiled program to this file instead of the cache. The path may not be inside a cache folder the command knows, whether the platform's, the one `WASIVERSE_CACHE` names, or the one `--cache-dir` names |
| `--cpu-profile <profile>` | Compiles for `portable` or `native`, as `run` does |
| `--store`, `--cache-dir`, `--system-cache`, `--catalog` | As [above](#subcommands) |
| `--json` | Prints what it compiled as JSON |

## Verify

`wasiverse verify` checks downloaded programs against their SHA-256 digests. A program that is not downloaded counts as missing. It prints one line per program and exits non-zero on any missing or changed byte. With none of `--all`, `--programs`, and `--cache`, it exits 2.

| Option | What it does |
|---|---|
| `--all` | Checks every program in the catalog |
| `--programs <names>` | Checks the programs named, as `--programs jq,python` |
| `--cache` | Checks each compiled program in the cache against the digest kept beside it |
| `--store`, `--cache-dir`, `--system-cache`, `--catalog` | As [above](#subcommands) |
| `--json` | Prints the report as JSON |

## The Store

The store is the folder where downloaded programs are kept. The command and every library share one store, as [The Store and the Cache](store.md) explains. [Run in Production](production.md) covers where to put it on a server.
