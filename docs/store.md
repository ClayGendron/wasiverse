# The Store and the Cache

wasiverse keeps two folders on your machine. The store holds the programs as they were downloaded. The cache holds each program compiled to your processor's machine code. This page lists where each one is, what names another, and the environment variables wasiverse reads.

## The Store

A program's files are not part of any package. `download` fetches them, checks each one against the SHA-256 its release pins, and keeps them in the store. A download waits at most 30 seconds to connect, and 60 seconds for the server's answer. Then a file's bytes have 76 seconds to arrive, and one second more for each 64 KiB the file holds, or the download fails. A file that is sent on from server to server has 90 seconds more than its bytes do for all of it. So a program's download ends within the time of its files together. Each file is written beside its place under another name, and moved into place only once its pin matches, so a download that fails leaves no partial file in the store. A run only reads the store, so a store the process cannot write still works. A run never downloads. The command does, the first time it runs a program, unless downloads are turned off.

The command and every library share one store. A program one of them downloaded is found by the others with no request.

| | Linux | macOS | Windows |
|---|---|---|---|
| The store | `~/.local/share/wasiverse/store` | `~/Library/Application Support/wasiverse/store` | `%LOCALAPPDATA%\wasiverse\store` |

On Linux, `XDG_DATA_HOME` moves the store as it moves other programs' folders. `WASIVERSE_STORE` names another store, in every library and in the command.

| | Names the store |
|---|---|
| Python | `Wasiverse(store=...)` |
| Node and Bun | `new Wasiverse({ store })` |
| Rust | The `store` field of `WasiverseOptions`, and `Wasiverse::default_store_folder()` returns the folder used when none is named |
| The command | `--store <path>` |

No writable grant may reach the store. One that does is refused before the program starts.

## The Cache

The first run of a program in a process compiles it to machine code. The cache keeps what was compiled, so a later process loads it instead. `download` puts a compiled program there when the release carries one for your platform. A release carries them for Linux, macOS, and Windows on x86-64 and aarch64. On another platform, `wasiverse download --compile` compiles each program into the cache at download time, so the first run compiles nothing.

| | Linux | macOS | Windows |
|---|---|---|---|
| The cache | `~/.cache/wasiverse` | `~/Library/Caches/wasiverse` | `%LOCALAPPDATA%\wasiverse\cache` |

On Linux, `XDG_CACHE_HOME` moves the cache. `WASIVERSE_CACHE` names another cache.

| | Names the cache | Keeps no cache |
|---|---|---|
| Python | `Wasiverse(cache_dir=...)` | `Wasiverse(disable_cache=True)` |
| Node and Bun | `new Wasiverse({ cacheDir })` | `new Wasiverse({ disableCache: true })` |
| Rust | The `cache` field of `WasiverseOptions`, set to `Cache::Folder(path)`, and `Wasiverse::default_cache_folder()` returns the folder used when none is named | `Cache::Off` |
| The command | `--cache-dir <path>`, or `--system-cache` for the shared one | |

With no cache, each process compiles each program at its first use.

A compiled program wasiverse wrote to the cache runs only as the program it was compiled from. [Downloads and the Cache](security.md#downloads-and-the-cache) says what is checked at a start and what `wasiverse verify --cache` checks. An entry left by an earlier version of wasiverse is compiled again once, with no warning.

### A Private Cache

The cache must be private. Its files are machine code that your process loads and runs. Anyone who could write them could run code as your process. wasiverse loads the cache only from a folder that belongs to the user the process runs as and that no other user can write. On Linux and macOS no other user may read it either. Its mode is `0700`, with no access control list, and each folder above it is closed to writes by other users. When the path has a link in it, so is each folder on the way to the link. On Windows its access list may let only that user, SYSTEM, and the Administrators group write it, and each folder above it must be a real folder, not a link. An entry for OWNER RIGHTS counts as that user's, since the folder must belong to them. Python gives such an entry to a folder made by `tempfile.mkdtemp`. Another user may read it. wasiverse makes a new cache folder that way itself.

A cache that fails the check is not used. Each process then compiles every program again in memory, at its first run, and one warning says so.

| | The warning |
|---|---|
| Python | A `RuntimeWarning` whose message starts with `[cache]` |
| Node and Bun | A `WasiverseWarning` with the code `WASIVERSE_CACHE_NOT_USED`, at the first refusal |
| Rust | Each message passes to the function you give `Wasiverse::on_cache_warning` |
| The command | One line on standard error that names the folder |

A container built as one user and run as another meets this warning. Download as the user the process runs as. [Run in Production](production.md#the-store-and-the-cache) shows the check in Python.

A cache copied from another folder or another host is not used by default either. Each program is compiled again, and the warning says that the copy was refused. `trust_copied_cache=True` in Python's `Wasiverse()`, `trustCopiedCache: true` in Node's `new Wasiverse()`, `trust_copied_cache` in Rust's `WasiverseOptions`, and `--trust-copied-cache` for `wasiverse run` load such a copy. A compiled program is native code, so copy only a cache you made, from a place only you can write. [A copied cache](security.md#downloads-and-the-cache) says what this trusts.

### The System Cache

The command's `--system-cache` uses a cache that an administrator fills and others may read. It is `/usr/local/share/wasiverse/cache` on Linux and macOS, and `%ProgramData%\wasiverse\cache` on Windows. On Linux and macOS, it must belong to root, and no other user may write it. On Windows it may belong to SYSTEM or the Administrators group, and only they and the user may write it.

## Environment Variables

| Variable | What it does |
|---|---|
| `WASIVERSE_STORE` | Names another store |
| `WASIVERSE_CACHE` | Names another cache |
| `WASIVERSE_BASE_URL` | Names a mirror for every download. It must be `https://`, or `http://` on a loopback address |
| `WASIVERSE_NO_DOWNLOAD` | Set to any value but `0`, it stops the command from downloading a program at its first run. A missing program then exits with status 3 |
| `WASIVERSE_INSTALL_DIR` | Names the folder the install script installs into |
| `WASIVERSE_INSTALL_BASE_URL` | Names a mirror for the install script |
| `XDG_DATA_HOME`, `XDG_CACHE_HOME` | On Linux, move the default store and cache |

An empty variable counts as unset. A program in the sandbox sees none of these variables. It sees only the variables you give it.
