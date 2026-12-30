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
| `tools` | `tools` | `tools` | The tool record, when the run served tools, as [Offer Tools](tools.md#the-call-record) shows |
| `snapshot_memory_sha256` | `snapshotMemorySha256` | `snapshot_memory_sha256` | The digest of the snapshot the run started from, or none |
| `value` | `value` | `value` | With `results` on, the value of Python's last expression, or none |
| `displays` | `displays` | `displays` | With `results` on, each other display, in the order Python sent it |
| `displays_truncated` | `displaysTruncated` | `displays_truncated` | Whether a display was cut, refused, or not kept for want of room |

None is `None` in Python and Rust, and `null` in Node and Bun.

A program stopped at a limit has no exit code. A program that exits, with any status, has no `stopped`. Exactly one of the two is set.

### Every Value of `stopped`

`stopped` is set only when the program was stopped. A program that exits, with any status, leaves it empty.

| `stopped` | Why the program stopped |
|---|---|
| `"timeout"` | The time limit passed |
| `"out of fuel"` | The compute limit was reached |
| `"out of file calls"` | The file-call limit was reached |
| `"cancelled"` | You cancelled the run |
| `"memory limit exceeded"` | The program could not go on after the memory limit refused it more. A program that then reads or writes outside its memory ends so too |
| `"uncaught exception"` | A WebAssembly exception that nothing caught |
| A trap's text | A trap stopped the program. The table below gives the common ones |

Any other value of `stopped` is a trap's text, in the engine's words. Rust gives it as `StopReason::Trap`, whose `message` is the text.

| A trap's text | Why the program stopped |
|---|---|
| `"stack overflow"` | The program used up its stack, as in runaway recursion |
| `"out of bounds memory access"` | The program read or wrote outside its own memory |
| `"integer divide by zero"` | The program divided an integer by zero |
| ``"wasm `unreachable` instruction executed"`` | The program reached code its compiler marked as never reached, as `abort()` does |
| `"wasm trap: "` and a description | Any other WebAssembly trap, in Wasmtime's words |
| Other text | The engine stopped the run for another reason, such as a WebAssembly file that breaks WASI's rules. The text is the error's first line |

A cancel is a set `cancel` event in Python's `run`, an `AbortSignal` in Node and Bun, and a `CancelHandle` in Rust. A run whose cancel is already set when it starts returns `cancelled` and runs none of the program. A cancelled `run_async` task in Python raises `asyncio.CancelledError` instead of returning. [When a Run Fails](when-a-run-fails.md) says what to do about each one.

## Why a Session Ends

A turn on a session that has ended fails with `SESSION_ENDED`. The error carries the reason, and the session's `ended_reason` holds the same reason, or none while the session is open. In Node and Bun it is `endedReason`.

| `reason` | Why the session ended |
|---|---|
| `closed` | You closed it |
| `idle` | No turn ran for the idle limit, 15 minutes by default |
| `lifetime` | The session was open for its lifetime. A turn running then is stopped with `timeout`, and the session's reason is `lifetime` |
| A value of `stopped`, such as `timeout`, `out of fuel`, `cancelled`, or `stack overflow` | A turn was stopped, and the session ended with it. [Every value of `stopped`](#every-value-of-stopped) lists them |
| `quit` | The program ended its own session, as `process.exit()` in JavaScript or `exit` in Perl does |
| `exit` | The program exited at once, as `os._exit()` in Python does |
| `error` | A turn failed with an error of wasiverse's or of your own code's, which the call raised, and the program could not go on. A panic in a turn's step, or in your code that answers it, is one |
| `forked` | The session was closed, or dropped, in a child process forked after it opened. The child's copy ends with nothing run, and the parent's session is whole. Only Rust reports it. In Python a forked child's `close()` gives `closed`, and a turn there raises `RuntimeError`. Node does not fork |
| `snapshot error` | Making a snapshot failed after the program had begun it, as when the program was stopped while it got ready. The snapshot call failed with the reason, and the session could not go on |
| The program's line, such as `wasiverse: cannot enter working directory …` | The first turn could not enter the session's `cwd`, and ran no code. When a mount you serve failed there, the line ends with what your code raised, in parentheses |

### Which Turns End a Session

A turn ends its session when it is stopped, for any reason. That covers its time, fuel, and file-call limits, a cancel, and a trap such as `stack overflow` or `memory limit exceeded`. A cancel already set when the turn starts stops it before any of its code runs, and so does a fuel limit of 0. Such a turn ends the session too, and the files an earlier turn left open are closed without the writes your mount was not yet given. The session's reason is then the turn's `stopped` value. A turn also ends its session when its program quits or exits, as the table says.

Every other turn leaves the session open. A turn whose code raises an error does not end the session, `MemoryError` included. A Python turn that calls `sys.exit(3)` does not end it either. That turn returns exit status 3, and the next turn runs as usual.

### When a Session Ends

A session that ends frees its interpreter's memory. What else happens depends on how it ends.

- **A close.** Call `close()`, or leave a `with` block. A session you drop is closed too, at the drop in Rust, and in Python and Node when garbage collection or the process's exit gets to it. The program's own shutdown runs then, such as Python's exit handlers. It runs for a session closed before its first turn too, so the exit handlers a snapshot registered run.
- **A close during a turn.** A close that comes while the program is still running a turn stops the turn, and the shutdown is skipped. A close that comes after the program finished its turn counts as a close after the turn, even if the turn has not yet returned to you. The shutdown runs. A program that exited before the close keeps its writes, and the session ends `exit`.
- **A close while your mount answers.** A close that lands while your mount is answering one of the turn's file calls returns at once. Your mount's answer is used, and the rest of the turn is served on the thread that runs it. So a mount is never called from two threads at once, and an `async def` method or a mount under Node's `runAsync` keeps the writes the turn hands over. A session dropped during a turn gives the turn up, as the next bullet says. One dropped between turns is closed.
- **Your code leaves a turn by an error.** While your code serves one of a turn's file calls, it may leave by an error instead of an answer. In Python that is a Ctrl-C, a `SystemExit`, or a task that is cancelled or runs out of time. A `KeyboardInterrupt` or a `SystemExit` raised in a tool or a gate leaves the turn too. In Node and Bun it is an error the library throws as it serves the call. The turn then ends at once, on that thread, and the session ends with it. In Rust, `session.abandon()` does the same for a turn you step by hand, and a drop of the session during a turn does it too.
  - What your code answered has reached your code. A file whose committing close you had answered is kept. Every other open file, the one whose call you left among them, is closed with `commit` false, which asks you to discard what you were given for it. Nothing more is written, the shutdown is skipped, and the session ends `closed`, or as the program's exit or quit.
  - A mount that serves by handle gets that `close` for each of those files, once, on the thread that leaves the turn. An async provider's closes are made one at a time, and each is awaited before your call raises, or its promise rejects. A provider that applies writes as they arrive decides what a discard means, such as truncating the file, or leaving what it wrote and saying so. A close your code was inside when it left may already have taken effect, and a `close` with `commit` false may then come for the same handle. Treat a close of a handle you no longer hold as done, without an error.
  - A mount that serves by path gets no call, and the bytes held for its open files are let go of.
  - A one-shot run your code leaves by an error is left as a session's turn is. What your code answered stays answered, each file still open is closed with `commit` false, and nothing more is written.
  - A close made at a leave that fails is let go, since your call already ends by an error. A `KeyboardInterrupt` or a `SystemExit` that a `close` with `commit` false raises after a stop comes out of your call, and every other open file is still closed first.
- **A cancel.** A cancel stops the program. What your code answered stays answered, and no file call reaches your mount after it but a close with `commit` false for each file still open. A cancel that comes as your code serves the turn's hand-over, or the closes of a quit's shutdown, stops the turn too, and the session ends `cancelled`, as the table below says.
  - An async provider has at most one second for each close made after a stop or at a leave. A mount whose close takes longer is told nothing more. It gets no later call, not even a close, and what its call settles to later is let go. A result's record names that call as a fault. Your other mounts still get their closes. In Python the waits add up, so a stop with several slow mounts can take a second for each. In Node the call a stop cut short and the closes after it share one second, and so do the closes made at a leave. Each close still has at least 20 ms, so a mount that answers soon closes its files after another took the whole second.
  - A call that a cancel or a time limit cuts short ends in its language's way. Python cancels the `async def` method where it waits, and a method that catches `CancelledError` goes on until it returns. A promise cannot be cancelled, so Node awaits it for at most one second, and then calls that mount no more, as after a slow close. An answer that comes within that second is kept, and the record says what your mount took. A commit that Python cuts short so is followed by a `close` with `commit` false for the same handle, so your provider can let go of what it had half done.
  - The call then ends `cancelled` or `timeout`, or by its error at a leave.
- **The shutdown calls none of your code but your mounts.** A close can come at any time and on any thread, as when the process exits. So the shutdown calls none of your tools, gates, or host functions. A tool call it makes raises `ToolDenied`, and a host call fails. What the shutdown prints is dropped, because a close returns no result.
- **How the shutdown went.** `shutdown_outcome` says how the program's own shutdown went once the session ended, as the table below lists. In Node and Bun it is `shutdownOutcome`. It is none until the session has ended.
- **The idle limit and the lifetime.** A timer ends the session at its idle limit or its lifetime in every library, with no call from you. Its memory goes back then. Between turns, its program's shutdown does not run, and none of your code is called. A turn running at the lifetime is stopped.

A file the program leaves open on a mount you serve holds its writes in your process. Each ending hands them to your mount, or throws them away.

| Ending | The writes of a file still open | Where your mount is called |
|---|---|---|
| The turn's code finishes, raises an error, or calls `sys.exit` | Handed over as the turn ends. The file stays open for the next turn | The thread that runs the turn |
| The program exits, as `os._exit` does | Handed over, and the file is closed | The thread that runs the turn |
| The program quits, as `exit()` in Python or `process.exit()` in JavaScript does | Handed over as the turn ends, before the shutdown runs. What the shutdown writes is handed over when it returns or exits, as at a close | The thread that runs the turn |
| A stop, at a limit, a trap, a cancel, or a close while the program runs. A cancel set before the turn began is a stop too | Thrown away | The thread that runs the turn, or for a turn that waits on your tool, gate, or host function, the thread that closes the session |
| A close after the turn, or once the program has finished it | Handed over as the turn ends. The shutdown's own writes are handed over when it returns or exits. They are thrown away when it traps, runs past `shutdown_timeout`, is given no time, or does not run | The thread that closes the session, or the one that runs the turn |
| The idle limit, or the lifetime between turns | Handed over at the end of the turn that made them, unless that turn's record names them | Not called |
| The lifetime while the program runs | Thrown away, as at any stop | The thread that runs the turn |
| The time limit or the lifetime once the program has finished its turn, as your code serves its hand-over | What your code answered stays answered. When a file's writes were not handed over yet, nothing more is synced or committed, and every file still open is closed with `commit` false. The turn is stopped `timeout`, and the session ends `timeout` or `lifetime`, its shutdown skipped. When every file had been handed over, nothing was cut short, and the turn ends as its program ended it. A one-shot run follows the same rule | The thread that runs the turn |
| Your code leaves a turn by an error while it is serving the turn's files, or drops the session during a turn | What your code answered has reached your code. A file whose committing close you had answered is kept. Every other open file, the one whose call you left among them, is closed with `commit` false, which asks you to discard what you were given for it. A provider that applies writes as they arrive decides what a discard means, such as truncating the file, or leaving what it wrote and saying so. Nothing more is written, the shutdown is skipped, and the session ends `closed`, or as the program's exit or quit | The thread that leaves the turn |
| A cancel once the program has finished its turn, as your code serves its hand-over | What your code answered stays answered. Nothing more is synced or committed, and every file still open is closed with `commit` false. The turn is stopped `cancelled`, and the session ends `cancelled`, its shutdown skipped | The thread that runs the turn |
| A cancel during the shutdown a quit runs, as your code serves its closes | What your code answered stays answered. Each file not yet closed is closed with `commit` false. The turn is stopped `cancelled`, and the session ends `cancelled`, its shutdown `stopped` | The thread that runs the turn |
| A panic in a mount your Rust code serves, as wasiverse calls it | Not handed over. Every file still open on your other mounts is closed with `commit` false. A panic in the turn, its hand-over, or an exit's close ends the session `error`, its shutdown skipped, and `run` returns an error that names the mount. A panic in a close the shutdown makes, at `close()` or a quit, ends it as the close or the quit, its shutdown `stopped`. A close returns no error, so the panic goes on from `close()`, once no file is left open. A panic in a close made once the turn has finished, at `abandon()` or a drop, ends it `closed`, its shutdown skipped | Not called again in the session, at any path it is mounted at. A call to it fails with `EIO`, as a fault that names the mount |
| A panic in your own code as you step a turn by hand | Not handed over, and no file is closed on any mount while the panic unwinds, since a second panic would end the process. A session dropped there ends `error`, its shutdown skipped. If your code catches its own panic and keeps the session, the session's later calls reach your other mounts as before | Not called again in the session, at any path it is mounted at. A call to it fails with `EIO`, as a fault that names the mount. As you step by hand, this holds when the panic unwinds while your code still holds the event unanswered. A panic you catch inside that code, or one after you let the event go, is yours to handle |
| A close or a drop in a child process forked after the session opened | The child's copy runs nothing and keeps nothing. The parent's session and its files are whole | Not called in the child |
| A snapshot that fails | None is held, since a snapshot is refused while a file is open | Not called |

A turn that is stopped throws the writes away, and its record names them, refused at `"end"` with cause `"stopped"`. A turn a close stops returns no record, and nor does a shutdown that does not finish, which throws away what it wrote. A file an open created or emptied is already at your mount, empty, since the open wrote it at once.

In Python, an exit handler's writes to a mount you serve reach it at a close after the turn. That holds whether the handler closes its file, leaves it open, calls `os._exit`, or raises, and `shutdown_outcome` is then `finished`. A handler that runs past `shutdown_timeout` loses its writes, and `shutdown_outcome` is `stopped`. A file it created is left at your mount, empty.

A close may call your mount on a thread you did not pick. That may be the garbage collector's thread or the process's exit. In Python the GIL is held then. A shutdown calls your mount as a blocking run does. In Python a method that is `async def` cannot be awaited there, and gets none of the shutdown's writes. A `KeyboardInterrupt` raised in a mount then ends the shutdown and comes out of `close()`. In Node and Bun, a shutdown that runs off JavaScript's thread, after `runAsync` or at garbage collection or the process's exit, cannot call your JavaScript. Its file calls to a mount you serve fail with `ENOSYS`, so the mount gets none of its writes. In both, the writes of a turn that was not stopped reached your mount as the turn ended. A close and the program's own ending can land together. A close that lands as the program exits or quits ends the session as the exit or the quit does, and the writes are handed over.

| `shutdown_outcome` | How the shutdown went |
|---|---|
| `"finished"` | It returned, or ended with the program's own exit, as an exit handler that calls `os._exit` does. The writes of each file left open were handed over. In Python, `close()` gives a `RuntimeWarning` that names each write a mount refused then |
| `"stopped"` | It trapped, ran past `shutdown_timeout` or its fuel, or a cancel or an interrupt in a mount stopped it. The writes of each file still open at that moment were thrown away. A file the shutdown had already closed was handed over |
| `"skipped"` | It did not run. The close gave it no time, the program has none or refused it, or the session ended at a limit, a stop, its idle limit, its lifetime, or a failed snapshot |

A session that its idle limit or its lifetime ends between turns calls none of your code. So a mount that serves handles gets no `close` for the files left open. Free what it holds for them once the session ends.

[Handle an Ended Session](sessions.md#handle-an-ended-session) shows how to plan for each end. [Mounts](sandbox.md#mounts) gives the rules of a mount.

## Errors in Every Library

Every error has a code, the same in every library. In Node and Bun, `err.code` is the code with `ERR_WASIVERSE_` before it, and `ERROR_CODES` holds the codes by name. In Rust, `e.code()` gives it. In Python, each code is an exception.

| Code | Python | Node and Bun | Rust | When |
|---|---|---|---|---|
| `UNKNOWN_PROGRAM` | `UnknownProgram` | `ERR_WASIVERSE_UNKNOWN_PROGRAM` | `Error::UnknownProgram` | No program in the catalog has the name |
| `NOT_DOWNLOADED` | `NotDownloaded` | `ERR_WASIVERSE_NOT_DOWNLOADED` | `Error::NotDownloaded`, `Error::Prepare`, or `Error::Store` | The program is in the catalog and not in the store, or its files do not match their pins |
| `DOWNLOAD_FAILED` | `DownloadFailed` | `ERR_WASIVERSE_DOWNLOAD_FAILED` | `Error::DownloadFailed` | A download could not reach a program's file, or could not write it to the store. The message names the file and the reason |
| `NOT_SUPPORTED` | `NotSupported` | `ERR_WASIVERSE_NOT_SUPPORTED` | `Error::NotSupported` | The program has no sessions, snapshots, tools, or package listing |
| `SESSION_ENDED` | `SessionEnded` | `ERR_WASIVERSE_SESSION_ENDED` | `Error::SessionEnded` | A turn on a session that has ended. Its `reason` says why, as [above](#why-a-session-ends) |
| `SESSION_BUSY` | `SessionBusy` | `ERR_WASIVERSE_SESSION_BUSY` | `Error::SessionBusy` | A turn or a snapshot asked of a session while a turn is running or a snapshot is being made. Once a close is under way, the session gives `SESSION_ENDED` instead |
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

A run fails with `RUNTIME`, and runs no program code, when your process puts its own handler on a fault signal such as `SIGSEGV` or `SIGILL` after wasiverse's engine started. `faulthandler.enable()`, `signal.signal`, and crash reporters do that. A second WebAssembly engine made in the process after that does the same, since it installs handlers of its own, as the `wasmtime` package does when its engine is made. The error names the signal. A fault in a program would reach that handler and could end or hang your process, so wasiverse runs no more program code.

An engine of the same Wasmtime that wasiverse uses, made by a Rust program that depends on both, shares wasiverse's handler and stops no run, as [the Rust page](rust.md#install) says.

The engine starts at the first call that reads the catalog or runs a program, such as `wasiverse.catalog()`, or at `Wasiverse::new` in Rust. Install your handler before then, as pytest does with faulthandler, and leave it in place. Make any other engine before then, or run it in another process. The engine then passes your handler every fault that is not a program's. A handler installed later stops every run while it is in place.

The check is made each time program code is about to run. A handler that another thread replaces while program code runs is not seen until the next step, and a fault before then reaches it.
