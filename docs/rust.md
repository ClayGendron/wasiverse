| `max_wasm_bytes` | The largest WebAssembly file of your own `run_wasm` compiles | 128 MiB |
| `max_wasm_branches` | The most branches one function of that file may hold | 25,000 |
| `max_wasm_branch_locals` | The most one function's branches times its locals may come to | 1,500,000 |
| `max_wasm_branch_values` | The most one function's branches times the values its blocks carry may come to | 30,000,000 |
# Rust

The `wasiverse` crate runs the catalog's programs from Rust. The catalog is the list of programs built into the crate. This page goes from adding it to tools, sessions, and results, then lists the names the crate offers. The general pages explain the ideas. This one shows the Rust for them.

## Install

```sh
cargo add wasiverse
```

The crate builds with Rust 1.97 or later, on any platform that Rust and Wasmtime support. Its default features also build the `wasiverse` command. A library that does not want the command turns default features off and picks what it needs. `download` fetches programs, `cranelift` compiles them, and `cache` keeps the compiled programs on disk for the next process.

A program may make Wasmtime engines of its own beside wasiverse's, before or after its first call, when they use the same Wasmtime as wasiverse. On macOS, set `Config::macos_use_mach_ports(false)` on each, as wasiverse does. Wasmtime panics when two engines in one process catch faults in different ways.

```toml
[dependencies.wasiverse]
version = "0.1"
default-features = false
features = ["cache", "cranelift", "download"]
```

The crate is blocking and needs no async runtime. In async code, run a call on your runtime's blocking pool, such as `tokio::task::spawn_blocking`.

## Download, Then Run

Every call is a method on a `Wasiverse`, which holds the store, the folder where wasiverse keeps programs, and the engine that runs them. `Wasiverse::new()` uses the default store, `$WASIVERSE_STORE` or your platform's folder for it.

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

`run` takes the program's name, its arguments, and a `RunOptions`. It returns a `Completed`, the result of a finished run, with `exit_code`, `stdout`, `stderr`, `stopped`, and `fuel_used`. A program that is not downloaded returns `Error::NotDownloaded`, whose message is "jq is not downloaded; run 'wasiverse download jq' first".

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

Every limit is a field of `RunOptions`. A limit set to `None` has no limit. In this example, `data/sales.csv` holds a header line and two rows, `east,165` and `west,80`.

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

`cwd` names the folder the program starts in, and it must be a folder that a grant or a mount serves. A run whose `cwd` is not one returns `Error::InvalidGrant`. [The Sandbox](sandbox.md) shows what a program sees at each limit.

## Mounts

A mount is a folder that is not on your disk. A `Mount` has a `sandbox_path`, `writable`, and a `source`, a `MountSource`. `Mount::read_only(source, sandbox_path)` makes one, and `Mount::writable` lets the program write in it. `MountSource::Memory` serves files from a map of paths to bytes, and `MountSource::Zip` serves the files of a zip archive. `MountSource::Provider` serves them from your own `HandleFileProvider`, which answers each file operation. Its `serve` takes an `FsRequest` and returns an `FsReply` or an `FsError`. `FsError::fault(errno, reason)` marks an answer your code got wrong, which the result's `files` records with its reason, as [the file record](sandbox.md#the-file-record) says. The types those are made of, such as `FileStat` and `DirPage`, are part of this crate's API and change only as the rest of it does. A request names its mount by a `MountId` and an open file by an `FsHandle`, the number your provider gave it at the open. A provider builds them with their constructors, such as `FileStat::regular` and `DirPage::new`, and a `match` on a request needs a last arm for the rest. To test a provider, build each request with the constructor named for its operation, such as `FsRequest::open` or `FsRequest::stat_path`, and hand it to `serve`. An arm that names the fields of a request, an event, or an error the library makes ends with `..`, since each can gain a field. Paths in the map are relative to the mount. A run or a session refuses a path the mount would lose, or that a program could never open, before any work, and the files count against `max_staged_bytes`, as [Memory Sources](sandbox.md#memory-sources) says. A zip mount's compressed files count against it too, each from the program's open to its close. Rust has no provider that answers by path, as Python's and Node's do, so a Rust caller serves a mount of its own by the handle protocol.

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

A writable mount keeps the program's writes for as long as the run or the session. A run that is stopped keeps none of them.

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

The result's `tools` records every call and what became of it. `max_tool_requests` and `max_tool_request_bytes` limit a run's calls and the bytes of its requests. [Tools](tools.md) covers the record and the pattern of one program that calls several tools.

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

A session ends when you close it, after `idle_timeout` with no turn (15 minutes by default), or after `lifetime` (no limit by default). `None` turns off either limit. A turn on an ended session returns `Error::SessionEnded`, and `session.ended_reason()` gives the reason. A timer ends a session at its idle time or its lifetime, with no call from you, and its memory goes back then. A session can be shared between threads, and its methods take `&self`. A turn or a snapshot asked while a turn is running returns `Error::SessionBusy`. `session.close()` from another thread waits for a running step to return. `session.request_close()` asks for the same close and returns at once. A session whose working directory cannot be entered opens, and its first turn returns `Error::SessionEnded`. In `TurnOptions`, a limit left unset is the session's. `TurnOptions::default().timeout(d)` gives one turn its own time limit, and `.no_timeout()` lifts it for that turn. `max_fuel` and `max_output_bytes` have the same pair. A turn may set its own fuel limit whether or not the session has one. [Sessions and Snapshots](sessions.md) shows the pattern of one session per conversation.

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

`Results::Figures` also returns each Matplotlib figure the program shows, as a display whose `image/png` is `DisplayData::Bytes`. Matplotlib needs a folder it can write to. `root: Some(Root::Private)` gives the program a new private folder as `/`, removed when the run ends.

```rust
use wasiverse::results::{DisplayData, Results};
use wasiverse::{Root, RunOptions, Wasiverse};

const CODE: &str = r#"
import matplotlib.pyplot as plt

plt.bar(["east", "west"], [165, 80])
plt.title("Sales by region")
plt.show()
"#;

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // Matplotlib needs a writable folder, and a private root gives it one
    let mut opts = RunOptions::default();
    opts.results = Results::Figures;
    opts.root = Some(Root::Private);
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

`Wasiverse::new()` uses the default store, `$WASIVERSE_STORE` or your platform's folder for it. `Wasiverse::with_options` takes a `WasiverseOptions` with a store folder, a catalog, and a compile cache of your choosing. Its `trust_copied_cache` loads a cache copied from another folder or host, which is otherwise compiled again. Copy only a cache you made, as [Running in Production](production.md#two-folders) explains.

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

[Running in Production](production.md) covers where to put the store and the cache when you deploy.

## Errors

| Error | Code | When |
|---|---|---|
| `Error::UnknownProgram` | `UNKNOWN_PROGRAM` | No program in the catalog has the name |
| `Error::NotDownloaded` | `NOT_DOWNLOADED` | The program is in the catalog and not in the store |
| `Error::DownloadFailed` | `DOWNLOAD_FAILED` | A download could not reach a program's file, or could not write it to the store. It holds the program's name and the reason, which names the file |
| `Error::NotSupported` | `NOT_SUPPORTED` | The program has no sessions, snapshots, tools, or package listing |
| `Error::SessionEnded` | `SESSION_ENDED` | A turn on a session that is closed, idle too long, past its lifetime, or ended by its program, or whose earlier turn was stopped at a limit |
| `Error::SessionBusy` | `SESSION_BUSY` | A turn or a snapshot asked of a session while a turn is running or a snapshot is being made |
| `Error::SnapshotMismatch` | `SNAPSHOT_MISMATCH` | A snapshot given to another program, or to a program whose files changed |
| `Error::SnapshotFailed` | `SNAPSHOT_FAILED` | A snapshot could not be made, because a file was left open or the code failed |
| `Error::Invalid` | `INVALID` | An option out of range, or one the program cannot take |
| `Error::InvalidState` | `INVALID_STATE` | A call at the wrong moment, such as a step before the last event was answered, or a step of a run that has ended |
| `Error::InvalidGrant` | `INVALID_GRANT` | A grant the engine judged unsafe, or a working directory no grant or mount serves |
| `Error::Prepare` | `NOT_DOWNLOADED`, `INVALID_GRANT`, or `RUNTIME` | A program in the store could not be prepared to run. A missing or changed file is `NOT_DOWNLOADED`, and a path reserved for Python's library is `INVALID_GRANT` |
| `Error::Store` | `NOT_DOWNLOADED` or `RUNTIME` | The store could not check a program's files, or a catalog could not be read. A file missing or changed is `NOT_DOWNLOADED`. It holds a `StoreError`, whose `source` is the reason behind it |
| `Error::Engine` | `DISALLOWED_IMPORT`, `POOL_EXHAUSTED`, `PROTOCOL`, or `RUNTIME` | The engine could not start a WebAssembly file, set a limit, or read a file. It is also `RUNTIME` when your process put its own handler on a signal such as `SIGSEGV` after the engine started, which is at `Wasiverse::new`. A fault in a program could then end or hang the process, so no program code runs. Install your handler before that, and the engine passes it every fault that is not a program's |
| `Error::Io` | `RUNTIME` | A file of your own code could not be read or written, through `?` on a `std::io::Error` |

`Error::ToolError` and `Error::ToolDenied` are what a tool or a gate returns, with the codes `TOOL_ERROR` and `TOOL_DENIED`. The program receives them, and the call does not fail.

`e.code()` gives each error its code. Node's code is the same with `ERR_WASIVERSE_` before it, and Python has no codes. Its exception classes name the errors. A file that is missing from the store or does not match its pin is `NOT_DOWNLOADED`, whether `Error::NotDownloaded`, `Error::Prepare`, or `Error::Store` carries it.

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

A program that fails is not an error of the call. Its exit code, output, and `stopped` are in the `Completed`. [The Sandbox](sandbox.md#every-value-of-stopped) lists every value of `stopped`.

## Stepping a Run by Hand

`Wasiverse::start` begins a run and returns a `Run`. `Run::step` runs the program until it finishes or needs an answer from you, such as a tool call or a file operation on a mount, and `Run::answer` gives the answer. The library's own `run` is built on these, and so are the Python and Node libraries. Most callers never need them.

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

### Fields of `RunOptions`

| Field | What it does | Default |
|---|---|---|
| `stdin` | Bytes the program reads on standard input | empty |
| `env` | The program's environment | empty |
| `grants` | Folders of your machine, as `Grant` | none |
| `mounts` | Folders served from memory, a zip, or your code, as `Mount` | none |
| `root` | A writable folder the program sees as `/`, as [The Sandbox](sandbox.md#a-folder-as) explains | none |
| `cwd` | The folder the program starts in | `/` |
| `timeout` | Time limit | 60 seconds |
| `max_fuel` | Compute limit, in instructions | none |
| `max_memory_bytes` | Memory limit | 1 GiB |
| `max_output_bytes` | Bytes kept of each output stream | 16 MiB |
| `output_keep` | Keep the head or the tail of long output | the head |
| `max_file_calls` | File-call limit | 10,000 |
| `max_open_files` | Limit on files open at once | 1,024 |
| `tools` | Tools the program may call | none |
| `gate` | Allows or denies each tool call | none |
| `max_tool_requests` | Tool-call limit | 1,000 |
| `max_tool_request_bytes` | Limit on the bytes of all tool requests in a run | 16 MiB |
| `results` | `Results::Values` or `Results::Figures`, for the `python` program | `Results::Off` |
| `on_host_call` | An `OnHostCall`, your function that answers each host call. It takes the request the program sends through its import as bytes and returns the answer as bytes, as [the tool protocol](tool-protocol.md#one-import-two-layers) describes. Not with `tools` | none |
| `max_host_call_bytes` | Size limit of one request to `on_host_call` | 1 MiB |
| `max_staged_bytes` | Limit on the bytes the memory mounts hold together, their starting files and the program's writes, with a zip mount's compressed files while they are open | the smaller of `max_memory_bytes` and 64 MiB |
| `on_output` | Receives each piece of output as an `OutputChunk` | none |
| `cancel` | A `CancelHandle` that stops the run | none |
| `snapshot` | A `Snapshot` to start from | none |
| `import_path`, `local_imports` | Where the Python program imports from | none |
| `determinism` | A `Determinism` that seeds random bytes, fixes the clocks, and steadies file listings | changes nothing |
| `entrypoint` | Where a WebAssembly file of your own starts, for `run_wasm` | its command |

`opts.staged_bytes_limit()` gives the limit on staged bytes with its default worked out. `Determinism::deterministic(seed)` fixes everything at once, with the random source keyed by `seed` and virtual clocks that start on 2026-01-01. Its default changes nothing.

`SessionOptions` has the same fields, apart from `stdin`, `output_keep`, `on_output`, `cancel`, and `entrypoint`, and three of its own, `idle_timeout`, `lifetime`, and `shutdown_timeout`. The last is the time the program's own shutdown may take at a close, 5 seconds by default. The shutdown calls none of your tools, gates, or host functions, as [Sessions and Snapshots](sessions.md#when-a-session-ends) says. It still calls your mounts' providers, on the thread that closes or drops the session. Close each session yourself, on a thread you choose, if a provider must not be called where the session is dropped. What the shutdown prints is dropped. Its `timeout` is an `Option<Option<Duration>>`, as a turn's is. `None` names no time limit and takes the default, which is 60 seconds for each turn and 600 seconds for `make_snapshot`. `Some(None)` lifts it. `TurnOptions` has `stdin`, `timeout`, `max_fuel`, `max_output_bytes`, `output_keep`, `on_output`, and `cancel`.

### Types

| Type | What it holds |
|---|---|
| `Catalog` | A catalog of your own for `WasiverseOptions`, read with `Catalog::from_toml_str` or `Catalog::from_file`. `Catalog::built_in()` is the crate's own, and `release_tag()` names its release |
| `Completed` | `exit_code`, `stdout`, `stderr`, `stopped`, `fuel_used`, `truncated`, `snapshot_memory_sha256`, `files`, `tools`, `value`, `displays`, `displays_truncated`, and `peak_memory_bytes` |
| `Grant` | `host_path`, `sandbox_path`, and `writable` |
| `Mount` | `sandbox_path`, `writable`, and `source`, a `MountSource` |
| `HandleFileProvider` | Your code that serves a mount, by open handle, through `serve` |
| `FileRecord`, `FileFault`, `RefusedWrite` | `files`, [the file record](sandbox.md#the-file-record) of a run or a turn |
| `StopReason`, `SessionEnd`, `ShutdownOutcome`, `RefusedAt`, `RefusedCause` | Why a program was stopped, why a session ended, how its shutdown went, and where and why a write was refused. Each case's `as_str()` is the word Python and Node give, and so is its `Display`. A stored word parses back with `str::parse` to the case that gave it. Any other text is refused with `UnknownWord`, and so is a trap's text or a working directory's line, since that text could be anything. A trap carries its text as `StopReason::Trap { message, .. }`, and a working directory not entered carries the program's line as `SessionEnd::CwdNotEntered { line, .. }`. Only the library makes these two, so a `match` reads them with `..` and cannot build them. Each is `#[non_exhaustive]`, so a `match` on one has a `_` arm |
| `Session` | `run`, `start`, `step`, `answer`, `snapshot`, `close`, `program`, `ended_reason`, `running_calls`, `wait_limit`, `private_root`, and `shutdown_outcome` |
| `Run` | `step`, `answer`, `finish`, `cancel_handle`, `running_calls`, the tool calls left running, and `wait_limit`, how long you may wait on a gate or a tool before you answer `Answer::Timeout` |
| `Snapshot` | `save`, `Snapshot::load`, and `origin`, a `SnapshotOrigin` with the `program` and the `wasiverse_version` that made it |
| `Program` | `name`, `aliases`, `version`, `license`, `description`, `downloaded`, and whether it has `sessions`, `snapshots`, `tools`, and `packages` |
| `Package` | `name`, `version`, and `imports`. Its `Display` is the package as one line |
| `Stats` | The process's counters, such as `compiled`, `loaded_from_cache`, and `sessions_open` |
| `Tool`, `Gate`, `ToolCall`, `ToolRecord`, `ToolOutcome` | A tool, the gate, what the gate sees, and the record of a run's calls |
| `DownloadFrom` | Where `download_with` reads a release's files, `Release`, `Mirror(url)`, or `Folder(path)` |
| `Determinism` | `seed`, `realtime_start_ns`, `monotonic_start_ns`, `tick_per_call_ns`, `advance_on_poll_sleep`, `sort_readdir`, `normalize_filestat`, and `canonicalize_nans` |
| `StoreError` | What went wrong in the store. Its `source` is the reason behind it |
| `OutputChunk` | `stream`, `data`, and `truncated`, one piece of output that `on_output` receives |
| `tools::Value` | A value a tool takes or returns |
| `results::Display`, `results::DisplayData` | A value or a figure a Python program returned, by MIME type |
