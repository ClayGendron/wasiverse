# Your First Run in Python

In this tutorial you run Python code in the sandbox from a Python script. You give the program a folder to read and a folder to write, watch the sandbox refuse what you did not give it, stop a program that never ends, and check a result the way a service should. It takes about ten minutes.

You need Python 3.11 or later, with `pip install wasiverse` or `uv add wasiverse` done. Write each step into one script, `first_run.py`, below the step before it, and run the script after each step.

## Run One Line

A program's files are not part of the package. `download` fetches the Python program once, checks every file, and keeps it for later runs. `run` runs it and returns the result.

```python
import wasiverse

# fetch Python once, then run one line of it
wasiverse.download("python")
done = wasiverse.run("python", ["-c", "print(6 * 7)"])
print(done.exit_code, done.stdout.decode(), end="")
```

```text
0 42
```

The program exited with status 0 and printed `42`. Its output comes back as bytes, which is why the script decodes it.

## Give It a Folder

The program has no files of yours until you grant a folder. Here it reads a sales file from one folder and writes its total into another. The first folder is read-only. The second is writable.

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
print("on your machine:", Path("out/total.txt").read_text())
```

```text
total 245
on your machine: 245
```

The program saw your `data` folder at `/data` and your `out` folder at `/out`. What it wrote in `/out` is in `out/total.txt` on your machine.

## See What It Cannot Do

Now ask for two things you did not give: a write to the read-only folder, and a file outside every grant.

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

The write was refused, and your file is unchanged. `/etc/passwd` is not hidden from the program. For the program it does not exist, because no grant holds it.

## Stop a Program That Never Ends

A program can loop forever. Fuel counts the instructions a program runs. Set a fuel limit, and the program stops at that count, on any machine.

```python
# a loop that never ends stops at the fuel limit
done = wasiverse.run("python", ["-c", "while True: pass"], max_fuel=50_000_000)
print(done.exit_code, done.stopped)
```

```text
None out of fuel
```

A stopped program has no exit code. `stopped` says why it was stopped.

## Check the Result

A result is a success only when three things hold. The program was not stopped, it exited with status 0, and none of its output was cut at the output limit. Check all three.

```python
def succeeded(done: wasiverse.Completed) -> bool:
    return done.stopped is None and done.exit_code == 0 and not done.truncated


print(succeeded(wasiverse.run("python", ["-c", "print(6 * 7)"])))
print(succeeded(done))
```

```text
True
False
```

The first run succeeded. The second is the loop you stopped.

## What You Did

You ran Python in the sandbox, gave it one folder to read and one to write, saw it refused everything else, stopped a runaway loop with fuel, and checked a result in full.

- [Build an Agent Loop](agent-loop.md) puts a model in the loop.
- [Give a Program Files](files.md) and [Set Limits](limits.md) go further with what you did here.
- [Python](python.md) lists every function and option.

## In One Line

`run` starts a program with only the folders you grant, under limits you set, and a result is a success only when it was not stopped, exited 0, and was not cut.
