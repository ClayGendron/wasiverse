# Set Limits

Every run stops at limits. Each limit has a default, which [Limits](sandbox.md#limits) lists. This page shows how to choose your own for code a model wrote, how to measure what your work needs, and how to make a run repeatable. The examples are in Python. Node, Bun, and Rust take the same limits under their own names, as [The Same Names in Every Library](sandbox.md#the-same-names-in-every-library) lists. Each section ends with links to the same step in Node and Bun and in Rust. Node and Rust readers who have not run wasiverse yet can start with [Your First Run in Node and Bun](first-run-node.md) or [in Rust](first-run-rust.md).

## A Starting Set

A model's code is untrusted code. It may loop forever, print a gigabyte, or ask for all the memory it can. Start every run with limits you chose, and change them only after you measure.

| Limit | Start with | Why |
|---|---|---|
| `timeout_s` | 10 | A person is waiting. It also catches a program that waits, which fuel does not count. The default is 60 seconds |
| `max_fuel` | 10 billion | Fuel has no default. A time limit alone stops a loop at a different point on a busy machine. A fuel limit stops it at the same point every time. A request from the snapshot uses a few million, and a fresh pandas import about 3 billion |
| `max_memory_bytes` | 256 MiB | At 1 GiB or less, a run fits a pooled slot. This limit is also the number you plan memory with, as [Planning Memory](production.md#planning-memory) shows. The default is 1 GiB |
| `max_output_bytes` | 64 KiB | Output goes back to a model and into your logs. The default is 16 MiB |
| `max_tool_requests` | What one answer needs | Each tool call does work in your application. The default is 1,000 |
| `idle_timeout_s` | Your conversation's timeout | An idle session holds its memory. The default is 900 seconds |

Do not pass `None` for memory or output. `max_memory_bytes=None` sets no memory limit, and `max_output_bytes=None` keeps all of a program's output in your process. `timeout_s=None` turns the time limit off, and `idle_timeout_s=None` turns off a session's idle limit.

Keep the limits in one dictionary and pass it to every call. [Run in Production](production.md#limits-for-untrusted-code) shows such a dictionary stop a loop that never ends.

[Node and Bun](node.md#grants-and-limits) and [Rust](rust.md#grants-and-limits) set the same limits in a run that runs. [The options of a run](node.md#options-of-a-run) and [the fields of `RunOptions`](rust.md#fields-of-runoptions) list them all.

## Measure a Workload

Fuel has no default, and the numbers show why. No one limit fits every program. Measured the same way as below, `print(6 * 7)` in Python uses under 1 million instructions. A small pandas job uses about 3,000 million, most of it to import pandas. A jq run can use under 3 million. A fuel limit that suits one of these is far too low or far too high for another. The time limit is the limit every run gets, and fuel is the one you set once you know your work.

To set fuel, measure it. Run a task like the ones your application will see, with no fuel limit, and read `fuel_used`. Fuel counts instructions, not time. The same work uses nearly the same fuel on any machine. Python varies only slightly from one run to the next, when a package it loads draws random bytes. A `determinism` seed removes even that. Fuel is a loose stand-in for time, since some instructions take far longer than others. A millisecond burned about 15 million in a Python loop, and under 3 million in a Perl script that wrote one byte at a time. So set a time limit too.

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
measured 2,985.7 million instructions
limit    5,971.4 million instructions
None {'east': 165, 'west': 80}
```

Measure several tasks, not one. Set the limit with room above the largest. A model's code that passes it is doing much more work than any task you measured, and stopping it is the point of the limit.

Memory is measured on every result. `peak_memory_bytes` is the most memory the program held, and `wasiverse run --json` reports it too.

```sh
# the most memory the run held, among its other counters
wasiverse run --json python -c "data = bytearray(100 << 20)"
```

Set `max_memory_bytes` above the peak of your largest task. To check a value from Python, run your largest task under it and confirm that the program exits 0 with no `MemoryError` on standard error.

`fuelUsed` in [Node and Bun](node.md#download-then-run) and `fuel_used` in [Rust](rust.md#results) give the same count, on the result each example prints. So do `peakMemoryBytes` in Node and `peak_memory_bytes` in Rust.

## Limits in a Session

A session's turns take their limits from the session unless a turn names its own. A turn can set its own fuel limit in any session. A turn that sets none takes the session's `max_fuel`, and a session opened without one gives its turns no limit. A turn's `max_fuel=None` lifts the session's limit for that turn.

Choose a session's limits with one more fact in mind. A turn that is stopped, at a limit, by a cancel, or by a trap, ends the whole session, and the session's memory with it. A limit that is too tight on a session costs more than one turn. [A Run or a Session](run-or-session.md#when-a-turn-is-stopped) shows what each way of running steps loses to a stop.

A turn's own limits are [the options of a turn](node.md#options-of-a-turn) in Node and Bun, and [the fields of `TurnOptions`](rust.md#fields-of-turnoptions) in Rust.

## Make a Run Repeatable

A program's random bytes and clocks come from your machine by default, so two runs of the same code can differ. Pass `determinism`, and they come from a seed instead. `Determinism.deterministic(seed)` takes 32 bytes. It gives the program seeded random bytes and virtual clocks, sorts folder listings, gives every file the same times, and makes NaN values the same on every processor.

```python
import wasiverse
from wasiverse import Determinism

# two runs with one seed draw the same numbers and read the same clock
code = "import random, time\nprint(random.random(), time.time())"
fixed = Determinism.deterministic(bytes(32))
first = wasiverse.run("python", ["-c", code], determinism=fixed)
second = wasiverse.run("python", ["-c", code], determinism=fixed)
print(first.stdout == second.stdout)
```

```text
True
```

A run with the same seed and the same input then behaves the same way. With the command, `--seed <64 hex digits>` or `--virtual-clock` does the same. [The Security Model](security.md) says what a seed fixes in a fork of a snapshot.

Making NaN values the same takes a second way of compiling the program, which no release carries. The first run with a seed on a machine compiles the program so, which took about 35 seconds for Python on four processors. No limit counts that time, and no cancel ends it. The cache keeps the result. Make one such run as your server starts, or as you build its image, and no request waits for it.

Node and Bun export `deterministic(seed)`, as [its functions](node.md#functions) say. Rust has `Determinism::deterministic(seed)`, beside [the fields of `RunOptions`](rust.md#fields-of-runoptions).

## In One Line

Start from a tight set of limits, measure the fuel and memory your real work uses, set the limits with room above that, and pass a seed when a run must repeat.
