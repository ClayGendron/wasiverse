# How It Works

You call `run("python", ["-c", code])`, and a moment later you have the program's output. In between, a full Python interpreter ran code you may never have read, inside your own application's process. It could not read your files, reach the network, or use more than you allowed. This page follows one run from start to end to show why.

## A Program on Your Machine

Start with a program you already know. Python on your laptop is machine code for your processor. It can add numbers and move bytes around in memory on its own. It cannot read a file on its own.

To read a file, a program asks the operating system. The request is a system call, such as "open this path". The operating system checks that your user account may read the file, opens it, and hands back the bytes. Every file, every network connection, and every new process goes through calls like this one.

The operating system checks the user, not the program. Any program you start can read every file you can read, connect to any server, and start other programs. When the code comes from an AI model, that is more than you want to give it.

## WebAssembly

WebAssembly is an instruction format. Like your processor's machine code, it is a list of simple steps, such as "add these two numbers" or "load four bytes from this address". Unlike machine code, no processor runs it directly. It was designed for web browsers, which run code from any website and must keep that code away from everything else on the machine.

A compiler can target WebAssembly the way it targets a processor. Each program in wasiverse is C, C++, or Rust source compiled to one `.wasm` file. Python is CPython's C source compiled together with the native parts of NumPy, pandas, SciPy, and its other packages.

wasiverse runs these files with Wasmtime, a WebAssembly runtime. Wasmtime translates a program into your processor's machine code before it runs. Each release has already made that translation for the platforms wasiverse ships for, and a download brings it with the program. On any other platform, the first run makes the translation and keeps it in a cache for later runs. [Compiled Ahead of Time](#compiled-ahead-of-time) says more. Wasmtime runs inside your application's process. There is no second operating system, no container, and no service to call.

Three rules of WebAssembly do the work of containing a program.

1. **A program has its own memory.** A WebAssembly program sees one block of memory, numbered from zero. Every read and write is checked to fall inside that block. Your application's memory is not in it, and no instruction can name an address outside it.
2. **A program cannot make a system call.** WebAssembly has no instruction that asks the operating system for anything. On its own, a program can only compute.
3. **A program reaches out only through imports.** A program lists the functions it needs from outside, its imports. The runtime must supply every one before the program starts. Calling an import is the only way a program can affect anything beyond its own memory.

The third rule is the one that matters most. Whoever supplies the imports decides what the program can do. In wasiverse, that is wasiverse.

## WASI

CPython's C source was written for an operating system. It calls functions such as `open`, `read`, and `clock_gettime`. A WebAssembly program needs imports that stand in for those calls.

WASI, the WebAssembly System Interface, is a standard set of such imports. It names functions for opening files, reading and writing them, reading a clock, and getting random bytes. Every program in wasiverse was compiled against WASI. Where CPython's C code calls `open`, the compiled program calls WASI's `path_open` import instead.

wasiverse supplies every WASI import itself, in its own Rust code. It does not hand them through to your operating system. Each import is a function that decides, call by call, what the program gets.

## Following One File Read

Follow one line of a program. A model writes `open("/data/sales.csv").read()`, and you run it with your `data` folder granted at `/data`. A grant is a folder on your machine that you let one run use, at a path you choose.

1. Python's `open` calls C's `open`. In the compiled program, that is a call to the `path_open` import, with the path written into the program's memory.
2. The call leaves the program and arrives in wasiverse. wasiverse reads the path out of the program's memory.
3. wasiverse looks for `/data` among this run's grants. It finds your `data` folder, which it opened before the program started.
4. It resolves `sales.csv` inside that folder. A `..` or a symbolic link that would climb out of the folder is refused, and so is a symbolic link to an absolute path.
5. It counts one file call against the run's limit, opens the file, and gives the program a small number that stands for it, a file descriptor.
6. Python then calls `read`, which is the `fd_read` import. wasiverse copies the file's bytes into the program's memory.

Now change the path to `/etc/passwd`. At step 3, no grant holds `/etc`. wasiverse answers that there is no such file, and Python raises `FileNotFoundError`. Your `/etc/passwd` was never opened. As far as the program can tell, it does not exist.

Change the call to a write. At step 3, wasiverse finds the grant, sees that it is read-only, and answers that the program has no permission. Python raises `PermissionError`, and your file is unchanged.

Every file call takes this path. The program never touches your disk. It asks wasiverse, and wasiverse answers from the grants you gave.

## Following One Tool Call

Follow `tools.send_reminder(email, 300)` from a program, a call to a tool that sends a payment reminder.

1. The program's `tools` module turns the call into a request, a small JSON object that names the tool and its arguments.
2. The request leaves the sandbox through the one import wasiverse gives a program for tools, and arrives in wasiverse.
3. wasiverse checks the request. It must be well formed, name a tool you offered, and carry arguments that match the tool's input schema. `amount` must be an integer, and `"a lot"` is refused before your function runs.
4. wasiverse asks your gate, if you gave one.
5. wasiverse calls your function with the checked arguments.
6. The return value goes back to the program as JSON, and `send_reminder` returns `"sent"`.

A failure at any step comes back to the program as an exception it can catch. [Offer Tools](tools.md) shows one.

### One Program, Many Calls

Agents commonly use tools one at a time. The model asks for one call, waits for the result, reads it, and asks for the next. Ten steps take ten round trips through the model.

With wasiverse, the model can write one program that calls every tool it needs, with loops and conditions between the calls. The program runs once. The model reads one result.

## The Network

WASI has calls for sending and receiving on a network socket. wasiverse answers each one with "not supported". There is no option that changes the answer.

A program that tries to connect sees an error from its own language. Python's `socket` module raises `OSError`, and `urllib` raises `URLError`. Nothing leaves your machine.

When a program needs data from the network, give it a tool. A tool is a function in your application that the program can call by name. It runs with your code's rules, and you see every call. [Offer Tools](tools.md) explains how.

## Why the Limits Are Exact

wasiverse can stop a program at an exact point, because every resource passes through a place wasiverse controls.

- **Compute.** Wasmtime counts the WebAssembly instructions a program runs. wasiverse calls the count fuel. You set how much fuel a run may use, and the program stops at the instruction that would pass it. Fuel measures work, not time. A run that reaches the limit stops with exactly that much fuel used, on a fast machine or a slow one. Some programs draw random bytes as they work, and the work can depend on the bytes they draw. Python's `import pandas` is one. Two runs of it used about 4,757,800,000 instructions each and differed by up to 200,000. `print(1)` draws none, and every run of it uses the same fuel. A `determinism` seed fixes the random bytes, and `import pandas` then uses the same fuel on every run. Without one, a run can stop at a slightly different point, and a run that finishes can use slightly different fuel.
- **Time.** A time limit is time on the clock. When it passes, wasiverse stops the program, even while it sleeps.
- **Memory.** A program's memory grows only when it asks for more, with one instruction. wasiverse refuses a request that would pass your limit. The program sees an allocation fail, as it would on a machine that is out of memory.
- **Output.** A program's output goes to wasiverse, not to a terminal. wasiverse keeps it up to your limit, drops the rest, and names the cut stream in the result's `truncated`.
- **Files.** Every file call is an import. wasiverse counts file calls and stops the program at the limit. It counts open files and fails the one open that would pass that limit.

A limit holds because it is checked at the only places the resource can be used. A program cannot go around the instruction count, the memory request, or the import call.

## When a Program Fails

A program can fail in two ways. It can exit with an error, as a Python script does when an exception goes uncaught. It can also be stopped. A limit or a cancel stops it, and so does a trap. A trap is a fault of the program's own, a point where WebAssembly refuses to go on, such as reading memory outside its block.

Either way, the program ends and your call returns a result. The result holds the exit code, the output, and, for a program that was stopped, why. A stopped program has no exit code, and `stopped` holds the reason, such as `"stack overflow"` or ``"wasm `unreachable` instruction executed"``. [Results and Errors](results.md#every-value-of-stopped) lists every reason. Your application keeps running, and its next call runs as usual. [When a Run Fails](when-a-run-fails.md) says how to read the result.

## Starting Quickly

CPython does a good deal of work before the first line of your code runs. wasiverse does that work once, when the Python program is built, and saves the program's memory as it stands afterward. That saved memory is a snapshot. Each run of Python starts from the snapshot, with the interpreter already up.

You can take snapshots of your own. A session keeps one interpreter alive across calls, and its snapshot lets a new session start with your imports and data already loaded. [Keep a Session](sessions.md) shows how.

## Compiled Ahead of Time

Each release compiles every program to native code for six platforms, Linux, macOS, and Windows, each on x86-64 and aarch64. The compiled programs are pinned in the catalog beside the programs. On those platforms, a download includes the compiled program, and the first run compiles nothing. On another platform, which only the Rust crate and `cargo install` reach, the first run compiles the program and keeps the result in a private cache. `wasiverse download --compile` does that work at download time instead.

## Why Programs Are Downloaded

A program's files are not part of any package. The packages for Python, Node, and Rust hold no program. Every library and the command share one copy of each program, in the store. Each file is pinned by its SHA-256 in the package you installed, so a download is checked before it is kept. A run only reads the store and never downloads. [The Store and the Cache](store.md) says where the files are kept.

## In One Line

A program in wasiverse is WebAssembly that computes in its own memory and reaches the world only through calls that wasiverse answers, each against your grants and limits.
