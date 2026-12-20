# Your First Run in Python

In this tutorial you run Python in a sandbox from a Python script. You install wasiverse and download Python. You run one line, give the program a folder to read and one to write, and see the sandbox refuse what you did not grant. You stop a loop that never ends, and you learn to check a result. It takes about ten minutes.

This lesson is also written for [Node and Bun](first-run-node.md) and [Rust](first-run-rust.md).

You need Python 3.11 or later and a network connection for the one download. [Install](#install) installs wasiverse with `pip install wasiverse`. The first step downloads Python with `wasiverse.download("python")`.

## Install

Make a folder for the tutorial, and install the package.

```sh
mkdir first-run
cd first-run
pip install wasiverse
```

With uv, run `uv init` and then `uv add wasiverse` in place of the last line, and run the script below with `uv run`.

Make a file named `first_run.py` in the folder. Each step below adds code to the end of that file. Run it after each step with `python first_run.py`. The script runs from the start each time. The output under each step is what that step adds.

## Run One Line

wasiverse runs programs built as WebAssembly, and the package holds none of them. `download` fetches a program once into the store, a folder on your machine. It checks each file against the hash its release pins. A later call finds the files there and fetches nothing.

`run` takes the program's name and its arguments. Here the arguments are `-c` and one line of Python. `run` waits for the program to end and returns its result.

```python
import wasiverse

# fetch Python once, then run one line of it
wasiverse.download("python")
done = wasiverse.run("python", ["-c", "print(6 * 7)"])
print(done.stdout.decode(), end="")
print("exit code:", done.exit_code)
```

```text
42
exit code: 0
```

The line ran inside the sandbox. It could reach none of your files and no network. `stdout` holds what the program printed, as bytes, which is why the script decodes it. `exit_code` is its exit status.

## Give the Program Folders

A program sees none of your files until you grant it a folder. A grant names your folder and the path where the program sees it. A grant is read-only unless it says `writable=True`.

This step makes a folder `data` that holds a CSV of sales, and a folder `out` for the result. The program reads the CSV, totals it, prints the total, and writes it to `/out/total.txt`. Then your script reads the file the program wrote.

```python
from pathlib import Path

from wasiverse import Grant

# a file to read, and a folder to write in
Path("data").mkdir(exist_ok=True)
Path("data/sales.csv").write_text("region,amount\neast,165\nwest,80\n")
Path("out").mkdir(exist_ok=True)

code = """
import csv
rows = list(csv.DictReader(open("/data/sales.csv")))
total = sum(int(row["amount"]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print("total", total)
"""
grants = [Grant("data", "/data"), Grant("out", "/out", writable=True)]
done = wasiverse.run("python", ["-c", code], grants=grants)
print(done.stdout.decode(), end="")
print("out/total.txt holds", Path("out/total.txt").read_text())
```

```text
total 245
out/total.txt holds 245
```

The program saw your `data` folder as `/data`, and your `out` folder as `/out`. What it wrote to `/out` is in your `out` folder.

## See What It Cannot Do

Now ask for two things you did not give. The first is a write to `/data`, which the program may only read. The second is `/etc/passwd`, a path outside every grant.

```python
# a write to a read-only folder, and a file no grant holds
for line in ["open('/data/sales.csv', 'w')", "open('/etc/passwd')"]:
    done = wasiverse.run("python", ["-c", line], grants=grants)
    print(done.stderr.decode().strip().splitlines()[-1])
```

```text
PermissionError: [Errno 63] Operation not permitted: '/data/sales.csv'
FileNotFoundError: [Errno 44] No such file or directory: '/etc/passwd'
```

Each program raised an error and printed it on its standard error, `stderr`. The write was refused, and your file is unchanged. `/etc/passwd` is not hidden from the program. For the program it does not exist, because no grant holds it.

## Stop a Loop That Never Ends

A program can run forever. `max_fuel` limits the instructions a program may run. A billion is enough to start Python and run a short script. The loop below uses up the rest, and the sandbox stops the program where it stands.

```python
# a loop that never ends, stopped after a billion instructions
done = wasiverse.run("python", ["-c", "while True: pass"], max_fuel=1_000_000_000)
print("stopped:", done.stopped)
print("exit code:", done.exit_code)
```

```text
stopped: out of fuel
exit code: None
```

`stopped` says why the sandbox stopped the program. `exit_code` is `None`, because the program never exited. Fuel counts instructions, not time, so the loop stops at the same point on a fast machine and a slow one.

## Check the Result

A program that fails does not make `run` raise. Its result says what went wrong, in three fields.

- `stopped` is `None` when nothing stopped the program.
- `exit_code` is 0 when the program exited without an error.
- `truncated` is empty when no output passed its limit.

Check all three before you trust what a program printed. This step runs three programs. The first goes well. The second raises an error. The third prints more than a limit of 10 bytes, set with `max_output_bytes`.

```python
# a run went well when nothing stopped it, it exited 0, and no output was cut
def went_well(done: wasiverse.Completed) -> bool:
    return done.stopped is None and done.exit_code == 0 and not done.truncated


fine = wasiverse.run("python", ["-c", "print('done')"])
raised = wasiverse.run("python", ["-c", "1 / 0"])
cut = wasiverse.run("python", ["-c", "print('x' * 100)"], max_output_bytes=10)
for name, done in [("fine", fine), ("raised", raised), ("cut", cut)]:
    print(f"{name}:", went_well(done), done.stopped, done.exit_code, done.truncated)
```

```text
fine: True None 0 ()
raised: False None 1 ()
cut: False None 0 ('stdout',)
```

The second program raised `ZeroDivisionError`, so Python exited with status 1. The third exited with status 0, and yet its output was cut. An exit status alone would have missed it.

## What You Did

You downloaded Python once and ran it in a sandbox. You granted it one folder to read and one to write. You saw it refused a write to the read-only folder and a file outside every grant. You stopped a loop with a fuel limit. You checked a fine run, a raised error, and a cut run on their three fields.

[Build an Agent Loop in Python](agent-loop.md) puts a model in the loop. [Give a Program Files](files.md) and [Set Limits](limits.md) go further with what you did here. [Python](python.md) lists every function and option, and [Grants and Limits](sandbox.md#limits) gives each limit's default.

## In One Line

Download a program once, run it with only the folders it needs and a fuel limit, and trust a result only when `stopped` is `None`, `exit_code` is 0, and `truncated` is empty.
