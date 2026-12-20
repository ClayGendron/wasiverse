# Your First Run in Rust

In this tutorial you run Python in a sandbox from a Rust program. You add wasiverse to a project and download Python. You run one line, give the program a folder to read and one to write, and see the sandbox refuse what you did not grant. You stop a loop that never ends, and you learn to check a result. You need no Python of your own.

This lesson is also written for [Python](first-run.md) and [Node and Bun](first-run-node.md).

You need Rust 1.97 or later and a network connection for the one download. [Install](#install) adds wasiverse with `cargo add wasiverse`. The first step downloads Python with `wv.download(&["python"])`.

## Install

Make a new project and add the `wasiverse` crate.

```sh
cargo new first-run
cd first-run
cargo add wasiverse
```

Each step below is a whole program. Put it in `src/main.rs` in place of what is there, and run it with `cargo run`. The output under each step is what that program prints.

## Run One Line

wasiverse runs programs built as WebAssembly, and the crate holds none of them. `Wasiverse::new()` opens the store, a folder on your machine where wasiverse keeps programs. `download` fetches a program into it once. It checks each file against the hash its release pins. A later call finds the files there and fetches nothing.

`run` takes the program's name, its arguments, and a `RunOptions`. Here the arguments are `-c` and one line of Python. `run` never downloads. It waits for the program to end and returns its result, a `Completed`.

```rust
use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // fetch Python once, then run one line of it
    wv.download(&["python"])?;
    let done = wv.run("python", &["-c", "print(6 * 7)"], RunOptions::default())?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    println!("exit code: {:?}", done.exit_code);
    Ok(())
}
```

```text
42
exit code: Some(0)
```

The line ran inside the sandbox. It could reach none of your files and no network. `stdout` holds the bytes the program printed, and `exit_code` its exit status.

## Give the Program Folders

A program sees none of your files until you grant it a folder. A grant names your folder and the path where the program sees it. `Grant::read_only` makes a grant the program may only read, and `Grant::writable` one it may also write.

This program makes a folder `data` that holds a CSV of sales, and a folder `out` for the result. The Python code reads the CSV, totals it, prints the total, and writes it to `/out/total.txt`. Then your Rust code reads the file the program wrote.

```rust
use wasiverse::{Grant, RunOptions, Wasiverse};

const CODE: &str = r#"
import csv
rows = list(csv.DictReader(open("/data/sales.csv")))
total = sum(int(row["amount"]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print("total", total)
"#;

fn main() -> Result<(), wasiverse::Error> {
    // a file to read, and a folder to write in
    std::fs::create_dir_all("data")?;
    std::fs::write("data/sales.csv", "region,amount\neast,165\nwest,80\n")?;
    std::fs::create_dir_all("out")?;

    let wv = Wasiverse::new()?;
    let opts = RunOptions {
        grants: vec![
            Grant::read_only("data", "/data"),
            Grant::writable("out", "/out"),
        ],
        ..RunOptions::default()
    };
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    println!(
        "out/total.txt holds {}",
        std::fs::read_to_string("out/total.txt")?
    );
    Ok(())
}
```

```text
total 245
out/total.txt holds 245
```

The program saw your `data` folder as `/data`, and your `out` folder as `/out`. What it wrote to `/out` is in your `out` folder.

## See What It Cannot Do

Now ask for two things you did not give. The first is a write to `/data`, which the program may only read. The second is `/etc/passwd`, a path outside every grant.

```rust
use wasiverse::{Grant, RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // a write to a read-only folder, and a file no grant holds
    for line in ["open('/data/sales.csv', 'w')", "open('/etc/passwd')"] {
        let opts = RunOptions {
            grants: vec![Grant::read_only("data", "/data")],
            ..RunOptions::default()
        };
        let done = wv.run("python", &["-c", line], opts)?;
        let stderr = String::from_utf8_lossy(&done.stderr);
        println!("{}", stderr.trim().lines().last().unwrap_or_default());
    }
    Ok(())
}
```

```text
PermissionError: [Errno 63] Operation not permitted: '/data/sales.csv'
FileNotFoundError: [Errno 44] No such file or directory: '/etc/passwd'
```

Each program raised an error and printed it on its standard error, `stderr`. The write was refused, and your file is unchanged. `/etc/passwd` is not hidden from the program. For the program it does not exist, because no grant holds it.

## Stop a Loop That Never Ends

A program can run forever. `max_fuel` limits the instructions a program may run. A billion is enough to start Python and run a short script. The loop below uses up the rest, and the sandbox stops the program where it stands.

```rust
use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // a loop that never ends, stopped after a billion instructions
    let opts = RunOptions {
        max_fuel: Some(1_000_000_000),
        ..RunOptions::default()
    };
    let done = wv.run("python", &["-c", "while True: pass"], opts)?;
    println!("stopped: {:?}", done.stopped);
    println!("exit code: {:?}", done.exit_code);
    Ok(())
}
```

```text
stopped: Some("out of fuel")
exit code: None
```

`stopped` says why the sandbox stopped the program. `exit_code` is `None`, because the program never exited. Fuel counts instructions, not time, so the loop stops at the same point on a fast machine and a slow one.

## Check the Result

A program that fails does not make `run` return an error. Its result says what went wrong, in three fields.

- `stopped` is `None` when nothing stopped the program.
- `exit_code` is `Some(0)` when the program exited without an error.
- `truncated` is empty when no output passed its limit.

Check all three before you trust what a program printed. This program runs three programs. The first goes well. The second raises an error. The third prints more than a limit of 10 bytes, set with `max_output_bytes`.

```rust
use wasiverse::{Completed, RunOptions, Wasiverse};

// a run went well when nothing stopped it, it exited 0, and no output was cut
fn went_well(done: &Completed) -> bool {
    done.stopped.is_none() && done.exit_code == Some(0) && done.truncated.is_empty()
}

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    let fine = wv.run("python", &["-c", "print('done')"], RunOptions::default())?;
    let raised = wv.run("python", &["-c", "1 / 0"], RunOptions::default())?;
    let small = RunOptions {
        max_output_bytes: Some(10),
        ..RunOptions::default()
    };
    let cut = wv.run("python", &["-c", "print('x' * 100)"], small)?;
    for (name, done) in [("fine", &fine), ("raised", &raised), ("cut", &cut)] {
        let (stopped, code, truncated) = (&done.stopped, done.exit_code, &done.truncated);
        println!(
            "{name}: {} {stopped:?} {code:?} {truncated:?}",
            went_well(done)
        );
    }
    Ok(())
}
```

```text
fine: true None Some(0) []
raised: false None Some(1) []
cut: false None Some(0) [Stdout]
```

The second program raised `ZeroDivisionError`, so Python exited with status 1. The third exited with status 0, and yet its output was cut. An exit status alone would have missed it.

## What You Did

You downloaded Python once and ran it in a sandbox. You granted it one folder to read and one to write. You saw it refused a write to the read-only folder and a file outside every grant. You stopped a loop with a fuel limit. You checked a fine run, a raised error, and a cut run on their three fields.

[Build an Agent Loop in Rust](agent-loop-rust.md) puts a model in the loop. [Rust](rust.md) lists every name the crate offers, and [Grants and Limits](sandbox.md#limits) gives each limit's default.

## In One Line

Download a program once, run it with only the folders it needs and a fuel limit, and trust a result only when `stopped` is `None`, `exit_code` is `Some(0)`, and `truncated` is empty.
