# Your First Run in Rust

This lesson runs Python inside a sandbox from a Rust program. You will download Python, run one line of it, and give it a folder to read and a folder to write. Then you will watch the sandbox refuse a write, stop a loop that never ends, and check a result the way a program should. You need Rust 1.97 or later, and a network connection for the one download.

The sandbox is a WebAssembly runtime. Python runs inside it as a WebAssembly program. It sees only the folders you give it, and it stops at the limits you set.

## Make a Project

Make a new project and add the `wasiverse` crate.

```sh
cargo new first-run
cd first-run
cargo add wasiverse
```

Each step below is a whole program. Put it in `src/main.rs` in place of what is there, and run it with `cargo run`. The output under each program is what it prints.

## Run One Line of Python

```rust
use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // fetch Python once and check each file against its pin
    wv.download(&["python"])?;
    let done = wv.run("python", &["-c", "print(6 * 7)"], RunOptions::default())?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

```text
42
```

`Wasiverse::new()` opens the store, the folder on your machine where wasiverse keeps programs. `download` fetches Python into it and checks every file against the SHA-256 the release pins. It runs once. The next time, the files are already there, and `download` checks them and fetches nothing.

`run` takes the program's name, its arguments, and a `RunOptions`. It never downloads. It runs the program to its end and returns a `Completed`, the result. `done.stdout` holds the bytes the program printed.

## Give the Program Folders

A program in the sandbox sees no file of your machine. A grant gives it one folder, at a path you choose inside the sandbox. This program makes a folder `data` with a small CSV file in it, and an empty folder `out`. It grants `data` read-only at `/data` and `out` writable at `/out`.

```rust
use wasiverse::{Grant, RunOptions, Wasiverse};

const CODE: &str = r#"
import csv

rows = list(csv.DictReader(open("/data/sales.csv")))
total = sum(int(row["amount"]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print("read", len(rows), "rows")
"#;

fn main() -> Result<(), wasiverse::Error> {
    // a folder for the program to read and a folder for it to write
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
    // the file the program wrote is on your machine now
    println!(
        "total.txt holds {}",
        std::fs::read_to_string("out/total.txt")?
    );
    Ok(())
}
```

```text
read 2 rows
total.txt holds 245
```

The Python code read `/data/sales.csv`, added up the `amount` column, and wrote the total to `/out/total.txt`. That file is `out/total.txt` on your machine, and your Rust code read it back.

## See a Write Refused

`data` is read-only. This program grants it again and tries to add a row to the CSV file.

```rust
use wasiverse::{Grant, RunOptions, Wasiverse};

const CODE: &str = r#"
try:
    open("/data/sales.csv", "a").write("north,90\n")
except OSError as error:
    print("refused:", type(error).__name__)
print(open("/data/sales.csv").read(), end="")
"#;

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // the same folder as before, still read-only
    let opts = RunOptions {
        grants: vec![Grant::read_only("data", "/data")],
        ..RunOptions::default()
    };
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
```

```text
refused: PermissionError
region,amount
east,165
west,80
```

The write failed inside the program, as a Python `PermissionError`. The run itself went on, and the program printed the file, which is unchanged. A grant is the only way in. A path that no grant holds does not exist for the program at all.

## Stop a Runaway Loop

A program can run forever. Fuel limits how much work a run may do. It counts the WebAssembly instructions the program runs. This program sets `max_fuel` to two billion and runs a loop that never ends.

```rust
use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    // a loop that never ends, stopped after two billion instructions
    let opts = RunOptions {
        max_fuel: Some(2_000_000_000),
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

The run stopped when its fuel ran out. `stopped` says why, and the exit code is `None`, because the program never exited. Fuel counts work, not time, so the loop stops at the same point on a fast machine and a slow one. `timeout` limits time on the clock, and `max_memory_bytes` limits memory.

## Check a Result

A run that returns `Ok` may still have gone wrong. The program may have raised an error, been stopped, or printed more than you kept. `went_well` checks the three fields that say so. This program runs three pieces of Python and checks each.

```rust
use wasiverse::{Completed, RunOptions, Wasiverse};

// a run went well when no limit stopped it, it exited 0, and none of its output was cut
fn went_well(done: &Completed) -> bool {
    done.stopped.is_none() && done.exit_code == Some(0) && done.truncated.is_empty()
}

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::new()?;
    let fine = wv.run("python", &["-c", "print('done')"], RunOptions::default())?;
    let raised = wv.run("python", &["-c", "1 / 0"], RunOptions::default())?;
    let small = RunOptions {
        max_output_bytes: Some(100),
        ..RunOptions::default()
    };
    let cut = wv.run("python", &["-c", "print('x' * 1000)"], small)?;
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

`stopped` is `None` when no limit stopped the run. `exit_code` is `Some(0)` when the program ended well. `truncated` is empty when no output passed `max_output_bytes`. The second run raised `ZeroDivisionError`, so Python exited with status 1. The third printed 1,001 bytes and kept 100, so its output was cut. Check all three before you trust what a run printed.

## Where to Go Next

[Build an Agent Loop in Rust](agent-loop-rust.md) runs a model's code turn by turn in one session. [Rust](rust.md) lists every name the crate offers. [Grants and Limits](sandbox.md#grants) has the rules for grants, and [every value of `stopped`](results.md#every-value-of-stopped) lists each reason a run can stop.

## In One Line

Download a program once, grant it only the folders it needs, set a fuel limit, and trust a result only when `stopped` is `None`, `exit_code` is `Some(0)`, and `truncated` is empty.
