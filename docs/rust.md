# Rust

The `wasiverse` crate runs the catalog's programs from Rust. The catalog is the list of programs built into the crate. Each section below covers one part of the crate in the order a caller meets it, with an example that runs. The tables at the end list every public name. [Your First Run in Rust](first-run-rust.md) is the place to start.

## Install

```sh
cargo add wasiverse
```

The crate builds with Rust 1.98 or later, on any platform that Rust and Wasmtime support. Its default features also build the `wasiverse` command. A library that does not want the command turns default features off and picks what it needs. `download` fetches programs, `cranelift` compiles them, and `cache` keeps the compiled programs on disk for the next process. `pooling` builds the pool that `WasiverseOptions::pooling` turns on. Without that feature the option does nothing.

A program may make Wasmtime engines of its own beside wasiverse's, before or after its first call, when they use the same Wasmtime as wasiverse. On macOS, set `Config::macos_use_mach_ports(false)` on each, as wasiverse does. Wasmtime panics when two engines in one process catch faults in different ways.

```toml
[dependencies.wasiverse]
version = "0.1"
default-features = false
features = ["cache", "cranelift", "download"]
```

The crate is blocking and needs no async runtime. In async code, run a call on a thread that may block, such as one of `tokio::task::spawn_blocking`. A server that runs many small programs does better with a few threads of its own that take the requests in turn, as [Many Calls at Once](#many-calls-at-once) shows. A blocking pool starts many more threads than there are processors, and they slow each other.

## Download, Then Run

Every call is a method on a `Wasiverse`, which holds [the store](store.md#the-store) and the engine that runs its programs. `Wasiverse::new()` uses the default store, `$WASIVERSE_STORE` or your platform's folder for it.

A program is downloaded once and kept in the store. `download` fetches programs, checks every file against the SHA-256 its release pins, and makes no request for a file already checked. `run` never downloads.

A download that cannot reach a file, or cannot write it to the store, returns `Error::DownloadFailed`, whose message names the file and the reason. A file that arrives and does not match its pin returns `Error::Store`.

`download_from(&names, folder)` installs programs from a folder that holds a release's files, and opens no socket. `download_with(&names, from, progress)` takes a `DownloadFrom`, which is `Release`, `Mirror(url)`, or `Folder(path)`, and calls `progress` with the program's name, the bytes fetched, and the bytes in all.

```rust
use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    wv.download(&["jq"])?;
    let done = wv.run("jq", &["-n", "[1,2]|add"], RunOptions::default())?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

```text
3
```

`run` takes the program's name, its arguments, and a `RunOptions`. It returns a `Completed`, [the result](results.md#the-result) of a finished run, with `exit_code`, `stdout`, `stderr`, `stopped`, and `fuel_used`. A program that is not downloaded returns `Error::NotDownloaded`, whose message is "jq is not downloaded; run 'wasiverse download jq' first".

## Standard Input

`RunOptions` is a struct with public fields. Start from its default and set the ones you need. The option structs and the enums they take are marked `#[non_exhaustive]`, so a later release can add a field or a case. A `match` on one of the enums needs a last arm for the rest.

```rust
use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    let code = "import sys\nfor line in sys.stdin:\n    print(line.strip().upper())";
    // give the program lines on standard input
    let mut opts = RunOptions::default();
    opts.stdin = b"east\nwest\n".to_vec();
    let done = wv.run("python", &["-c", code], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

```text
EAST
WEST
```

`on_output` receives each piece of output as the program writes it, as an `OutputChunk`. `cancel` takes a `CancelHandle`. Call `cancel()` on a clone of it from another thread, and the run stops with `stopped` set to `"cancelled"`.

## Grants and Limits

A `Grant` gives a program a folder from your machine. `Grant::read_only(host_path, sandbox_path)` grants it read-only, and `Grant::writable` lets the program write in it. A relative host path is read from the folder your process runs in.

Every limit is a field of `RunOptions`. A limit set to `None` has no limit, apart from `max_staged_bytes`, where `None` takes the default. A turn's limits are `Option<Option<_>>`, as [its table](#fields-of-turnoptions) says. In this example, `data/sales.csv` holds a header line and two rows, `east,165` and `west,80`.

```rust
use std::time::Duration;

use wasiverse::{Grant, RunOptions, Wasiverse};

const CODE: &str = r#"
import csv

rows = list(csv.DictReader(open("/data/sales.csv")))
total = sum(int(row["amount"]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print(len(rows), "rows,", total, "in all")
"#;

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // data is read-only and out is writable, with ten seconds and 256 MiB
    let mut opts = RunOptions::default();
    opts.grants = vec![Grant::read_only("data", "/data"), Grant::writable("out", "/out")];
    opts.timeout = Some(Duration::from_secs(10));
    opts.max_memory_bytes = Some(256 << 20);
    opts.max_fuel = Some(5_000_000_000);
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    println!("{:?} {:?}", done.exit_code, done.stopped);
    Ok(())
}
```

```text
2 rows, 245 in all
Some(0) None
```

`cwd` names the folder the program starts in, and it must be a folder that a grant or a mount serves. A run whose `cwd` is not one returns `Error::InvalidGrant`. [Grants and Limits](sandbox.md#limits) shows what a program sees at each limit.

## A Repeatable Run

A program's random bytes and clocks come from your machine by default, so two runs of the same code can differ. Set `determinism`, and they come from a seed instead. `Determinism::deterministic(seed)` takes 32 bytes, as `[u8; 32]`. It gives the program seeded random bytes and virtual clocks, sorts folder listings, gives every file the same times, and makes NaN values the same on every processor.

```rust
use wasiverse::{Determinism, RunOptions, Wasiverse};

const CODE: &str = "import random, time\nprint(random.random(), time.time())";

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // two runs with one seed draw the same numbers and read the same clock
    let seed = [7u8; 32];
    let mut printed = Vec::new();
    for _ in 0..2 {
        let mut opts = RunOptions::default();
        opts.determinism = Determinism::deterministic(seed);
        printed.push(wv.run("python", &["-c", CODE], opts)?.stdout);
    }
    println!("{}", printed[0] == printed[1]);
    Ok(())
}
```

```text
true
```

## Mounts

A mount is a folder that is not on your disk. A `Mount` has a `sandbox_path`, `writable`, and a `source`, a `MountSource`. `Mount::read_only(source, sandbox_path)` makes one, and `Mount::writable` lets the program write in it. `MountSource::Memory` serves files from a map of paths to bytes, and `MountSource::Zip` serves the files of a zip archive. `MountSource::Provider` serves them from your own `HandleFileProvider`, which answers each file operation. Its `serve` takes an `FsRequest` and returns an `FsReply` or an `FsError`. `FsError::fault(errno, reason)` marks an answer your code got wrong, which the result's `files` records with its reason, as [the file record](sandbox.md#the-file-record) says. The types those are made of, such as `FileStat` and `DirPage`, are part of this crate's API and change only as the rest of it does. A request names its mount by a `MountId` and an open file by an `FsHandle`, the number your provider gave it at the open. A provider builds them with their constructors, such as `FileStat::regular` and `DirPage::new`, and a `match` on a request needs a last arm for the rest. To test a provider, build each request with the constructor named for its operation, such as `FsRequest::open` or `FsRequest::stat_path`, and hand it to `serve`. An arm that names the fields of a request, an event, or an error the library makes ends with `..`, since each can gain a field. Paths in the map are relative to the mount. A run or a session refuses a path the mount would lose, or that a program could never open, before any work, and the files count against `max_staged_bytes`, as [Memory Sources](sandbox.md#memory-sources) says. A zip mount's compressed files that are open count against it too, apart from the memory mounts. Rust has no provider that answers by path, as Python's and Node's do, so a Rust caller serves a mount of its own by the handle protocol.

```rust
use std::collections::BTreeMap;

use wasiverse::{Mount, MountSource, RunOptions, Wasiverse};

const CODE: &str = r#"
import os

for name in sorted(os.listdir("/reports")):
    print(name, open(f"/reports/{name}").read().strip())
"#;

fn main() -> Result<(), wasiverse::Error> {
    let files = BTreeMap::from([
        ("q1.txt".to_string(), b"revenue 3632\n".to_vec()),
        ("q2.txt".to_string(), b"revenue 3606\n".to_vec()),
    ]);
    // a read-only folder served from memory
    let reports = Mount::read_only(MountSource::Memory(files), "/reports");
    let wv = Wasiverse::new()?;
    let mut opts = RunOptions::default();
    opts.mounts = vec![reports];
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

```text
q1.txt revenue 3632
q2.txt revenue 3606
```

A writable mount keeps the program's writes for as long as the run or the session. A stop throws away the writes not yet handed over, as [Mounts](sandbox.md#mounts) says.

## Tools

A tool is a function of your application that code in the program can call by name. `Tool::new` describes one, with its name, a description, the JSON Schema of its arguments, and a closure. It returns an error for a name or a schema it cannot take. The closure takes and returns a `wasiverse::tools::Value`. It indexes as a `serde_json::Value` does, with `Null` for a missing key, and converts to and from one. Pass tools in `RunOptions::tools`.

```rust
use serde_json::json;
use wasiverse::tools::Value;
use wasiverse::{RunOptions, Tool, Wasiverse};

const CODE: &str = r#"
from host import tools

overdue = [row for row in tools.list_invoices("EMEA") if row["overdue"]]
print(len(overdue), "overdue,", sum(row["amount"] for row in overdue), "owed")
"#;

fn main() -> Result<(), wasiverse::Error> {
    let invoices = json!([
        {"region": "EMEA", "amount": 1200, "overdue": true},
        {"region": "EMEA", "amount": 800, "overdue": false},
        {"region": "APAC", "amount": 450, "overdue": true},
        {"region": "EMEA", "amount": 300, "overdue": true},
    ]);
    let schema = json!({
        "type": "object",
        "properties": {
            "region": {"type": "string", "description": "The region's name."},
        },
        "required": ["region"],
    });
    // the program sees the name, the description, and the schema
    let about = "List the invoices of a region.";
    let list_invoices = Tool::new("list_invoices", about, schema, move |args: Value| {
        let region = args["region"].as_str().unwrap_or_default();
        let rows = invoices.as_array().into_iter().flatten();
        let found: Vec<_> = rows.filter(|row| row["region"] == region).collect();
        Ok(Value::from(json!(found)))
    })?;
    let wv = Wasiverse::new()?;
    let mut opts = RunOptions::default();
    opts.tools = vec![list_invoices];
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

```text
2 overdue, 1500 owed
```

wasiverse checks every call's arguments against the schema before the closure runs. The closure fails a call with `Err(Error::ToolError { message })` and denies it with `Err(Error::ToolDenied { message })`. The program reads the message. Any other error reaches the program as "internal error". `Tool::builder(name, about, schema, f).timeout(d).build()?` makes a tool whose calls are answered `timeout` once they run past `d`.

Positional arguments bind in the order the schema lists its properties, the required ones first.

A `Gate`, in `RunOptions::gate`, sees each call first. `Gate::new` makes one from a closure that takes the `ToolCall`, with the tool and its `arguments`. It returns `Ok(true)` to allow the call, `Ok(false)` to deny it, or `Err(Error::ToolDenied { message })` to deny it with a reason. The program catches a denial as `ToolDenied`.

```rust
use serde_json::json;
use wasiverse::tools::Value;
use wasiverse::{Error, Gate, RunOptions, Tool, ToolCall, Wasiverse};

const CODE: &str = r#"
from host import ToolDenied, tools

for amount in [300, 1200]:
    try:
        print(tools.send_reminder("ap@acme.example", amount))
    except ToolDenied as error:
        print("held", amount, "-", error)
"#;

const HELD: &str = "reminders over 1,000 need a person to approve them";

fn main() -> Result<(), wasiverse::Error> {
    let schema = json!({
        "type": "object",
        "properties": {"email": {"type": "string"}, "amount": {"type": "integer"}},
        "required": ["email", "amount"],
    });
    let about = "Send a payment reminder.";
    let send = Tool::new("send_reminder", about, schema, |_args: Value| {
        Ok(Value::from(json!("sent")))
    })?;
    // a person approves any reminder over 1,000
    let gate = Gate::new(|call: &ToolCall| {
        if call.arguments["amount"].as_i64().unwrap_or(0) > 1000 {
            let message = HELD.to_string();
            return Err(Error::ToolDenied { message });
        }
        Ok(true)
    });
    let wv = Wasiverse::new()?;
    let mut opts = RunOptions::default();
    opts.tools = vec![send];
    opts.gate = Some(gate);
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

```text
sent
held 1200 - reminders over 1,000 need a person to approve them
```

The result's `tools` records every call and what became of it. `max_tool_requests` and `max_tool_request_bytes` limit a run's calls and the bytes of its requests. [Offer Tools](tools.md#the-call-record) covers the record.

## Sessions and Snapshots

`open_session` opens a session, one interpreter kept alive across turns. `session.run(code, TurnOptions)` runs a turn. `session.snapshot()` saves the session's memory, and a `SessionOptions` whose `snapshot` is set starts a new session from it. `snapshot.save(path)` writes a snapshot to a file, and `Snapshot::load(path)` reads it back. A session closes when you call `close()` or drop it.

```rust
use std::path::Path;
use std::time::Duration;

use wasiverse::{SessionOptions, Snapshot, TurnOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // load once, keep the snapshot in a file, then start each session from it
    let base = wv.open_session("python", SessionOptions::default())?;
    let setup = "import pandas as pd\nsales = pd.Series({'east': 165, 'west': 80})";
    base.run(setup, TurnOptions::default())?;
    base.snapshot()?.save(Path::new("sales.snapshot"))?;
    base.close();

    let snapshot = Snapshot::load(Path::new("sales.snapshot"))?;
    let mut fork = SessionOptions::default();
    fork.snapshot = Some(snapshot);
    let session = wv.open_session("python", fork)?;
    // this turn's own time limit
    let turn = TurnOptions::default().timeout(Duration::from_secs(5));
    let done = session.run("sales.sum()", turn)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

```text
np.int64(245)
```

A Python turn prints the value of its last expression, as the Python prompt does.

`wv.make_snapshot(program, from, SessionOptions)` runs code in a new session and returns its snapshot in one call. `from` is the code as a `&str`, or a `SnapshotFrom` that names Python packages to import.

A session ends when you close it, after `idle_timeout` with no turn, or after `lifetime`. [Why a session ends](results.md#why-a-session-ends) lists every reason, and [Handle an Ended Session](sessions.md#handle-an-ended-session) shows how to plan for one. In Rust, a turn on an ended session returns `Error::SessionEnded`, and `session.ended_reason()` gives the reason. A session whose working directory cannot be entered opens, and its first turn returns `Error::SessionEnded`.

A session can be shared between threads, and its methods take `&self`. A turn or a snapshot asked while a turn is running returns `Error::SessionBusy`. `session.close()` from another thread stops a running turn, skips the program's shutdown, and waits for the step to return. `session.request_close()` asks for the same close and returns at once. A turn you step by hand that waits on a file event you hold ends at your next step instead, and `close()` returns at once. `session.abandon()` gives up the event the last step handed your thread, when your code will never answer it. Only the thread that holds the event may call it. The turn ends there, on that thread, and the session ends with it. Call it instead of `close()` when your code leaves a turn it steps by hand while it holds an event it will not answer, by an error of its own, an interrupt, or a timeout. `close()` would leave that turn to your code, to answer at its next step. What happens to the open files is in [When a Session Ends](results.md#when-a-session-ends). With no turn between steps, `abandon()` is a close. The program's shutdown calls none of your tools, gates, or host functions. It still calls your mounts' providers, on the thread that closes or drops the session. What the shutdown prints is dropped.

`TurnOptions` gives one turn its own limits, as [its table](#fields-of-turnoptions) lists. [One session per conversation](sessions.md#one-session-per-conversation) shows the pattern an agent uses.

## Many Calls at Once

A `Wasiverse` can be shared between threads, and each thread may run a program at the same time. Put a limit of your own in front of the runs, such as a fixed number of threads that take the requests in turn. A run makes its memory when it starts, so the limit also bounds the memory the runs hold together. With `pooling`, keep the limit at 16 or fewer, since a seventeenth run at once fails with `POOL_EXHAUSTED`.

```rust
use std::sync::Mutex;
use std::thread;

use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // twenty requests, and at most four programs run at once
    let requests = Mutex::new(0..20);
    let answers = Mutex::new(vec![String::new(); 20]);
    let worker = || -> Result<(), wasiverse::Error> {
        loop {
            let next = requests.lock().unwrap().next();
            let Some(n) = next else { return Ok(()) };
            let code = format!("print({n} * {n})");
            let mut opts = RunOptions::default();
            opts.max_memory_bytes = Some(256 << 20);
            let done = wv.run("python", &["-c", &code], opts)?;
            answers.lock().unwrap()[n] = String::from_utf8_lossy(&done.stdout).trim().to_string();
        }
    };
    thread::scope(|s| {
        let workers: Vec<_> = (0..4).map(|_| s.spawn(worker)).collect();
        workers.into_iter().try_for_each(|w| w.join().unwrap())
    })?;
    let answers = answers.into_inner().unwrap();
    println!("{} answers, the last {}", answers.len(), answers[19]);
    Ok(())
}
```

```text
20 answers, the last 361
```

## Results

A Python program can return values as well as print them. With `results: Results::Values`, the value of the program's last expression is in the result's `value`, and each other display the program sends is in `displays`. A `Display` holds its content by MIME type, and `get` reads one. Text such as `text/plain` is `DisplayData::Text`.

```rust
use wasiverse::results::{DisplayData, Results};
use wasiverse::{RunOptions, Wasiverse};

const CODE: &str = r#"
import pandas as pd

sales = pd.Series({"east": 165, "west": 80})
sales.sum()
"#;

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // keep the value of the last expression
    let mut opts = RunOptions::default();
    opts.results = Results::Values;
    let done = wv.run("python", &["-c", CODE], opts)?;
    if let Some(value) = &done.value
        && let Some(DisplayData::Text(text)) = value.get("text/plain")
    {
        println!("{text}");
    }
    Ok(())
}
```

```text
np.int64(245)
```

`Results::Figures` also returns each Matplotlib figure the program shows, as a display whose `image/png` is `DisplayData::Bytes`.

```rust
use wasiverse::results::{DisplayData, Results};
use wasiverse::{RunOptions, Wasiverse};

const CODE: &str = r#"
import matplotlib.pyplot as plt

plt.bar(["east", "west"], [165, 80])
plt.title("Sales by region")
plt.show()
"#;

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    let mut opts = RunOptions::default();
    opts.results = Results::Figures;
    let done = wv.run("python", &["-c", CODE], opts)?;
    for display in &done.displays {
        if let Some(DisplayData::Bytes(png)) = display.get("image/png") {
            std::fs::write("sales.png", png)?;
            println!("saved sales.png, {} figure in all", done.displays.len());
        }
    }
    Ok(())
}
```

```text
saved sales.png, 1 figure in all
```

The displays share the room `max_output_bytes` gives, and `displays_truncated` is `true` when one was cut to fit. With `max_output_bytes: None` they have no limit, and each is kept whole, as large as the program's memory can hold.

Results are for the `python` program, and `run_wasm` refuses them. A session takes `results` in its `SessionOptions`.

## A Store of Your Own

`Wasiverse::with_options` takes a `WasiverseOptions` with a store folder, a catalog, and a compile cache of your choosing. Its `trust_copied_cache` loads a cache copied from another folder or host, which is otherwise compiled again. Copy only a cache you made, as [Run in Production](production.md#the-store-and-the-cache) explains.

```rust
use wasiverse::{RunOptions, Wasiverse, WasiverseOptions};

fn main() -> Result<(), wasiverse::Error> {
    // keep this application's programs in its own folder
    let mut options = WasiverseOptions::default();
    options.store = Some("programs".into());
    let wv = Wasiverse::with_options(options)?;
    let done = wv.run("jq", &["-n", "[1,2]|add"], RunOptions::default())?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

```text
3
```

[Run in Production](production.md) covers where to put the store and the cache when you deploy.

## Errors

| Error | Code | When |
|---|---|---|
| `Error::UnknownProgram` | `UNKNOWN_PROGRAM` | No program in the catalog has the name |
| `Error::NotDownloaded` | `NOT_DOWNLOADED` | The program is in the catalog and not in the store |
| `Error::DownloadFailed` | `DOWNLOAD_FAILED` | A download could not reach a program's file, or could not write it to the store. It holds the program's name and the reason, which names the file |
| `Error::NotSupported` | `NOT_SUPPORTED` | The program has no sessions, snapshots, tools, or package listing |
| `Error::SessionEnded` | `SESSION_ENDED` | A turn on a session that is closed, idle too long, past its lifetime, or ended by its program, or whose earlier turn was stopped at a limit |
| `Error::SessionBusy` | `SESSION_BUSY` | A turn or a snapshot asked of a session while a turn is running or a snapshot is being made. Once a close is under way, the session returns `Error::SessionEnded` instead |
| `Error::SnapshotMismatch` | `SNAPSHOT_MISMATCH` | A snapshot given to another program, or to a program whose files changed |
| `Error::SnapshotFailed` | `SNAPSHOT_FAILED` | A snapshot could not be made, because a file was left open, the code failed, or no turn of the session has returned yet |
| `Error::Invalid` | `INVALID` | An option out of range, or one the program cannot take |
| `Error::InvalidState` | `INVALID_STATE` | A call at the wrong moment, such as a step before the last event was answered, or a step of a run that has ended |
| `Error::InvalidGrant` | `INVALID_GRANT` | A grant the engine judged unsafe, or a working directory no grant or mount serves |
| `Error::Prepare` | `NOT_DOWNLOADED`, `INVALID_GRANT`, or `RUNTIME` | A program in the store could not be prepared to run. A missing or changed file is `NOT_DOWNLOADED`, and a path reserved for Python's library is `INVALID_GRANT` |
| `Error::Store` | `NOT_DOWNLOADED` or `RUNTIME` | The store could not check a program's files, or a catalog could not be read. A file missing or changed is `NOT_DOWNLOADED`. It holds a `StoreError`, whose `source` is the reason behind it |
| `Error::Engine` | `DISALLOWED_IMPORT`, `POOL_EXHAUSTED`, `PROTOCOL`, or `RUNTIME` | The engine could not start a WebAssembly file, set a limit, or read a file. It is also `RUNTIME` when a handler for a fault signal such as `SIGSEGV` was set after the first wasiverse call, or a second WebAssembly engine was made in the process after it. Every later run then fails with an error that names the signal. Set the handler or make the engine first |
| `Error::Io` | `RUNTIME` | A file of your own code could not be read or written, through `?` on a `std::io::Error` |

`Error::ToolError` and `Error::ToolDenied` are what a tool or a gate returns, with the codes `TOOL_ERROR` and `TOOL_DENIED`. The program receives them, and the call does not fail.

`e.code()` gives each error its code. Node's code is the same with `ERR_WASIVERSE_` before it, and Python names each error by an exception class instead, as [errors in every library](results.md#errors-in-every-library) lists. A file that is missing from the store or does not match its pin is `NOT_DOWNLOADED`, whether `Error::NotDownloaded`, `Error::Prepare`, or `Error::Store` carries it.

```rust
use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // jq is in the catalog, and this store does not hold it yet
    match wv.run("jq", &["-n", "1"], RunOptions::default()) {
        Ok(done) => print!("{}", String::from_utf8_lossy(&done.stdout)),
        Err(e) => println!("{}", e.code()),
    }
    Ok(())
}
```

```text
NOT_DOWNLOADED
```

`Error` is marked `#[non_exhaustive]`, and a `match` on it needs a last arm for the rest. Its message is a sentence. A `main` that returns it prints the message and the variant's name.

A program that fails still returns a `Completed`, as [the result](results.md#the-result) describes.

## Stepping a Run by Hand

`Wasiverse::start` begins a run and returns a `Run`. `Run::step` runs the program until it finishes or needs an answer from you, such as a tool call or a file operation on a mount, and `Run::answer` gives the answer. The library's own `run` is built on these, and so are the Python and Node libraries. Most callers never need them. [Stepping a Run](#stepping-a-run) lists each name.

## Reference

### Methods of `Wasiverse`

| Method | What it does |
|---|---|
| `Wasiverse::new()` | The default store, the built-in catalog, and the default compile cache |
| `Wasiverse::with_options(WasiverseOptions)` | A store folder, a catalog, or a cache of your own |
| `Wasiverse::default_store_folder()` | The store's folder when none is named, `$WASIVERSE_STORE` or your platform's folder |
| `Wasiverse::default_cache_folder()` | The compile cache's folder when none is named, or `None` where the platform has none |
| `Wasiverse::on_cache_warning(f)` | Calls `f` with each warning about the compile cache, such as a folder others can open, which is then not used |
| `store_folder()` | The store's folder |
| `download(&[..])` | Downloads programs and checks each file |
| `download_from(&[..], folder)` | Installs programs from a folder of the release's files, with no socket |
| `download_with(&[..], DownloadFrom, progress)` | Downloads from the release, a mirror, or a folder, and reports the bytes fetched |
| `run(program, &args, RunOptions)` | Runs a program and returns a `Completed` |
| `start(program, &args, RunOptions)` | Begins a run and returns a `Run` to step by hand |
| `run_wasm(&wasm, &args, RunOptions)` | Runs a WebAssembly file of your own. `args` starts with its name. The file is trusted to compile, as [The Sandbox](sandbox.md#limits) explains |
| `start_wasm(&wasm, &args, RunOptions)` | Begins a run of a WebAssembly file of your own and returns a `Run` |
| `open_session(program, SessionOptions)` | Opens a session |
| `make_snapshot(program, from, SessionOptions)` | Runs code in a new session and returns its `Snapshot` |
| `check_snapshot(&snapshot)` | Checks that a snapshot can start a session here |
| `packages(program)` | Lists a program's packages. Only `python` has a listing |
| `catalog()` | Lists every program |
| `manual(name)` | Returns a program's manual, or `None` for an unknown name |
| `stats()` | Returns the process's counters |

`run_wasm` and `start_wasm` compile the file before the program starts. The file is trusted to compile, as [Limits](sandbox.md#limits) explains. The two `max_wasm_` fields of `RunOptions` refuse a file before it is compiled, with `Error::Invalid`.

A file of your own is compiled once and kept in the process's memory, and nothing of it is written to the cache folder. Callers who want the same file at once wait for one compile. Each run hashes the file to find its compiled form, so a large file costs a little at every run. The process keeps the files used last, up to 128 MiB of them, and on Linux no more than half as many as it may have files open.

### Fields of `RunOptions`

| Field | What it does | Default |
|---|---|---|
| `stdin` | Bytes the program reads on standard input | empty |
| `env` | The program's environment | empty |
| `grants` | Folders of your machine, as `Grant` | none |
| `mounts` | Folders served from memory, a zip, or your code, as `Mount` | none |
| `root` | A writable folder the program sees as `/`, as [Grants and Limits](sandbox.md#a-folder-as) explains | none |
| `cwd` | The folder the program starts in. A grant or a mount must serve it | `/` |
| `timeout` | Time limit | 60 seconds |
| `max_fuel` | Compute limit, in instructions | none |
| `max_memory_bytes` | Memory limit | 1 GiB |
| `max_output_bytes` | Bytes kept of each output stream | 16 MiB |
| `output_keep` | Keep the head or the tail of long output | the head |
| `max_file_calls` | File-call limit | 10,000 |
| `max_open_files` | Limit on files open at once | 1,024 |
| `tools` | Tools the program may call | none |
| `gate` | Allows or denies each tool call | none |
| `max_tool_requests` | Limit on tool requests | 1,000 |
| `max_tool_request_bytes` | Limit on the bytes of all tool requests in a run | 16 MiB |
| `results` | `Results::Values` or `Results::Figures`, for the `python` program | `Results::Off` |
| `on_host_call` | An `OnHostCall`, your function that answers each host call. It takes the request the program sends through its import as bytes and returns the answer as bytes, as [the tool protocol](tool-protocol.md#one-import-two-layers) describes. Not with `tools` | none |
| `allow_host_call` | Lets a WebAssembly file of your own that imports the host call start with no `on_host_call` and no `tools`. Its calls are then told there is no host. Without it, such a file is refused before it starts. A catalog program's entry decides this for it | `false` |
| `max_host_call_bytes` | Size limit of one request to `on_host_call` | 1 MiB |
| `max_staged_bytes` | Limit on the bytes the memory mounts hold together, their starting files and the program's writes, and apart from those on a zip mount's compressed files while they are open | the smaller of `max_memory_bytes` and 64 MiB |
| `on_output` | Receives each piece of output as an `OutputChunk` | none |
| `cancel` | A `CancelHandle` that stops the run. One cancelled before the run starts stops it before any of its code runs, with `stopped` set to `Cancelled` | none |
| `snapshot` | A `Snapshot` to start from, and [a run can start from one of `python` alone](run-or-session.md) | none |
| `import_path` | Folders the Python program imports from | none |
| `local_imports` | Let a Python script import the files beside it | `false` |
| `determinism` | A `Determinism` that seeds random bytes, fixes the clocks, and steadies file listings | changes nothing |
| `entrypoint` | Where a WebAssembly file of your own starts, for `run_wasm` | its command |
| `max_wasm_bytes` | The largest WebAssembly file of your own `run_wasm` compiles, and the largest program of a catalog of your own a run compiles | 128 MiB |
| `max_wasm_function_cost` | The highest estimated compile cost of one function of such a file, as [Limits](sandbox.md#limits) says | 1,000 |

`opts.staged_bytes_limit()` gives the limit on staged bytes with its default worked out. `Determinism::deterministic(seed)` fixes everything at once, with the random source keyed by `seed` and virtual clocks that start on 2026-01-01. Its default changes nothing.

### Fields of `SessionOptions`

| Field | What it does | Default |
|---|---|---|
| `env`, `grants`, `mounts`, `root`, `cwd`, `import_path`, `local_imports`, `determinism` | As in `RunOptions`, for the whole session | as in `RunOptions` |
| `results` | `Results::Values` or `Results::Figures`, for each turn of the `python` program | `Results::Off` |
| `max_memory_bytes` | Memory limit | 1 GiB |
| `timeout` | Each turn's time limit | 60 seconds |
| `snapshot_timeout` | The time limit on `make_snapshot` | 600 seconds |
| `max_fuel` | Each turn's compute limit, in instructions | none |
| `max_output_bytes` | Bytes kept of each output stream of a turn | 16 MiB |
| `max_file_calls` | File-call limit of a turn | 10,000 |
| `max_open_files` | Limit on files open at once | 1,024 |
| `on_host_call`, `max_host_call_bytes` | As in `RunOptions` | none, 1 MiB |
| `max_staged_bytes` | Limit on the bytes the memory mounts hold together, as in `RunOptions` | the smaller of `max_memory_bytes` and 64 MiB |
| `tools`, `gate` | Tools the program may call in every turn, and the gate that sees each call | none |
| `max_tool_requests` | Limit on a turn's tool requests | 1,000 |
| `max_tool_request_bytes` | Limit on the bytes of a turn's tool requests | 16 MiB |
| `idle_timeout` | How long the session may go with no turn before it ends. `None` for no limit | 15 minutes |
| `lifetime` | How long the session may live from its opening. `None` for no limit | none |
| `shutdown_timeout` | How long the program's own shutdown may take at a close | 5 seconds |
| `snapshot` | A `Snapshot` to start from. The session is a fork of the session that made it | none |

`staged_bytes_limit()` gives the bytes the mounts may hold, with the default worked out.

### Fields of `TurnOptions`

| Field | What it does | Default |
|---|---|---|
| `stdin` | Bytes the turn reads on standard input | empty |
| `timeout` | This turn's time limit | the session's |
| `max_fuel` | This turn's compute limit | the session's |
| `max_output_bytes` | Bytes kept of each output stream of this turn | the session's |
| `output_keep` | Keep the head or the tail of long output | the head |
| `on_output` | Receives the turn's output as it is written | none |
| `cancel` | A `CancelHandle` that stops the turn. A cancelled turn ends the session, as any stopped turn does, whether the handle was cancelled before the turn or during it. One cancelled before stops the turn before any of its code runs. The next turn returns `Error::SessionEnded` with the reason `cancelled` | none |

Each limit is an `Option<Option<_>>`. `None` takes the session's, and `Some(None)` lifts it for this turn. `.timeout(d)` and `.no_timeout()` set the pair for time, `.max_fuel(n)` and `.no_max_fuel()` for fuel, and `.max_output_bytes(n)` and `.no_max_output_bytes()` for output. A turn may set its own fuel limit whether or not the session has one.

### Stepping a Run

| Name | What it is |
|---|---|
| `Wasiverse::start`, `Wasiverse::start_wasm` | Begin a run as `run` and `run_wasm` do, and return it as a `Run` |
| `Run` | A run in progress. It owns all it needs, so it may move between threads |
| `Run::step` | Runs the program until it asks for something your code answers, or until it ends. It returns a `Next` |
| `Run::answer` | Answers the event the last step returned |
| `Run::finish` | Runs to the end, answering each event from the callbacks in the options |
| `Run::cancel_handle` | A `CancelHandle` that stops this run from another thread |
| `Run::running_calls` | The run's `tools::RunningCalls` |
| `Run::wait_limit` | How long you may wait on the gate or the tool the last step handed out before you answer `Answer::Timeout`. `None` when nothing bounds it |
| `Next::Event`, `Next::Done` | What a step came to, an `Event` for your code or the run's `Completed` |
| `Event::HostCall` | The program sent a raw request. Answer with `Answer::HostCall`, or with `Answer::Timeout` once you stop waiting at the end of the run's time |
| `Event::Gate` | A tool call that passed its checks waits for the gate. Answer with `Answer::Gate` |
| `Event::Tool` | A tool call the gate allowed, or that has no gate, waits for its tool. Answer with `Answer::Tool`, or with `Answer::Timeout` or `Answer::Cancelled` once you stop waiting for it |
| `Event::File` | A file operation, an `FsRequest`, under a mount your code serves, named by its `sandbox_path`. Answer with `Answer::File` |
| `Event::Output` | Output as it was written, when the options set `on_output`. It needs no answer |
| `Answer::HostCall` | The bytes the program reads back, or `None` to tell it the host failed |
| `Answer::File` | The result of a file operation, an `FsReply` or an `FsError` |
| `Answer::Gate` | The gate's verdict. `Ok(true)` allows the call, `Ok(false)` refuses it, and `Error::ToolDenied` or `Error::ToolError` refuses it with that message |
| `Answer::Tool` | The tool's result. `Error::ToolError` fails the call with its message, `Error::ToolDenied` refuses it, and any other error answers "(internal error)" |
| `Answer::Timeout` | The call ran out of time. A tool call is answered `timeout`. A file operation and a raw request have no limit but the run's, so the run or the turn stops there, `timeout` |
| `Answer::Cancelled` | The call was cancelled. The program is answered `cancelled` |
| `Answer::Ended` | The call ended with an outcome of your own. It holds `kind`, one of the protocol's kinds of failure, the `message` the program reads, the `fault` the record keeps, and `abandoned`, whether the tool was left running |
| `Session::start`, `Session::step`, `Session::answer` | The same for a session's turn. `start` begins the turn, and `step` and `answer` go on as a run's do |

### Types

| Type | What it holds |
|---|---|
| `WasiverseOptions` | The options of `Wasiverse::with_options`. `store` names the store's folder, `catalog` a catalog of your own, and `cache` where compiled programs are kept. `pooling` keeps 16 slots ready, each for a run or an open session of at most 1 GiB. `protected` lists folders of yours that no writable grant may reach. `trust_copied_cache` loads a cache copied from another folder or host |
| `Cache` | Where compiled programs are kept. `Cache::Default` is `$WASIVERSE_CACHE` or your platform's folder, `Cache::Folder(path)` is a folder of yours, and `Cache::Off` compiles each program at its first use in the process |
| `Catalog` | A catalog of your own for `WasiverseOptions`, read with `Catalog::from_toml_str` or `Catalog::from_file`. `Catalog::built_in()` is the crate's own, and `release_tag()` names the release of each program that names none of its own |
| `DownloadFrom` | Where `download_with` reads a release's files, `Release`, `Mirror(url)`, or `Folder(path)` |
| `DownloadedFile` | A file a download fetched, or found in place, and checked against its pin. It holds `program`, `role`, `path`, `sha256`, and `size_bytes` |
| `Completed` | `exit_code`, `stdout`, `stderr`, `stopped`, `fuel_used`, `truncated`, `snapshot_memory_sha256`, `files`, `tools`, `value`, `displays`, `displays_truncated`, and `peak_memory_bytes` |
| `Grant` | `host_path`, `sandbox_path`, and `writable` |
| `Mount` | `sandbox_path`, `writable`, and `source`, a `MountSource` |
| `MountSource` | `Memory(map)`, files by their path in the mount, `Zip(path)`, the files of a zip archive, read-only, or `Provider(provider)`, your own `HandleFileProvider` |
| `Root` | `Root::Private`, a new private folder removed when the run or the session ends, or `Root::Folder(path)`, a folder of yours, writable |
| `HandleFileProvider` | Your code that serves a mount, by open handle, through `serve` |
| `FsRequest`, `FsReply`, `FsError`, `Errno`, `AccessMode`, `OpenFlags`, `FdFlags`, `OpenedHandle`, `WriteTarget`, `TimeSpec`, `FileStat`, `FileType`, `DirEntry`, `DirPage`, `MountId`, `FsHandle` | What a `HandleFileProvider` reads and answers, as [Provider Requests](provider-requests.md) lists. `FsRequest` is one file operation, and `FsReply` its answer. Each kind of request has a constructor named for its operation, to build one in a test: `FsRequest::open`, `read_at`, `write`, `set_size`, `set_flags`, `stat_handle`, `sync`, `close`, `readdir_page`, `stat_path`, `mkdir`, `remove`, `rmdir`, `rename`, `set_times`, `readlink`, `symlink`, and `link`. Each takes the `MountId` first. A `MountId` names a mount, and an `FsHandle` an open file, by the number your provider gave it at the open. `method_name()` names a request, and `mount_id()` gives its mount's `MountId`. `FsError::errno(e)` answers with an `Errno`, such as `Errno::NoEnt`, as a file system would. `FsError::fault(e, reason)` marks an answer your code got wrong, and `is_fault()` tells the two apart. `Errno::from_io_error`, `from_u16`, `as_u16`, and `as_i32` turn an errno to and from other forms. `AccessMode`'s `allows_read()` and `allows_write()` say what an open may do, and `FdFlags` holds `append`, `dsync`, `nonblock`, `rsync`, and `sync`. `FileStat` holds `dev`, `ino`, `file_type`, `nlink`, `size`, and the times `atim_ns`, `mtim_ns`, and `ctim_ns`, and `normalized()` gives it with fixed times. `FileType::as_u8` is WASI's number for a kind. A `DirPage` holds `entries` and the `next_cursor`. The others are the parts of a request and of its reply |
| `FileRecord`, `FileFault`, `RefusedWrite` | `files`, [the file record](sandbox.md#the-file-record) of a run or a turn. A `FileFault` holds the `method`, the `path`, and the `error`. A `RefusedWrite` holds the `mount`, the `method`, the `paths`, the `errno`, `at`, a `RefusedAt`, and `cause`, a `RefusedCause` |
| `StopReason`, `SessionEnd`, `ShutdownOutcome`, `RefusedAt`, `RefusedCause` | Why a program was stopped, why a session ended, how its shutdown went, and where and why a write was refused, as [the table below](#the-words-of-an-ending) lists. Each case's `as_str()` is the word Python and Node give, and so is its `Display`. A stored word parses back with `str::parse` to the case that gave it. Any other text is refused with `UnknownWord`. So is a trap's text or a working directory's line, unless that text is itself a fixed word, which parses as that word's case. So an `Ok` is always a fixed case. A trap carries its text as `StopReason::Trap { message, .. }`, and a working directory not entered carries the program's line as `SessionEnd::CwdNotEntered { line, .. }`. Only the library makes these two, so a `match` reads them with `..` and cannot build them. Each is `#[non_exhaustive]`, so a `match` on one has a `_` arm |
| `Session` | `run`, `start`, `step`, `answer`, `abandon`, `snapshot`, `close`, `request_close`, `program`, `ended_reason`, `running_calls`, `wait_limit`, `private_root`, and `shutdown_outcome` |
| `Snapshot` | `save`, `Snapshot::load`, `Snapshot::load_with_max_bytes`, `memory`, and `origin`, a `SnapshotOrigin` |
| `SnapshotOrigin` | Where a snapshot came from. It holds the `program`, the `wasm_sha256` and `library_sha256` of the files that made it, the `code` it ran with its `code_sha256` and its `code_fuel_used`, its `memory_bytes` and `memory_sha256`, `made_from`, `parent_memory_sha256`, the `home`, `sandbox_paths`, and `env_names` it was made with, `made_at`, and the `wasiverse_version` that made it, as [Python's](python.md#types) row says field by field. A start from it is refused unless the program and its files are the same |
| `SnapshotFrom` | What `make_snapshot` makes a snapshot from. `Code(code)` is code, `Packages(names)` is Python's packages by distribution name, and `AllPackages` is every package Python lists. A `&str` is code |
| `Program` | `name`, `aliases`, `version`, `license`, `description`, `downloaded`, and whether it has `sessions`, `snapshots`, `tools`, and `packages` |
| `Package` | `name`, `version`, and `imports`. Its `Display` is the package as one line |
| `Stats` | The process's counters, `compiled`, `loaded_from_cache`, `written_to_cache`, `snapshots_made`, `snapshot_starts`, `sessions_open`, `tool_threads_running`, and `tool_calls_left_running`, as [Python's](python.md#counters) table says |
| `Tool`, `Gate`, `ToolCall`, `ToolRecord`, `ToolOutcome` | A tool, the gate, what the gate sees, and the record of a run's calls. A `ToolCall` holds the `seq`, the `tool`, the `arguments`, and the `request_bytes`. A `ToolRecord` holds `requests`, `outcomes`, `unlisted`, and `abandoned`. A `ToolOutcome` holds `seq`, `op`, `tool`, `outcome`, `message`, `request_bytes`, `response_bytes`, `fault`, and `abandoned`, as [Offer Tools](tools.md#the-call-record) shows |
| `tools::ToolBuilder` | What `Tool::builder` returns. `timeout`, `output_schema`, `validates_input`, `read_only`, `destructive`, `idempotent`, and `open_world` set it, and `build` makes the `Tool` |
| `tools::RunningCalls` | The tool calls a run, or a session across its turns, answered without waiting for and that have not ended. `count()` says how many. A caller that answers a call `Answer::Timeout` or `Answer::Cancelled` calls `ended()` when it does end. While four are running, the next call is refused before its gate or its tool is asked |
| `tools::PROTOCOL_VERSION` | The version of the tool protocol the crate speaks, 1 |
| `tools::Value` | A value a tool takes or returns. `Value::parse` and `to_json` read and write it as JSON. `as_bool`, `as_f64`, `as_bytes`, and `big_int` read a value of that kind, or give `None` |
| `results::Results` | What a run or a session keeps of Python's results, `Off`, `Values`, or `Figures` |
| `results::Display`, `results::DisplayData` | A value or a figure a Python program returned, by MIME type. A `Display` holds `data`, `truncated`, and `stdout_at` and `stderr_at`, the bytes of each stream written before it |
| `Determinism` | `seed`, `realtime_start_ns`, `monotonic_start_ns`, `tick_per_call_ns`, `advance_on_poll_sleep`, `sort_readdir`, `normalize_filestat`, and `canonicalize_nans` |
| `Entrypoint` | Where a WebAssembly file of your own starts. `Command` starts at its `_start` export, `Reactor` at its `_initialize` and then its `run` export, and `Export(name)` at an export that takes no arguments. A catalog program refuses any but `Command` |
| `CancelHandle` | Stops a run or a turn from another thread. One handle may be given to many runs, and `cancel()` stops each that is running and each that starts after. `is_cancelled()` says whether it was cancelled |
| `OnOutput`, `OnHostCall` | The functions `on_output` and `on_host_call` hold, made with `OnOutput::new(f)` and `OnHostCall::new(f)` |
| `OutputChunk` | `stream`, `data`, and `truncated`, one piece of output that `on_output` receives |
| `OutputStream`, `OutputKeep` | `OutputStream::Stdout` or `Stderr`, the stream an `OutputChunk` or `truncated` names. `OutputKeep::Head` or `Tail`, the bytes of a long stream that are kept |
| `StoreError` | What went wrong in the store. Its `source` is the reason behind it |
| `KnownNames` | What the names in `Error::UnknownProgram` are. `Programs` is the catalog's programs, and `NamesAndAliases` every name and alias the catalog answers to |
| `UnknownWord` | The error a stored ending word gives when it parses as none of its enum's words. It holds `set`, the enum's name, such as `RefusedAt`, and `word`, the text |
| `PrepareStep` | Where `Error::Prepare` failed. `Verify` is a file that does not match its pin, `NoFile` a catalog that names no file to run, `Load(path)` a file that could not be loaded or compiled, `Module` a module that could not be prepared, `Library` the program's library that could not be mounted, and `Reserved` a path the library is mounted at |
| `EngineError`, `EngineErrorKind` | What `Error::Engine` holds. `kind()` gives its `EngineErrorKind`, which is `DisallowedImport`, `PoolExhausted`, `Protocol`, `Io`, `Config`, or `Other` |
| `Feature`, `SnapshotUse` | What `Error::NotSupported` says the program lacks, `Sessions`, `Snapshots`, or `Packages`, with the programs that have it. `SnapshotUse` says what a snapshot was wanted for, `StartSession`, `StartRun`, or `Snapshot` |
| `SnapshotOutput` | What the code that was to make a snapshot wrote before `Error::SnapshotFailed`. It holds `stdout`, `stderr`, `exit_code`, and `stopped` |

### The Words of an Ending

Each case's word is what Python and Node give as a string. [Every value of `stopped`](results.md#every-value-of-stopped), [why a session ends](results.md#why-a-session-ends), [how the shutdown went](results.md#when-a-session-ends), and [the file record](sandbox.md#the-file-record) say what each means.

| Enum | Its cases, and their words |
|---|---|
| `StopReason` | `Timeout` (`timeout`), `OutOfFuel` (`out of fuel`), `OutOfFileCalls` (`out of file calls`), `Cancelled` (`cancelled`), `MemoryLimitExceeded` (`memory limit exceeded`), `UncaughtException` (`uncaught exception`), and `Trap { message, .. }`, whose word is the trap's own text |
| `SessionEnd` | `Closed`, `Idle`, `Lifetime`, `Quit`, `Exit`, `Error`, `Forked`, and `SnapshotError` (`closed`, `idle`, `lifetime`, `quit`, `exit`, `error`, `forked`, and `snapshot error`), `Stopped(StopReason)`, whose word is the stop's, and `CwdNotEntered { line, .. }`, whose word is the program's line |
| `ShutdownOutcome` | `Finished`, `Stopped`, and `Skipped` (`finished`, `stopped`, and `skipped`) |
| `RefusedAt` | `Call`, `Close`, `Sync`, and `End` (`call`, `close`, `sync`, and `end`) |
| `RefusedCause` | `ReadOnly` (`read-only`), `Denied` (`denied`), `Fault` (`fault`), `Limit` (`limit`), and `Stopped` (`stopped`) |

[docs.rs](https://docs.rs/wasiverse) holds the crate's full list of items, with the documentation of each.
