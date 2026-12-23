# A Run or a Session

An agent works in steps. The model writes some code, reads what it printed, and writes the next piece. It loads data in one step, looks at it in the next, and builds on what it found. A run starts a program, runs it to the end, and throws its memory away. That suits a one-off task. If every step starts from nothing, every step pays to load the data again. You decide how each step runs. It can be a fresh run, a turn in a session, or a turn in a copy made from a snapshot.

This page does one task all three ways and measures each one. The measure is fuel, the count of WebAssembly instructions a program runs. Fuel counts work, not time, and it comes out the same on a fast machine and a slow one. Some of Python's packages draw random bytes as they load, and their work depends on those bytes. A run that imports pandas can differ by a few hundred thousand instructions from the last one.

Sessions and snapshots work with `python`, `js`, and `perl`. Every other program runs fresh each time. A run can start from a snapshot of `python` alone. For `js` and `perl`, open a session from it.

## The Task

A model analyses a small sales file in three steps. Each step needs pandas and the file loaded. The first step totals the sales by region. The second step makes a mistake. It means to look at the regions other than east, but it overwrites `sales` and drops the east rows for good. The third step sums the amounts.

```python
from pathlib import Path

import wasiverse
from wasiverse import Grant

Path("data").mkdir(exist_ok=True)
Path("data/sales.csv").write_text(
    "region,amount\neast,120\nwest,80\nnorth,45\neast,45\nwest,30\n"
)
grants = [Grant("data", "/data")]

LOAD = """
import pandas as pd
sales = pd.read_csv('/data/sales.csv')
"""

# step two drops the east rows by mistake
STEPS = [
    "print(sales.groupby('region').amount.sum().to_dict())",
    "sales = sales[sales.region != 'east']\nprint(len(sales), 'rows')",
    "print(sales.amount.sum())",
]


def show(how, done):
    used = f"{done.fuel_used / 1e6:>9,.1f} million instructions"
    print(f"{how} {used} {done.stdout.decode().strip()}".rstrip())
```

The correct total is 320. Watch what each way prints at step three.

## A Fresh Run Each Time

A run starts the program, runs it to the end, and throws its memory away. Nothing is left for the next step. Each step must load pandas and read the file again before it does its own work.

```python
for step in STEPS:
    show("run ", wasiverse.run("python", ["-c", LOAD + step], grants=grants))
```

```text
run    4,765.8 million instructions {'east': 165, 'north': 45, 'west': 110}
run    4,765.2 million instructions 3 rows
run    4,762.7 million instructions 320
```

Every step costs about 4.8 billion instructions. Almost all of it is the load, paid three times.

Step three prints 320, the right answer. The mistake in step two did not reach it. Nothing else from step two reached it either. A fresh run isolates each step completely, and it pays for that with a full load each time.

## A Session

A session keeps one interpreter alive across calls. Each call is a turn, and a turn sees everything that earlier turns left in memory. Here the load is one turn, and each step is a turn after it.

```python
with wasiverse.open_session("python", grants=grants) as session:
    show("load", session.run(LOAD))
    for step in STEPS:
        show("turn", session.run(step))
```

```text
load   4,494.9 million instructions
turn       4.2 million instructions {'east': 165, 'north': 45, 'west': 110}
turn       3.5 million instructions 3 rows
turn       1.0 million instructions 155
```

The load costs about 4.5 billion instructions, once. Each step after it costs a few million, because pandas and `sales` are already in memory.

Step three prints 155. That is wrong. Step two replaced `sales`, and the session kept the replacement, as it keeps everything. A session carries every turn's work forward, the good and the bad alike.

## Copies From a Snapshot

A snapshot is a session's memory, saved. A session opened from a snapshot is a fork. It starts with that memory in place. Nothing one fork does reaches another fork or the snapshot.

`make_snapshot` runs the load once and returns the snapshot. Each step then runs in a fork of its own.

```python
snapshot = wasiverse.make_snapshot("python", LOAD, grants=grants)
print(f"load {snapshot.origin.code_fuel_used / 1e6:>9,.1f} million instructions")

for step in STEPS:
    with wasiverse.open_session("python", snapshot=snapshot, grants=grants) as fork:
        show("fork", fork.run(step))
```

```text
load   4,556.0 million instructions
fork       6.7 million instructions {'east': 165, 'north': 45, 'west': 110}
fork       6.5 million instructions 3 rows
fork       3.7 million instructions 320
```

The load costs about 4.6 billion instructions, once. Each step costs a few million, as in the session.

Step three prints 320, the right answer. It started from the snapshot, where `sales` still has every row. A fork per step costs about what a session's turn costs, and it is as isolated as a fresh run. It also keeps nothing between steps. A step that needs an earlier step's result must run in the same fork, or the result must be in the snapshot.

## What Each Costs

| | First step | Each later step | Does step two's mistake reach step three? |
|---|---|---|---|
| A fresh run | About 4.8 billion | About 4.8 billion | No |
| A session | About 4.5 billion for the load, then a few million | A few million | Yes |
| A fork per step | About 4.6 billion for the snapshot, once, then a few million | A few million | No |

The numbers are for this task. A step that loads nothing costs little in any of the three ways. The difference grows with the size of the load.

## What Each Holds Between Steps

A fresh run holds nothing. Its memory is freed when the call returns.

A session holds its program's memory from the moment it opens until it ends. That is the interpreter with pandas, `sales`, and whatever else the turns made. It ends when you close it, or leave its `with` block. It also ends after 15 minutes with no turn, its idle limit. A timer ends a session at its idle limit and frees its memory, with no call from you. Set the limit with `idle_timeout_s` when you open the session, or turn it off with `idle_timeout_s=None`. A session has no lifetime limit unless you set `lifetime_s`.

wasiverse sets no limit on how many sessions one process holds. Each one holds its own memory, up to its memory limit, 1 GiB by default. `wasiverse.stats()["sessions_open"]` counts the sessions open now.

A snapshot holds a copy of the session's memory in your process for as long as you keep the `Snapshot`. For this task that is about 66 MiB. Each fork holds its own memory while it is open, and frees it when it closes. On Linux, the forks of one snapshot share the parts none of them has written, except with `pooling=True`. The second fork makes that shared copy, and it goes with the `Snapshot`, as [Planning Memory](production.md#planning-memory) says. `snapshot.save(path)` writes the snapshot to a file, and `Snapshot.load(path)` reads it back in a later process.

## When a Turn Is Stopped

A limit stops a program where it stands. Fuel is the limit here. A step that loops forever runs out of fuel, and each way recovers from that differently.

```python
SPIN = "while True: pass"
LIMIT = 50_000_000

done = wasiverse.run("python", ["-c", SPIN], max_fuel=LIMIT)
print("run ", done.stopped)
done = wasiverse.run("python", ["-c", LOAD + STEPS[2]], grants=grants)
print("run ", done.stdout.decode().strip())

session = wasiverse.open_session("python", grants=grants, max_fuel=10_000_000_000)
session.run(LOAD)
done = session.run(SPIN, max_fuel=LIMIT)
print("turn", done.stopped, "and the session ended:", session.ended_reason)
try:
    session.run(STEPS[2])
except wasiverse.SessionEnded as error:
    print("turn", error)

# a stopped fork leaves the snapshot as it was
opened = {"snapshot": snapshot, "grants": grants, "max_fuel": 10_000_000_000}
with wasiverse.open_session("python", **opened) as fork:
    print("fork", fork.run(SPIN, max_fuel=LIMIT).stopped)
with wasiverse.open_session("python", **opened) as fork:
    print("fork", fork.run(STEPS[2]).stdout.decode().strip())
```

```text
run  out of fuel
run  320
turn out of fuel and the session ended: out of fuel
turn the session has ended: out of fuel
fork out of fuel
fork 320
```

A stopped run costs nothing beyond itself. The next run starts fresh, as it always does.

A stopped turn ends its session. The interpreter stopped in the middle of the loop, and wasiverse runs no further turn in it. Everything the earlier turns built is gone with it. `session.ended_reason` gives the reason, and the next turn raises `SessionEnded`. To go on, open a new session and run the load again. A turn whose code only raises an error is different. The turn exits with status 1, and the session goes on.

A stopped fork ends too, but the snapshot is untouched. The next fork starts loaded, at the cost of a few million instructions.

The same holds in a session you keep for a conversation. Take `session.snapshot()` after a costly turn. If a later turn is stopped, open a fork of that snapshot, and you lose only the turns after it.

## Which to Pick

- **A fresh run** suits a one-off task, a step that loads little, and every program without sessions, such as `jq` or `awk`. Each step starts clean, and nothing is held between steps.
- **A session** suits a conversation whose steps build on one another. The load is paid once. Every turn's work carries forward, mistakes included, and a stopped turn loses it all.
- **A fork per step** suits many independent tasks over the same loaded data, such as one question each from many users. Each starts loaded and clean, and none can change another.

The ways combine. An agent that serves many conversations takes one snapshot at start and opens one fork per conversation. Each conversation then keeps its own state as a session, and starts loaded. [Keep a Session](sessions.md) shows that pattern.

## In One Line

A fresh run pays the full load every step and keeps nothing, a session pays it once and keeps everything, and a fork from a snapshot pays it once and starts every step clean.
