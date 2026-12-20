# Python

The `wasiverse` package runs the catalog's programs from Python. The catalog is the list of programs built into the package. This page goes from installing it to tools and sessions, then lists every name the package offers. The general pages explain the ideas. This one shows the Python for them.

## Install

```sh
pip install wasiverse
```

The wheel needs Python 3.11 or later and is built for Linux, macOS, and Windows. It also puts the `wasiverse` command on your path. Importing `wasiverse` starts no engine, the part that compiles and runs programs. The engine starts on the first call that needs it.

## Download, Then Run

A program is downloaded once and kept in the store, the folder where wasiverse keeps programs. `download` fetches a program, checks every file against the SHA-256 its release pins, and makes no request for a file already checked. `run` never downloads.

```python
import wasiverse

wasiverse.download("jq")
done = wasiverse.run("jq", ["-n", "[1,2]|add"])
print(done.exit_code, done.stdout.decode(), end="")
```

```text
0 3
```

`run` takes the program's name, its arguments, and options by keyword. It returns a `Completed`, the result of a finished run. A program that is not downloaded raises `NotDownloaded`, whose message names the command that fetches it. A download that cannot reach a file, or cannot write it to the store, raises `DownloadFailed`, whose message names the file and the reason.

A program reads standard input from `stdin` and its environment from `env`.

```python
# give the program lines on standard input
code = "import sys\nfor line in sys.stdin:\n    print(line.strip().upper())"
done = wasiverse.run("python", ["-c", code], stdin=b"east\nwest\n")
print(done.stdout.decode(), end="")
```

```text
EAST
WEST
```

## Without Blocking

`run_async` is the same call for `asyncio`. It yields to the event loop while the program runs. `on_output` receives each piece of output as the program writes it, which lets you show progress before the run ends.

```python
import asyncio

import wasiverse


async def main() -> None:
    # print each piece of output as the program writes it
    code = "for n in range(3):\n    print('step', n, flush=True)"
    done = await wasiverse.run_async(
        "python", ["-c", code], on_output=lambda chunk: print("got", chunk.data)
    )
    print("exit", done.exit_code)


asyncio.run(main())
```

```text
got b'step 0\n'
got b'step 1\n'
got b'step 2\n'
exit 0
```

To stop a running call, cancel its task, and the `await` raises `asyncio.CancelledError`. The blocking `run` takes `cancel=`, a `threading.Event` that stops the program when set. That run returns with `stopped` set to `"cancelled"`. The program sees a cancel at its next check, so one more tool call or output callback may reach your code after you set the event. When your own provider, tool, or callback sets it, wasiverse asks your code for nothing more in that run. It only tells a provider to close what the program still held open, without saving.

## Grants and Limits

`Grant` gives a program a folder from your machine. Its first argument is the folder on your machine, `host_path`. Its second is where the program sees it, `sandbox_path`. It is read-only unless you pass `writable=True`.

```python
from pathlib import Path

from wasiverse import Grant, run

# a file to read, and a folder to write in
Path("data").mkdir(exist_ok=True)
Path("data/sales.csv").write_text("region,amount\neast,165\nwest,80\n")
Path("out").mkdir(exist_ok=True)

# data is read-only, out is writable
grants = [Grant("data", "/data"), Grant("out", "/out", writable=True)]
done = run("python", ["-c", "print(open('/data/sales.csv').read())"], grants=grants)
```

Every limit is a keyword argument of the call. To use the same limits on many calls, keep them in a dictionary.

```python
# ten seconds, five billion instructions, and 256 MiB
limits = {"timeout_s": 10, "max_fuel": 5_000_000_000, "max_memory_bytes": 256 << 20}
done = run("python", ["-c", "print(sum(range(10)))"], **limits)
```

`cwd` names the folder the program starts in. It must be a folder that a grant or a mount serves. [The Sandbox](sandbox.md) shows what a program sees at each limit.

## Mounts

A mount is a folder whose files come from your code. Write a provider, an object with three methods, and pass it in a `Mount` with the path where the program sees it.

- `stat(path)` returns a `Stat`, with the kind, `"file"` or `"dir"`, the size, and `mtime_ns`, the time it was changed. The size and the time are 0 when left out.
- `list(path)` returns the folder's entries as `(name, kind)` pairs.
- `read(path)` returns the file's bytes.

Paths are relative to the mount and begin with `/`. A missing path raises `FileNotFoundError`, which the program sees as a missing file. `stat` answers `"dir"` for every folder your paths imply, even where a flat store keeps no entry for it. Otherwise a program's `..` and `chdir` there fail.

```python
import wasiverse
from wasiverse import Mount, Stat

REPORTS = {"/q1.txt": b"revenue 3632\n", "/q2.txt": b"revenue 3606\n"}


# a read-only folder served from a dictionary
class Reports:
    def stat(self, path: str) -> Stat:
        if path == "/":
            return Stat("dir")
        if path not in REPORTS:
            raise FileNotFoundError(path)
        return Stat("file", size=len(REPORTS[path]))

    def list(self, path: str) -> list[tuple[str, str]]:
        return [(name.lstrip("/"), "file") for name in sorted(REPORTS)]

    def read(self, path: str) -> bytes:
        return REPORTS[path]


code = """
import os
for name in sorted(os.listdir("/reports")):
    print(name, open("/reports/" + name).read().strip())
"""
done = wasiverse.run("python", ["-c", code], mounts=[Mount(Reports(), "/reports")])
print(done.stdout.decode(), end="")
```

```text
q1.txt revenue 3632
q2.txt revenue 3606
```

A writable mount's provider also answers `write`, `mkdir`, `remove`, `rmdir`, and `rename`. A call that Linux refuses, such as a file made under a file or a folder renamed onto a file, reaches none of them, and the program gets Linux's errno. Each call first asks `stat`, and `list` where a folder must be empty, as [Mounts](sandbox.md#mounts) lists. An open that creates or empties a file writes the empty file at once. The program's other writes reach `write` when it closes the file, and those to a file still open reach it when the program exits, with any status. A stop at a limit throws those away, and leaves an emptied or new file empty. `write`, `mkdir`, `remove`, `rmdir`, and `rename` return `None` or an `Errno`. `WritableFileProvider` types them so, and a writable `Mount` takes its provider as one, so a type checker refuses the count `Path.write_bytes` returns where the mount is made. Any other value is your provider's fault when it runs, and the program gets `EIO`. Your change may still stand in your store, and the fault's reason says so. [Mounts](sandbox.md#mounts) gives every rule, the same in Node. A provider's methods may be `async def` in `run_async`. A task cancelled while the run hands its open files over at the end can leave some of them written and others not, and the cancelled call returns no record. The result's `files` records the run's file calls, the calls your provider failed, and the writes that did not reach it, as [the file record](sandbox.md#the-file-record) says.

A mount needs no provider when its files are held in memory. `MemorySource(files, dirs)` takes a mapping of each path within the mount to its bytes or its text, kept as UTF-8, and the paths of empty folders. Pass it as a mount's source, as in `Mount(MemorySource({"/q1.txt": b"revenue 3632\n"}), "/reports")`. A writable one keeps the program's writes for the run or the session. Your mapping never changes. Node's `MemorySource` and Rust's `MountSource::Memory` serve the same files. A name the mount would lose is refused here with `ValueError`, and so is text or a name with a lone surrogate. A name whose path is too long for a program to open is refused when a run or a session starts with it mounted. The files count against `max_staged_bytes`, as [Memory Sources](sandbox.md#memory-sources) says.

## Tools

`@tool` makes a function a tool. Pass tools in `tools=`, and code in the program imports them from `host`. A `gate=` function sees each call first, and `done.tools` records every call.

```python
import wasiverse
from wasiverse.tools import tool

INVOICES = [
    {"region": "EMEA", "amount": 1200, "overdue": True},
    {"region": "EMEA", "amount": 800, "overdue": False},
    {"region": "APAC", "amount": 450, "overdue": True},
    {"region": "EMEA", "amount": 300, "overdue": True},
]


# the program sees this function's name, signature, and docstring
@tool
def list_invoices(region: str) -> list[dict]:
    """List the invoices of a region.

    Args:
        region: The region's name, such as "EMEA".
    """
    return [row for row in INVOICES if row["region"] == region]


code = """
from host import tools

overdue = [row for row in tools.list_invoices("EMEA") if row["overdue"]]
print(len(overdue), "overdue,", sum(row["amount"] for row in overdue), "owed")
"""

done = wasiverse.run("python", ["-c", code], tools=[list_invoices])
print(done.stdout.decode(), end="")
```

```text
2 overdue, 1500 owed
```

Code in the JavaScript and Perl programs calls the same tools. [Tools](tools.md) covers the gate, the record, the errors a program sees, and the pattern of one program that calls several tools.

## Sessions and Snapshots

`open_session` opens a session, one interpreter kept alive across turns. Use it with `with`, or call `close()`. `session.run(code)` runs a turn, and `await session.run_async(code)` runs one without blocking. `session.snapshot()` saves the session's memory, and `open_session(program, snapshot=s)` starts a new session from it.

```python
import wasiverse

# load once, then start each session from the snapshot
with wasiverse.open_session("python") as base:
    base.run("import pandas as pd\nsales = pd.Series({'east': 165, 'west': 80})")
    snapshot = base.snapshot()

with wasiverse.open_session("python", snapshot=snapshot) as session:
    print(session.run("sales.sum()").stdout.decode(), end="")
```

```text
np.int64(245)
```

A session ends when you close it, after `idle_timeout_s` seconds with no turn (900 by default), or after `lifetime_s` seconds (no limit by default). `idle_timeout_s=None` turns off the idle limit. A turn on an ended session raises `SessionEnded`, and `session.ended_reason` holds the reason. A timer ends a session at its idle limit or its lifetime, with no call from you, and its program's shutdown does not run. A turn or a snapshot asked while a turn is running, or while a snapshot is being made, raises `SessionBusy`. `close()` from another thread cancels a running turn, and the session ends `closed`. A session whose working directory cannot be entered opens, and its first turn raises `SessionEnded`. A session still open when a pytest run ends is closed with its shutdown skipped, and quietly, because pytest turns faulthandler off as it ends. Close each session in the test that opens it. [Sessions and Snapshots](sessions.md) shows the pattern of one session per conversation.

## A Store of Your Own

The functions above use the default store, `$WASIVERSE_STORE` or your platform's folder for it. `Wasiverse(store=None, cache_dir=None, disable_cache=False, pooling=False, *, trust_copied_cache=False)` holds a store and a compile cache of your choosing, and offers every function above as a method. `disable_cache=True` compiles each program afresh and keeps nothing. `trust_copied_cache=True` loads a cache copied from another folder or host, which is otherwise compiled again. Copy only a cache you made, as [Running in Production](production.md#two-folders) explains. `pooling=True` keeps memory for 16 runs of at most 1 GiB ready, and a seventeenth run at the same moment raises `PoolExhausted`.

```python
# keep this application's programs in its own folder
wv = wasiverse.Wasiverse(store="/srv/agent/programs")
wv.download("python")
done = wv.run("python", ["-c", "print('hello')"])
```

[Running in Production](production.md) covers where to put the store and the cache when you deploy.

## Errors

| Error | When |
|---|---|
| `UnknownProgram` | No program in the catalog has the name |
| `NotDownloaded` | The program is in the catalog and not in the store, or its files do not match their pins |
| `DownloadFailed` | A download could not reach a program's file, or could not write it to the store |
| `NotSupported` | The program has no sessions, snapshots, tools, or package listing |
| `SessionEnded` | A turn on a session that is closed, idle too long, past its lifetime, or ended by its program, or whose earlier turn was stopped at a limit |
| `SessionBusy` | A turn or a snapshot asked of a session while a turn is running or a snapshot is being made. Once a close is under way, the session raises `SessionEnded` instead |
| `SnapshotMismatch` | A snapshot given to another program, or to a program whose files changed |
| `SnapshotFailed` | A snapshot could not be made, because a file was left open, the code failed, or no turn of the session has returned yet |
| `TypeError`, `ValueError` | An argument of the wrong type or value |

[When a Run Fails](when-a-run-fails.md) shows each failure and what to do about it.

`ToolError` and `ToolDenied` are in `wasiverse` and in `wasiverse.tools`. A tool raises them to fail a call with a message the program reads. The program receives them, and `run` does not raise. `@tool(timeout_s=5)` limits one call of a tool, and a call past it reaches the program as `ToolTimeout`. While four calls are left running past their limits, the run refuses further calls until one ends.

A program that fails is not an error of the call. Its exit code, output, and `stopped` are in the `Completed`. [The Sandbox](sandbox.md#every-value-of-stopped) lists every value of `stopped`.

## Reference

### Functions

| Function | What it does |
|---|---|
| `download(programs, *, from_dir=None)` | Downloads programs, a name or a list of names, and checks each file. It returns a list of `DownloadedFile`. `from_dir` reads the release's files from a folder |
| `run(program, args=(), **options)` | Runs a program and returns a `Completed` |
| `run_async(program, args=(), *, executor=None, **options)` | The same, without blocking. `executor` is the `concurrent.futures.Executor` that starts the run |
| `run_wasm(wasm, args=(), **options)` | Runs a WebAssembly file of your own, from its bytes or a path |
| `run_wasm_async(wasm, args=(), **options)` | The same, without blocking |
| `open_session(program, **options)` | Opens a session |
| `make_snapshot(program, code=None, packages=None, **options)` | Runs code, or imports the packages named, in a new session and returns its `Snapshot`. Its timeout is 600 seconds by default |
| `packages(program)` | Lists a program's packages. Only `python` has a listing |
| `catalog()` | Lists every program, as `Program` |
| `manual(name)` | Returns a program's manual |
| `stats()` | Returns the process's counters |

### Options of a Run

| Option | What it does | Default |
|---|---|---|
| `stdin` | Bytes the program reads on standard input | none |
| `env` | The program's environment | empty |
| `grants` | Folders of your machine, as `Grant` | none |
| `mounts` | Folders served by your code, as `Mount` | none |
| `cwd` | The folder the program starts in | `/` |
| `root` | A writable folder the program sees as `/`, `True` for a private one, as [The Sandbox](sandbox.md#a-folder-as) explains | `False` |
| `timeout_s` | Time limit, in seconds | 60 |
| `max_fuel` | Compute limit, in instructions | none |
| `max_memory_bytes` | Memory limit | 1 GiB |
| `max_output_bytes` | Bytes kept of each output stream | 16 MiB |
| `output_keep` | Keep the `"head"` or the `"tail"` of long output | `"head"` |
| `max_file_calls` | File-call limit | 10,000 |
| `max_open_files` | Limit on files open at once | 1,024 |
| `max_staged_bytes` | Limit on the bytes the memory mounts hold together, their starting files and the program's writes, and apart, on the bytes your path providers' open files hold. `None` gives the default, not no limit | the smaller of `max_memory_bytes` and 64 MiB |
| `tools` | Tools the program may call | none |
| `gate` | Your function that sees each tool call first | none |
| `max_tool_requests` | Limit on tool requests | 1,000 |
| `max_tool_request_bytes` | Limit on the bytes of all tool requests | 16 MiB |
| `on_host_call` | Your function that answers each host call. It takes the request the program sends through its import as bytes and returns the answer as bytes, as [the tool protocol](tool-protocol.md#one-import-two-layers) describes. Not with `tools` | none |
| `max_host_call_bytes` | Size limit of one request to `on_host_call` | 1 MiB |
| `on_output` | Receives each piece of output as an `OutputChunk` | none |
| `snapshot` | A `Snapshot` to start from | none |
| `import_path` | Folders the Python program imports from | none |
| `local_imports` | Let a Python script import the files beside it | `False` |
| `results` | Return the last expression's value and the displays | `False` |
| `figures` | Return each Matplotlib figure as a PNG display | `False` |
| `determinism` | A `Determinism` that seeds random bytes and fixes clocks | none |
| `cancel` | A `threading.Event` that stops the run when set, in `run` | none |

`run_wasm` also takes two limits on the file it compiles, `max_wasm_bytes` and `max_wasm_function_cost`. A file over one is refused with `ValueError` before it is compiled, with a message that names the function by its index in the file, its estimate, and the limit, as in `function 12 of the WebAssembly file has an estimated compile cost of at least 1001, over max_wasm_function_cost (1000), mostly from 22250 branches that follow one another`. A large function of generated code may be refused. Raise `max_wasm_function_cost` for a file you trust. `None` lifts one. The file is trusted to compile, since no other limit stops the compile, as [The Sandbox](sandbox.md#limits) explains.

`open_session` takes the same options, apart from `stdin`, `on_output`, `output_keep`, and `cancel`, and three of its own, `idle_timeout_s`, `lifetime_s`, and `shutdown_timeout_s`. The last is the time the program's own shutdown may take at a close, 5 seconds by default. The shutdown calls none of your tools, gates, or host functions, as [Sessions and Snapshots](sessions.md#when-a-session-ends) says. It still calls your mounts, on the thread that closes the session. That may be the garbage collector's, or the process's exit, with the GIL held. A close that comes while your code serves the turn's file call leaves the turn to your code, so the shutdown then runs on the thread that runs the turn, in `run_async` one of the executor's. It calls them as a blocking run does, so a method that is `async def` cannot be awaited there, and its mount gets none of the shutdown's writes. A turn that quits hands its own writes over before the shutdown runs. A Ctrl-C raised in your code, or a task `asyncio` cancels, while a turn's files are handed over ends the session at once, and your mount keeps only what it had answered, as [Sessions and Snapshots](sessions.md#when-a-session-ends) says. Close each session yourself, on a thread you choose, if a mount must not be called there. What the shutdown prints is dropped. A turn, `session.run(code, ...)`, takes `stdin`, `timeout_s`, `max_fuel`, `max_output_bytes`, `output_keep`, `on_output`, and `cancel`. A turn's limit you leave out is the session's. A turn may set `max_fuel` in any session, one opened without a fuel limit too.

### Types

| Type | What it holds |
|---|---|
| `Completed` | `exit_code`, `stdout`, `stderr`, `stopped`, `fuel_used`, `truncated`, `files`, `tools`, `snapshot_memory_sha256`, `value`, `displays`, `displays_truncated`, true when a display was cut or refused for want of room, and `peak_memory_bytes`, the most memory the program held |
| `Grant` | `host_path`, `sandbox_path`, and `writable` |
| `Mount` | `source`, a `MemorySource` or the provider, `sandbox_path`, where the program sees it, `writable`, and `kind`, `"memory"`, `"paths"`, or `"handles"` by where the files come from |
| `MemorySource` | `files`, each file's name within the mount, with no leading `/`, and its bytes, and `dirs`, the empty folders by name, a mount held in memory |
| `Session` | `run`, `run_async`, `snapshot`, `close`, and `ended_reason` |
| `Snapshot` | `save(path)`, `Snapshot.load(path)`, and `origin`, a `SnapshotOrigin` that names the program that made it |
| `Program` | `name`, `aliases`, `version`, `license`, `description`, `downloaded`, and whether it has `sessions`, `snapshots`, `tools`, and `packages` |
| `Package` | `name`, `version`, and `imports` |
| `DownloadedFile` | `program`, `role`, `path`, `sha256`, and `size_bytes`, one file `download` checked |
| `OutputChunk` | `stream`, `data`, and `truncated` |
| `Display` | `data`, a dictionary of the display's forms by media type, `truncated`, `stdout_at`, and `stderr_at` |
| `Stat` | `kind`, `size`, and `mtime_ns`, what a mount's provider returns from `stat` |
| `FileProvider`, `WritableFileProvider` | The methods of a provider that serves a mount by path, read-only and writable. A writable `Mount` takes its provider as a `WritableFileProvider` |
| `HandleFileProvider` | The methods of a provider that serves a mount by open handle. A method that changes files or an open file's state returns `None` or an `Errno`, and `write` the count of bytes it wrote, an `int` and not a `bool`. `open` returns an `(int, Stat)` pair, `read_at` bytes, `readdir_page` its entries, each a `(name, kind)` pair, and the next cursor, and `readlink` a `str`. Any other value is a fault that names the method, what came, and what the method returns |
| `FileRecord`, `FileFault`, `RefusedWrite` | `files`, [the file record](sandbox.md#the-file-record) of a run or a turn |
| `Wasiverse` | A store, with every function above as a method |

`StopReason`, `SessionEnd`, `ShutdownOutcome`, `RefusedAt`, and `RefusedCause` type the words that say how a run, a session, its shutdown, and a refused write ended.

In `wasiverse.tools`, `tool` makes a tool, `Tool` is one, `ToolCall` is what a gate sees, `ToolRecord` and `ToolOutcome` are the record, and `stubs(tools)` renders tools for a prompt.
