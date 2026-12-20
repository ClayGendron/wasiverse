# Security policy

wasiverse is a sandbox: people use it to run programs they do not trust. A way out of the sandbox, or around one of its limits, is a vulnerability.

## Threat model

**Who is trusted.** Your code is trusted. That is the process that calls wasiverse, and its tools, its mount providers, and its callbacks. So are your user account, root, and the folders you choose as the store and the cache. A cache copied from another folder or host is not used unless you turn on trusting copied caches. Then whoever made the copy is trusted too, since a compiled program is native code. A release file of wasiverse is trusted once its SHA-256 matches its pin.

**Who is not.** The program in the sandbox is not trusted, and neither are its arguments, its input, or any byte it writes.

**A WebAssembly file of your own.** A file you pass to `run_wasm`, or to `wasiverse run --wasm`, is not trusted to run. It is trusted to compile. The compile comes before the run, and the time limit, the memory limit, and a cancel do not stop it. Four limits refuse a file before it is compiled. One is its size. The other three measure each function by its branches, the places where its compiled code may jump. They bound the compile of one function. The costliest function we could write under them took under 4 seconds of processor time and 800 MiB to compile. They do not bound the compile of a whole file. A file of many functions, each under the limits, costs time in proportion to its size, about 35 seconds of processor time a megabyte, up to the size limit of 128 MiB. Its functions compile side by side, so their memory adds up across your processor's cores. Eight costly functions in 700 KB took 5 GiB at once. The time a compile takes counts against the call's time limit once the compile ends, and once compiled, the file runs under every limit. To compile files from strangers, set `max_wasm_bytes` low, run each call in a process of its own, and kill that process from outside at your own time limit. `wasiverse run --wasm`, started by your code and killed by your own timer, does this. Its `--timeout-s` does not, since a compile cannot be stopped from inside. `wasiverse compile --wasm` writes a compiled file that no library and no command runs, so it is not a way to compile apart.

**What the program cannot do.** It cannot reach a file outside the folders you gave it, or write one you gave read-only. It cannot reach the network or start a process. It sees only the environment variables you pass, and those wasiverse sets. `PWD` is the `cwd` you name, and a run with no `cwd` has none. The Python program also gets `HOME`, `TMPDIR`, and `PYTHONTZPATH`, unless you pass your own. None of them holds a value from your host. Once it starts, it cannot run past its limits. While a mount provider of yours answers, the program waits for it, and the time limit stops it only once the provider returns, in Python and in Node's blocking calls. A provider's own time is yours to bound. It cannot call a tool or a provider except through the requests the [tool protocol](docs/tool-protocol.md) and the [mount rules](docs/sandbox.md#mounts) describe.

**What is yours to guard.** What a tool does with its arguments. What a provider does with a path. The disk a writable folder or a private root fills. Other users of the machine who can write your store, your cache, or a folder you grant. What you do with the program's output.

## Reporting

Please report privately through GitHub: the **Security** tab of this repository, then **Report a vulnerability**. Do not open a public issue for a security problem.

Include what you ran, what happened, and what you expected. A reproducer that uses the `wasiverse` command, or `wasiverse.run` from Python, `run` from Node or `Wasiverse::run` from Rust, is the most useful. A fix is released as soon as it is ready, and the advisory credits you unless you ask otherwise.

## Supported versions

Only the newest release is supported. A fix goes into the next release, and older releases are not patched.

## In scope

- **The sandbox boundary.** A program that reaches a host file outside the folders it was given, the network, a host process, or host memory. The same for any way out through the WASI calls or the host door.
- **The limits.** A program that runs past its deadline, fuel, memory or output cap, or a call that keeps host resources after it ends.
- **The libraries and the command.** Anything a program does that makes a call crash the host process or return another call's result. The same for an argument that silently removes a limit or changes what the program sees.
- **Downloads.** A program file that runs without matching the SHA-256 its release pins, or a download that writes outside the store or the cache.

## Out of scope

- Disk use inside a writable folder you granted, and timing side channels. The [security model](https://claygendron.github.io/wasiverse/security/) says what is guarded.
- A bug in an upstream program or library (CPython, jaq, SQLite, Wasmtime) that does not cross the sandbox boundary. Please report it upstream; we move our pin when a fix ships.
- What an embedder's own host function does with the frames it receives.
