# Provider Requests

A mount served by handle answers one request for each thing a program does to its files. This page lists every request, its fields, and its answers in Python, Node, and Rust. [Mounts](sandbox.md#mounts) says how a mount behaves, and [the three libraries' differences](sandbox.md#where-the-libraries-providers-differ) says where they part. A provider by path answers fewer and simpler calls, and suits most code.

## Every Request

The fields are Rust's names. Node uses the same ones. Every request also carries `mount_id`, the number of the mount among the run's, which Python's methods are not given.

| Request | Fields | What it asks | Python's method | Answer |
|---|---|---|---|---|
| `Open` | `path`, `folder_only`, `follow_symlinks`, `open_flags`, `access`, `fd_flags` | Open a file or a folder. `folder_only` asks for a folder | `open(path, *, folder_only, follow_symlinks, create, exclusive, truncate, access, append)` | `Opened` |
| `ReadAt` | `handle`, `offset`, `max_bytes` | Read at most `max_bytes` from `offset` | `read_at(handle, offset, max_bytes)` | `Bytes` |
| `Write` | `handle`, `target`, `data` | Write `data` where `target` says | `write(handle, data, *, offset, append)` | `Written` |
| `SetSize` | `handle`, `size` | Make the file `size` bytes long | `set_size(handle, size)` | `Unit` |
| `SetFlags` | `handle`, `fd_flags` | Change how the open file is written | `set_flags(handle, *, append, nonblock)` | `Unit` |
| `StatHandle` | `handle` | Give the details of the open file | `stat_handle(handle)` | `Stat` |
| `Sync` | `handle`, `data_only` | Make the file's writes last. With `data_only`, its bytes alone | `sync(handle, *, data_only)` | `Unit` |
| `Close` | `handle`, `commit` | Close the file. Keep its writes with `commit`, and drop them without | `close(handle, *, commit)` | `Unit` |
| `ReaddirPage` | `handle`, `cursor`, `max_entries` | List the open folder from `cursor`, at most `max_entries` | `readdir_page(handle, cursor, max_entries)` | `DirPage` |
| `StatPath` | `path`, `follow_symlinks` | Give the details of the path | `stat_path(path, *, follow_symlinks)` | `Stat` |
| `Mkdir` | `path` | Make a folder | `mkdir(path)` | `Unit` |
| `Remove` | `path` | Remove a file | `remove(path)` | `Unit` |
| `Rmdir` | `path` | Remove an empty folder | `rmdir(path)` | `Unit` |
| `Rename` | `old_path`, `new_path` | Move a file or a folder | `rename(old_path, new_path)` | `Unit` |
| `SetTimes` | `path`, `handle`, `follow_symlinks`, `atim`, `mtim` | Set the times of the path or of the open file. The other of the two is `None` or `null` | `set_times(request)`, optional | `Unit` |
| `Readlink` | `path` | Give the target of a link | `readlink(request)`, optional | `LinkTarget` |
| `Symlink` | `target`, `link_path` | Make a link at `link_path` to `target` | `symlink(request)`, optional | `Unit` |
| `Link` | `old_path`, `new_path`, `follow_symlinks` | Give a file a second name | `link(request)`, optional | `Unit` |

- **Paths.** In Node and Rust a path is relative to the mount, with no `/` at its start, and the mount's root is an empty path. In Python a method's path starts with `/`, and the root is `/`.
- **`cursor`.** It is `None` or `null` for the first page, and then the `next_cursor` of the page before. Its text is your provider's own.
- **Python's optional methods.** Each is given one dictionary. It holds `kind`, which is `"fs"`, `op`, the method's name, `mount_id`, and the request's fields, with paths as Node and Rust have them. A provider without the method answers ENOTSUP.
- **The largest file.** Python and Node hand a provider no offset and no size past the largest file, 2^63 - 1 bytes in Python and 2^53 - 1 in Node. The library answers such a request itself. A read there finds the end of the file, and a write or a change of size is EFBIG. In Rust an offset is any `u64`.

## Every Answer

Any request may be answered with an errno instead, as [Mounts](sandbox.md#mounts) says. An answer of another kind than the request takes is a fault of your code, and the program gets EIO.

| Answer | Python returns | Node returns | Rust returns |
|---|---|---|---|
| `Opened` | `(handle, Stat(...))` | `{ Opened: { handle, stat } }` | `FsReply::Opened(OpenedHandle::new(handle, stat))` |
| `Bytes` | `bytes`, a `bytearray`, or a `memoryview` | `{ Bytes: bytes }` | `FsReply::Bytes(bytes)` |
| `Written` | The count of bytes written | `{ Written: n }` | `FsReply::Written(n)` |
| `Stat` | `Stat(kind, size, mtime_ns)` | `{ Stat: stat }` | `FsReply::Stat(stat)` |
| `DirPage` | `(entries, next_cursor)`, each entry `(name, kind)` | `{ DirPage: { entries, next_cursor } }` | `FsReply::DirPage(DirPage::new(entries, next_cursor))` |
| `LinkTarget` | A `str` | `{ LinkTarget: text }` | `FsReply::LinkTarget(text)` |
| `Unit` | `None` | Nothing, or `"Unit"` | `FsReply::Unit` |

A handle is a number of your own choice, from 0 to 2^64 - 1, which each later request names the open file by. An empty `Bytes` is the end of the file. A `next_cursor` of `None` or `null` ends the listing. A count is from 0 to the bytes the write was given.

## The Values in Them

| Type | Its fields or values | In Python |
|---|---|---|
| `OpenFlags` | `create`, `exclusive`, `truncate` | The same three, as keywords of `open` |
| `FdFlags` | `append`, `dsync`, `nonblock`, `rsync`, `sync` | `append`, as a keyword of `open`, and `append` and `nonblock`, as keywords of `set_flags` |
| `AccessMode` | `ReadOnly`, `WriteOnly`, `ReadWrite` | `"ro"`, `"wo"`, or `"rw"` |
| `WriteTarget` | `At`, `Append` | `offset`, or `append=True` with an `offset` of `None` |
| `TimeSpec` | `Omit`, `Now`, `TimestampNs` | `("omit", None)`, `("now", None)`, or `("ns", nanoseconds)` |
| `FileStat` | `dev`, `ino`, `file_type`, `nlink`, `size`, `atim_ns`, `mtim_ns`, `ctim_ns` | `Stat(kind, size, mtime_ns)` |
| `DirPage` | `entries`, `next_cursor` | A pair of the two |
| `DirEntry` | `name`, `file_type`, `ino` | A pair, `(name, kind)` |
| `FileType` | `Unknown`, `BlockDevice`, `CharacterDevice`, `Directory`, `RegularFile`, `SocketDgram`, `SocketStream`, `SymbolicLink` | `"file"` or `"dir"` |

Node writes a value with no content as its name, such as `"ReadOnly"`, `"Append"`, or `"Now"`. One with content is an object with that one key, such as `{ At: offset }` or `{ TimestampNs: nanoseconds }`. The nanoseconds are a `BigInt`, and every other number of a request is a number. A time counts from 1970.

[The Node page](node.md#mounts) and [the Rust page](rust.md#mounts) show a provider at work. In Rust the types are documented on [docs.rs](https://docs.rs/wasiverse/latest/wasiverse/enum.FsRequest.html).
