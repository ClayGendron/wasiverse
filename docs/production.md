# Running in Production

A service that runs a model's code has a life with five parts. You build it, you deploy it, it starts, it answers requests, and it shuts down. wasiverse asks something of you at each one. This page follows one service through all five.

The service answers questions about a sales table. A model writes pandas code for each question, and the service runs that code in Python and sends back what it printed. The examples are in Python. The [Node and Bun](node.md) and [Rust](rust.md) pages show the same calls in those languages.

## Install the Programs When You Build

A program's files are not part of any package. They are downloaded once and kept in the store, the folder where wasiverse keeps programs. A run never downloads. A service whose store is empty fails its first request with `NotDownloaded`.

Fill the store when you build the service, not when it starts. Then a deploy never waits on a download, and a service with no network still runs.

```sh
# at build time, as the user the service will run as
export WASIVERSE_STORE=/srv/agent/programs
export WASIVERSE_CACHE=/srv/agent/cache
wasiverse download python
```

`download` checks every file against the SHA-256 its release pins before it keeps the file. A build machine with no network can install from a folder that holds the release's files. The command reads them by name, checks the same pins, and opens no connection.

```sh
# the same install, from files you copied in
wasiverse download --from ./release-files python
```

In Python, `wasiverse.download("python", from_dir="./release-files")` does the same.

The libraries never download during a run. The command does, the first time it runs a program, unless `WASIVERSE_NO_DOWNLOAD=1` is set. Set it in the service's environment if anything there runs the command. A missing program then fails at once with exit status 3.

### Two Folders

wasiverse uses two folders on your machine. The service needs both, with the same paths it had at build time.

- **The store** holds the programs as they were downloaded. `download` writes it. A run only reads it, and a store the service cannot write works.
- **The cache** holds each program translated to your processor's machine code. `download` puts the translation there when the release carries one for your platform. Otherwise the first run in a process translates the program and writes the cache.

Each has a default, and an environment variable that names another.

| | Variable | Linux | macOS | Windows |
|---|---|---|---|---|
| Store | `WASIVERSE_STORE` | `~/.local/share/wasiverse/store` | `~/Library/Application Support/wasiverse/store` | `%LOCALAPPDATA%\wasiverse\store` |
| Cache | `WASIVERSE_CACHE` | `~/.cache/wasiverse` | `~/Library/Caches/wasiverse` | `%LOCALAPPDATA%\wasiverse\cache` |

On Linux, `XDG_DATA_HOME` and `XDG_CACHE_HOME` move the defaults as they move other programs' folders. `Wasiverse(store=..., cache_dir=...)` names both folders in code instead.

The cache must be private. Its files are machine code that your process loads and runs. Anyone who could write them could run code as your service. wasiverse loads the cache only when the folder belongs to the user the process runs as and no other user has any access to it. On Linux and macOS, that is mode `0700` with no access control list. Each folder above it must also be closed to writes by other users. wasiverse makes a new cache folder that way itself.

A cache that fails the check is not used. wasiverse warns, and each process translates every program again in memory at its first run.

```python
import os
import warnings
from pathlib import Path

import wasiverse

# a cache folder that other users can read
shared = Path("shared-cache")
shared.mkdir(exist_ok=True)
os.chmod(shared, 0o755)

wv = wasiverse.Wasiverse(cache_dir=shared)
with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    done = wv.run("jq", ["-n", "[1,2]|add"])
print(done.stdout.decode(), end="")
print(str(caught[0].message).split(" at ")[0])
```

```text
3
[cache] ignoring untrusted compile cache
```

The run still works. It pays again for what the cache would have saved. A container built as one user and run as another meets this warning. Run `download` as the user the service runs as.

A cache copied from another folder or another host is not used by default, even when it passes this check. A cache built into an image is usually a copy wherever the image runs, since unpacking the image makes new files. In a folder the service can write, the first start translates each program and replaces the copy, and later starts load it. In a folder it cannot write, every start translates each program again. On a busy test machine, translating Python took 38 seconds, with 107 seconds of processor time and 3.4 GB of memory. The warning says the copy was refused. If you made the cache yourself, pass `trust_copied_cache=True` to `Wasiverse()`. Node's `new Wasiverse()` takes `trustCopiedCache: true`, Rust's `WasiverseOptions` takes `trust_copied_cache`, and the command takes `--trust-copied-cache`. A compiled program is native code. With this on, a copied cache is as trusted as a program you run, so copy only a cache you made, from a place only you can write.

A copy is used only when it keeps what the check asks. The folder must have mode `0700`, each file mode `0600`, and both must belong to the user the service runs as. A copied folder at `0555` or `0755` is not used, and every process translates the program in memory. A file at `0644` is translated again and, in a folder the service can write, replaced. The libraries never use a cache that belongs to another user, root included. The command uses one that belongs to root only with `--system-cache`.

The first start that uses a copied file reads it whole to check it. For Python's 334 MB file that took about 0.2 seconds of processor time. The record is then written again, and later starts read nothing. From then on the copy is used as a file wasiverse wrote, by every caller of that folder, with or without the setting. In a folder the service cannot write, the record stays as it was, so every start reads the file again, and a caller without the setting does not use it.

No grant may reach either folder with write access. A writable grant over the store or the cache raises `ValueError` before the program starts. Keep the folders you grant apart from both.

### Check at Start

When the service starts, check that the store holds what it needs. `catalog()` reads the store without the network and without hashing a file.

```python
import wasiverse

NEEDED = {"python"}

# refuse to start without the programs the service runs
missing = NEEDED - {p.name for p in wasiverse.catalog() if p.downloaded}
print("missing:", sorted(missing))
```

```text
missing: []
```

## Make a Snapshot When You Deploy

Every request needs pandas and the sales table. Loading them is most of the work of a request. A snapshot is a program's memory, saved after it ran some code. A run that starts from a snapshot begins with that code already done.

Make the snapshot when you deploy, and save it to a file beside the service.

```python
import wasiverse

SETUP = """
import numpy as np
import pandas as pd

rng = np.random.default_rng(7)
sales = pd.DataFrame({
    "region": rng.choice(["east", "west", "north"], 1000),
    "amount": rng.integers(10, 500, 1000),
})
"""

# at deploy, run the setup once and save the memory it leaves
snapshot = wasiverse.make_snapshot("python", SETUP)
snapshot.save("sales.snapshot")
```

When the service starts, read the file once and keep the snapshot in memory. `check()` confirms that the program that made it is in the store with the same files. Each request then starts from the loaded snapshot.

```python
# at start, read the file once and check it against the store
loaded = wasiverse.Snapshot.load("sales.snapshot")
loaded.check()

code = "print(sales.groupby('region').amount.sum().idxmax())"
warm = wasiverse.run("python", ["-c", code], snapshot=loaded)
cold = wasiverse.run("python", ["-c", SETUP + code])
for name, done in [("from the snapshot", warm), ("from nothing", cold)]:
    used = f"{done.fuel_used / 1e6:>7,.1f} million instructions"
    print(f"{name:<17}", used, done.stdout.decode().strip())
```

```text
from the snapshot     7.8 million instructions north
from nothing      4,767.2 million instructions north
```

Both runs print the same answer. The one from the snapshot skipped the setup, and did a small fraction of the work. Fuel is the count of instructions a program ran. It does not depend on how fast the machine is. That makes it a fair way to compare the two.

A snapshot belongs to the program files that made it. After you download a new release, `check()` raises `SnapshotMismatch` for a snapshot the old files made, and a run or a session from it is refused the same way. Make the snapshot in the same build step as the download, and the two always match.

`save` writes the file readable by its owner alone. A snapshot is a program's memory, and the program runs from it as it is. Treat the file as you treat your service's code, and let only your build write it. Each session or run started from a Python snapshot reseeds the `random` module and NumPy's global generator. A generator object the snapshot already holds, such as one made by `random.Random()`, repeats its numbers in every copy.

## Start the Service

`import wasiverse` starts nothing. The engine, the part that runs programs, starts at the first call that needs it, and it belongs to the process that started it.

A server that starts worker processes by forking must make its first wasiverse call in each worker, after the fork. A worker forked from a parent that already ran a program cannot run one. Its call raises `RuntimeError`, whose message names the fork and says to make the first call after it or to start the worker with the spawn method.

After its first call that runs a program, a process has threads of wasiverse's own. One keeps time for the limits, and it lives as long as the process. A call that makes a private root may start one more, which removes roots that killed processes left behind, and ends when it is done. Python 3.12 and later warns at `os.fork()` in a process with more than one thread, so a fork after a wasiverse call gives a `DeprecationWarning`. Under `-W error` the warning is an error. The spawn method, or a fork before the first call, avoids both.

## Limits for Untrusted Code

A model's code is untrusted code. It may loop forever, print a gigabyte, or ask for all the memory it can. Start every run with limits you chose, and change them only after you measure. [When a Run Fails](when-a-run-fails.md) shows how to measure a workload's fuel.

| Limit | Start with | Why |
|---|---|---|
| `timeout_s` | 10 | A person is waiting. The default is 60 seconds |
| `max_fuel` | 10 billion | Fuel has no default. A time limit alone stops a loop at a different point on a busy machine. A fuel limit stops it at the same point every time. A request from the snapshot uses a few million, and a fresh pandas import about 5 billion |
| `max_memory_bytes` | 256 MiB | It keeps the run in a ready slot, and sets the memory plan below. The default is 1 GiB |
| `max_output_bytes` | 64 KiB | Output goes back to a model and into your logs. The default is 16 MiB |
| `max_tool_requests` | What one answer needs | Each tool call does work in your application. The default is 1,000 |
| `idle_timeout_s` | Your conversation's timeout | An idle session holds its memory. The default is 900 seconds |

Do not pass `None` for memory or output. `max_memory_bytes=None` sets no memory limit, and `max_output_bytes=None` keeps all of a program's output in your process.

Keep the limits in one dictionary and pass it to every call.

```python
MIB = 1 << 20

# a starting set for code a model wrote
LIMITS = {
    "timeout_s": 10,
    "max_fuel": 10_000_000_000,
    "max_memory_bytes": 256 * MIB,
    "max_output_bytes": 64 * 1024,
}

done = wasiverse.run("python", ["-c", code], snapshot=loaded, **LIMITS)
print(done.exit_code, done.stdout.decode().strip())
runaway = wasiverse.run("python", ["-c", "while True: pass"], **LIMITS)
print(runaway.exit_code, runaway.stopped)
```

```text
0 north
None out of fuel
```

The second program never ends on its own. It stops at the ten billionth instruction, on any machine, and the result says so.

## What to Log

Log one line for every run. A result already holds what you need to see why a request went wrong, and a log line is how you see it later.

- `exit_code` and `stopped`. Together they say whether the program finished, failed, or was stopped, and by which limit.
- `fuel_used`. It shows how close a workload runs to its fuel limit, and its growth over time.
- `truncated`. It names any output stream that was cut at `max_output_bytes`.
- The sizes of `stdout` and `stderr`. Log the text where your policy allows it.
- `done.tools`, when the run had tools. Each call's tool and outcome show what the program asked your application to do, and what your gate denied.

Log the code the model wrote, or its digest, beside the result. It is the one thing a result does not hold.

```python
def log_line(done: wasiverse.Completed) -> str:
    ended = done.stopped or f"exit {done.exit_code}"
    calls = done.tools.outcomes if done.tools else ()
    failed = sum(1 for call in calls if call.outcome != "ok")
    return (
        f"{ended:<11} fuel={done.fuel_used / 1e6:,.1f} million instructions"
        f" out={len(done.stdout)}B err={len(done.stderr)}B"
        f" cut={','.join(done.truncated) or '-'} tools={len(calls)}/{failed}"
    )


print(log_line(done))
print(log_line(runaway))
```

```text
exit 0      fuel=7.7 million instructions out=6B err=0B cut=- tools=0/0
out of fuel fuel=10,000.0 million instructions out=0B err=0B cut=- tools=0/0
```

## Many Requests at Once

One process can run many programs at the same time, on threads. How many depends on the kind of call.

- **A run.** A run makes its memory when it starts, and there is no fixed number of runs. A `Wasiverse` made with `pooling=True` instead keeps 16 slots ready. A slot is a block of memory set aside for one run of at most 1 GiB, reused from run to run. A seventeenth run at the same moment raises `PoolExhausted`.
- **A session.** A session makes its memory when it opens, and takes no slot. There is no fixed number of sessions. Each one holds its memory until it ends, and an idle session ends after 15 minutes by default.
- **An async call.** `run_async` and a session's `run_async` run on a pool of worker threads, one for each processor `os.cpu_count()` reports, and at most 8. A call waits for a free worker. Pass `executor=` with a pool of your own to change the number.

Put a limit of your own in front of the runs, and a request waits for room instead of failing. With pooling, keep the limit at 16 or fewer.

```python
import asyncio

import wasiverse

# at most eight programs run at once in this process
running = asyncio.Semaphore(8)


async def answer(n: int) -> str:
    async with running:
        code = f"print({n} * {n})"
        done = await wasiverse.run_async("python", ["-c", code], max_memory_bytes=256 << 20)
    return done.stdout.decode().strip()


async def main() -> None:
    answers = await asyncio.gather(*(answer(n) for n in range(20)))
    print(len(answers), "answers, the last", answers[-1])


asyncio.run(main())
```

```text
20 answers, the last 361
```

### Planning Memory

The memory limit is a limit, not a cost. A program's memory grows only as it asks for more. Plan for the worst case anyway, because a model's code can ask for all of it. Eight runs at once with the default limit of 1 GiB can hold 8 GiB. With a limit of 256 MiB, they hold at most 2 GiB. Add each open session's memory, and the process's own, which holds each program's machine code once.

Measure what a request really uses before you set the limit. Each result carries `peak_memory_bytes`, or `peakMemoryBytes` in Node, the most memory the program held. The command's `--json` prints it too.

```sh
# the most memory a pandas request holds
wasiverse run --json --no-download python -c "import pandas; print(pandas.__version__)"
```

## Shut Down

A session holds its program's memory until it ends. Close each conversation's session when the conversation ends. When the process exits, wasiverse closes every session still open. When the main thread ends, wasiverse stops each async run or session turn still running, so the process can exit. One awaited on another thread is stopped too, because CPython takes no more work on its executors from then on. For the same reason a session turn started after that is stopped at once, and a new async run fails to start. A call that is not async is not stopped. A close gives the program up to `shutdown_timeout_s` seconds, 5 by default, to finish its own shutdown. That shutdown may run at the process's exit, on a thread you did not pick, so it calls none of your tools, gates, or host functions. It still calls your mounts there, with the GIL held. Garbage collection may also close a session you no longer hold, on whatever thread it runs. If a mount of yours must not be called at exit or from garbage collection, close each session yourself, on a thread you choose. A session that its idle limit ends, or its lifetime between turns, calls none of your code, so a mount that serves handles gets no `close` for the files its program left open. [Sessions and Snapshots](sessions.md#when-a-session-ends) says what each ending does with those files. `stats()` counts the sessions still open.

```python
# one session per conversation, closed when each ends
sessions = [wasiverse.open_session("python") for _ in range(3)]
print("open:", wasiverse.stats()["sessions_open"])
for session in sessions:
    session.close()
print("open:", wasiverse.stats()["sessions_open"])
```

```text
open: 3
open: 0
```

Closing sessions does not stop a run. To stop a run in progress, cancel it. For `run`, set the `threading.Event` you passed as `cancel=`. For `run_async`, cancel its task. A cancelled run ends with `stopped` set to `"cancelled"`.

## What Remains Yours

wasiverse holds a program to the grants and limits you give it. Choosing them is your job, and so are the things outside the sandbox. [Security Model](security.md) explains why each matters. Before you serve real users, do each of these.

- **Pass only the environment a program needs.** A program's environment is empty unless you pass `env`. Never pass a secret in it.
- **Grant the smallest folders you can, read-only.** Make a grant writable only when the program must write, and point it at a folder made for that run.
- **Check what a granted folder holds.** A hard link in a granted folder serves its file wherever that file lives, and a writable grant can change it.
- **Treat what a program leaves behind as untrusted.** A file or a symbolic link it wrote in a writable folder is the model's work. Read it as you read the model's code, and do not follow its links.
- **Limit the disk a writable grant can fill.** wasiverse counts file calls, not bytes written. Put a writable grant on a volume with a quota, or check its size after each run.
- **Keep each tool's rights small.** A tool runs in your application with your application's rights. Give it only what its job needs, and put your policy in a gate.
- **Read what a tool returns before it reaches a model.** A tool's answer can carry text from outside, and a model may follow instructions in it.
- **Keep the store, the cache, and saved snapshots where only the service's user can write.**
- **Download a new release and make a new snapshot in the same build.**
- **Limit how many programs run at once, and close sessions you are done with.**

## In One Line

Download programs and make the snapshot when you build, start each request from the snapshot under limits you measured, limit how many run at once, log every result, and keep the grants, the tools, and the folders around the sandbox as tight as the sandbox itself.
