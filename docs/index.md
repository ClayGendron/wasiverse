# wasiverse

wasiverse ships command-line programs such as Python, JavaScript, Perl, jq, and awk compiled to WebAssembly, and runs them in a sandbox for AI agents inside your application's process. A program has no network or file access beyond what you grant, and it stops at the memory, compute, and time limits you set.

WebAssembly is an instruction format built to run code that no one has checked, such as a web page's. A sandbox is the closed space where such code runs, with nothing in it that you did not put there. [How It Works](how-it-works.md) explains how the two keep a program in.

An agent that can write code can answer more than one that can only call a fixed list of functions. It can load a spreadsheet, join it to a CSV, fit a model, and chart the result, in one program. Running that code on your own machine gives it everything your user account can reach. wasiverse runs it where it can reach only what you hand it.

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

## What You Can Do

- **Run a program.** Python, JavaScript, Perl, jq, awk, sed, SQLite, ripgrep, and sixteen POSIX utilities, each the tool you know. [Programs](programs.md) describes each one.
- **Grant folders and set limits.** A program reads only the folders you grant and stops at the time, compute, and memory limits you set. [The Sandbox](sandbox.md) shows each one.
- **Offer tools.** A program can call functions of your application by name. A gate, a function of yours, sees each call first and can deny it. [Tools](tools.md) explains how a model writes one program that calls several.
- **Keep a session.** An interpreter stays alive across turns, each turn one piece of code. A snapshot, the interpreter's memory saved, starts each new conversation already loaded. [Sessions and Snapshots](sessions.md) shows the pattern.

## Where to Go Next

- [How It Works](how-it-works.md) follows one run from your code into the sandbox and back, and explains why the limits are exact.
- [Python](python.md), [Node and Bun](node.md), and [Rust](rust.md) are guides to each library, from install to tools and sessions, with a reference of each one's names.
- [The Command](cli.md) describes `wasiverse` at the shell.
- [Security Model](security.md) says what the sandbox guards and how.
- [Build an Agent Loop](agent-loop.md) puts a model, a session, and tools together.
- [Tool Protocol](tool-protocol.md) describes the bytes a program and your application exchange when a program calls a tool.

## In One Line

wasiverse runs the command-line programs an AI agent writes code for, inside your process, with only the folders, tools, and limits you give them.
