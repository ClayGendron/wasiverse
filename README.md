<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wasiverse-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/wasiverse-light.svg">
    <img alt="WASIVERSE" width="538" src="docs/assets/wasiverse-light.svg">
  </picture>
</p>

<p align="center">
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <img alt="Python 3.11 or later" src="https://img.shields.io/badge/python-3.11%2B-3776AB">
</p>

wasiverse ships command-line programs such as Python, JavaScript, Perl, jq, and awk compiled to WebAssembly, and runs them in a sandbox for AI agents inside your application's process. A program has no network or file access beyond what you grant, and it stops at the memory, compute, and time limits you set.

## Install

```sh
pip install wasiverse
npm install wasiverse
cargo install wasiverse
```

Or install the command alone on Linux and macOS.

```sh
curl -LsSf https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v0.1.1-rc.2/install.sh | sh
```

## The First Program

Each example downloads Python, checks it against its pinned SHA-256, and runs the same program. It sums a year of daily sales by quarter with NumPy and pandas. `run` never downloads. Call `download` first.

### Python

```python
import wasiverse

code = """
import numpy as np
import pandas as pd

days = pd.date_range("2026-01-01", periods=365)
sales = pd.Series(np.random.default_rng(7).poisson(40, 365), index=days)
print(sales.resample("QE").sum().to_frame("total"))
"""

wasiverse.download("python")
done = wasiverse.run("python", ["-c", code])
print(done.stdout.decode(), end="")
```

### Node and Bun

```js
import { download, runAsync } from "wasiverse";

const code = `
import numpy as np
import pandas as pd

days = pd.date_range("2026-01-01", periods=365)
sales = pd.Series(np.random.default_rng(7).poisson(40, 365), index=days)
print(sales.resample("QE").sum().to_frame("total"))
`;

await download(["python"]);
const done = await runAsync("python", ["-c", code]);
process.stdout.write(done.stdout);
```

### Rust

```rust
use wasiverse::{RunOptions, Wasiverse};

const CODE: &str = r#"
import numpy as np
import pandas as pd

days = pd.date_range("2026-01-01", periods=365)
sales = pd.Series(np.random.default_rng(7).poisson(40, 365), index=days)
print(sales.resample("QE").sum().to_frame("total"))
"#;

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    wv.download(&["python"])?;
    let done = wv.run("python", &["-c", CODE], RunOptions::default())?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

Each prints the same table.

```text
            total
2026-03-31   3632
2026-06-30   3606
2026-09-30   3764
2026-12-31   3651
```

Remaining examples on this page will be written in Python, but are also supported in Node, Bun, and Rust.

## The Programs

| Program | What it is | Version | Download |
|---|---|---|---|
| `python` | CPython with NumPy, pandas, SciPy, scikit-learn, statsmodels, Matplotlib, and more | 3.15.2 | 297.0 MiB |
| `js` | JavaScript and TypeScript on QuickJS-ng | 0.1.0 | 3.7 MiB |
| `perl` | Perl with its core modules and a CSV and JSON bundle | 5.42.3 | 26.7 MiB |
| `jq` | jaq, for JSON, YAML, TOML, XML, CSV, and more | 3.2.0 | 1.5 MiB |
| `awk` | POSIX AWK with CSV, from onetrueawk | 20261106 | 165.5 KiB |
| `utils` | 16 POSIX text and file utilities in one program | 0.1.0 | 363.5 KiB |
| `sqlite3` | The SQLite shell | 3.54.1 | 645.9 KiB |
| `rg` | ripgrep, a fast text search | 16.0.0 | 1.2 MiB |
| `sed` | FreeBSD's sed | 14.2.0 | 133.6 KiB |

The Download column counts the program's own files. A first download also fetches the program compiled for your platform, and `wasiverse catalog` shows the whole size for your machine.

### Python, With the Scientific Stack

Python is the largest program in wasiverse. It is CPython 3.15 with 90 packages built in. NumPy, pandas, SciPy, scikit-learn, statsmodels, and Matplotlib are compiled into the program. The rest include seaborn, plotly, SymPy, NetworkX, pydantic, and readers and writers for Excel, Word, PowerPoint, and PDF.

This program fits a curve with SciPy and finds three clusters with scikit-learn.

```python
import wasiverse

# fit a decay curve to noisy data and find three clusters of points
code = """
import numpy as np
from scipy import optimize
from sklearn.cluster import KMeans

rng = np.random.default_rng(7)
t = np.linspace(0, 5, 200)
decay = 3 * np.exp(-0.7 * t) + rng.normal(0, 0.1, t.size)
(a, k), _ = optimize.curve_fit(lambda t, a, k: a * np.exp(-k * t), t, decay)
print(f"curve fit: a={a:.2f} k={k:.2f}")

centers = np.array([[1, 1], [5, 5], [1, 5]])
points = np.vstack([c + rng.normal(0, 0.5, (100, 2)) for c in centers])
model = KMeans(n_clusters=3, n_init=10, random_state=0).fit(points)
print("cluster centers:", sorted(model.cluster_centers_.round(1).tolist()))
"""

done = wasiverse.run("python", ["-c", code])
print(done.stdout.decode(), end="")
```

```text
curve fit: a=2.96 k=0.70
cluster centers: [[1.0, 1.0], [1.0, 5.0], [5.0, 4.8]]
```

`wasiverse.packages("python")` lists every Python package with its version and the names it imports as. Put the list in a prompt to tell an agent what it can import.

```python
# tell the model which packages it can import
packages = wasiverse.packages("python")
prompt = "Python packages you can import:\n" + "\n".join(map(str, packages))
```

## The Sandbox

A program does not run in a container. It runs in a WebAssembly sandbox inside your application's process, and it starts with no file access and no network access. You grant the folders it may use, and you set the limits it stops at.

### How WebAssembly Contains a Program

WebAssembly is an instruction format built to run untrusted code in web browsers, but it can also do the same thing on a web server. When a program is compiled, it is given instructions for calling the machine's operating system to do things like open a file or make a network call. A program can be compiled to WebAssembly instead. WebAssembly has no instructions for calling the operating system. It calls WASI instead, a standard interface that stands in for an operating system. Those calls are answered by a runtime, which in wasiverse is Wasmtime together with wasiverse's own WASI functions. That runtime is the gate between agent code and the host system. The gate covers memory too, because the runtime gives the program one block of its own and no way to read or write outside it.

### Files and Network

A `Grant` gives a program one folder from your machine, at a path you choose. The folder is read-only unless you pass `writable=True`. No option turns the network on.

```python
from pathlib import Path

from wasiverse import Grant, run

# make one folder to read from and one to write to
Path("data").mkdir(exist_ok=True)
Path("data/sales.csv").write_text("region,amount\neast,120\n")
Path("out").mkdir(exist_ok=True)

code = """
import urllib.request

def attempt(label, action):
    try:
        action()
        print(label, "-> allowed")
    except OSError as error:
        print(label, "->", type(error).__name__)

attempt("read /data", lambda: open("/data/sales.csv").read())
attempt("write /data", lambda: open("/data/sales.csv", "w"))
attempt("write /out", lambda: open("/out/report.txt", "w").write("done"))
attempt("read /etc/passwd", lambda: open("/etc/passwd").read())
attempt("open a URL", lambda: urllib.request.urlopen("https://example.com"))
"""

# data is read-only, out is writable
grants = [Grant("data", "/data"), Grant("out", "/out", writable=True)]
done = run("python", ["-c", code], grants=grants)
print(done.stdout.decode(), end="")
```

```text
read /data -> allowed
write /data -> PermissionError
write /out -> allowed
read /etc/passwd -> FileNotFoundError
open a URL -> URLError
```

The program has its own file tree. Your `/etc/passwd` is not in it. After the run, `out/report.txt` is on your machine and `data/sales.csv` is unchanged.

### Compute, Memory, and Time

Every call takes limits. A program that reaches one is stopped, and the result says which one.

```python
import wasiverse

MIB = 1024 * 1024

code_spin = "while True: pass"
done = wasiverse.run("python", ["-c", code_spin], timeout_s=1)
print("time    ->", done.stopped)

code_heavy = "print(sum(n * n for n in range(10**9)))"
done = wasiverse.run("python", ["-c", code_heavy], max_fuel=1_000_000_000)
print("compute ->", done.stopped)

code_big = "data = bytearray(512 * 1024 * 1024)"
done = wasiverse.run("python", ["-c", code_big], max_memory_bytes=128 * MIB)
print("memory  ->", done.stderr.decode().strip().splitlines()[-1])

code_loud = "print('x' * 10_000_000)"
done = wasiverse.run("python", ["-c", code_loud], max_output_bytes=1_000_000)
print("output  ->", len(done.stdout), "bytes kept of 10,000,001")
```

```text
time    -> timeout
compute -> out of fuel
memory  -> MemoryError
output  -> 1000000 bytes kept of 10,000,001
```

Every host has the same grants and limits, with the same defaults.

| | Python | Node and Bun | Rust | The command | Default |
|---|---|---|---|---|---|
| Time | `timeout_s` | `timeoutMs` | `timeout` | `--timeout-s` | 60 seconds |
| Compute | `max_fuel` | `maxFuel` | `max_fuel` | `--max-fuel` | none |
| Memory | `max_memory_bytes` | `maxMemoryBytes` | `max_memory_bytes` | `--max-memory-bytes` | 1 GiB |
| Output | `max_output_bytes` | `maxOutputBytes` | `max_output_bytes` | `--max-output-bytes` | 16 MiB |
| File calls | `max_file_calls` | `maxFileCalls` | `max_file_calls` | `--max-file-calls` | 10,000 |
| Open files | `max_open_files` | `maxOpenFiles` | `max_open_files` | `--max-open-files` | 1,024 |
| A folder | `Grant` | `grants` | `Grant` | `--grant`, `--grant-writable` | none |

## The Calls to Host

A tool is a function from your application that a program can call. Decorate the function, pass it in `tools=`, and the program imports it from `host`. The program sees the function's name, signature, and docstring. A model can read `help(tools)` to learn what it can call.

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

# the program can call only the tools passed here
done = wasiverse.run("python", ["-c", code], tools=[list_invoices])
print(done.stdout.decode(), end="")
```

```text
2 overdue, 1500 owed
```

Each argument is checked against the function's signature before the function runs. A `gate=` function sees every call first and can deny it, and `done.tools` records each call.

## The Session

A session keeps one interpreter alive across calls. A later turn can use what an earlier turn loaded or defined. Sessions are supported by Python, JavaScript, and Perl. The other programs start fresh on every call.

```python
import wasiverse

# each string is one turn
turns = [
    "import pandas as pd",
    "sales = pd.Series({'east': 165, 'west': 80, 'north': 45})",
    "sales.idxmax()",
]

# all three turns run in the same interpreter
with wasiverse.open_session("python") as session:
    for code in turns:
        done = session.run(code)
        used = f"{done.fuel_used / 1e6:>7,.1f} million instructions"
        print(used, done.stdout.decode().strip())
```

```text
4,491.6 million instructions
    2.3 million instructions
    0.6 million instructions 'east'
```

The first turn pays for `import pandas`. The later turns use it and cost a small fraction of that. The last turn is a bare expression, and Python echoes its value.

### Fork a Session

Load a session once, take a snapshot, and start any number of sessions from it. Each fork begins with the imports and variables already in memory, and none can change another.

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

The load runs once. Each fork starts with pandas imported and the full `sales` table. The second fork prints 210 because it does not see the first fork's change. `snapshot.save(path)` writes a snapshot to disk, and `Snapshot.load(path)` reads it in a later process.

### When a Session Ends

A session holds its interpreter's memory until it ends. Close it when you are done, or use `with` as above. wasiverse also ends a session that has had no call for 15 minutes by default. This keeps a forgotten session from holding memory. A call on an ended session raises `SessionEnded`.

## The Things it Does Not Do

wasiverse is not a container or a virtual machine. A program in the sandbox cannot do the following.

- **Reach the network.** A program cannot open a socket, and no option changes that.
- **Install a package.** There is no `pip` or `npm`, and nothing can be downloaded from inside.
- **Run a shell.** There is no `sh` or `bash`, and no pipe between programs. Your application passes one program's output to the next as standard input.
- **Start a process or a thread.** A program cannot start another program, and it runs on one thread.
- **Run native code.** Only WebAssembly runs in the sandbox.

## The Platforms

The command, the npm package, and the Python wheel are prebuilt for each platform below, and installing one compiles nothing.

- Linux x86-64 and aarch64, with glibc 2.28 or later
- macOS x86-64 and aarch64
- Windows x86-64 and aarch64

`cargo install wasiverse` and the Rust crate compile from source. They build on each platform above. On another platform that Rust and Wasmtime support, `cargo install wasiverse` builds the command from source. No prebuilt file serves it.

## The Documentation

The documentation is at [claygendron.github.io/wasiverse](https://claygendron.github.io/wasiverse/). Start with Your First Run, in [Python](https://claygendron.github.io/wasiverse/first-run/), [Node and Bun](https://claygendron.github.io/wasiverse/first-run-node/), or [Rust](https://claygendron.github.io/wasiverse/first-run-rust/).

- [Build an Agent Loop](https://claygendron.github.io/wasiverse/agent-loop/) puts a model, a session, and tools together, in Python, [Node and Bun](https://claygendron.github.io/wasiverse/agent-loop-node/), and [Rust](https://claygendron.github.io/wasiverse/agent-loop-rust/).
- [Install](https://claygendron.github.io/wasiverse/install/) covers every way to install and how to check a download.
- [Give a Program Files](https://claygendron.github.io/wasiverse/files/), [Set Limits](https://claygendron.github.io/wasiverse/limits/), [Offer Tools](https://claygendron.github.io/wasiverse/tools/), and [Keep a Session](https://claygendron.github.io/wasiverse/sessions/) show the common tasks.
- [Python](https://claygendron.github.io/wasiverse/python/), [Node and Bun](https://claygendron.github.io/wasiverse/node/), [Rust](https://claygendron.github.io/wasiverse/rust/), and [The command](https://claygendron.github.io/wasiverse/cli/) list each library's names and the command's options.
- [Programs](https://claygendron.github.io/wasiverse/programs/) describes each program and how it differs from the native tool.
- [Grants and Limits](https://claygendron.github.io/wasiverse/sandbox/), [Results and Errors](https://claygendron.github.io/wasiverse/results/), and [The Store and the Cache](https://claygendron.github.io/wasiverse/store/) give the rules every library shares.
- [Security model](https://claygendron.github.io/wasiverse/security/) says what the sandbox guards and how.
- [Tool protocol](https://claygendron.github.io/wasiverse/tool-protocol/) describes the messages a program and your application exchange when a program calls a tool.

To report a vulnerability, follow the [security policy](SECURITY.md). wasiverse is licensed under the [Apache License 2.0](LICENSE).
