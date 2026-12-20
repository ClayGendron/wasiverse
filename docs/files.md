# Give a Program Files

A program starts with no files. This page shows how to give it a folder from your machine, a folder to write in, a folder your code serves, and modules of your own. The examples are in Python. Node, Bun, and Rust take the same options under their own names, as [The Same Names in Every Library](sandbox.md#the-same-names-in-every-library) lists. Each section ends with links to the same step in Node and Bun and in Rust. Node and Rust readers who have not run wasiverse yet can start with [Your First Run in Node and Bun](first-run-node.md) or [in Rust](first-run-rust.md).

## Grant a Folder

Name the folder on your machine and the path where the program sees it. A grant is read-only unless you make it writable. Start the program in that folder with `cwd`, and it reads a file there by a relative name.

```python
from pathlib import Path

from wasiverse import Grant, run

# read sales.csv from /data without naming the folder
Path("data").mkdir(exist_ok=True)
Path("data/sales.csv").write_text("region,amount\neast,165\nwest,80\n")
done = run("python", ["-c", "print(open('sales.csv').read(), end='')"],
           grants=[Grant("data", "/data")], cwd="/data")
print(done.stdout.decode(), end="")
```

```text
region,amount
east,165
west,80
```

1. Pass `Grant(host_path, sandbox_path)` for each folder the program reads.
2. Add `writable=True` to a folder the program writes. What it writes there is on your machine after the run.
3. Name the folder the program starts in with `cwd`. A grant must serve it.

[Grants](sandbox.md#grants) gives the rules a grant must meet, such as which pairs of grants are refused.

In [Node and Bun](node.md#grants-and-limits) and [Rust](rust.md#grants-and-limits), a grant takes the same two paths and the same `writable` choice.

## Give a Program a Writable `/`

A program that writes a temporary file needs a `/tmp`, and a program's `/` holds only what you grant. Pass `root=True`, and the program gets a private writable `/` with an empty `/tmp`, removed when the run ends.

```python
from wasiverse import run

# tempfile needs a writable /tmp
code = "import tempfile\nwith tempfile.TemporaryFile() as f:\n    f.write(b'draft')\nprint('wrote a temporary file')"
done = run("python", ["-c", code], root=True)
print(done.stdout.decode(), end="")
```

```text
wrote a temporary file
```

To keep what the program writes there, pass a folder of yours as `root` instead. Grants and mounts still sit on top of it at their own paths. [A Folder as `/`](sandbox.md#a-folder-as) gives the rules.

Node and Bun take `root` among [the options of a run](node.md#options-of-a-run), and Rust takes it among [the fields of `RunOptions`](rust.md#fields-of-runoptions).

## Serve a Folder From Your Code

A mount is a folder whose files come from your code instead of your disk. It can serve records from a database as files, or keep what a program writes in memory for you to read after the run.

1. Write a provider, an object of yours that answers the program's file calls.
2. Have its `stat` answer `"dir"` for every folder its paths imply, even where a flat store keeps no entry for it. Otherwise a program's `..` and `chdir` there fail.
3. Pass it as a mount, with the path where the program sees it.
4. Read the file record after the run, to see what your provider answered wrongly and which writes it did not take.

Each library's page shows its providers and a mount that runs: [Python](python.md#mounts), [Node and Bun](node.md#mounts), and [Rust](rust.md#mounts). [Mounts](sandbox.md#mounts) gives the rules every provider meets.

## Import Your Own Modules

A pure-Python module or package of yours can be imported from a granted folder. Name the folder in `import_path`, and it joins the import path after the standard library.

```python
from pathlib import Path

import wasiverse
from wasiverse import Grant

# a helper module for the program to import
Path("lib").mkdir(exist_ok=True)
Path("lib/greeting.py").write_text("def greet(name):\n    return f'hello, {name}'\n")

code = "import greeting\nprint(greeting.greet('sales team'))"
grants = [Grant("lib", "/lib")]
done = wasiverse.run("python", ["-c", code], grants=grants, import_path=["/lib"])
print(done.stdout.decode(), end="")
```

```text
hello, sales team
```

A program can also import the files beside its own script. Pass `local_imports=True`, and the script's folder comes last on the import path, after the standard library and `import_path`. A file named like a built-in module never replaces it. With `local_imports` on, files outside the import path the run started with are read from their `.py` source alone, never from compiled `.pyc` files. The code that runs is the code a reader sees.

Other programs load the files beside them by their own rules. A JavaScript import of `./helper.mjs` works as in Node. Perl needs `use lib` or `-I`, and jq needs `-L` or a `search` key. [Files Beside a Program](programs.md#files-beside-a-program) gives the line each program needs.

Node and Bun take `importPath` and `localImports` among [the options of a run](node.md#options-of-a-run). Rust takes `import_path` and `local_imports` among [the fields of `RunOptions`](rust.md#fields-of-runoptions).

## In One Line

Grant the folders a program reads, make writable the ones it writes, give it a root when it needs `/tmp`, and serve a folder from your code when the files are not on your disk.
