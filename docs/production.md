# Run in Production

A service that runs a model's code has a life with five parts. You build it, you deploy it, it starts, it answers requests, and it shuts down. wasiverse asks something of you at each one. This page follows one service through all five.

The service answers questions about a sales table. A model writes pandas code for each question, and the service runs that code in Python and sends back what it printed. The examples are in Python. Node and Rust readers who have not run wasiverse yet can start with [Your First Run in Node and Bun](first-run-node.md) or [in Rust](first-run-rust.md). Each section links the same calls in [Node and Bun](node.md#reference) and [Rust](rust.md#reference) where they differ.

## Install the Programs When You Build

A program's files are not part of any package. They are downloaded once and kept in the store, the folder where wasiverse keeps programs. A run never downloads. A service whose store is empty fails its first request with `NotDownloaded`.

Fill the store when you build the service, not when it starts. Then a deploy never waits on a download, and a service with no network still runs.

```sh
# at build time, as the user the service will run as
export WASIVERSE_STORE=/srv/agent/programs
export WASIVERSE_CACHE=/srv/agent/cache
wasiverse download python
```

`download` checks every file against the SHA-256 its release pins before it keeps the file. A build machine with no network can install from a folder that holds the release's files. [Without a Network](install.md#without-a-network) says which files to copy. The command reads them by name, checks the same pins, and opens no connection.

```sh
# the same install, from files you copied in
wasiverse download --from ./release-files python
```

In Python, `wasiverse.download("python", from_dir="./release-files")` does the same.

The libraries never download during a run. The command does, the first time it runs a program, unless `WASIVERSE_NO_DOWNLOAD=1` is set. Set it in the service's environment if anything there runs the command. A missing program then fails at once with exit status 3.

### The Store and the Cache

The service needs the store and the cache at the same paths it had at build time, and the cache must be private. A cache copied in from elsewhere is not used by default. The paragraphs below say when a copy is used. [The Store and the Cache](store.md#the-store) gives each folder's default and the variable that names another. [A Private Cache](store.md#a-private-cache) gives the cache's rule on each platform.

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

Changing the owner or the mode of a cache file wasiverse wrote has the next start read the file whole once, in the same time, and then write its record again. It needs no setting. A start that may not write the folder leaves the record as it was, so every such start reads the file. After a `chown` or a `chmod` of a cache others only read, run each program once as a user who may write it.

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
from the snapshot     7.5 million instructions north
from nothing      2,988.1 million instructions north
```

Both runs print the same answer. The one from the snapshot skipped the setup, and did a small fraction of the work. Fuel is the count of instructions a program ran. It does not depend on how fast the machine is. That makes it a fair way to compare the two.

A snapshot belongs to the program files that made it. After you download a new release, `check()` raises `SnapshotMismatch` for a snapshot the old files made, and a run or a session from it is refused the same way. Make the snapshot in the same build step as the download, and the two always match.

`save` writes the file readable by its owner alone. A snapshot is a program's memory, and the program runs from it as it is. Treat the file as you treat your service's code, and let only your build write it. Each session or run started from a Python snapshot reseeds the `random` module and NumPy's global generator. A generator object the snapshot already holds, such as one made by `random.Random()`, repeats its numbers in every copy.

Node and Bun and Rust make, save, and load a snapshot as [Node and Bun](node.md#sessions-and-snapshots) and [Rust](rust.md#sessions-and-snapshots) show.

## Start the Service

`import wasiverse` starts nothing. The engine, the part that runs programs, starts at the first call that needs it, and it belongs to the process that started it.

A server that starts worker processes by forking must make its first wasiverse call in each worker, after the fork. A worker forked from a parent that already ran a program cannot run one. Its call raises `RuntimeError`, whose message names the fork and says to make the first call after it or to start the worker with the spawn method. `Snapshot.load` runs no program, so a server may load a saved snapshot before the fork, and every worker can start from it.

After its first call that runs a program, a process has threads of wasiverse's own. One keeps time for the limits, and it lives as long as the process. In Python, a blocking call on the main thread starts one more, which waits for Ctrl-C and stays for the next such call. A call that makes a private root may start one more, which removes roots that killed processes left behind, and ends when it is done. Python 3.12 and later warns at `os.fork()` in a process with more than one thread, so a fork after a wasiverse call gives a `DeprecationWarning`. Under `-W error` the warning is an error. The spawn method, or a fork before the first call, avoids both.

## Keep Starts Short

A small program can finish in less time than it takes to start. These habits keep the start short. The times here were measured in Python on a Linux server with four processors.

- **Keep one process.** The first run of a program in a process loads it and reads its files whole to check them. For Python that took about 165 milliseconds. On Linux, macOS, and any other Unix, a later run only checks that the files have not changed. A run of `print(1)` then took about 1 millisecond in Python, 0.5 in JavaScript, and 0.8 in Perl. On Windows, every run reads the files whole.
- **Warm each process with requests like your own.** The first user's request then does not pay for the load. On Linux, the first runs of a program also show wasiverse which parts of the memory your requests write, and later starts have those parts ready. Ten of your own requests, one after another, are enough. Warm what you use, since a run, a session, and a run from a snapshot each start in a way of their own.
- **Put the imports your requests use in a snapshot.** A run that imports pandas and answers one question took 600 milliseconds from nothing and 7 from a snapshot. On Linux, the runs from one snapshot share its memory, and each copies only the parts it writes. On macOS and Windows each run copies all of it, so leave out the packages no request needs.
- **Do the first of everything before the snapshot.** Many packages do work at their first use and not at their import. Draw one small figure, read one small file, or answer one sample request in the code the snapshot runs, and no request pays for that again.
- **Ask for a private root only where a program writes.** `root=True` makes a folder for each run and removes it after, which took about 0.6 milliseconds. A program that only reads its input and prints needs none.
- **Open a session ahead.** A small turn in an open session took 0.1 milliseconds. Where requests must share nothing, give each a session of its own, close it after, and open the next one before it is needed.
- **Use a pool for many small runs.** `pooling=True` keeps 16 blocks of memory ready, and a run from nothing starts faster in one, most of all with several threads at work. A run or a session from a snapshot starts faster without a pool. A process can hold a `Wasiverse` of each kind.

## Limits for Untrusted Code

A model's code is untrusted code. It may loop forever, print a gigabyte, or ask for all the memory it can. Start every run with limits you chose, and change them only after you measure. [Set Limits](limits.md#a-starting-set) gives a starting set, with the reason for each, and shows how to measure a workload.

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

[Node and Bun](node.md#grants-and-limits) and [Rust](rust.md#grants-and-limits) set the same limits in a run that runs.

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
exit 0      fuel=7.5 million instructions out=6B err=0B cut=- tools=0/0
out of fuel fuel=10,000.0 million instructions out=0B err=0B cut=- tools=0/0
```

## Many Requests at Once

One process can run many programs at the same time, on threads. How many depends on the kind of call.

- **A run.** A run makes its memory when it starts, and there is no fixed number of runs. A `Wasiverse` made with `pooling=True` instead keeps 16 slots ready. A slot is a block of memory set aside for one run of at most 1 GiB, reused from run to run. Between runs, the slots keep at most about 145 MiB of what earlier runs used. A seventeenth run at the same moment raises `PoolExhausted`.
- **A session.** A session makes its memory when it opens, and there is no fixed number of sessions. With `pooling=True`, a session takes one of the 16 slots for as long as it is open, and an opening past them raises `PoolExhausted`. Each one holds its memory until it ends, and an idle session ends after 15 minutes by default.
- **An async call.** `run_async` and a session's `run_async` run their programs in places, one for each processor `os.cpu_count()` reports, and at most 8. A call waits for a free place, and holds none of its program's memory until it has one. A program that sleeps holds no place while it does. One that has computed for 20 milliseconds in one go leaves its place to the next call and goes on beside it, so a few long programs do not hold up the short ones. A call starts only while fewer than twice as many programs as places are at work. One under way waits for a place alone, so it never waits for a long program to end. `timeout_s` does not count the wait before the start, of a run or of a session's turn. `asyncio.timeout` around the call bounds both, since a cancelled call ends at once where it waits. Pass `executor=` with a pool of your own to change the number.

A program computes on one processor at a time. More runs at once than processors do not finish more work in a second. They make each run slower, and hold more memory. Where your own threads call `run`, start with a limit of twice the processors, and measure. An async call waits for a place by itself, so there a limit of yours bounds memory and not computing. A program that sleeps or waits for a tool holds its memory and no place, so a limit as low as the processors would leave them idle. Let as many begin as your memory allows. With four processors, small Python runs reached 2,100 a second from four threads, and 3,300 with `pooling=True`.

In an `asyncio` server, `open_session`, a session's `close` and `snapshot`, and `make_snapshot` hold the event loop while they work. Call them with `asyncio.to_thread`. In Node, `openSession`, `close`, `session.snapshot()`, and `makeSnapshot` hold JavaScript's thread in the same way. Opening and closing take about a millisecond each. A close runs the program's own shutdown, and `shutdown_timeout_s=0` leaves that out for a session whose exit handlers and open files do not matter. Making a snapshot takes as long as its code does, so do it at deploy.

Give a program its files in a granted folder or a `MemorySource` where you can. wasiverse serves those itself. A mount your own code serves calls that code each time the program opens, looks up, or lists a file. In Python each such call needs the interpreter's lock, and in Node JavaScript's thread, so runs side by side wait for each other there. The reads of a file on a mount served by path are not such calls, since the open takes the whole file. One long file costs little, and hundreds of short ones cost more.

Put a limit of your own in front of the runs, and a request waits for room instead of failing. With pooling, keep the limit at 16 or fewer. An open session holds its slot between its turns too, so there the limit must count open sessions and not calls.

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

[Node and Bun](node.md#many-calls-at-once) and [Rust](rust.md#many-calls-at-once) put the same limit in front of their calls. Node's `runAsync` has at most 16 places and a queue of 256 calls yet to start, past which a call fails. Rust is blocking, as [Install](rust.md#install) says.

### Planning Memory

The memory limit is a limit, not a cost. A program's memory grows only as it asks for more. Plan for the worst case anyway, because a model's code can ask for all of it. Eight runs at once with the default limit of 1 GiB can hold 8 GiB. With a limit of 256 MiB, they hold at most 2 GiB. Add each open session's memory, and the process's own, which holds each program's machine code once.

A `Snapshot` holds its memory in your process until you let go of it, about 45 MiB for one of plain Python. On Linux, a snapshot of 1 MiB or more is held as one open file, which is in memory and on no disk, and every start from it shares that one copy. A process holds at most 64 snapshots so at once. A start from any other copies its memory, as every start does on macOS, on Windows, and with `pooling=True`. So does every start where a process may not write a file as long as the snapshot, or where Linux is set to refuse more memory than it has (`vm.overcommit_memory` is 2).

A session holds open files of your process too, one for each session, one for each folder it is granted, and two for a private root. The system's limit on open files, `ulimit -n`, is often 1,024, so raise it where a process keeps hundreds of sessions. A call that finds none free raises an `OSError`, and a download raises `DownloadFailed`.

Measure what a request really uses before you set the limit. Each result carries `peak_memory_bytes`, or `peakMemoryBytes` in Node, the most memory the program held. The command's `--json` prints it too. On Linux, it counts the memory a program shares with the others from its snapshot, and so does the process's resident memory for each of them. The proportional size, `Pss` in `/proc/self/smaps_rollup`, counts shared memory once.

```sh
# the most memory a pandas request holds
wasiverse run --json --no-download python -c "import pandas; print(pandas.__version__)"
```

## Shut Down

A session holds its program's memory until it ends. Shut down in three steps.

1. **Close each conversation's session when the conversation ends.** When the process exits, wasiverse closes every session still open. `stats()` counts the sessions still open.
2. **Close sessions yourself if a mount must not be called at exit.** Do it on a thread you choose, so that no mount of yours is called at exit or from garbage collection. A close gives the program up to `shutdown_timeout_s` seconds, 5 by default, to finish its own shutdown. [When a Session Ends](results.md#when-a-session-ends) says what the shutdown may call, and on which thread.
3. **Free what a mount that serves handles holds once its session ends.** A session ended by its idle limit, or by its lifetime between turns, calls none of your code. Such a mount gets no `close` for the files left open.

To stop a run, cancel it, as the end of this section shows. In Python, the end of the main thread stops async calls too, as [Without Blocking](python.md#without-blocking) says.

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

- **Set limits for your load.** Fuel has no limit by default, the time limit is 60 seconds, and memory is 1 GiB. Choose each for the work you expect, as [Set Limits](limits.md) shows.
- **Pass only the environment a program needs.** A program's environment is empty unless you pass `env`. Never pass a secret in it. [A Call's Environment](security.md#a-calls-environment) names the variables that load code.
- **Grant the smallest folders you can, read-only.** Make a grant writable only when the program must write, and point it at a folder made for that run.
- **Check what a granted folder holds.** A hard link in a granted folder serves its file wherever that file lives, and a writable grant can change it.
- **Treat what a program leaves behind as untrusted.** A file or a symbolic link it wrote in a writable folder is the model's work. Read it as you read the model's code. Open its files with a call that does not follow symbolic links.
- **Limit the disk a writable grant can fill.** wasiverse counts file calls, not bytes written. Put a writable grant on a volume with a quota, or check its size after each run. A private root is in the temporary folder, so point `TMPDIR` at such a volume too.
- **Keep each tool's rights small.** A tool runs in your application with your application's rights. Give it only what its job needs, check what each argument means, and put your policy in a gate.
- **Give each tool a timeout, and write it so that it can stop on its own.** wasiverse cannot stop it for you.
- **Read what comes out before it acts on anything.** A program's output, its files, and a tool's answer are text a model or a person will read. A tool's answer can carry text from outside, and a model may follow instructions in it.
- **Keep the store, the cache, and saved snapshots where only the service's user can write.** A snapshot file carries no signature. Load only a snapshot your own service wrote.
- **Draw secrets fresh in each copy.** A generator object made before a snapshot repeats its numbers in every session started from it. `os.urandom`, `secrets`, and the `random` module's own functions do not repeat.
- **Download a new release and make a new snapshot in the same build.**
- **Limit how many programs run at once, and close sessions you are done with.**
- **Keep wasiverse up to date.** Only the newest release is supported.

## In One Line

Build the programs and the snapshot ahead, run each request from the snapshot under measured limits, cap how many run at once, log every result, and keep the grants and tools as tight as the sandbox.
