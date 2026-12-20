# Results and Errors

A call that runs a program returns a result. A call that cannot run it fails with an error. This page lists both, in every library.

## The Result

A run, or a turn of a session, returns a `Completed`. A program that fails still returns one. Its exit code, its output, and `stopped` say what happened.

| Python | Node and Bun | Rust | What it holds |
|---|---|---|---|
| `exit_code` | `exitCode` | `exit_code` | The program's exit status, or none when it was stopped |
| `stopped` | `stopped` | `stopped` | Why the program was stopped, or none when it exited, as [below](#every-value-of-stopped) |
| `stdout` | `stdout` | `stdout` | Standard output, as bytes |
| `stderr` | `stderr` | `stderr` | Standard error, as bytes |
| `fuel_used` | `fuelUsed` | `fuel_used` | The instructions the program used, or none when a stop came in the middle of a count |
| `truncated` | `truncated` | `truncated` | The streams cut at the output limit |
| `files` | `files` | `files` | [The file record](sandbox.md#the-file-record), the file calls the program made under your mounts |
| `tools` | `tools` | `tools` | The tool record, when the run served tools, as [Tools](tools.md#the-call-record) shows |
| `snapshot_memory_sha256` | `snapshotMemorySha256` | `snapshot_memory_sha256` | The digest of the snapshot the run started from, or none |
| `value` | `value` | `value` | With `results` on, the value of Python's last expression, or none |
| `displays` | `displays` | `displays` | With `results` on, each other display, in the order Python sent it |
| `displays_truncated` | `displaysTruncated` | `displays_truncated` | Whether a display was cut, refused, or not kept for want of room |

None is `None` in Python and Rust, and `null` in Node and Bun. Rust's `Completed` also has `peak_memory_bytes`, the most memory the program held.

A program stopped at a limit has no exit code. A program that exits, with any status, has no `stopped`. Exactly one of the two is set.

### Every Value of `stopped`

`stopped` is set only when the program was stopped. A program that exits, with any status, leaves it empty.

| `stopped` | Why the program stopped |
|---|---|
| `"timeout"` | The time limit passed |
| `"out of fuel"` | The compute limit was reached |
| `"out of file calls"` | The file-call limit was reached |
| `"cancelled"` | You cancelled the run |
| `"memory limit exceeded"` | The program could not go on after the memory limit refused it more |
| `"stack overflow"` | The program used up its stack, as in runaway recursion |
| `"out of bounds memory access"` | The program read or wrote outside its own memory |
| `"integer divide by zero"` | The program divided an integer by zero |
| ``"wasm `unreachable` instruction executed"`` | The program reached code its compiler marked as never reached, as `abort()` does |
| `"uncaught exception"` | A WebAssembly exception that nothing caught |
| `"wasm trap: "` and a description | Any other WebAssembly trap, in Wasmtime's words |
| Other text | The engine stopped the run for another reason, such as a WebAssembly file that breaks WASI's rules. The text is the error's first line |

A cancel is a set `cancel` event in Python's `run`, an `AbortSignal` in Node and Bun, and a `CancelHandle` in Rust. A cancelled `run_async` task in Python raises `asyncio.CancelledError` instead of returning. [When a Run Fails](when-a-run-fails.md) says what to do about each one.

## Why a Session Ends

A turn on a session that has ended fails with `SESSION_ENDED`. The error carries the reason, and the session's `ended_reason` holds the same reason, or none while the session is open. In Node and Bun it is `endedReason`.

| Reason | Why the session ended |
|---|---|
| `closed` | You closed it |
| `idle` | No turn ran for the idle limit, 15 minutes by default |
| `lifetime` | The session was open for its lifetime. A turn running then is stopped with `timeout`, and the session's reason is `lifetime` |
| A `stopped` value, such as `timeout`, `out of fuel`, or `cancelled` | A turn was stopped, and the session ended with it |
| `quit` | The program ended its own session, as `process.exit()` in JavaScript or `exit` in Perl does |
| `exit` | The program exited at once, as `os._exit()` in Python does |
| `wasiverse: cannot enter working directory …` | The first turn could not enter the session's `cwd` |

A turn whose code raises an error does not end the session. A Python turn that calls `sys.exit(3)` does not end it either. That turn returns exit status 3, and the next turn runs as usual.

A program that ends its own session, with `quit` or `exit`, keeps the writes of each file it left open, as a turn that returns does. Only a stopped turn throws them away, and the file record names them. [Sessions and Snapshots](sessions.md#when-a-session-ends) says what each end means for your code.

## Errors in Every Library

Every error has a code, the same in every library. In Node and Bun, `err.code` is the code with `ERR_WASIVERSE_` before it, and `ERROR_CODES` holds the codes by name. In Rust, `e.code()` gives it. In Python, each code is an exception.

| Code | Python | Node and Bun | Rust | When |
|---|---|---|---|---|
| `UNKNOWN_PROGRAM` | `UnknownProgram` | `ERR_WASIVERSE_UNKNOWN_PROGRAM` | `Error::UnknownProgram` | No program in the catalog has the name |
| `NOT_DOWNLOADED` | `NotDownloaded` | `ERR_WASIVERSE_NOT_DOWNLOADED` | `Error::NotDownloaded`, `Error::Prepare`, or `Error::Store` | The program is in the catalog and not in the store, or its files do not match their pins |
| `DOWNLOAD_FAILED` | `DownloadFailed` | `ERR_WASIVERSE_DOWNLOAD_FAILED` | `Error::DownloadFailed` | A download could not reach a program's file, or could not write it to the store. The message names the file and the reason |
| `NOT_SUPPORTED` | `NotSupported` | `ERR_WASIVERSE_NOT_SUPPORTED` | `Error::NotSupported` | The program has no sessions, snapshots, tools, or package listing |
| `SESSION_ENDED` | `SessionEnded` | `ERR_WASIVERSE_SESSION_ENDED` | `Error::SessionEnded` | A turn on a session that has ended. Its `reason` says why, as [above](#why-a-session-ends) |
| `SESSION_BUSY` | `SessionBusy` | `ERR_WASIVERSE_SESSION_BUSY` | `Error::SessionBusy` | A turn or a snapshot asked of a session while a turn is running or a snapshot is being made |
| `SNAPSHOT_MISMATCH` | `SnapshotMismatch` | `ERR_WASIVERSE_SNAPSHOT_MISMATCH` | `Error::SnapshotMismatch` | A snapshot given to another program, or to a program whose files changed |
| `SNAPSHOT_FAILED` | `SnapshotFailed` | `ERR_WASIVERSE_SNAPSHOT_FAILED` | `Error::SnapshotFailed` | A snapshot could not be made. Its `reason` says why, such as `no turn`, `open file`, `exit`, `timeout`, or `out of fuel`, and `completed` holds the output of the code that ran for it, or none when no code ran |
| `TOOL_ERROR` | `ToolError` | `ERR_WASIVERSE_TOOL_ERROR` | `Error::ToolError` | Your tool failed a call. The program reads the message, and the run does not fail |
| `TOOL_DENIED` | `ToolDenied` | `ERR_WASIVERSE_TOOL_DENIED` | `Error::ToolDenied` | Your gate or your tool refused a call, or the session is closing. The program reads the message, and the run does not fail |
| `INVALID` | `ValueError` | `ERR_WASIVERSE_INVALID` | `Error::Invalid` | A wrong argument or option, such as a limit out of range |
| `INVALID_STATE` | `RuntimeError` | `ERR_WASIVERSE_INVALID_STATE` | `Error::InvalidState` | A call at the wrong moment, such as a step of a run that has ended |
| `INVALID_GRANT` | `ValueError` | `ERR_WASIVERSE_INVALID_GRANT` | `Error::InvalidGrant` or `Error::Prepare` | A grant, a mount, or a working directory that is refused |
| `DISALLOWED_IMPORT` | `RuntimeError` | `ERR_WASIVERSE_DISALLOWED_IMPORT` | `Error::Engine` | A WebAssembly file that imports what the sandbox does not offer |
| `POOL_EXHAUSTED` | `PoolExhausted` | `ERR_WASIVERSE_POOL_EXHAUSTED` | `Error::Engine` | A pooled `Wasiverse` with every slot in use |
| `PROTOCOL` | `RuntimeError` | `ERR_WASIVERSE_PROTOCOL` | `Error::Engine` | A program that broke the protocol with its host |
| `RUNTIME` | `RuntimeError`, `OSError`, or `ValueError` | `ERR_WASIVERSE_RUNTIME` | `Error::Engine`, `Error::Prepare`, `Error::Store`, or `Error::Io` | Any other failure. In Python, a failure of your machine's file system is `OSError`, and a setting the engine refused is `ValueError` |
| `UNSUPPORTED_PLATFORM` | none | `ERR_WASIVERSE_UNSUPPORTED_PLATFORM` | none | A platform with no native package |
| `NATIVE_PACKAGE_MISSING` | none | `ERR_WASIVERSE_NATIVE_PACKAGE_MISSING` | none | A platform package that is not installed |

In Python, an argument of the wrong type raises `TypeError`. Python's `ToolError` and `ToolDenied` are in `wasiverse` and in `wasiverse.tools`, and `ToolDenied` is a kind of `ToolError`. The same holds in Node and Bun.

### A Signal Handler of Your Own

A run fails with `RUNTIME`, and runs no program code, when your process puts its own handler on a fault signal such as `SIGSEGV` after wasiverse's engine started. A second WebAssembly engine made in the process after that does the same, since it installs handlers of its own. The error names the signal. A fault in a program would reach that handler and could end or hang your process.

The engine starts at the first call that reads the catalog or runs a program, or at `Wasiverse::new` in Rust. Install your handler before then, and make any other engine before then. The engine then passes your handler every fault that is not a program's. [When a Run Fails](when-a-run-fails.md) shows the remedy in Python.
