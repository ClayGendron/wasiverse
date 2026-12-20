# Security Model

wasiverse treats every program it runs, and every input to it, as untrusted. A model's code may be wrong, and it may be hostile. One step is trusted: the compile of a WebAssembly file of your own, which no limit stops. [The threat model](https://github.com/ClayGendron/wasiverse/blob/main/SECURITY.md#threat-model) says who is trusted and who is not. This page describes what wasiverse guards, how, and where the guard is enforced. [How It Works](how-it-works.md) explains the ideas underneath.

The guards are enforced in Rust, in wasiverse's engine and its WASI layer, before and during every run. The Python, Node and Bun, and Rust libraries, and the command, all call that same engine.

## Sealed Imports

A WebAssembly program can affect the world only by calling its imports, the functions it declares it needs from outside. Before a program starts, wasiverse reads every import it declares. Only two sets are ever supplied.

1. `wasi_snapshot_preview1`, the 46 WASI preview 1 functions, which wasiverse implements itself. The socket calls (`sock_accept`, `sock_recv`, `sock_send`, and `sock_shutdown`) and `proc_raise` always refuse. They answer `ENOTSUP`, or `EBADF` for a socket call on a descriptor that is not open.
2. `wasiverse_host::call`, one function that carries tool calls and host calls. A host call is a request the program sends as bytes, which a function of yours answers with no tool protocol. The import is supplied only when the run asks for it and the program declares it. Its signature is `(i32, i32, i32, i32) -> i32`, and the program must export `host_alloc` for wasiverse to write the answer into. An older program may import it as `host::call`, which is the same function.

A program that declares any other import is refused before it starts. No program can reach a function wasiverse did not choose to give it.

## Files

A program sees no file of yours unless you grant it.

- **Grants are opened by handle.** A granted folder is opened once, before the run, as a folder handle. Every later path is resolved inside that handle. The walk to the granted folder does not follow a link at its last step.
- **No symbolic link leads out.** A symbolic link with an absolute target is refused, in granted folders and in mounts alike. A relative path that would resolve outside a grant is refused. FIFOs, device nodes, and other special files are refused when opened. A hard link is not a path. It is the file itself, and a grant serves it as part of the folder.
- **Writes to a mount wait for the program to exit.** A writable mount holds the writes to each file the program has open. When the program exits, with any exit status, those writes reach your provider. A stop at a limit, a cancel, or a trap throws them away. A file the program closed before the stop has already reached the provider. A new folder, a removal, and a rename reach it at once.
- **Writes to a grant are immediate.** A writable grant writes each change to your disk as the program makes it. A stop does not undo them.
- **A writable grant can plant code.** A writable grant lets the program change any file in that folder. If your own process later loads code from the folder, such as your Python's `site-packages` or a folder on `sys.path`, the program can plant code that your process runs. wasiverse allows such a grant, since you chose the folder.
- **No shared path, and no writable way around a read-only grant.** Two grants or mounts at the same sandbox path are refused before the run starts. So is a read-only grant whose folder is the folder of a writable grant or inside it, and a writable grant that reaches the store, the folder where wasiverse keeps its programs, or a compile cache. A read-only grant of the store is allowed. No grant may be the temporary folder this process uses, where private roots are made, nor a private root made there or a folder inside one, except the call's own. No writable grant may be a folder above that temporary folder. Any other folder inside it may be granted.
- **A read-only grant above the temporary folder shows other runs' roots.** A read-only grant of a folder that holds the temporary folder, such as `/` or your home folder, is allowed. It shows the program the private roots of your user's other runs there. Hiding them inside any grant is planned. The rule covers only the temporary folder of the process that makes the call. Other users' roots are closed to you by their mode, not by this rule.

## Imports From Your Folders

Python can import a module from two kinds of file. A `.py` file is source, the code a person reads. A `.pyc` file is bytecode, compiled from source and kept beside it in `__pycache__`. Python runs a `.pyc` without checking that it came from the `.py` beside it. A `.pyc` can hold different code from its source. A reviewer who reads the `.py` would then approve code that never runs.

`local_imports` lets a Python script import the files beside it. With it on, wasiverse reads code from a program's own folders as source alone. The code that runs is the code a reader sees. With it off, the script's own folder is not on the import path.

The rules in full:

- With `local_imports` off, the one exception is a script that is itself a folder or a zip. It runs with itself first on the path and is read with its bytecode files, as CPython reads it.
- With `local_imports` on, every folder outside the import path the run started with, and outside the folders under those entries, is read from `.py` source alone. That covers the program's folder, its packages, a script that is a folder, and a folder the program adds to `sys.path` itself.
- A bytecode file in `__pycache__`, or a lone `.pyc`, in such a folder is never loaded. A module kept only as a `.pyc` there does not import.
- The standard library, the `import_path` entries, and the folders under them are read as before, bytecode included.
- A zip archive is one file and is read as CPython reads it.
- The program writes no bytecode.

The sandbox, the limits, and the grants are the same with the switch on or off. Turn it on only where whoever names the program may trust the files in its folder.

## A Call's Environment

A run's environment is part of its program. `PERL5LIB`, `PERLLIB`, and `PERL5OPT` load Perl code, and `HOME` names a folder that jq searches for modules. An application that passes a caller's variables to a run passes these with them.

## Limits

Every run has limits, enforced in Rust.

- **Fuel and time limits.** Wasmtime counts instructions as fuel and stops a runaway loop at an exact count. A time limit is enforced by stopping the program, even while it sleeps or waits on a tool. A WebAssembly file with a `start` function has its fuel set before that function runs.
- **Memory, output, and files.** Each program's memory is capped by a limiter that refuses growth past `max_memory_bytes`. Standard output and standard error are each kept up to `max_output_bytes`, from the start or from the end. File calls and open files are counted exactly.
- **Repeatable runs.** A determinism setting replaces the random bytes and clocks a program sees with a seeded ChaCha20 stream and virtual clocks. It can also sort folder listings, normalize file times, and make NaN values the same on every processor. A run with the same seed and the same input then behaves the same way.

## Downloads and the Cache

- **Pinned digests.** Every file of every program is pinned by SHA-256 in the catalog built into each package. A download is checked against its pin before it enters the store. A run checks the program's files against their pins again before it starts, and refuses a file that changed.
- **The cache folder is the boundary.** A compiled program is native code, and wasiverse runs what it finds in the cache without checking what that code does. So only you and an administrator may write the cache folder, and wasiverse writes it in two ways only: it compiles a program whose SHA-256 it has just checked, or it installs a download that the built-in catalog pins. Anyone who can write the folder can run code as you.
- **A private cache.** Compiled programs are loaded only from a private folder that belongs to your user, and wasiverse checks that the folder is not a link and that no one else can write it. On Linux and macOS, no one else may read it either. A folder that fails the check is not used, and each program is compiled in memory. The command prints one warning line that says so. A compiled program runs only as the program it was compiled from. Beside each one it compiles or downloads, wasiverse writes a record of the program and of the file it wrote. By default, a file put under a program's name in any other way, such as by a copy, is not loaded, and the program is compiled again. `wasiverse compile --out` refuses a path inside any cache folder it knows, however the path is spelled. Unless you trust copied caches, a compiled program enters the cache only when wasiverse compiled it, or when a download brought one the built-in catalog pins. A catalog file you supply puts none there, in any cache. A module you pass to `run_wasm` is compiled in memory and never written to disk.
- **A copied cache.** By default, a cache copied from another folder or another host is not used, and each program is compiled again. The records came with the copy, so they cannot say who made it. You turn this on by name. It is `--trust-copied-cache` for `wasiverse run`, `trust_copied_cache=True` in Python's `Wasiverse()`, `trustCopiedCache: true` in Node's `new Wasiverse()`, and `trust_copied_cache` in Rust's `WasiverseOptions`. A copied file is then loaded when its bytes match the digest its record holds. A compiled program is native code. With this on, a copied cache is as trusted as a program you run, so copy only a cache you made, from a place only you can write.
- **Release checks.** Each release builds the programs from pinned sources on Linux x86-64. It builds each program other than Python twice and requires the same bytes from both builds. It runs the download checks and the programs' own test suites before it publishes anything. Every release file carries a GitHub build attestation. After it publishes, the release reads back PyPI's PEP 740 provenance, npm's SLSA provenance and SHA-512 integrity, and the exact SHA-256 of each crate on crates.io, which must match the attested file.

## What the Sandbox Does Not Guard

The sandbox is a wall between the program and your application. Everything above holds the program on its side. Some things stand on your side of the wall, where the sandbox cannot guard them. This section names each one and says what wasiverse does and does not do there.

- **The code that builds the wall.** Wasmtime and wasiverse's own WASI layer are the trusted base. Wasmtime runs every instruction the program runs, and the WASI layer answers every file call it makes. A bug in either one is a way out.
- **The compile of a file of your own.** A WebAssembly file you pass to `run_wasm` or `wasiverse run --wasm` is compiled before it runs, and the time limit, the memory limit, and a cancel do not stop the compile. `max_wasm_bytes` refuses a file over 128 MiB by default. `max_wasm_function_cost` refuses a function whose estimated compile cost, computed from its shape, is over 1,000 by default. They refuse files and functions whose shape is known to make the compiler's cost grow far faster than the file. They are a guard against known shapes and bound no compile's time or memory, and the estimate's formula may change between releases. One function under the default has taken nearly 4 GiB to compile. A whole file is not bounded either. Its functions compile side by side, so their memory adds up across the processor's cores. A file of 100 KB whose functions were each under the default passed 6.3 GiB in 1.8 seconds. A typical file of 1 MB took 58 seconds of processor time and 2.3 GiB. Nothing bounds a file's processor time, so a hostile file at the default `max_wasm_bytes` of 128 MiB can take hours of it. The compile's time counts against the time limit once the compile ends, and a compile that uses all of it ends the call as a timeout with none of the program run. A large function of generated code may be refused. Raise `max_wasm_function_cost` for a file you trust. To compile a file you do not trust, set `max_wasm_bytes` low, and compile in a process whose memory and time the operating system limits. On Linux that is a container's memory limit, or a cgroup's through `systemd-run --user --scope -p MemoryMax=4G -p MemorySwapMax=0` (or as root, without `--user`). Without `MemorySwapMax=0` the compile swaps at the limit instead of ending. On macOS, which refuses `ulimit -v`, it is a container or a virtual machine. On Windows it is a job object with a process memory limit. Limit the time from outside too, for example with the `timeout` command. A program from a catalog of your own, such as one `--catalog` names, is compiled with no compile limit, so name only a catalog you trust.
- **Clocks.** By default a program reads your machine's real clocks. It can time its own work with them. A `determinism` setting gives it virtual clocks instead. A virtual clock does not date files. A file's times stay your machine's, and a program that stamps a file with the current time stamps your machine's time. Normalizing file times gives every file one fixed time instead.
- **Your machine's memory.** Each run, and each open session, may hold up to its memory limit, 1 GiB by default. A pool limits how many runs share its slots. No library pools unless you turn `pooling` on. Nothing limits how many sessions you open, or how many runs start outside a pool. An idle session keeps its memory for 15 minutes by default. A timer then ends it, in every library.
- **Output and tool buffers.** Each output stream is held in your process up to `max_output_bytes`. With no output limit, all of it is held. Tool requests are held up to `max_tool_request_bytes` in a run, and one tool answer up to 16 MiB.
- **Your disk.** Nothing limits the bytes a program writes to a writable grant. A write counts one file call for each 64 KiB it moves. One call can still set a file's size, to 10 GiB or more.
- **Your tools.** A tool runs in your application, with your application's rights. The schema checks an argument's shape, such as a string or an integer, and not its meaning. A path, an address, or an amount that fits the schema still needs your check. A tool's return value goes back into the program, and from there it often reaches a model. Text a tool fetched from elsewhere can carry instructions aimed at that model. A gate that fails with an error of its own denies the call. It fails closed.
- **A tool still running at the time limit.** When the time limit passes during a tool call, the program stops and your function does not. In Python and Rust the function runs on in its own thread until it returns, and its result is dropped. In an async Node run, wasiverse stops waiting for the promise, and the promise runs on. While 4 such calls are still running in one run or session, in any library, the next tool call is answered as timed out at once. A sync Node run calls the tool on the JavaScript thread and cannot stop it.
- **Links in granted folders.** A hard link is the file itself, wherever else it is linked. A grant serves a hard-linked file, and a writable grant changes it in every place it is linked. A program can also make a symbolic link in a writable folder, with a relative target such as `../secret.txt`. The sandbox refuses to follow it out. The link stays on your disk, and your own code may follow it later.
- **Snapshot files.** A snapshot holds the program's whole memory. `Snapshot.load` checks that the file is a regular file, not a link, owned by you, and writable by no one else. It checks the format, the size, and a SHA-256 digest of the memory that the file itself carries. A session started from it checks that the snapshot names the downloaded program's files. The digest finds a damaged file. It does not prove who wrote the file. Anyone who can write the file can write a new digest too. A changed snapshot can make the program do anything the program can do, with the grants, mounts, and tools of the session it starts.
- **Mount providers.** A provider is your code, and it runs in your application. wasiverse resolves each path before a provider sees it. The path is inside the mount, with no `.` or `..` part and no doubled slash. A symbolic link's target is passed as the program wrote it, and it may hold `..` or begin with `/`.
- **Random numbers.** By default a program's random bytes come from your operating system's random source. A `determinism` seed replaces them with a ChaCha20 stream, and two runs with the same seed draw the same bytes. A fork of a snapshot copies its memory, random state included. Each fork reseeds Python's `random` and NumPy's global generator, JavaScript's `Math.random`, and Perl's `rand`. A generator object made before the snapshot, such as `random.Random()`, is copied with its state, and every fork draws the same numbers from it. Python's string hash seed is fixed. `secrets` and `os.urandom` read fresh bytes on every call. Forks under the same `determinism` seed draw the same numbers.
- **Where trust in a download starts.** The pins are built into the package you installed. They are as trustworthy as that package and the registry it came from. A mirror named by `WASIVERSE_BASE_URL` is still checked against the pins. Two install routes check less. The install script's `--allow-unverified-mirror` trusts a mirror's own `SHA256SUMS`, and `cargo binstall` checks no attestation.

## What You Must Still Do

The wall holds the program. These steps guard what stands on your side of it.

- **Set limits for your load.** Fuel has no limit by default, the time limit is 60 seconds, and memory is 1 GiB. Choose each for the work you expect. Limit how many runs and sessions you start at once, and close each session when its conversation ends.
- **Grant the least.** Grant the smallest folder that does the job, read-only where you can. Check that a granted folder holds no hard link to a file outside it.
- **Give writes a place that can fill.** Nothing limits the bytes a program writes under a writable grant. Put the grant on a volume with a quota, or check its size after each run. Treat what a program leaves there as untrusted. Open its files with a call that does not follow symbolic links.
- **Treat each tool as a way into your application.** Check what each argument means. Put your policy in a gate. Give a tool a timeout, and write it so that it can stop on its own. wasiverse cannot stop it for you.
- **Treat what comes out as untrusted.** A program's output, its files, and a tool's answer are text a model or a person will read. Check them before they act on anything.
- **Keep snapshots where only you can write.** A snapshot file carries no signature. Load only a snapshot your own service wrote, and keep it where no one else can write.
- **Draw secrets fresh in each copy.** A generator object made before a snapshot repeats its numbers in every session started from it. `os.urandom`, `secrets`, and the `random` module's own functions do not repeat.
- **Pass only the environment a program needs.** [A Call's Environment](#a-calls-environment) names the variables that load code.
- **Keep wasiverse up to date.** Only the newest release is supported.

[Running in Production](production.md) gathers these steps with a starting set of limits.

## Reporting a Vulnerability

A way out of the sandbox, or around one of its limits, is a vulnerability. Report it privately, as the [security policy](https://github.com/ClayGendron/wasiverse/security/policy) describes.

## In One Line

A program can call only the functions wasiverse supplies, reach only the folders you grant, and use only the resources you allow, and every file it runs was checked against a pinned digest. What the program's output, files, and tool calls then do in your application is yours to guard.
