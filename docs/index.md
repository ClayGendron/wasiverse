# wasiverse

wasiverse ships command-line programs such as Python, JavaScript, Perl, jq, and awk compiled to WebAssembly, and runs them in a sandbox for AI agents inside your application's process. A program has no network or file access beyond what you grant, and it stops at the memory, compute, and time limits you set.

WebAssembly is an instruction format built to run code that no one has checked, such as a web page's. A sandbox is the closed space where such code runs, with nothing in it that you did not put there. [How It Works](how-it-works.md) explains how the two keep a program in.

An agent that can write code can answer more than one that can only call a fixed list of functions. It can load a spreadsheet, join it to a CSV, fit a model, and chart the result, in one program. Running that code on your own machine gives it everything your user account can reach. wasiverse runs it where it can reach only what you hand it.

A program can call functions of your application by name, and a gate of yours sees each call first. An interpreter can stay alive across an agent's steps, and a snapshot starts each conversation already loaded. Every library and the command share one store of programs, checked against pinned digests.

## Install

```sh
pip install wasiverse
npm install wasiverse
cargo add wasiverse
```

[Install](install.md) covers every platform, the install script, and how to check a download.

## The First Program

Each example downloads Python, checks it against its pinned SHA-256, and runs the same program. It sums a year of daily sales by quarter with NumPy and pandas. `run` never downloads. Call `download` first.

=== "Python"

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

=== "Node and Bun"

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

=== "Rust"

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

## Where to Go Next

The pages come in four kinds. Pick the one that fits what you came to do.

- **Learn by doing.** Your First Run runs a program with a folder and a limit, in [Python](first-run.md), [Node and Bun](first-run-node.md), or [Rust](first-run-rust.md). Build an Agent Loop puts a model, a session, and tools together, in [Python](agent-loop.md), [Node and Bun](agent-loop-node.md), or [Rust](agent-loop-rust.md).
- **Do a task.** The guides show each task in Python and link each step to the same names in Node and Bun and in Rust. [Give a Program Files](files.md), [Set Limits](limits.md), [Offer Tools](tools.md), [Keep a Session](sessions.md), [Get Values and Figures Back](values-and-figures.md), [When a Run Fails](when-a-run-fails.md), and [Run in Production](production.md).
- **Look up a name.** [Python](python.md), [Node and Bun](node.md), [Rust](rust.md), and [The Command](cli.md) list each library's names. [Programs](programs.md) describes Python, JavaScript, Perl, jq, awk, sed, SQLite, ripgrep, and sixteen POSIX utilities, each the tool you know. [Grants and Limits](sandbox.md), [Results and Errors](results.md), [The Store and the Cache](store.md), [The Python Program](python-packages.md), and [Tool Protocol](tool-protocol.md) give the rules every library shares.
- **Understand why.** [How It Works](how-it-works.md) follows one run from your code into the sandbox and back, and explains why the limits are exact. [A Run or a Session](run-or-session.md) weighs the ways to run an agent's steps. [Security Model](security.md) says what the sandbox guards and how.

## In One Line

wasiverse runs the command-line programs an AI agent writes code for, inside your process, with only the folders, tools, and limits you give them.
