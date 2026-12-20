# Sessions and Snapshots

A run starts a program, runs it to the end, and throws its memory away. That suits a one-off task. An agent that works in steps wants more. It loads data in one step, looks at it in the next, and builds on what it found. If every step starts from nothing, every step pays to load the data again.

A session keeps one interpreter alive across calls. Each call is a turn, one piece of code run in the session. A turn sees every variable, import, and function that earlier turns left in memory.

Sessions work with `python`, `js`, and `perl`. The other programs start fresh on every run. [A Run or a Session](run-or-session.md) does one task as runs, as a session, and as copies from a snapshot, and compares what each costs in fuel.

## Turns

Open a session, run turns, and close it. Here three turns add to one running total.

```python
import wasiverse

with wasiverse.open_session("python") as session:
    session.run("total = 0")
    for amount in [120, 80, 45]:
        session.run(f"total += {amount}")
    done = session.run("total")
    print(done.stdout.decode(), end="")
    # an error ends the turn, not the session
    done = session.run("total / undefined_name")
    print(done.exit_code, done.stderr.decode().strip().splitlines()[-1])
    done = session.run("print(total)")
    print(done.stdout.decode(), end="")
```

```text
245
1 NameError: name 'undefined_name' is not defined
245
```

A turn returns the same result as a run, with its output, its exit code, and the fuel it used. In Python, a turn that ends in a bare expression prints its value, as the interactive interpreter does. A turn whose code raises an error exits with code 1, and the session carries on with its memory intact.

A turn can take its own time, fuel, and output limits, its own standard input, and a cancel. A limit you leave out takes the session's. A turn stopped at a limit or by its cancel ends the session, as [When a Session Ends](#when-a-session-ends) explains.


## JavaScript and Perl

A JavaScript turn is a global script, and it may use top-level `await`. `let`, `const`, `class`, and `function` declarations carry to later turns. The last expression's value prints as `console.log` prints it, and a declaration prints nothing. Timers and promises finish inside the turn.

```python
import wasiverse

# declarations carry, and the last value prints
with wasiverse.open_session("js") as session:
    session.run("const prices = [3, 4, 5]")
    print(session.run("prices.reduce((a, b) => a + b, 0)").stdout.decode(), end="")
```

```text
12
```

A static `import` is refused, with a message that says to write `const m = await import("node:fs")` instead.

A turn's exit status follows Node's rules.

- An uncaught error or an unhandled rejection gives the turn status 1, and the session goes on.
- `process.exitCode` set in a turn is that turn's status.
- A timer that throws prints its error and gives the turn status 1. The turn's other timers still run.
- `process.exit(n)` ends the session.
- A top-level `await` that never settles ends the session too, with status 13.

A turn reads its own standard input with `require("fs").readFileSync(0, "utf8")` or `process.stdin.readAllSync()`.

Open the session as `bun` to run TypeScript turns, where `const n: number = 6; n * 7` prints `42`.

A Perl turn is code in package `main`, as with `perl -e`. Subs, `our` variables, package variables, loaded modules, and open handles carry to later turns. A top-level `my` lasts one turn, and so does a `package` statement. Use `our` or a package variable to keep a value. Nothing is echoed. Print what you want to see.

```python
import wasiverse

# our carries to the next turn, and my does not
with wasiverse.open_session("perl") as session:
    session.run("our $kept = 41; my $gone = 1; sub inc { $_[0] + 1 }")
    for code in ["print inc($kept)", "print defined($gone) ? 'seen' : 'gone'"]:
        print(session.run(code).stdout.decode())
```

```text
42
gone
```

`strict` and `warnings` are off unless a turn turns them on. `die` prints its error and gives Perl's exit status, 255 by default, and the session goes on. `exit` ends the session, and `END` blocks run when the session closes.

## Snapshots

A snapshot is a session's memory, saved. `session.snapshot()` takes one between turns. Opening a session with `snapshot=` starts it from that memory, with every import and variable already in place.

The load runs once. The start from a snapshot is fast, because nothing in it runs again.

```python
import wasiverse

setup = """
import numpy as np
import pandas as pd

sales = pd.Series({'east': 165, 'west': 80, 'north': 45})
"""

# load once, then keep the snapshot
with wasiverse.open_session("python") as base:
    loaded = base.run(setup)
    snapshot = base.snapshot()

print(f"load {loaded.fuel_used / 1e6:>7,.1f} million instructions")

# each fork sets one region to zero and prints the new total
for region in ["east", "west"]:
    with wasiverse.open_session("python", snapshot=snapshot) as fork:
        done = fork.run(f"sales['{region}'] = 0\nprint(sales.sum())")
    used = f"{done.fuel_used / 1e6:>7,.1f} million instructions"
    print("fork", used, done.stdout.decode().strip())
```

```text
load 4,493.7 million instructions
fork     3.9 million instructions 125
fork     4.0 million instructions 210
```

A session started from a snapshot is a fork. Each fork has its own copy of the memory. The second fork prints 210 because it never sees the first fork's change.

A fork of a JavaScript or Perl session works the same way. Each fork also gets a new random seed and a fresh clock, and the arguments, environment, grants, and working directory it was opened with. Its tools are the ones it was opened with too, not the ones the snapshot's session had. A tool function the program saved in a variable before the snapshot still calls by its name, and the call fails as an unknown tool if the fork was not given that tool.

A Perl session cannot be snapshotted while a file it opened is still open. The snapshot is refused with `SnapshotFailed`. Close the file, and the next snapshot is taken.

A snapshot belongs to the program that made it. Python's snapshot cannot start a Perl session, and a snapshot from a program whose files have since changed is refused. Each is refused with `SnapshotMismatch`.

### Keep a Snapshot

`snapshot.save(path)` writes a snapshot to a file, readable by your user alone. `Snapshot.load(path)` reads it back, in this process or a later one.

```python
# reuse yesterday's load
snapshot.save("sales.snapshot")
later = wasiverse.Snapshot.load("sales.snapshot")
```

`make_snapshot` makes a snapshot from code without a session you manage. It runs the code once in a fresh program and saves the memory, ready to ship with your application.

```python
# build the snapshot once, at deploy time
snapshot = wasiverse.make_snapshot("python", setup)
snapshot.save("sales.snapshot")
```

[Running in Production](production.md) covers where to keep snapshots and the store when you deploy.

## One Session per Conversation

Put the pieces together for an agent that serves many conversations.

1. When your application starts, open one session, load everything each conversation needs, and take a snapshot.
2. When a conversation starts, open a session from the snapshot. It begins loaded, in a moment.
3. Run each of the conversation's code turns in its own session. Variables carry from one turn to the next.
4. Before a turn, check that the session has not ended. If it has, open a new one from the snapshot.

```python
import wasiverse

SETUP = """
import pandas as pd

sales = pd.DataFrame({
    "region": ["east", "west", "north", "east", "west"],
    "amount": [120, 80, 45, 45, 30],
})
"""

# at startup, load once and keep the snapshot
with wasiverse.open_session("python") as loader:
    loader.run(SETUP)
    loaded = loader.snapshot()

conversations = {}


def turn(conversation_id: str, code: str) -> str:
    session = conversations.get(conversation_id)
    if session is None or session.ended_reason:
        session = wasiverse.open_session("python", snapshot=loaded)
        conversations[conversation_id] = session
    done = session.run(code)
    return (done.stdout + done.stderr).decode()


print(turn("alice", "by_region = sales.groupby('region').amount.sum()"), end="")
print(turn("bob", "print(len(sales))"), end="")
print(turn("alice", "print(by_region.idxmax())"), end="")
print(turn("bob", "print('by_region' in globals())"), end="")
```

```text
5
east
False
```

Alice's second turn uses `by_region` from her first. Bob's session never sees it. Both started from the same loaded data, which was loaded once.

[Build an Agent Loop](agent-loop.md) adds the model's side. It shows the message sent back after each turn, and what to do when a turn fails.

## When a Session Ends

A session holds its interpreter's memory until it ends. It ends for one of these reasons.

- **You close it.** Call `close()`, or leave a `with` block. A session you drop is closed too, at the drop in Rust, and in Python and Node when garbage collection or the process's exit gets to it. The program's own shutdown runs then, such as Python's exit handlers. A close that comes while the program is still running a turn stops the turn, and the shutdown is skipped. A close that comes once the program has finished its turn, before the turn has returned to you, is a close after the turn, and the shutdown runs. A close can come at a time and on a thread you did not pick, as when the process exits, so the shutdown calls none of your tools, gates, or host functions. A tool call it makes raises `ToolDenied`, and a host call fails. What the shutdown prints is dropped, since a close returns nothing.
- **It sits idle.** A session with no turn for 15 minutes ends. This keeps a forgotten session from holding memory. Set the idle limit when you open the session, or turn it off. A timer ends the session at its idle limit in every library, with no call from you, and its memory goes back then. Its program's shutdown does not run.
- **It reaches its lifetime.** A session has no lifetime limit unless you set one. A turn still running at the lifetime is stopped there for time.
- **A turn is stopped.** A turn that hits its time, fuel, or file-call limit is stopped where it stands, and the session ends with it. So does a turn you cancel, whether the cancel came during the turn or was set before it began. A turn cancelled before it began runs none of its code. A turn whose code only raises an error, `MemoryError` included, does not end the session.

A file the program leaves open on a mount you serve holds its writes in your process. Each ending hands them to your mount, or throws them away. A turn that is stopped throws them away, and its record names them, refused at `"end"` with cause `"stopped"`. A turn a close stops returns no record, and nor does a shutdown that does not finish, which throws away what it wrote. A file an open created or emptied is already at your mount, empty, since the open wrote it at once. [Mounts](sandbox.md#mounts) gives the rules.

| Ending | The writes of a file still open | Where your mount is called |
|---|---|---|
| The turn's code finishes, raises an error, or calls `sys.exit` | Handed over as the turn ends. The file stays open for the next turn. | The thread that runs the turn |
| The program exits, as `os._exit` does | Handed over, and the file is closed | The thread that runs the turn |
| The program quits, as `exit()` in Python or `process.exit()` in JavaScript does | Handed over as the turn ends, before the shutdown runs. What the shutdown writes is handed over when it returns or exits, as at a close. | The thread that runs the turn |
| A stop, at a limit, a trap, a cancel, or a close while the program runs. A cancel set before the turn began is a stop too | Thrown away | The thread that runs the turn, or for a turn that waits on your tool, gate, or host function, the thread that closes the session |
| A close after the turn, or once the program has finished it | Handed over as the turn ends. What the shutdown writes is handed over when it returns or exits, and thrown away when it traps, runs past `shutdown_timeout`, is given no time, or the program has none or refuses it. | The thread that closes the session, or the one that runs the turn |
| The idle limit, or the lifetime between turns | Handed over at the end of the turn that made them, unless that turn's record names them | Not called |
| The lifetime while the program runs | Thrown away, as at any stop | The thread that runs the turn |
| The lifetime once the program has finished its turn, as your code serves its hand-over | What your code served is kept, and the rest is not handed over | The thread that runs the turn |
| Your code leaves a turn by an error while it is serving the turn's files, or drops the session during a turn | What your code answered has reached your code. A file whose committing close you had answered is kept. Every other open file, the one whose call you left among them, is closed with `commit` false, which asks you to discard what you were given for it. A provider that applies writes as they arrive decides what a discard means, such as truncating the file, or leaving what it wrote and saying so. Nothing more is written, the shutdown is skipped, and the session ends `closed`, or as the program's exit or quit. | The thread that leaves the turn |
| A cancel once the program has finished its turn, as your code serves its hand-over | What your code answered stays answered. Nothing more is synced or committed, and every file still open is closed with `commit` false. The turn is stopped `cancelled`, and the session ends `cancelled`, its shutdown skipped. | The thread that runs the turn |
| A cancel during the shutdown a quit runs, as your code serves its closes | What your code answered stays answered. Each file not yet closed is closed with `commit` false. The turn is stopped `cancelled`, and the session ends `cancelled`, its shutdown `stopped`. | The thread that runs the turn |
| A panic in a mount your Rust code serves, under `run` or as you step a turn by hand | Not handed over, and no file is closed on any mount while the panic unwinds, since a second panic would end the process. A panic in the turn, its hand-over, or an exit's close ends the session `error`, its shutdown skipped. A panic in a close the shutdown makes, at `close()` or a quit, ends it as the close or the quit, its shutdown `stopped`. A panic in a close made once the turn has finished, at `abandon()` or a drop, ends it `closed`, its shutdown skipped. The panic then reaches your code. If your code catches its own panic as it steps by hand and keeps the session, the session's later calls reach your other mounts as before. | Not called again in the session, at any path it is mounted at. A call to it fails with `EIO`, as a fault that names the mount. As you step by hand, this holds when the panic unwinds while your code still holds the event unanswered. A panic you catch inside that code, or one after you let the event go, is yours to handle |
| A snapshot that fails | None is held, since a snapshot is refused while a file is open | Not called |

A cancel stops the program: what your code answered stays answered, and no file call reaches your mount after it but a close with `commit` false for each file still open.

A close your code was inside when it left may already have taken effect, and a `close` with `commit` false may then come for the same handle. Treat a close of a handle you no longer hold as done, without an error.

An async provider is told differently at a leave in each library. In Python, an `async def` provider is told nothing, since its close cannot be awaited on the thread that leaves. In Node, its closes are made one at a time, each awaited, before the call's promise rejects, and a close that fails then is let go.

In Node, a call that a cancel or a time limit cuts short is awaited for at most one second, and so is each close made at a leave or after a cancel. A mount whose call does not settle by then is told nothing more. It gets no later call, not even a close, and what its call settles to later is let go. A result's record names that call as a fault that says the mount did not settle. Your other mounts still get their closes. The call's promise settles `cancelled` or `timeout`, or rejects at a leave. One case differs. A time limit that cuts short a call in a finished turn's hand-over does not stop the turn. The turn returns with that call as a fault in its record, and the session goes on without that mount.

`shutdown_outcome` says how the program's own shutdown went once the session ended. Node names it `shutdownOutcome`. It is `None` in Python, `null` in Node, and `None` in Rust until the session has ended.

| `shutdown_outcome` | How the shutdown went |
|---|---|
| `"finished"` | It returned, or ended with the program's own exit. The writes of each file left open were handed over |
| `"stopped"` | It trapped, ran past `shutdown_timeout` or its fuel, or a cancel stopped it. The writes of each file still open at that moment were thrown away. A file the shutdown had already closed was handed over |
| `"skipped"` | It did not run. The close gave it no time, the program has none or refused it, or the session ended at a limit, a stop, its idle limit, its lifetime, or a failed snapshot |

A session that its idle limit or its lifetime ends between turns calls none of your code, so a mount that serves handles gets no `close` for the files left open. Free what it holds for them once the session ends. A close may call your mount on a thread you did not pick, the garbage collector's or the process's exit, in Python with the GIL held. If it must not be called there, close each session yourself, on a thread you choose. A shutdown calls your mount as a blocking run does, so in Python a method that is `async def` cannot be awaited there, and gets none of the shutdown's writes. In Node, a shutdown that runs off JavaScript's thread, after `runAsync` or at garbage collection or the process's exit, cannot call your JavaScript, so your mount gets none of its writes. In both, the writes of a turn that was not stopped reached your mount as the turn ended. A close and the program's own ending can land together. A close that lands as the program exits or quits ends the session as the exit or the quit does, and the writes are handed over.

The session records why it ended. A turn on an ended session raises `SessionEnded`, which gives the reason.

```python
import time

import wasiverse

# end the session after one second with no turn
session = wasiverse.open_session("python", idle_timeout_s=1)
session.run("x = 1")
time.sleep(2)
try:
    session.run("print(x)")
except wasiverse.SessionEnded as error:
    print(error)
```

```text
the session has ended: idle
```

An ended session is gone, with its memory. A snapshot is not. Keep the snapshot, and you can always start again from it. [When a Run Fails](when-a-run-fails.md) lists every reason a session ends.

## In Every Library

| | Python | Node and Bun | Rust |
|---|---|---|---|
| Open a session | `open_session(program)` | `openSession(program)` | `wv.open_session(program, SessionOptions)` |
| Run a turn | `session.run(code)` | `session.run(code)` | `session.run(code, TurnOptions)` |
| Take a snapshot | `session.snapshot()` | `session.snapshot()` | `session.snapshot()` |
| Start from one | `snapshot=` | `{ snapshot }` | `snapshot` of `SessionOptions` |
| Idle limit | `idle_timeout_s` | `idleTimeoutMs` | `idle_timeout` |
| Lifetime limit | `lifetime_s` | `lifetimeMs` | `lifetime` |
| End it | `session.close()` | `session.close()` | `session.close()` |

## In One Line

A session keeps an interpreter alive across turns, a snapshot saves its memory, and a fork from the snapshot starts a new session already loaded.
