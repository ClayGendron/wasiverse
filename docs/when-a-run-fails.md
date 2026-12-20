# When a Run Fails

You called `run`, and something went wrong. Either a result came back that is not what you wanted, or the call raised an exception instead of returning. These are two different kinds of failure, and they mean different things.

When the program fails, the call still succeeds. wasiverse started the program, the program ran and ended badly, and the result tells you how. When the call raises, the program never ran, or a session can no longer take a turn. This page shows how to read a result, lists every way a run stops with what to do about each, and ends with how to choose limits for production.

The examples are in Python. The [Node and Bun](node.md) and [Rust](rust.md) libraries return the same result and raise the same errors under their own names.

## Read the Result First

A run returns a `Completed`, the result of a finished run. Four of its fields tell you how the run ended.

- `stopped` is the reason the program was stopped, or `None` when the program ended on its own. A limit, such as running out of fuel, stops a program. So does a cancel, and so does a trap, a fault where WebAssembly refuses to go on. Fuel is the count of WebAssembly instructions a program runs.
- `exit_code` is the status the program exited with. It is `None` when the program was stopped, because a stopped program never exits.
- `truncated` names each output stream that was cut at the output limit. It is empty when you have all of the output.
- `stderr` is what the program wrote on standard error. When a program fails, it usually says why here.

This example makes four runs that end four ways and prints the same summary of each.

```python
import wasiverse


def summary(done: wasiverse.Completed) -> str:
    last = done.stderr.decode().strip().splitlines()[-1:]
    ending = f"exit={done.exit_code} stopped={done.stopped}"
    return f"{ending} truncated={done.truncated} {last}"


print(summary(wasiverse.run("python", ["-c", "print(6 * 7)"])))
print(summary(wasiverse.run("python", ["-c", "1 / 0"])))
print(summary(wasiverse.run("python", ["-c", "while True: pass"], max_fuel=50_000_000)))
print(summary(wasiverse.run("python", ["-c", "print('x' * 100)"], max_output_bytes=10)))
```

```text
exit=0 stopped=None truncated=() []
exit=1 stopped=None truncated=() ['ZeroDivisionError: division by zero']
exit=None stopped=out of fuel truncated=() []
exit=0 stopped=None truncated=('stdout',) []
```

Read the fields in that order. The first run worked. The second program raised an error and exited with status 1, and its standard error holds the traceback. The third program never finished. wasiverse stopped it at the fuel limit, and it has no exit code. The fourth program finished, but you hold only the first 10 bytes of what it printed.

A result is a success only when `stopped` is `None`, `exit_code` is `0`, and `truncated` is empty. Check all three. A run that writes to a mount or a grant has one more field to read. `files.refused` lists each write that did not reach its folder, even one made as the program exited, as [the file record](sandbox.md#the-file-record) says.

## The Program Exited With an Error

A program that exits with a status other than 0 failed by its own account. Each language has its own status for an error it did not catch. Python exits with 1, JavaScript with 1, and Perl's `die` with 255. A program can also choose any status itself, as `sys.exit(3)` does.

One status is wasiverse's own. Every program in the catalog enters its working directory before it runs any of your code. When it cannot, it exits with status 125 and writes one line on standard error that names the folder.

```python
from pathlib import Path

import wasiverse
from wasiverse import Grant


def ending(done: wasiverse.Completed) -> str:
    first = done.stderr.decode().strip().splitlines()[0]
    return f"exit={done.exit_code} {first}"


Path("notes").mkdir(exist_ok=True)
print(ending(wasiverse.run("python", ["-c", "1 / 0"])))
print(ending(wasiverse.run("js", ["-e", "throw new Error('no')"])))
print(ending(wasiverse.run("perl", ["-e", "die 'no'"])))
# the grant serves /notes, but /notes/new is not a folder in it
missing = {"grants": [Grant("notes", "/notes")], "cwd": "/notes/new"}
print(ending(wasiverse.run("perl", ["-e", "print 1"], **missing)))
```

```text
exit=1 Traceback (most recent call last):
exit=1 Error: no
exit=255 no at -e line 1.
exit=125 wasiverse: cannot enter working directory /notes/new: No such file or directory
```

For an error of the program's own, give the model the standard error and let it fix its code. For status 125, the fault is yours. Make the folder, or name a folder that a grant serves.

A `FileNotFoundError` can be yours too. A program sees only the folders you grant or mount. With no grant and no `root`, even `/` does not exist, and `os.listdir('/')` raises `FileNotFoundError`.

## The Program Was Stopped

When wasiverse stops a program, `stopped` says why. The program had no chance to react. Its output up to that point is in the result, and nothing after it.

This example stops seven programs in seven ways.

```python
import threading
from pathlib import Path

import wasiverse
from wasiverse import Grant

Path("notes").mkdir(exist_ok=True)
spin = ["-c", "while True: pass"]
deep = ["-c", "import sys\nsys.setrecursionlimit(10**7)\ndef f(): f()\nf()"]
stat = ["-c", "import os\nwhile True: os.stat('/notes')"]

# set the event half a second from now
cancel = threading.Event()
threading.Timer(0.5, cancel.set).start()

notes = [Grant("notes", "/notes")]
runs = {
    "time": ("python", spin, {"timeout_s": 0.5}),
    "compute": ("python", spin, {"max_fuel": 50_000_000}),
    "file calls": ("python", stat, {"grants": notes, "max_file_calls": 200}),
    "cancel": ("python", spin, {"cancel": cancel}),
    "recursion": ("python", deep, {}),
    "abort": ("python", ["-c", "import os; os.abort()"], {}),
    "tiny memory": ("python", ["-c", "print(1)"], {"max_memory_bytes": 1 << 20}),
}
for label, (program, argv, options) in runs.items():
    done = wasiverse.run(program, argv, **options)
    print(f"{label:<12} exit={done.exit_code} stopped={done.stopped!r}")
```

```text
time         exit=None stopped='timeout'
compute      exit=None stopped='out of fuel'
file calls   exit=None stopped='out of file calls'
cancel       exit=None stopped='cancelled'
recursion    exit=None stopped='stack overflow'
abort        exit=None stopped='wasm `unreachable` instruction executed'
tiny memory  exit=None stopped='memory limit exceeded'
```

Every value `stopped` can hold is in this table.

| `stopped` | What stopped the program | What to do |
|---|---|---|
| `"timeout"` | The run passed `timeout_s` seconds on the clock | Tell the model its code took too long. Raise the time limit only for work you expect to be slow |
| `"out of fuel"` | The run used the `max_fuel` you allowed | Tell the model its code did too much work, or raise `max_fuel` after you measure the task |
| `"out of file calls"` | The run made `max_file_calls` calls that touch a file or folder | Look for a loop over the file system. Raise the limit for a task that reads many files |
| `"cancelled"` | You set the run's `cancel` event | Nothing. You asked for it |
| `"memory limit exceeded"` | The program needs more memory to start than `max_memory_bytes` allows, or it stopped after a request for more memory was refused | Raise `max_memory_bytes` to at least what the program needs to start |
| `"stack overflow"` | The program's call stack ran out, as in deep recursion | Tell the model to recurse less deeply |
| ``"wasm `unreachable` instruction executed"`` | The program gave up on itself, as `os.abort()` or a failed C assertion does | Read `stderr`. The program may have said why before it stopped |
| `"uncaught exception"` | A WebAssembly file of your own, run with `run_wasm`, threw a WebAssembly exception that nothing caught | Fix the file |
| Any other text | Another trap, named by Wasmtime's message | Read the message. The program reached a state WebAssembly refuses |

[The Sandbox](sandbox.md#every-value-of-stopped) lists the other traps by name, such as `"out of bounds memory access"` and `"integer divide by zero"`.

A run you cancel with `run_async` ends differently. Cancel its task, and the `await` raises `asyncio.CancelledError` instead of returning a result.

## The Program Was Refused Something

Some limits never stop a program. They make one request fail, and the program sees an ordinary error in its own language. It can catch the error and go on, or it can fail and exit.

Memory is the common one. Memory grows only when the program asks for more. When a request would pass `max_memory_bytes`, wasiverse refuses it, and each language reports that in its own way.

```python
import wasiverse

limit = {"max_memory_bytes": 64 << 20}
python = wasiverse.run("python", ["-c", "data = bytearray(512 << 20)"], **limit)
grow_js = "const a = []; while (true) a.push(new Array(1e6).fill(1));"
js = wasiverse.run("js", ["-e", grow_js], **limit)
perl = wasiverse.run("perl", ["-e", "my @a; push @a, 'x' x 1e6 while 1;"], **limit)

print("python", python.exit_code, python.stderr.decode().strip().splitlines()[-1])
print("js    ", js.exit_code, js.stderr.decode().strip().splitlines()[0])
print("perl  ", perl.exit_code, perl.stderr.decode().strip().splitlines()[-1])
```

```text
python 1 MemoryError
js     1 InternalError: out of memory
perl   1 Out of memory in perl:util:safesysmalloc
```

Each program exited with status 1, and none of them was stopped. In Python, the program can catch `MemoryError` itself and carry on.

Files and the network are refused the same way. A path no grant serves does not exist for the program. A write to a read-only grant is refused, and so is a symbolic link that leads out of a grant. A socket is never supported.

```python
from pathlib import Path

import wasiverse
from wasiverse import Grant

Path("data").mkdir(exist_ok=True)
Path("data/sales.csv").write_text("region,amount\neast,165\n")

code = """
import socket

def attempt(label, action):
    try:
        action()
        print(label, "-> allowed")
    except OSError as error:
        print(label, "->", type(error).__name__, error.errno)

attempt("read /etc/hosts", lambda: open("/etc/hosts").read())
attempt("write /data", lambda: open("/data/sales.csv", "w"))
attempt("open 20 files", lambda: [open("/data/sales.csv") for _ in range(20)])
attempt("open a socket", lambda: socket.socket())
"""
grants = [Grant("data", "/data")]
done = wasiverse.run("python", ["-c", code], grants=grants, max_open_files=10)
print(done.stdout.decode(), end="")
```

```text
read /etc/hosts -> FileNotFoundError 44
write /data -> PermissionError 63
open 20 files -> OSError 33
open a socket -> OSError 58
```

The numbers are WASI's error numbers, not your operating system's. 44 is "no such file", 63 is "not permitted", 33 is "too many open files", and 58 is "not supported".

These failures reach you only through the program. If it catches them, the run exits 0 and the result shows nothing wrong. If it does not, the run exits with an error and `stderr` holds the message.

| What happened | What the program sees | What to do |
|---|---|---|
| A request for memory passed `max_memory_bytes` | Python raises `MemoryError`. JavaScript fails with `InternalError: out of memory`. Perl prints `Out of memory` and exits 1 | Tell the model to work in smaller pieces, or raise `max_memory_bytes` |
| Output passed `max_output_bytes` | Nothing. Its writes succeed | Check `truncated`. Pass `output_keep="tail"` to keep the end instead of the start |
| A path that no grant serves | `FileNotFoundError` | Grant the folder, or tell the model which folders it has |
| A write to a read-only grant | `PermissionError` | Grant the folder with `writable=True` if the program should write there |
| A symbolic link that leads out of a grant | `PermissionError` | Grant the folder the link points into, or remove the link |
| More files open at once than `max_open_files` | `OSError` with error number 33 | Tell the model to close files it has finished with |
| A socket | `OSError` with error number 58, and `URLError` from `urllib` | Offer a [tool](tools.md) that fetches what the program needs |
| A tool call failed, or passed `max_tool_requests` | A kind of `ToolError`, such as `ToolDenied` or `ToolBudgetExceeded` | Read `done.tools` for each call's outcome. [Tools](tools.md) lists each kind |

## The Call Raised an Error

Sometimes the call itself raises. Then you have no `Completed`, because the program never ran or the session could not run the turn. Most of these are mistakes in the call. Two of them, `SessionEnded` and `SnapshotFailed`, can follow from what a model's code did earlier in a session.

```python
import wasiverse


def attempt(label, action):
    try:
        action()
        print(label, "-> ran")
    except Exception as error:
        name, reason = type(error).__name__, getattr(error, "reason", None)
        print(label, "->", name if reason is None else f"{name} ({reason})")


attempt("unknown name", lambda: wasiverse.run("pythn", ["-c", "1"]))
attempt("no sessions", lambda: wasiverse.open_session("jq"))
attempt("cwd not served", lambda: wasiverse.run("python", ["-c", "1"], cwd="/nowhere"))

# a turn stopped at a limit ends its session
session = wasiverse.open_session("python")
session.run("while True: pass", timeout_s=0.5)
attempt("next turn", lambda: session.run("print(1)"))

with wasiverse.open_session("perl") as perl:
    perl.run("open(our $log, '<', '/dev/null'); 1")
    attempt("snapshot", perl.snapshot)
```

```text
unknown name -> UnknownProgram
no sessions -> NotSupported
cwd not served -> ValueError
next turn -> SessionEnded (timeout)
snapshot -> SnapshotFailed (open file)
```

| Error | When | What to do |
|---|---|---|
| `UnknownProgram` | No program in the catalog has the name | Use a name from `wasiverse.catalog()` |
| `NotDownloaded` | The program is in the catalog and not in the store, or its files do not match their pins | Run `wasiverse.download(name)` first. Its message names the command |
| `DownloadFailed` | A download could not reach a program's file, or could not write it to the store. Its message names the file and the reason | Check the network, the mirror, or the folder, and the room in the store. Then download again |
| `NotSupported` | The program has no sessions, snapshots, tools, or package listing | Use `run` for that program. Only `python`, `js`, and `perl` have sessions |
| `SessionEnded` | A turn on a session that has ended. Its `reason` says why | Open a new session, from a snapshot if you have one. The reasons are listed below |
| `SessionBusy` | A turn or a snapshot asked of a session while a turn is running or a snapshot is being made, from a tool or another thread | Wait for the turn or the snapshot to return. A session does one thing at a time |
| `SnapshotFailed` | A snapshot could not be made. Its `reason` says why, such as `no turn`, `open file`, `exit`, `timeout`, or `out of fuel` | For `no turn`, run one turn of the session before the snapshot. For `open file`, close the files the session opened. For the others, fix the code the snapshot runs |
| `SnapshotMismatch` | A snapshot given to another program, or to a program whose files have changed | Make the snapshot again with the program you run |
| `ValueError` | A grant whose folder does not exist, a sandbox path that is not absolute, a `cwd` that no grant serves, or a limit out of range, such as `max_memory_bytes` over 4 GiB | Fix the call |
| `TypeError` | An argument of the wrong type, such as a string where the arguments should be a list | Fix the call |
| `RuntimeError` naming a signal | Your process put its own handler on a signal such as `SIGSEGV` or `SIGILL` after wasiverse's engine started, as `faulthandler.enable()`, `signal.signal`, and crash reporters do. A second WebAssembly engine in the process does it too, such as the `wasmtime` package, when its own engine is made. An engine of the same Wasmtime that wasiverse uses, made by a Rust program that depends on both, shares wasiverse's handler and stops no run. The engine starts at the first call that reads the catalog or runs a program, such as `wasiverse.catalog()`. A fault in a program would reach that handler and could end or hang your process, so wasiverse runs no more program code. The check is made each time program code is about to run. A handler that another thread replaces while program code runs is not seen until the next step, and a fault before then reaches it | Install your handler before the engine starts, as pytest does with faulthandler, and leave it in place. Make another engine before your first wasiverse call, or run it in another process. The engine then passes it every fault that is not a program's. A handler installed later stops every run while it is in place |

`SessionEnded` carries the reason the session ended, and `session.ended_reason` holds the same reason, or `None` while the session is open.

| `reason` | Why the session ended |
|---|---|
| `closed` | You called `close()`, or left the `with` block |
| `idle` | No turn ran for `idle_timeout_s` seconds |
| `lifetime` | The session was open for `lifetime_s` seconds. A turn running then is stopped with `timeout`, and the session's reason is `lifetime` |
| A value of `stopped`, such as `timeout`, `out of fuel`, or `cancelled` | A turn was stopped, and the session ended with it. [The Sandbox](sandbox.md#every-value-of-stopped) lists every value |
| `quit` | The program ended its own session, as `process.exit()` in JavaScript or `exit` in Perl does |
| `exit` | The program exited at once, as `os._exit()` in Python does |
| `error` | A turn failed with an error of wasiverse's or of your own code's, which the call raised, and the program could not go on. A panic in a turn's step, or in your code that answers it, is one |
| `forked` | The process was forked, and the forked copy closed its copy of the session without running any of it |
| `snapshot error` | The program was stopped while a snapshot was being made, and could not go on |
| The program's line, such as `wasiverse: cannot enter working directory …` | The first turn could not enter the session's `cwd`, and ran no code |

A turn whose code raises an error does not end the session. A Python turn that calls `sys.exit(3)` does not end it either. That turn returns exit status 3, and the next turn runs as usual.

## Choosing Limits for Production

Every limit has a default. A call that leaves a limit out gets this value.

| Limit | Option | Default |
|---|---|---|
| Time | `timeout_s` | 60 seconds |
| Compute | `max_fuel` | none |
| Memory | `max_memory_bytes` | 1 GiB, and at most 4 GiB |
| Output | `max_output_bytes` | 16 MiB of each stream |
| File calls | `max_file_calls` | 10,000 |
| Open files | `max_open_files` | 1,024 |
| Tool requests | `max_tool_requests` | 1,000 |
| Bytes of all tool requests | `max_tool_request_bytes` | 16 MiB |
| A session's idle time | `idle_timeout_s` | 900 seconds |
| A session's lifetime | `lifetime_s` | none |
| `make_snapshot`'s time | `timeout_s` | 600 seconds |

`timeout_s=None` turns the time limit off, and `idle_timeout_s=None` turns off a session's idle limit. `max_memory_bytes=None` sets no memory limit, and `max_output_bytes=None` keeps all of the output. Each is held in your process.

Fuel has no default, and the numbers show why. No one limit fits every program. Measured the same way as below, `print(6 * 7)` in Python uses about 36 million instructions. A small pandas job uses about 4,800 million, most of it to import pandas. A jq run can use under 5 million. A fuel limit that suits one of these is far too low or far too high for another. The time limit is the limit every run gets, and fuel is the one you set once you know your work.

To set fuel, measure it. Run a task like the ones your application will see, with no fuel limit, and read `fuel_used`. Fuel counts instructions, not time. The same work uses nearly the same fuel on any machine. Python varies only slightly from one run to the next, when a package it loads draws random bytes. A `determinism` seed removes even that.

```python
import wasiverse

job = """
import pandas as pd

sales = pd.DataFrame({"region": ["east", "west", "east"], "amount": [120, 80, 45]})
print(sales.groupby("region").amount.sum().to_dict())
"""

# measure with no fuel limit, then allow twice what the task used
measured = wasiverse.run("python", ["-c", job])
limit = 2 * measured.fuel_used
done = wasiverse.run("python", ["-c", job], max_fuel=limit)
print(f"measured {measured.fuel_used / 1e6:,.1f} million instructions")
print(f"limit    {limit / 1e6:,.1f} million instructions")
print(done.stopped, done.stdout.decode(), end="")
```

```text
measured 4,763.5 million instructions
limit    9,527.0 million instructions
None {'east': 165, 'west': 80}
```

Measure several tasks, not one. Set the limit with room above the largest. A model's code that passes it is doing much more work than any task you measured, and stopping it is the point of the limit.

Memory is measured on every result. `peak_memory_bytes` in Python and Rust, and `peakMemoryBytes` in Node, is the most memory the program held, and `wasiverse run --json` reports it too.

```sh
# the most memory the run held, among its other counters
wasiverse run --json python -c "data = bytearray(100 << 20)"
```

Set `max_memory_bytes` above the peak of your largest task. To check a value from Python, run your largest task under it and confirm that the program exits 0 with no `MemoryError` on standard error.

A session's turns take their limits from the session unless a turn names its own. Choose them with one more fact in mind. A turn stopped at its time limit, its fuel, or its file calls ends the whole session, and the session's memory with it. A limit that is too tight on a session costs more than one turn.

## In One Line

When a call returns, read `stopped`, then `exit_code`, then `truncated`, and when it raises, the program never ran and the error says what to fix.
