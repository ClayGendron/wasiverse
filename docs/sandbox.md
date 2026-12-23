# Grants and Limits

A program in wasiverse starts with nothing. It has no files, no network, and no way to start another program. You give it the folders it may use, and you set the limits it stops at. This page covers each of those, and what a program sees when it reaches one.

The examples are in Python. Node, Bun, and Rust take the same grants and limits under their own names, listed in the table at the end of this page. [How It Works](how-it-works.md) explains why the sandbox holds.

## Grants

A grant gives a program one folder from your machine, at a path you choose inside the sandbox. The folder is read-only unless you make it writable.

The program has its own file tree, and the grants are the only folders in it. A path that no grant holds does not exist for the program. It is not hidden or refused. It is not there.

This program tries five things. It reads and writes in two granted folders, reads a file from your machine that it was not given, and opens a web address.

```python
from pathlib import Path

from wasiverse import Grant, run

# make one folder to read from and one to write to
Path("data").mkdir(exist_ok=True)
Path("data/sales.csv").write_text("region,amount\neast,165\nwest,80\n")
Path("out").mkdir(exist_ok=True)

code = """
import urllib.request

def attempt(label, action):
    try:
        action()
        print(label, "-> allowed")
    except OSError as error:
        print(label, "->", type(error).__name__)

attempt("read /data", lambda: open("/data/sales.csv").read())
attempt("write /data", lambda: open("/data/sales.csv", "w"))
attempt("write /out", lambda: open("/out/report.txt", "w").write("done"))
attempt("read /etc/passwd", lambda: open("/etc/passwd").read())
attempt("open a URL", lambda: urllib.request.urlopen("https://example.com"))
"""

# data is read-only, out is writable
grants = [Grant("data", "/data"), Grant("out", "/out", writable=True)]
done = run("python", ["-c", code], grants=grants)
print(done.stdout.decode(), end="")
```

```text
read /data -> allowed
write /data -> PermissionError
write /out -> allowed
read /etc/passwd -> FileNotFoundError
open a URL -> URLError
```

After the run, `out/report.txt` is on your machine and `data/sales.csv` is unchanged. A program's `chmod` returns without an error and changes nothing, because a program has no call that sets permissions. A file's change time, `st_ctime` in Python, is when anything about it last changed, as Linux and macOS keep it. On Windows it is when its bytes last changed.

An append goes to the end of the file as one step, 64 KiB at a time. So two runs that append to one log at once, each a line at a write, both keep every line.

A grant's first path is the folder on your machine, its `host_path`. The second is where the program sees it, its `sandbox_path`, which must be absolute. It may not be `/`, and no part of it may be empty, `.`, or `..`.

A read-only grant is a promise that the program cannot change those files. Two grants can break that promise when they name the same files. Say you grant `data` read-only at `/data`, and the folder that holds `data` writable at `/work`. The program cannot write `/data/sales.csv`. It can write `/work/data/sales.csv`, which is the same file. wasiverse refuses such a pair before the run starts. A read-only grant may not be the folder of a writable grant, or a folder inside it. Two grants may not share a `sandbox_path` either.

A symbolic link inside a granted folder cannot lead out of it. A symbolic link that points outside the folder, or to an absolute path, is refused, and so is a path whose `..` would climb above the grant. The program sees `PermissionError`. Inside a grant, `..` works as on Linux. It climbs out of a folder. After a link, it climbs from where the link leads. After a file it is `NotADirectoryError`, and after a missing name `FileNotFoundError`. A name that ends in `/` names a folder. Creating a file by such a name, in a folder that exists, raises `IsADirectoryError`, even when nothing by that name is there yet. A hard link is the file it names, wherever else that file is linked. A grant serves it as it serves any other file in the folder.

## The Working Directory

A program starts at `/` unless you name another folder with `cwd`. The folder must be one that a grant serves. The program reads it as `PWD`, and every program in the catalog enters it before anything else. A relative name such as `sales.csv` is then read there. [Give a Program Files](files.md#grant-a-folder) shows a run that starts in a granted folder.

A folder that does not exist ends the run with exit status 125 and one line on standard error that names the folder.

## A Folder as `/`

A program's `/` holds only the folders you grant or mount. A program that writes a temporary file to `/tmp` then fails, because there is no `/tmp`. `root` gives the program a writable folder as its `/`.

- `True` makes a new private folder, readable only by your user, with an empty `tmp`. It is removed when the run or the session ends. It is the `root` folder inside a folder of its own in your system's temporary folder, whose name starts with `wasiverse-root-`. Beside `root` is a lock file, which the process holds for as long as the root is in use.
- A path uses that folder of yours, writable. The folders on that path that do not exist yet are made, for your user alone on Linux and macOS. Each is made inside the folder before it, as the check of the grants saw that folder. A name that something else took between the check and the making is refused, unless what is there is a folder of your user's alone. A link, a file, or another user's folder there ends the call before the program starts.

A private root has no limit on its size. A program can fill the disk that holds your temporary folder, as it can fill the disk of any writable grant. Where that matters, point `TMPDIR` at a disk or a volume with a size of its own.

A process that is killed cannot remove its root, which may hold what the program wrote. The operating system lets go of its lock when it ends. A later call that makes a private root, in any process of your user's that uses the same temporary folder, sweeps for such folders. It removes them on a thread of its own, so the call does not wait.

- **What a sweep reads.** A sweep reads at most the first 65,536 entries of the temporary folder. It checks at most 16 roots among them. A root past those may never be found.
- **What it removes.** It claims at most two roots. Taking a root's lock proves no process uses it. A removal that is cut short, as when its process ends first, keeps the folder's lock file, and a later sweep finishes it.
- **Where locks are trusted.** wasiverse trusts a lock only on a local filesystem known to keep locks for every process. On Linux these are tmpfs, ramfs, ext2, ext3, ext4, XFS, Btrfs, F2FS, ZFS, and overlay. On macOS they are APFS and HFS+. On Windows it is a fixed drive. The drive is the one the temporary folder is really on, with links and junctions on the way resolved. A network filesystem, or one a program serves, as FUSE does, may report a lock as taken without keeping it, so a root there is never removed this way. On Linux and macOS a lock is also trusted only by a process under the same boot of the same kernel.
- **What it never removes.** A sweep never removes a folder whose lock it cannot take or read, one that is a link, one that is not your user's alone, or one whose `root` is not a folder. It never enters a filesystem mounted inside a root. It stops there and leaves that root as it is. Three kinds of root are never swept. One is on a filesystem not named above. One was left before the machine restarted. One belonged to a process killed between making the folder and locking it.

The temporary folder this process uses is guarded, since private roots are made there. It is `TMPDIR`, or the system's own folder when `TMPDIR` is not set, and `TEMP` on Windows. No grant may be that folder, read-only or writable, and no root may be it. No grant may be a private root made there, or a folder inside one, except the call's own. No writable grant and no root may hold it. Through such a folder, a program could change or remove the roots. A read-only grant of a folder above it, such as `/` or your home folder, is allowed. It shows the program every other file it holds, but no private root. A name that starts with `wasiverse-root-`, in any case, is missing from each listing in that grant, and a path to one, or a link that leads to one, is not found. Any other folder inside the temporary folder may be granted as usual.

The rule covers only this process's temporary folder. A process with another `TMPDIR` may grant the folder where this one makes its roots. Other users cannot open your roots at all, since each is for your user alone.

Grants and mounts sit on top of the root at their own paths. A grant or a mount inside a grant sits on top of that grant in the same way. It does not hide what the grant holds beneath it. A link in the grant to that folder still reaches the grant's files there, and so does another spelling of its name on a disk that ignores case, or its short name on Windows. To keep the program out of a folder, leave it out of the grant. The root is checked as a writable grant is. A read-only grant of a folder inside it is refused, because the program could change that folder through `/`. In Python and Node the option is `root`, `True` or a path. In Rust it is `root: Some(Root::Private)` or `Some(Root::Folder(path))`.

## Mounts

A mount is a folder whose files come from your code instead of your disk. You write a provider, an object of yours that answers the program's file calls. The program sees its answers as files. A mount can serve records from a database as files, or keep what a program writes in memory for you to read after the run. The [Python](python.md) page lists the calls a provider answers.

A provider that serves a mount by path answers the same calls in Python and in Node, in the same order.

- An open reads the file with `read` alone. A folder open, an open that must create a new file, and an open that empties a file ask `stat` of it first.
- An open that creates a file or empties it writes the empty file at once, with `write` and no bytes. The program finds the file by its path, and sees it emptied, as on a disk.
- A call that Linux refuses reaches no method that changes anything, `write`, `mkdir`, `remove`, `rmdir`, or `rename`, and the program gets Linux's errno. To learn it, each call first asks `stat`, and `list` where emptiness counts. A file's folder is asked about only when it is not the mount's root, and only when the file is not there.
  - An open that creates a file asks `stat` of its folder. A missing folder is ENOENT, and a file there is ENOTDIR. An open that empties a folder is EISDIR.
  - A lookup that fails with any errno but ENOENT, such as EACCES, fails the call with that errno, and nothing is written. Linux fails a call on a path it may not look up the same way. So a provider whose `stat` refuses a path refuses a create or an emptying open there too, even where its `write` would take the path.
  - `mkdir` asks `stat` of the path, and of its folder where the path is missing. A path that is there is EEXIST.
  - `remove` asks `stat` of the path. A folder is EISDIR, and a missing path is ENOENT, or ENOTDIR where its folder is a file.
  - `rmdir` asks `stat` of the path and `list` of it. A file is ENOTDIR, and a folder that holds anything ENOTEMPTY.
  - `rename` asks `stat` of both paths. Where the new one is missing, it asks `stat` of its folder, unless that is the old one's folder too. A file onto a folder is EISDIR, a folder onto a file ENOTDIR, and a folder onto a folder asks `list` of it, which must be empty or the rename is ENOTEMPTY. A rename onto a folder that holds the old path is ENOTEMPTY too. Where the old path is missing, `stat` of both folders tells ENOENT from ENOTDIR. A rename onto itself does nothing and calls no `rename`.
- The program's other writes to a file are held in your process's memory. They reach `write` when the program closes the file or syncs it. Those to a file still open reach it when the program exits, with any status, or when a session's turn ends.
- A file renamed while open takes its writes to its new name. A file removed while open is not written back. A folder removed while open lists as missing, with ENOENT, and your provider is not asked.
- Each open of a file holds its own copy of the file's bytes, as they were at the open. A write through one open file is not seen through another, even after an open that empties the file, until the file is opened again. Each open file hands its writes over at its own close, so the last close decides what the file holds.
- A file's inode number is a 53-bit hash of the path the program first saw it at, the same in Python and Node. Two files share a number only by a chance of one in 2^53. A file keeps its number when it is renamed, and when a folder above it is, open or not. The one exception takes more than 2,000 folders, each made inside the last one and then moved to that one's place. A file made there gets a new number when it is renamed. A new file at the old path gets a new number. So does a file made where an open one was removed, and the open one keeps its own. No two files the program can see are given one number by a rename.
- A `stat` answers three things, in Python's `Stat(kind, size, mtime_ns)` and Node's `{ kind, size, mtimeNs }`. The kind, `"file"` or `"dir"`, must be given, and a stat with none is a fault. The size and the time it was changed, in nanoseconds since 1970, are 0 when left out. The adapter makes the rest. It gives the inode number above, one link, since a provider serves no links, and the time as the access and change times too. A size past 2^63 - 1 is a fault, since a program reads a size as a signed number.
- A name with a colon, a backslash, or a NUL is refused with EINVAL, and your code is not asked. So is a name Windows reads as a device, and a name that ends in a dot or a space. The devices are `CON`, `PRN`, `AUX`, `NUL`, `CONIN$`, `CONOUT$`, and `COM` or `LPT` with one digit from 0 to 9 or a superscript one, two, or three, with or without an extension, so `aux.py`, `con.py`, and `nul.txt` are refused too. The match ignores case, and takes a letter of another alphabet for the one it is written as in upper case.
  - This holds for every mount your code serves, by path or by handle, in Python, Node, and Rust, and on every host, Linux and macOS too.
  - The reason is a provider that joins a path onto a folder of its own. On Windows a colon names a drive or a stream, a device name opens the device, and a last dot or space is dropped. Each would take the path out of that folder, or to another file. Windows' other reserved characters, such as `<`, `>`, `?`, and `*`, are not on the list. Windows fails a name that holds one with an error, so it cannot lead a path anywhere else.
  - On a mount your code serves, the rule holds for the target of a link the program makes too. A provider that stores a link as a real link on a host might read its target as a host path, and a colon or a backslash names another place there. A grant and a memory mount take such a target, since they keep it as text.
  - Your code must never resolve a link's target against a folder of its own, by either rule. A target that starts with `/` or holds `..` reaches it as the program wrote it.
  - A short name such as `PROGRA~1`, which Windows keeps as a second name for a long one, is not refused, so a provider that allows or refuses by name must know that one file can have two names.
  - A folder you grant refuses the same names on Windows alone, except for a backslash. Elsewhere a name with a colon, a device's name, or a last dot or space is an ordinary name of your files. A backslash in a path is refused with EINVAL in every folder on every system, so a program behaves the same on each. A file of yours whose name holds one is listed, and the program cannot open it.
  - A name your `list` gives with one of them is listed, and the program cannot open it. The root of a mount is a folder, and a `stat` that calls it a file is a fault.
- A stop at a limit, a cancel, or a trap throws away the writes not yet handed over. It leaves what your provider already has, such as an emptied file or a new empty one. The record names each file whose writes were thrown away.
- Setting a file's times succeeds where `stat` finds the file, and changes nothing, since a provider keeps no times. Reading a link asks `stat`, and fails with EINVAL where the path exists, since a provider serves no links.
- An error your code raises or throws that names an errno, EIO among them, is the program's answer. The errnos are the 23 that `Errno` names, EBADF and ELOOP among them, the same in Python and Node. Any other error is a fault, and the program gets EIO.
- Returning an `Errno` from any method, `stat`, `list`, and `read` among them, is the same as raising or throwing it, in Python and in Node. An `Errno` is a value of its own in both, so a string or text a method returns is never taken for one. A handle provider may return one from any method too. A path provider's `write`, `mkdir`, `remove`, `rmdir`, and `rename` return nothing, `None` in Python and `undefined` or `null` in Node, or an `Errno`. Any other value they return is a fault, and the program gets EIO, so it is never told of a change your provider may not have made. The change may still stand in your store, though the program was told it failed, and the fault's reason says so. A handle provider's methods follow the same rule, but `write`, which returns the count of bytes it wrote, as the table below says.
- A store that cannot rename, such as an object store, returns EXDEV from `rename`, as a disk does for a rename across two disks. A program's `os.rename` then fails with EXDEV, and Python's `shutil.move` copies the file and removes the old one instead.
- A run that blocks cannot wait. In Python, `run` refuses a provider with an `async def` method before any work, and a method that returns a coroutine there fails its call as a fault, with the coroutine closed. In Node, `run`, a session's `run`, and its `close()` fail the call of any function that returns a promise as a fault, and catch the promise's rejection, so it never ends your process. Any other object with a `then` function fails the same way, and its `then` is never called, since calling it may start the work it stands for.

[Provider Requests](provider-requests.md) lists every request a provider by handle answers, with its fields and its answers. Such a provider is asked to close an open file by the file's handle and `commit`. With `commit` it keeps the file's writes, and without it drops them. A close the end of a run or a session makes is asked the same way as the program's own, in Python, Node, and Rust, since a provider does the same for both.

A provider's `stat` answers `"dir"` for every folder its paths imply. A provider over a flat store, such as an object store with a key `/d/x.txt` and no key `/d`, must still answer `/d` as a folder. Otherwise a program's `..` out of `/d` and a `chdir` into it fail.

### Memory Sources

A memory source holds a mount's files in memory, with no code of yours: `MemorySource` in Python and Node, and `MountSource::Memory` in Rust. Its names are paths within the mount. One leading `/` is dropped, and so is a folder's one trailing `/`. A name the mount would lose, or that a program could never open, is refused with an error that names it: an empty name, one with an empty, `.`, or `..` part, a file's that ends in `/`, one with a NUL, a backslash, or a colon, one with a part longer than 255 bytes, two names of one file, and a file that another name makes a folder. Python and Node refuse these when the source is made, and Rust when the run or the session starts, since its source is a plain map. A name whose path in the sandbox, the mount's path and the name, is longer than 4,096 bytes is refused in all three when a run or a session starts with it mounted. A program opens and reads the longest names that hold: a part of 255 bytes, and a path of 4,096 bytes, however many folders deep. Python and Node refuse a lone surrogate, in a name or in text, when the source is made, since UTF-8 cannot hold one. Windows' device names, such as `CON`, and a name that ends in a dot or a space are kept, since a memory mount joins no name onto a host folder.

In Python, `files` is any mapping, and in Node a plain object, each of its own string keys a file, or a `Map` whose keys are strings. In both, `dirs` is any iterable of paths but a string. Node takes a `Map`, a plain object, or a `Uint8Array` from another realm, such as a `vm` context, as it takes its own, and refuses a `Uint8Array` whose memory was detached. A change to what you passed never reaches a mount. Python keeps a `bytes` value as it is, since it cannot change, and copies any other kind when the source is made. Node copies every kind then.

`max_staged_bytes` bounds the bytes the memory mounts of a run or a session hold together, read-only or writable, since wasiverse holds both in memory. Their starting files count, and so do the program's writes, which fail with EFBIG past the limit. Starting files that hold more than the limit, with those of the memory mounts before them, are refused before the run, as invalid options. A session's turns share the one limit. In Python and Node the same number also bounds, apart, the bytes the path providers' open files hold together in your process. So under a limit of N, the mounts can make the host hold N in the memory mounts and N more in the path providers' open files, beside your own copy of the memory files and the program's memory, which `max_memory_bytes` bounds. Names count against none of these. In Node the names of a memory source's files and folders do count toward the one string a run's options are sent in, as [Node and Bun](node.md) says. The names a program makes in the writable memory mounts have a bound of their own, the same number again and never less than 16 MiB. A file, a folder, or a link counts there for its name's bytes and 256 more, and a link for its target's bytes too. A call that would make a name past the bound fails with ENOSPC. The names a mount starts with do not count.

In Rust a zip mount is read from its archive as the program asks, so the archive's size does not matter. Leave the archive as it is while a run or a session uses it. What a zip mount holds in memory is the archive's list, about 400 bytes for each file and 150 for each folder, and each compressed file from its first open to its last close. The compressed files that are open count against `max_staged_bytes`, apart from the memory mounts, and an open that finds no room fails with ENOMEM. A file stored without compression is read where it lies, and holds nothing. The list counts against no limit, since its size follows from the archive you chose. Bound the size of an archive a stranger gives you. Its list takes at most about 50 times that size. An archive whose names hold more than 1,000 folders, and 16 more for each of its entries, is refused before the run. An archive that holds an encrypted file, or one compressed in a way wasiverse does not read, is refused before the run.

In Rust a run's memory files move into wasiverse, so their bytes are held once. A Rust session holds them twice: 64 MiB of files raise its peak by 128 MiB. In Python a one-shot run given `bytes` holds them twice at its start, yours and wasiverse's: 64 MiB of files raise the peak by 128 MiB. Given any other kind, or in a session, it holds them three times, 192 MiB for 64 MiB. In Node they reach wasiverse as base64 text, so a run's or a session's start holds about eleven and a half copies: 64 MiB of files raise the peak by about 730 MiB. That text must fit in one JavaScript string, with the files' names and folders and the run's stdin. So Node refuses a run, a session, or a turn that would send more than 535,822,312 characters, the longest string less 1 MiB for the other options, before any text is built. Its words give the size of each part. For memory files with short names and no stdin that is about 383 MiB. Bun's longest string is longer, and so is its limit.

### Where the Libraries' Providers Differ

Each row is a part of a provider's shape. The last column says the part is the same in each library, or says why it is not.

| | Python | Node and Bun | Rust | The same, or why not |
|---|---|---|---|---|
| Where files come from | A `MemorySource`, a path provider, or a handle provider | A `MemorySource`, a path provider, or a handle provider | `MountSource::Memory`, `MountSource::Zip`, or `MountSource::Provider`, a handle provider | Rust has no path provider yet. One path adapter in Rust, under all three libraries, is planned after 0.1.0. Only Rust takes a zip archive, since the other libraries were not given it |
| How the kind of source is told | A `MemorySource`, or code with `read_at` for a handle provider | A `MemorySource`, or code with `handle` for a handle provider | The variant of `MountSource` | Each library's own way to name a kind of object |
| A path provider's methods | `stat`, `list`, and `read`, and for a writable mount `write`, `mkdir`, `remove`, `rmdir`, and `rename(old_path, new_path)` | The same, with `rename(oldPath, newPath)` | None | The same, up to each language's casing |
| What `stat` returns | `Stat(kind, size, mtime_ns)`, and no other type | A plain object of `kind`, `size`, and `mtimeNs`, and no other key | None | The same rule, each in its language's record. The kind is required. A size or a time left out is 0, and `None` or `null` is a fault. A size of 2^63 or more is a fault, at the root too. A stat of `None` or `null` is a fault. A case holds each |
| What `list` returns | Any iterable of `(name, kind)` pairs, a generator or a set among them | An array of `{ name, kind }` objects, with no other key and no hole. A generator, a `Set`, or a `Map` is a fault | None | Each language's usual listing: Python lists with a generator as often as with a list, and JavaScript's own file functions give an array. The rules for each entry are the same. `None` or `null` is a fault. A name that is empty, `.`, `..`, holds a `/`, a NUL, or a lone surrogate, is past 255 bytes, or comes twice is a fault. A case holds each |
| What `read` returns | `bytes`, `bytearray`, or `memoryview` | A `Buffer`, a `Uint8Array`, or a string, as UTF-8 | None | JavaScript code often holds a file's text as a string. Python keeps text and bytes apart, so it takes bytes alone |
| An error a provider gives | An `OSError` whose errno `Errno` names, or a returned `Errno` | An error whose `code` is one of `Errno`'s names or an `Errno`, or a returned `Errno`. A `code` that is a number is a fault | `FsError::errno` or `FsError::fault` | Each language's way to carry an error. The errnos are the same, and any other error is a fault. Python's `OSError(13, ...)` is EACCES, since a Python error carries its number, and a JavaScript error carries a name |
| A returned `Errno` | The error, from any method of a path or a handle provider. `Errno` is an `IntEnum`, and only one of its members counts | The error, from any function of a path provider and from `handle`, whichever copy of the library in the process made it. A structured clone, a JSON copy, or a look-alike is a fault whose reason says to throw an error with that `code` | None | The same. A string or text a method returns is never an errno. Cases hold it, one with a file whose text is `ENOENT` and one on a mount served by handle |
| What a path provider's method that changes files returns | `None`, or an `Errno`. Any other value is a fault. `WritableFileProvider` types each method so, and a writable `Mount` takes its provider as one | `undefined` or `null`, or an `Errno`. Any other value is a fault. `WritableFileProvider` types each function so, and a writable `Mount` takes its provider as one | None | The same. The program is never told of a change the provider may not have made. A faulted change may already stand in the provider's store, and the reason says so. A case holds a number, text, `true`, an object, and a list |
| What a handle provider's method that changes files returns | `None`, or an `Errno`, from `mkdir`, `remove`, `rmdir`, `rename`, `set_size`, `set_flags`, `sync`, `close`, and the optional `set_times`, `symlink`, and `link`. `write` returns the count it wrote, an `int` from 0 to the bytes it was given, and a `bool` is no count. Any other value is a fault | `undefined`, `null`, `"Unit"`, or an `Errno` for a request that carries no value back. `{ Written: n }` for a write, `n` from 0 to the bytes it was given. Any other answer is a fault | `FsReply::Unit`, or `FsReply::Written(n)` for a write, `n` from 0 to the bytes it was given. A larger count is a fault, and any other reply is EIO | The same rule for a count, and a case holds it in Python and Node. In all three a program tries again when a write takes no byte, so the tenth such write in a row is a fault. A faulted change may already stand in the provider's store, and the reason says so. Rust's caller answers in the engine's own type |
| What a handle provider's open, read, listing, and link return | `open` returns an `(int, Stat)` pair, `read_at` bytes, a `bytearray`, or a `memoryview`, `readdir_page` a pair of its entries, each a `(name, kind)` pair, and the next cursor, and `readlink` a `str`, or an `Errno`. Any other value is a fault whose reason names what came and what the method returns, never NUL bytes or the target `"None"` | `{ Opened: { handle, stat } }`, `{ Bytes: bytes }`, `{ DirPage: { entries, next_cursor } }`, each entry `{ name, ino, file_type }`, and `{ LinkTarget: text }`, or an `Errno`. The bytes are a `Buffer`, a `Uint8Array`, or an array of byte values, and a target or a name is text. Any other answer, such as nothing, `"Unit"`, or another variant, is a fault whose reason names what came and what the request takes, and so is a key that a stat, an open, a listing, or an entry does not take | `FsReply::Opened`, `FsReply::Bytes`, `FsReply::DirPage`, and `FsReply::LinkTarget`. A reply of another variant records no fault, and the call mostly fails with EIO | Python and Node hold the same rule, each in its library's shape of answer: a wrong answer is a recorded fault, never EIO alone. Cases hold another type or variant from each, an item an open, a listing, or an entry does not take, and a read's bytes, in both. Rust's caller answers in the engine's own type |
| Waiting | A method may be `async def` in `run_async`. A blocking run refuses one before any work, and a method that returns a coroutine there fails its call as a fault, with the coroutine closed | A function may return a promise in `runAsync`. In `run`, a session's `run`, and `close()`, a promise from any function fails its call as a fault, and its rejection is caught | `serve` never waits | Python can tell an `async def` before it calls it. JavaScript learns of a promise only from the call. Rust's engine asks synchronously, and a caller who must wait steps the run by hand. A case holds a promise and a coroutine from each method in a run that blocks |
| The thread that calls a provider | The thread that called `run`, a turn, or `close`, or `run_async`'s event loop | JavaScript's own thread, always | The thread that steps the run, or that closes or drops the session | Each library calls code where its language runs it |
| A handle provider | One method for each request, with keyword arguments. `set_times`, `readlink`, `symlink`, and `link` are optional, and each is given the request whole | One function, `handle(request)`, given the engine's request as `{ Kind: { fields } }` and answering `{ Reply: value }` | `serve(FsRequest)`, which returns an `FsReply` or an `FsError` | Node and Rust hand over the engine's own request. Python gives a method for each, as its path provider has |
| A handle provider's open | `folder_only`, `follow_symlinks`, `create`, `exclusive`, `truncate`, `access` (`"ro"`, `"wo"`, or `"rw"`), and `append` | `folder_only`, `follow_symlinks`, `open_flags` (`create`, `exclusive`, and `truncate`), `access` (`"ReadOnly"`, `"WriteOnly"`, or `"ReadWrite"`), and `fd_flags` | The same as Node | One word, `folder_only`, asks for a folder in all three. Python gives the flags as keywords, and of the file's flags only `append`, which is the one that changes where a write goes |
| A handle provider's close | The handle and `commit` | The handle and `commit` | The handle and `commit` | The same |
| A handle provider's stat | Exactly `Stat(kind, size, mtime_ns)`, and a subclass is a fault. The adapter makes the inode number from the path the program first saw the file at. A file a rename moves keeps its number, a new file at the old path gets a new one, and a file open where a rename lands keeps its own, as on a path mount. A rename onto itself changes no number | The engine's `FileStat`: `dev`, `ino`, `file_type`, `nlink`, `size`, and three times, each as the provider gives it. A key `FileStat` does not have, such as `kind` or `mtimeNs`, is a fault that names it | `FileStat`, the same | Node and Rust answer in the engine's own type, whose kinds, `"RegularFile"` and `"Directory"`, are WASI's names, and so give their own inode and link count. Python answers as its path provider does. In all three a size of 2^63 or more is a fault, by path, by open, and by handle. Each library holds a stat to its own keys, and a case holds an unknown key in Python and Node. Cases hold the size and the inode, a file open where a rename lands, and a rename onto itself |
| A handle provider's `link` | The optional `link` may give a file a second name, but the adapter gives the two names two inode numbers, each with `nlink` 1 | The provider gives its own inode numbers and link count | The same as Node | Python's adapter makes a number from a path, and cannot tell two names of one file apart. A path provider has no `link`, and a program's `os.link` there gets EOPNOTSUPP |
| The reason for a promise or a coroutine in a blocking call | `bad answer: coroutine`, after the method's name by path, as in `write: bad answer: coroutine` | `stat: returned a promise, and a blocking run cannot wait for one: use runAsync`, with the function's name, `handle` for a handle provider | None | Each names what came in its language's word. Node's says what to use instead, since a function may return a promise only in `runAsync` |
| An unknown handle in a request to a path provider's adapter | EINVAL, and ENOTDIR from a listing | EBADF | None | A program cannot send one: it names a file by its descriptor, and the engine sends only the handles the adapter gave it. So no program or provider sees the difference |
| A number in an answer | An `int` | A whole number up to 2^53 - 1, or a `BigInt` up to 2^64 - 1 | A `u64` | A JavaScript number holds an integer exactly only up to 2^53 - 1 |
| A memory source | `MemorySource(files, dirs)`: any mapping, of `bytes`, `bytearray`, `memoryview`, or `str`, and any iterable of folders but a string | `new MemorySource(files, dirs)`: a plain object or a `Map`, of a `Buffer`, a `Uint8Array`, or a string, and any iterable of folders but a string | `MountSource::Memory`, a map in which a key that ends in `/` and holds no bytes is a folder | The same names, rules, and limit, which the shared rows hold in all three. Rust checks a name's parts when the run or the session starts, since its source is a plain map, and a Rust string cannot hold a lone surrogate. When two names clash, the words name the pair in the order each library reads them. Python keeps a `bytes` value as it is, and Node copies every kind. Node's memory files, their names, and stdin reach wasiverse as one string of text, which limits them to about 383 MiB a run. A Rust session holds the files twice, and a Rust run once |
| The bytes the memory mounts may hold together | `max_staged_bytes` | `maxStagedBytes` | `RunOptions::max_staged_bytes` | The same, up to each language's casing |
| The bytes a path provider's open files may hold together | `max_staged_bytes`, counted apart from the memory mounts | `maxStagedBytes`, counted apart from the memory mounts | None | Rust has no path provider. Its `RunOptions::max_staged_bytes` bounds the open compressed files of its zip mounts in the same way, apart from the memory mounts |
| A writable path provider without a method that changes files | Refused before any work, when the run takes the mount | Refused before any work, when the `Mount` is made | None | The same rule. Python's `Mount` is a frozen record that a run checks, and Node's checks in its constructor |
| What object `stat` may return | Exactly `Stat`. A subclass, or a `dict`, is a fault | A plain object, read by its own enumerable keys named by text, as JSON carries it. Any other object is a fault, and a symbol key or one that is not enumerable is ignored. A listing's entry is read the same way | None | Each language's plain record. A key Python's `Stat` would refuse is a fault in Node. A change to `Object.prototype` changes nothing Node reads |
| The path a Python handle provider's optional method is given | `set_times`, `readlink`, `symlink`, and `link` get the request whole, with the path as the engine spells it, relative to the mount | The request whole, as every request | The request whole | Python's optional methods take the engine's request as Node's handler does, so its path is not the one its other methods are given |
| A link target with a colon, a backslash, or a NUL | Refused with EINVAL on a mount your code serves. Taken on a grant or a memory mount | The same | The same | The same in each library. It differs by kind of mount, since a grant and a memory mount keep the target as text |

## The File Record

Every result has `files`, the record of what the program's file calls did. It means the same in every library, and a run with no file calls has an empty one. A session's turn has a record of its own.

- `calls` counts the program's file calls to its root, its grants, and its mounts, by the name of each call, such as `open`, `read_at`, `write`, and `stat_path`. These are the calls `max_file_calls` limits. Calls to the program's own files, such as Python's library, are not counted.
- `faults` lists each call your code answered wrongly. A provider that raised an error that names no errno, or gave an answer of the wrong kind, made a fault. Each has the call, the path in the sandbox, and the reason. The reason names the error's type and the first line of its message, as in `TypeError: boom`. For a mount served by path, it begins with the name of the provider's method that failed, as in `read: TypeError: boom`.
- `refused` lists each write that did not reach its folder. Each has the path of the mount or grant, the call, the paths in the sandbox, the errno, `at`, and `cause`. `at` says where it was refused, and `cause` says why. A write a stop threw away is refused at `"end"`, with cause `"stopped"` and the errno ECANCELED.

| `at` | Where the write was refused |
|---|---|
| `"call"` | At the program's own call, such as a write or a rename |
| `"close"` | At a close of the file, which hands its writes over |
| `"sync"` | At a sync of the file, which hands its writes over |
| `"end"` | At the end of the run or the turn, which hands over the writes of each file still open, or throws them away at a stop |

| `cause` | Why the write was refused |
|---|---|
| `"read-only"` | The grant or the mount is read-only |
| `"denied"` | The folder or your provider said no, or had no room |
| `"fault"` | Your code that serves the mount failed, or gave an answer of the wrong kind |
| `"limit"` | A limit of the run's. It is either limit, the bytes a mount may hold for its open files or the file calls a run or a turn may make |
| `"stopped"` | A stop threw the write away |


A path in the record is one the program chose, so it can hold any character but a NUL, line ends and a terminal's control characters among them. Escape a path before you print it or write it to a log, as Python's `repr` and JavaScript's `JSON.stringify` do for control characters.

At the program's own call, a write counts as refused when the folder is read-only, says no, or has no room, or when your code fails. An answer such as "exists" or "not found" is the program's to handle, and is not a refusal. Writes handed over at a close, a sync, or the end are refused whatever the error, because the program may never learn of it.

The record keeps the first 1,000 faults and the first 1,000 refused writes, and `refused_total` counts every refused write. A fault's reason keeps its first 200 characters. Node names it `refusedTotal`. An errno is `Errno.EPERM` in Python, `"EPERM"` in Node, and `Errno::Perm` in Rust.

## The Network

No program can reach the network. WASI's socket calls are answered "not supported", and no option turns them on. Starting a process or a thread fails too.

```python
import wasiverse

code = """
import socket, subprocess, threading

def attempt(label, action):
    try:
        action()
        print(label, "-> allowed")
    except Exception as error:
        print(label, "->", type(error).__name__ + ":", error)

attempt("open a socket", lambda: socket.socket())
attempt("start a process", lambda: subprocess.run(["ls"]))
attempt("start a thread", lambda: threading.Thread(target=print).start())
"""

done = wasiverse.run("python", ["-c", code])
print(done.stdout.decode(), end="")
```

```text
open a socket -> OSError: [Errno 58] Not supported
start a process -> OSError: [Errno 58] wasi does not support processes.
start a thread -> RuntimeError: can't start new thread
```

Each refusal is an ordinary error in the program's own language. The program can catch it and carry on. A program that needs something from the outside world asks for it through a [tool](tools.md), a function of your application that you choose to offer.

## Limits

Every run takes these six limits. A limit you leave out takes its default.

| Limit | What it limits | Default |
|---|---|---|
| Time | Seconds on the clock | 60 seconds |
| Compute | WebAssembly instructions, counted as fuel | none |
| Memory | The program's memory | 1 GiB |
| Output | Bytes kept of standard output and of standard error | 16 MiB |
| File calls | Calls to open, read, write, list, or look up a file or a folder | 10,000 |
| Open files | Files open at the same time | 1,024 |

Memory may be at most 4 GiB. Tools, sessions, and snapshots take limits of their own, in the table below. So do the bytes staged for your mounts, as [Mounts](#mounts) says, and a WebAssembly file of your own, as the end of this section says.

| Limit | Option in Python | Default |
|---|---|---|
| Time of one tool call | `@tool(timeout_s=...)` | none beyond the run's time limit |
| Tool requests | `max_tool_requests` | 1,000 |
| Bytes of all tool requests | `max_tool_request_bytes` | 16 MiB |
| Bytes in one tool request | | 1 MiB |
| Bytes in one tool answer | | 16 MiB |
| A session's idle time | `idle_timeout_s` | 900 seconds |
| A session's lifetime | `lifetime_s` | none |
| `make_snapshot`'s time | `timeout_s` | 600 seconds |

A file call is one request from wasiverse's file layer to a grant or a mount. Each read, each write, and each look-up counts. One call of the program's can make several. A path that climbs out of a name with `..` looks up each name it climbs out of, and each look-up counts. One path makes at most 1,024 look-ups, and past that the call fails with ELOOP, as it does past 40 links. Only links that lead through many climbs reach it. A write counts one file call for each 64 KiB it moves. Python's own modules and its built-in packages are not files in your grants, and importing them costs no file call. `import pandas` runs under a file-call limit of 0.

A limit stops a program in one of two ways. Time, compute, and file calls stop it where it stands, and the result's `stopped` says which one. Memory and open files make a single request fail, and the program sees an error it can handle. Output never stops a program. Writes past the limit are dropped, and the result's `truncated` names the stream that was cut.

```python
import wasiverse

MIB = 1024 * 1024

code_spin = "while True: pass"
done = wasiverse.run("python", ["-c", code_spin], timeout_s=1)
print("time    ->", done.stopped)

code_heavy = "print(sum(n * n for n in range(10**9)))"
done = wasiverse.run("python", ["-c", code_heavy], max_fuel=1_000_000_000)
print("compute ->", done.stopped)

code_big = "data = bytearray(512 * 1024 * 1024)"
done = wasiverse.run("python", ["-c", code_big], max_memory_bytes=128 * MIB)
print("memory  ->", done.stderr.decode().strip().splitlines()[-1])

code_loud = "print('x' * 10_000_000)"
done = wasiverse.run("python", ["-c", code_loud], max_output_bytes=1_000_000)
print("output  ->", len(done.stdout), "bytes kept of 10,000,001")
```

```text
time    -> timeout
compute -> out of fuel
memory  -> MemoryError
output  -> 1000000 bytes kept of 10,000,001
```

The file limits work the same way. Twenty files opened under a limit of ten fail at the eleventh. A loop of file calls stops at the thousandth.

```python
from pathlib import Path

import wasiverse
from wasiverse import Grant

# twenty small files to open
Path("notes").mkdir(exist_ok=True)
for n in range(20):
    Path(f"notes/{n}.txt").write_text("note")

code_open = "files = [open(f'/notes/{n}.txt') for n in range(20)]"
done = wasiverse.run(
    "python", ["-c", code_open], grants=[Grant("notes", "/notes")], max_open_files=10
)
print("open files ->", done.stderr.decode().strip().splitlines()[-1])

code_calls = "import os\nwhile True: os.stat('/notes')"
done = wasiverse.run(
    "python", ["-c", code_calls], grants=[Grant("notes", "/notes")], max_file_calls=1_000
)
print("file calls ->", done.stopped)
```

```text
open files -> OSError: [Errno 33] No file descriptors available: '/notes/10.txt'
file calls -> out of file calls
```

A WebAssembly file of your own is compiled before it runs, and no limit stops the compile. Two more limits refuse such a file before it is compiled, with an error that names the limit. `max_wasm_bytes` is the largest file, 128 MiB by default. `max_wasm_function_cost` is the highest estimated compile cost of one function, 1,000 by default. The estimate is computed from the function's shape. The engine writes one more function, which sets up the file's globals, tables, and memory before the program starts, and that one is held to the limit too. The two limits refuse shapes known to make the compile grow far faster than the file. They are a guard against those shapes and bound no compile, and the estimate's formula may change between releases. A refusal names the function by its index in the file, its estimate, the option, and what most of the estimate comes from, as in `function 12 of the WebAssembly file has an estimated compile cost of at least 1001, over max_wasm_function_cost (1000), mostly from 22250 branches that follow one another`. Each library names the option as you write it there, and the command names its flag, `--max-wasm-function-cost`. A large function of generated code, such as a parser's, may be refused. For a file you trust, raise `max_wasm_function_cost`, or set it to `None` to lift it. Every function of the programs wasiverse ships estimates under a third of the default. For a file you do not trust, the limits are not enough on their own, so compile it in a process the operating system limits, as [The Security Model](security.md#what-the-sandbox-does-not-guard) says. The time the compile takes counts against the time limit once the compile ends. A compile that uses all of it ends the call with `stopped` set to `timeout` and `fuel_used` empty, as any timeout does, and none of the program runs. The size limit is checked on every call. The estimate is checked only before a compile, so a file compiled once in a process runs from its cache under a stricter limit. The limits bound compiling, not running. A program from a catalog of your own is held to the same two limits before it is compiled. A session, a snapshot, and a call with no option for the limits use the defaults. A program compiled before, in the process or in the cache, runs under any limit, so [`wasiverse compile`](cli.md#compile) with a limit lifted accepts one you trust. A program of the built-in catalog is not held to them. [The Security Model](security.md#what-the-sandbox-does-not-guard) says what these limits leave unbounded.

[Set Limits](limits.md#a-starting-set) gives a starting set of limits, with the reason for each.

## What a Program Sees

| Limit | In the program | In the result |
|---|---|---|
| Time | It stops | `stopped` is `"timeout"`, with no exit code |
| Compute | It stops | `stopped` is `"out of fuel"`, with no exit code |
| File calls | It stops | `stopped` is `"out of file calls"`, with no exit code |
| Memory | An allocation fails, as Python's `MemoryError` | The program's own exit code and message |
| Open files | Opening a file fails, as `OSError` | The program's own exit code and message |
| Output | Nothing. Its writes succeed | The output is cut at the limit, and `truncated` names the stream |

A stopped program has no exit code. Python returns `None`, Node and Bun return `null`, and Rust returns `None`.

[Results and Errors](results.md#every-value-of-stopped) lists every value of `stopped`, and what each one means.

## The Same Names in Every Library

The names differ, and so do some units. A time limit of ten seconds is `timeout_s=10` in Python, `timeoutMs: 10_000` in Node, and `Duration::from_secs(10)` in Rust.

| | Python | Node and Bun | Rust | The command | Default |
|---|---|---|---|---|---|
| Time | `timeout_s`, seconds | `timeoutMs`, milliseconds | `timeout`, a `Duration` | `--timeout-s`, seconds | 60 seconds |
| Compute | `max_fuel`, instructions | `maxFuel`, instructions | `max_fuel`, instructions | `--max-fuel`, instructions | none |
| Memory | `max_memory_bytes`, bytes | `maxMemoryBytes`, bytes | `max_memory_bytes`, bytes | `--max-memory-bytes`, bytes | 1 GiB |
| Output | `max_output_bytes`, bytes | `maxOutputBytes`, bytes | `max_output_bytes`, bytes | `--max-output-bytes`, bytes | 16 MiB |
| File calls | `max_file_calls` | `maxFileCalls` | `max_file_calls` | `--max-file-calls` | 10,000 |
| Open files | `max_open_files` | `maxOpenFiles` | `max_open_files` | `--max-open-files` | 1,024 |
| A folder | `Grant` | `grants` | `Grant` | `--grant`, `--grant-writable` | none |
| The working directory | `cwd` | `cwd` | `cwd` | `--cwd` | `/` |
| A folder as `/` | `root` | `root` | `root` | `--root` | none |
| A writable folder | `Grant(..., writable=True)` | `writable: true` in a grant | `Grant::writable` | `--grant-writable` | read-only |
| A folder your code serves | `Mount` | `Mount` | `Mount` | none | none |
| Bytes staged for the mounts | `max_staged_bytes` | `maxStagedBytes` | `max_staged_bytes` | none | 64 MiB, or the memory limit if smaller |
| A WebAssembly file's size | `max_wasm_bytes` | `maxWasmBytes` | `max_wasm_bytes` | `--max-wasm-bytes` | 128 MiB |
| The estimated compile cost of one of its functions | `max_wasm_function_cost` | `maxWasmFunctionCost` | `max_wasm_function_cost` | `--max-wasm-function-cost` | 1,000 |
| Python's import path | `import_path`, `local_imports` | `importPath`, `localImports` | `import_path`, `local_imports` | none | none |
| Tools | `tools` | `tools` | `tools` | none | none |
| A gate | `gate` | `gate` | `gate` | none | none |
| Tool requests | `max_tool_requests` | `maxToolRequests` | `max_tool_requests` | none | 1,000 |
| Python's last value and displays | `results=True` | `results: true` | `Results::Values` | none | off |
| Figures | `figures=True` | `figures: true` | `Results::Figures` | none | off |
| Repeatable runs | `Determinism.deterministic(seed)` | `deterministic(seed)` | `Determinism::deterministic(seed)` | `--seed`, `--virtual-clock` | none |
| A cancel | `cancel`, a `threading.Event`, or a cancelled task | `signal`, an `AbortSignal` | `cancel`, a `CancelHandle` | none | none |
| A session | `open_session` | `openSession` | `open_session` | none | none |
| A snapshot | `session.snapshot()`, `make_snapshot` | `session.snapshot()`, `makeSnapshot` | `session.snapshot()`, `make_snapshot` | none | none |
| A session's idle limit | `idle_timeout_s`, seconds | `idleTimeoutMs`, milliseconds | `idle_timeout`, a `Duration` | none | 15 minutes |
| A session's lifetime | `lifetime_s`, seconds | `lifetimeMs`, milliseconds | `lifetime`, a `Duration` | none | none |

In Rust, a run's limit is an `Option`, and `None` means no limit, apart from `max_staged_bytes`, where it takes the default. A turn's limits are `Option<Option<_>>`. There `None` takes the session's, and `Some(None)` lifts it. A session's `timeout` limits each turn, and its `snapshot_timeout` limits `make_snapshot`, 600 seconds by default.
