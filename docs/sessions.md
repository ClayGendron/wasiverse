# Keep a Session

This page shows how to keep a program's memory across the steps of an agent, and how to start each conversation already loaded. A session keeps one interpreter alive across calls. Each call is a turn, one piece of code run in the session. A turn sees every variable, import, and function that earlier turns left in memory.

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

A turn can take its own time, fuel, and output limits, its own standard input, and a cancel. A limit you leave out takes the session's. A turn that is stopped, at a limit, by a cancel, or by a trap, ends the session, as [Handle an Ended Session](#handle-an-ended-session) explains. That holds for a cancel set before the turn began, which stops the turn before any of its code runs.

[Node and Bun](node.md#sessions-and-snapshots) and [Rust](rust.md#sessions-and-snapshots) open a session and run a turn the same way.


## JavaScript and Perl

In a JavaScript session, declarations carry to later turns, and the last expression's value prints.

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

[A JavaScript Session](programs.md#a-javascript-session) gives a turn's rules, its exit status among them.

In a Perl session, `our` variables and subs carry to later turns, and a top-level `my` does not.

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

[A Perl Session](programs.md#a-perl-session) gives a turn's rules, its exit status among them.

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
load 2,904.8 million instructions
fork     3.7 million instructions 125
fork     3.8 million instructions 210
```

A session started from a snapshot is a fork. What one fork changes in its memory, no other fork sees. The second fork prints 210 because it never sees the first fork's change.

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

For `python`, `make_snapshot` can import packages in place of code. `packages=["pandas", "scikit-learn"]` names them, and `packages=True` imports all 90. A large package loads its parts only when they are asked for, so the program lists the parts to import with each one, such as `sklearn.linear_model`. A snapshot of every package holds about 290 MB of memory and takes about 10 seconds to make. Each start from it uses that much of the memory limit, so name the packages you need.

[Run in Production](production.md) covers where to keep snapshots and the store when you deploy.

A snapshot is made, saved, and loaded the same way in [Node and Bun](node.md#sessions-and-snapshots) and [Rust](rust.md#sessions-and-snapshots).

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

## Handle an Ended Session

A session holds its interpreter's memory until it ends. It ends when you close it, when it sits idle, when it reaches its lifetime, and when a turn is stopped. A turn stopped at a limit, by a cancel, or by a trap ends the session. A turn whose code only raises an error does not. [When a Session Ends](results.md#when-a-session-ends) gives every rule.

Plan for the end in three steps.

1. **Check the session before a turn.** `session.ended_reason` is `None` while the session is open, and names the reason once it has ended. A turn on an ended session raises `SessionEnded`, which gives the reason.
2. **Start again from a snapshot.** An ended session is gone, with its memory. A snapshot is not. Keep the snapshot, and you can always start again from it, as [Snapshots](#snapshots) shows.
3. **Close each session yourself.** Call `close()`, or leave a `with` block, when the conversation ends. Do it on a thread you choose if a mount you serve must not be called on the garbage collector's thread or at the process's exit.

A session with no turn for 15 minutes ends. This keeps a forgotten session from holding its program's memory. The bytes held for files the program left open on a mount you serve are let go of when your code next uses the session, or drops it. Set the idle limit when you open the session, or turn it off. A session has no lifetime limit unless you set one.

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

[Why a Session Ends](results.md#why-a-session-ends) lists every reason. The [Python](python.md#sessions-and-snapshots), [Node and Bun](node.md#sessions-and-snapshots), and [Rust](rust.md#sessions-and-snapshots) pages give each library's names for a session's calls and limits.

### Sessions in Tests

Close each session in the test that opens it. When a pytest run ends, each session still open is closed and its shutdown skipped. Nothing is printed, because pytest has turned faulthandler off.

## In One Line

A session keeps an interpreter alive across turns until a close, a stop, or a timer ends it, a snapshot saves its memory, and a fork from the snapshot starts a new session already loaded.
