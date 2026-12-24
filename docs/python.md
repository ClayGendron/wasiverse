# Python

The `wasiverse` package runs the catalog's programs from Python. The catalog is the list of programs built into the package. Each section covers one part of the package with an example that runs, and the tables at the end list every name it offers. [Your First Run in Python](first-run.md) is the place to start.

## Install

`pip install wasiverse` installs the package, as [Install](install.md#python) shows. The wheel needs Python 3.11 or later and is built for Linux, macOS, and Windows. It also puts the `wasiverse` command on your path. Importing `wasiverse` starts no engine, the part that compiles and runs programs. The engine starts on the first call that needs it.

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

`run_async` is the same call for `asyncio`. It yields to the event loop while the program runs. `on_output` receives each piece of output as the program writes it, which lets you show progress before the run ends. A callback that raises does not fail the run. Python warns with a `RuntimeWarning`, the callback is called no more, and the result holds the output as ever.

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

To stop a running call, cancel its task, and the `await` raises `asyncio.CancelledError`. A task cancelled while the run hands its open files over at the end can leave some of them written and others not, and the cancelled call returns no record. The blocking `run` takes `cancel=`, a `threading.Event` that stops the program when set. That run returns with `stopped` set to `"cancelled"`. An event set before the run starts stops it before any of its code runs, and no mount is called. The program sees a cancel at its next check, so one more tool call or output callback may reach your code after you set the event. When your own provider, tool, or callback sets it, wasiverse asks your code for nothing more in that run. It only tells a provider to close what the program still held open, without saving.

A signal handler of yours that raises may raise anywhere, in your code or in wasiverse's. One that raises `KeyboardInterrupt`, `SystemExit`, or another `BaseException` that is no `Exception` leaves the call, and each file a mount holds open is closed without saving. An `Exception`, such as a `TimeoutError` from `signal.alarm`, cannot be told from an error of the code it lands in. In a mount's method, a tool, a gate, a host function, or `on_output` it counts as that code's own error, so the program goes on and your call may not raise. Each file is still closed once. Python runs a handler on the main thread only, and not while the program computes. So to bound a run, set `timeout_s`.

When the main thread ends, wasiverse stops each async run or session turn still running, so the process can exit. One awaited on another thread is stopped too. CPython's executors take no new work once the main thread ends. For the same reason a session turn started after that is stopped at once, and a new async run fails to start. A blocking call goes on, on any thread, for as long as Python runs. So a server on another thread goes on serving after the main thread ends.

Python does not wait for a daemon thread as it exits. Once every other thread has ended, wasiverse stops the blocking runs and session turns still under way on daemon threads, and each ends with `stopped` set to `"cancelled"`. It waits up to five seconds for them to end, and for a session that is opening or closing there, and at most a second more for your own code to return. A run, a session, or a turn started on a daemon thread from then on raises `RuntimeError`. The exit then closes each session still open. A mount's method that never returns from such a close holds the exit, so give it a time limit of its own.

Async calls on daemon threads are stopped and waited for in the same way, but already as the main thread ends. The stop ends a wait on a tool or a gate, and it does not interrupt a mount's method. A call started there after that raises `RuntimeError`, and so does one that outlasts the wait. That one closes its open files with `commit` false first, unless the last of the exit has begun by then. A call left on a loop that no longer runs is not waited for.

A snapshot being made on a daemon thread is not stopped. It is dropped as the process exits. The process ends with its own exit code either way, but for one case on Linux with a Python before 3.14. Wasiverse calls your own code as a session opens or closes, or as a snapshot is made, such as a mount's method or a host function. When such code on a daemon thread is still running after those waits, the process can end with a signal. Give it a time limit of its own.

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

`cwd` names the folder the program starts in. It must be a folder that a grant or a mount serves. [Grants and Limits](sandbox.md) shows what a program sees at each limit.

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

A writable mount's provider also answers `write`, `mkdir`, `remove`, `rmdir`, and `rename`. A run refuses a writable mount whose provider lacks one, with `TypeError`, before any work. A provider that cannot rename returns `Errno.EXDEV`, as two disks do, and `shutil.move` then copies the file and removes the old one. `write`, `mkdir`, `remove`, `rmdir`, and `rename` return `None` or an `Errno`. `WritableFileProvider` types them so, and a writable `Mount` takes its provider as one, so a type checker refuses the count `Path.write_bytes` returns where the mount is made. Any other value is your provider's fault when it runs, and the program gets `EIO`. Your change may still stand in your store, and the fault's reason says so. In a blocking call the time limit does not stop a method of yours that is still answering. The program is stopped once it returns, so a method's own time is yours to bound. In `run_async` the time limit cancels an `async def` method where it waits, and the run ends as `timeout`. A method that catches `CancelledError` goes on until it returns. A call that Linux refuses, such as a file made under a file or a folder renamed onto a file, reaches none of them, and the program gets Linux's errno. To learn it, each call first asks `stat`, and `list` where a folder must be empty. An open that creates or empties a file writes the empty file at once. Other writes reach `write` when the program closes the file. Writes to a file still open reach it when the program exits, whatever its status. A stop at a limit throws those away, and leaves an emptied or new file empty. [Mounts](sandbox.md#mounts) gives every rule, the same in Node. A provider's methods may be `async def` in `run_async`. The result's `files` records the run's file calls, the calls your provider failed, and the writes that did not reach it, as [the file record](sandbox.md#the-file-record) says.

A mount needs no provider when its files are held in memory. `MemorySource(files, dirs)` takes a mapping of each path within the mount to its bytes or its text, kept as UTF-8, and the paths of empty folders. Pass it as a mount's source, as in `Mount(MemorySource({"/q1.txt": b"revenue 3632\n"}), "/reports")`. A writable one keeps the program's writes for the run or the session, and they are gone when it ends. To read what a program wrote, grant it a folder, or mount a provider of yours. Your mapping never changes. Node's `MemorySource` and Rust's `MountSource::Memory` serve the same files. A name the mount would lose is refused here with `ValueError`, and so is text or a name with a lone surrogate. A name whose path is too long for a program to open is refused when a run or a session starts with it mounted. The files count against `max_staged_bytes`, as [Memory Sources](sandbox.md#memory-sources) says.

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

`@tool` reads three things from the function. The program calls the tool by the function's name. Each parameter's type hint becomes part of the tool's input schema, the description of the arguments it accepts. The docstring's summary becomes the tool's description, and its `Args:` section describes each argument. A return type appears in the tool's stub only when wasiverse can write it as JSON Schema. A bare `dict` names no types for its keys and values. So `list[dict]` gets no return type in the stub, and `list[dict[str, int]]` does. `@tool` also takes four labels, `read_only`, `destructive`, `idempotent`, and `open_world`, which describe the tool to the program. They are labels only, and they grant nothing. A tool can be an `async def` function. wasiverse awaits it.

A gate receives the call, with the tool and its checked arguments, before the tool runs. It returns `True` or `None` to let the call run, and `False` to deny it. Raising `ToolDenied` with a message denies the call and tells the program why. A gate that raises any other exception denies the call. A broken gate fails closed. An exception in your tool never shows the program your stack trace. The program sees only a message you chose to raise. Any other exception reaches the program as the tool's name and `failed (internal error)`. `KeyboardInterrupt` and `SystemExit` are not the program's to see. Raised in a tool, a gate, or a mount, each stops the program and comes out of your call. In a session's turn it ends the session. A session that is closing calls no tool. A close can come at any time, on any thread. So each tool call an exit handler makes raises `ToolDenied`, and your gate is not asked.

Code in the JavaScript and Perl programs calls the same tools. [Offer Tools](tools.md) covers the gate, the record, the errors a program sees, and the pattern of one program that calls several tools.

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

A session ends when you close it, after `idle_timeout_s` seconds with no turn (900 by default), or after `lifetime_s` seconds (no limit by default). `idle_timeout_s=None` turns off the idle limit. A turn on an ended session raises `SessionEnded`, and `session.ended_reason` holds the reason. A timer ends a session at its idle limit or its lifetime, with no call from you, and its program's shutdown does not run. A turn or a snapshot asked while a turn is running, or while a snapshot is being made, raises `SessionBusy`. `close()` from another thread cancels a running turn, and the session ends `closed`. `session.run(code, cancel=event)` takes a `threading.Event` too. A turn it stops ends the session, whether the event was set before the turn or during it, and the next turn raises `SessionEnded` with the reason `cancelled`. Cancelling the task of a `run_async` turn that is under way ends the session the same way, with the reason `cancelled`. A task cancelled before its turn starts leaves the session open. A session whose working directory cannot be entered opens, and its first turn raises `SessionEnded`. [Sessions in Tests](sessions.md#sessions-in-tests) says how a pytest run ends the sessions still open. [Why a Session Ends](results.md#why-a-session-ends) lists every reason. [Keep a Session](sessions.md) shows the pattern of one session per conversation.

## A Store of Your Own

The functions above use the default store, `$WASIVERSE_STORE` or your platform's folder for it, as [The Store and the Cache](store.md) lists. `Wasiverse(store=None, *, cache_dir=None, disable_cache=False, pooling=False, trust_copied_cache=False)` holds a store and a compile cache of your choosing, and offers every function above as a method. `disable_cache=True` compiles each program afresh and keeps nothing. `trust_copied_cache=True` loads a cache copied from another folder or host, which is otherwise compiled again. Copy only a cache you made, as [Run in Production](production.md#the-store-and-the-cache) explains. `pooling=True` keeps 16 slots ready, each for a run of at most 1 GiB, and a seventeenth run at the same moment raises `PoolExhausted`.

```python
# keep this application's programs in its own folder
wv = wasiverse.Wasiverse(store="/srv/agent/programs")
wv.download("python")
done = wv.run("python", ["-c", "print('hello')"])
```

[Run in Production](production.md) covers where to put the store and the cache when you deploy.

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
| `PoolExhausted` | A run or a session of a `Wasiverse` made with `pooling=True` while every slot of its pool is in use |
| `TypeError`, `ValueError` | An argument of the wrong type or value |

[When a Run Fails](when-a-run-fails.md) shows each failure and what to do about it.

`ToolError` and `ToolDenied` are in `wasiverse` and in `wasiverse.tools`. A tool raises them to fail a call with a message the program reads. The program receives them, and `run` does not raise. `@tool(timeout_s=5)` limits one call of a tool, and a call past it reaches the program as `ToolTimeout`. While four calls are left running past their limits, the run refuses further calls until one ends.

A program that fails is not an error of the call. Its exit code, output, and `stopped` are in the `Completed`. [Results and Errors](results.md#every-value-of-stopped) lists every value of `stopped`.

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
| `make_snapshot(program, code=None, packages=None, **options)` | Runs code, or imports the packages named, or every package with `packages=True`, in a new session and returns its `Snapshot`. Its timeout is 600 seconds by default |
| `packages(program)` | Lists a program's packages. Only `python` has a listing |
| `catalog()` | Lists every program, as `Program` |
| `manual(name)` | Returns a program's manual, or raises `UnknownProgram` for an unknown name |
| `stats()` | Returns the process's counters, as a dictionary |

### Counters

`stats()` holds these counters, each a count for the whole process.

| Counter | What it counts |
|---|---|
| `compiled` | Programs compiled to machine code |
| `loaded_from_cache` | Programs loaded from the compile cache |
| `written_to_cache` | Programs written to the compile cache |
| `snapshots_made` | Snapshots made |
| `snapshot_starts` | Runs and sessions started from a snapshot |
| `sessions_open` | Sessions open now |
| `tool_threads_running` | Threads running a tool call now |
| `tool_calls_left_running` | Tool calls answered as timed out or cancelled whose functions still run. While 64 are running, every run refuses its next tool call |

### Options of a Run

| Option | What it does | Default |
|---|---|---|
| `stdin` | Bytes the program reads on standard input | none |
| `env` | The program's environment | empty |
| `grants` | Folders of your machine, as `Grant` | none |
| `mounts` | Folders served by your code, as `Mount` | none |
| `cwd` | The folder the program starts in | `/` |
| `root` | A writable folder the program sees as `/`, `True` for a private one, as [Grants and Limits](sandbox.md#a-folder-as) explains | `False` |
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
| `snapshot` | A `Snapshot` to start from, and [a run can start from one of `python` alone](run-or-session.md) | none |
| `import_path` | Folders the Python program imports from | none |
| `local_imports` | Let a Python script import the files beside it | `False` |
| `results` | Return the last expression's value and the displays | `False` |
| `figures` | Return each Matplotlib figure as a PNG display | `False` |
| `determinism` | A `Determinism` that seeds random bytes and fixes clocks | none |
| `cancel` | A `threading.Event` that stops the run when set, in `run`. One set before the run starts stops it before any of its code runs | none |
| `entrypoint` | Where a WebAssembly file of your own starts, in `run_wasm`. `"command"` calls `_start`, `"reactor"` calls `_initialize`, if it has one, and then its `run` export, and any other name calls the export of that name | `"command"` |
| `allow_host_call` | Let a WebAssembly file of your own that imports the host call start with no `on_host_call`, in `run_wasm` | `False` |
| `max_wasm_bytes` | The largest WebAssembly file of your own `run_wasm` compiles | 128 MiB |
| `max_wasm_function_cost` | The highest estimated compile cost of one function of that file, as [Limits](sandbox.md#limits) says | 1,000 |

A file over one of the two `max_wasm_` limits is refused with `ValueError` before it is compiled, with a message that names the function by its index in the file, its estimate, and the limit, as in `function 12 of the WebAssembly file has an estimated compile cost of at least 1001, over max_wasm_function_cost (1000), mostly from 22250 branches that follow one another`. A large function of generated code may be refused. Raise `max_wasm_function_cost` for a file you trust. `None` lifts the limit. The file is trusted to compile, since no other limit stops the compile, as [Limits](sandbox.md#limits) explains.

`open_session` takes the same options, apart from `stdin`, `on_output`, `output_keep`, and `cancel`, and three of its own, `idle_timeout_s`, `lifetime_s`, and `shutdown_timeout_s`. The last is the time the program's own shutdown may take at a close, 5 seconds by default. The shutdown calls none of your tools, gates, or host functions, as [When a Session Ends](results.md#when-a-session-ends) says. It still calls your mounts, on the thread that closes the session. That may be the garbage collector's, or the process's exit, with the GIL held. A close that comes while your code serves the turn's file call leaves the turn to your code, so the shutdown then runs on the thread that runs the turn, in `run_async` one of the executor's. It calls them as a blocking run does, so a method that is `async def` cannot be awaited there, and its mount gets none of the shutdown's writes. A close returns nothing, so a write of the shutdown's that a mount did not take is named in a `RuntimeWarning`. A turn that quits hands its own writes over before the shutdown runs. A Ctrl-C or a `SystemExit` raised in your code, or a task `asyncio` cancels, while a turn's files are handed over ends the session at once, and your mount keeps only what it had answered, as [When a Session Ends](results.md#when-a-session-ends) says. What the shutdown prints is dropped. A turn, `session.run(code, ...)`, takes `stdin`, `timeout_s`, `max_fuel`, `max_output_bytes`, `output_keep`, `on_output`, and `cancel`. A turn's limit you leave out is the session's. A turn may set `max_fuel` in any session, one opened without a fuel limit too.

`local_imports` reads the program's own folders from source alone, as [Imports From Your Folders](security.md#imports-from-your-folders) explains. These are its rules in full.

- With `local_imports` off, the script's own folder is not on the import path. The one exception is a script that is itself a folder or a zip. It runs with itself first on the path and is read with its bytecode files, as CPython reads it.
- With `local_imports` on, every folder outside the import path the run started with, and outside the folders under those entries, is read from `.py` source alone. That covers the program's folder, its packages, a script that is a folder, and a folder the program adds to `sys.path` itself.
- A bytecode file in `__pycache__`, or a lone `.pyc`, in such a folder is never loaded. A module kept only as a `.pyc` there does not import.
- The standard library, the `import_path` entries, and the folders under them are read as before, bytecode included.
- A zip archive is one file and is read as CPython reads it.
- The program writes no bytecode.

### Types

| Type | What it holds |
|---|---|
| `Completed` | `exit_code`, `stdout`, `stderr`, `stopped`, `fuel_used`, `truncated`, `files`, `tools`, `snapshot_memory_sha256`, `value`, `displays`, `displays_truncated`, true when a display was cut or refused for want of room, and `peak_memory_bytes`, the most memory the program held. `tools` is `None` when the run served no tools |
| `Grant` | `host_path`, `sandbox_path`, and `writable` |
| `Mount` | `source`, a `MemorySource` or the provider, `sandbox_path`, where the program sees it, `writable`, and `kind`, `"memory"`, `"paths"`, or `"handles"` by where the files come from |
| `MemorySource` | `files`, each file's name within the mount, with no leading `/`, and its bytes, and `dirs`, the empty folders by name, a mount held in memory |
| `Session` | `run`, `run_async`, `snapshot`, `close`, `ended_reason`, and `shutdown_outcome`. `ended_reason` says why the session ended, or is `None` while it is open. `shutdown_outcome` says how the program's shutdown went, `"finished"`, `"stopped"`, or `"skipped"`, or is `None` before the end. `open_session` makes one, and a direct call of `Session()` raises `TypeError`, which says so |
| `Snapshot` | `save(path)`, `Snapshot.load(path)`, `check()`, which raises `SnapshotMismatch` unless the program that made it is in the store with the same files. It looks in the store of the `Wasiverse` that made the snapshot, and in the default store for one loaded from a file. `origin` is a `SnapshotOrigin`. `make_snapshot`, `session.snapshot()`, and `Snapshot.load` make one, and a direct call of `Snapshot()` raises `TypeError`, which says so |
| `SnapshotOrigin` | Where a snapshot came from. `program` names the program that made it, and `wasiverse_version` the version that made it. `code`, `code_sha256`, and `code_fuel_used` are the code it ran and the fuel that code used. `made_from` is `"session"` for a session's memory taken between turns, or `"code"` for code run once by `make_snapshot`. `parent_memory_sha256` names the snapshot the session started from, or is `None`. `memory_bytes` and `memory_sha256` measure its memory. `wasm_sha256` and `library_sha256` are the digests of the program's files. `home`, `sandbox_paths`, and `env_names` are the folder, the paths, and the variable names it was made with, and `made_at` is when |
| `Program` | `name`, `aliases`, `version`, `license`, `description`, `downloaded`, and whether it has `sessions`, `snapshots`, `tools`, and `packages` |
| `Package` | `name`, `version`, and `imports` |
| `DownloadedFile` | `program`, `role`, `path`, `sha256`, and `size_bytes`, one file `download` checked |
| `OutputChunk` | `stream`, `data`, and `truncated` |
| `Display` | `data`, a dictionary of the display's forms by MIME type, `truncated`, `stdout_at`, and `stderr_at` |
| `Stat` | `kind`, `size`, and `mtime_ns`, what a mount's provider returns from `stat` |
| `FileProvider` | The methods of a provider that serves a mount by path, `stat`, `list`, and `read` |
| `WritableFileProvider` | The methods a writable provider adds, `write`, `mkdir`, `remove`, `rmdir`, and `rename`. Each returns `None` or an `Errno`. A writable `Mount` takes its provider as a `WritableFileProvider` |
| `HandleFileProvider` | The methods of a provider that serves a mount by open handle, which [Provider Requests](provider-requests.md) lists. `open`, `read_at`, `write`, `set_size`, `set_flags`, `stat_handle`, `sync`, `close`, and `readdir_page` act on an open handle. `stat_path`, `mkdir`, `remove`, `rmdir`, and `rename` act on a path. `write` takes an `offset`, or `append`, `sync` takes `data_only`, and `set_flags` takes `append` and `nonblock`. A method that changes files or an open file's state returns `None` or an `Errno`, and `write` the count of bytes it wrote, an `int` and not a `bool`. `open` returns an `(int, Stat)` pair, `read_at` bytes, `readdir_page` its entries, each a `(name, kind)` pair, and the next cursor, and `readlink` a `str`. Any other value is a fault that names the method, what came, and what the method returns |
| `Errno` | The errors a provider may raise for the program to see, by their WASI names, such as `Errno.ENOENT` |
| `FileRecord` | `files`, [the file record](sandbox.md#the-file-record) of a run or a turn. `calls` counts the program's file calls by name, `faults` lists the calls your code answered wrongly, `refused` lists the writes that did not reach their folder, and `refused_total` counts every refused write |
| `FileFault` | One call your code answered wrongly, with its `method`, its `path`, and the `error` |
| `RefusedWrite` | One write that did not reach its folder, with the `mount`, the `method`, the `paths`, the `errno`, `at`, where it was refused, and `cause` |
| `Determinism` | `seed`, 32 bytes or `None`, `realtime_start_ns`, `monotonic_start_ns`, `tick_per_call_ns`, `advance_on_poll_sleep`, `sort_readdir`, `normalize_filestat`, and `canonicalize_nans`. A field left out changes nothing. `Determinism.deterministic(seed)` fixes them all |
| `OutputFeed` | A feed to pass as `on_output` to `run_async` or `run_wasm_async`. Start the call as a task, then read its output with `async for chunk in feed.follow(task)`. One feed serves one call |
| `Wasiverse` | A store, with every function above as a method |

`StopReason`, `SessionEnd`, `ShutdownOutcome`, `RefusedAt`, and `RefusedCause` type the words that say how a run, a session, its shutdown, and a refused write ended.

### The Tools Module

These are in `wasiverse.tools`. `ToolError`, `ToolDenied`, and `PROTOCOL_VERSION`, the version of the [tool protocol](tool-protocol.md), are there too.

| Name | What it is |
|---|---|
| `tool(fn=None, *, name, description, input_schema, validates_input, timeout_s, read_only, destructive, idempotent, open_world)` | Makes a tool of a function, as a decorator with or without arguments. `name`, `description`, and `input_schema` replace what it reads from the function. `validates_input=True` says the function checks its own input, so the schema is not checked. `timeout_s` limits one call. `read_only`, `destructive`, `idempotent`, and `open_world` are labels the program sees, and they grant nothing |
| `Tool` | A tool, with `name`, `description`, `fn`, `validates_input`, `timeout_s`, `read_only`, `destructive`, `idempotent`, and `open_world` |
| `ToolCall` | What a gate sees of one call. `seq` is the request's number, from 1, `tool` the `Tool` called, `arguments` a copy of the checked arguments, and `request_bytes` the request's length |
| `ToolRecord` | A run's `tools`. `requests` counts every request, `outcomes` lists the first 1,000, `unlisted` counts the rest, and `abandoned` counts the calls answered while their tool ran on |
| `ToolOutcome` | One request. `seq`, `op`, which is `"list"`, `"call"`, or `None`, `tool`, `outcome`, `"ok"` or a [kind of failure](tool-protocol.md#kinds-of-failure), `message`, what the program was told, `request_bytes`, `response_bytes`, `fault`, an exception not meant for the program, and `abandoned`, whether the tool still ran when the program was answered |
| `stubs(tools)` | Renders tools as the program sees them, for a prompt |
