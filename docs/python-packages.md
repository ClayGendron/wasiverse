# The Python Program

The `python` program is CPython 3.15 with 90 packages built in. A model can write the data analysis, statistics, charts, and document handling it would write on your laptop, and the code runs in the sandbox as it is.

This page covers what is built in, how to tell a model about it, and how to add code of your own.

## What Is Built In

On your laptop, `pip install numpy` downloads a package and its compiled parts, files of native code that Python loads when you import it. A program in the sandbox cannot load native code, and it has no network to download from. Every package with compiled parts is therefore compiled into the Python program itself, when the program is built.

NumPy, pandas, SciPy, scikit-learn, statsmodels, and Matplotlib are compiled into the program this way. The rest of the 90 are pure Python, carried in the program's standard library archive. They include seaborn, plotly, SymPy, NetworkX, pydantic, and readers and writers for Excel, Word, PowerPoint, and PDF.

The set is fixed for each release. There is no `pip` inside the sandbox, and a package with compiled parts that is not in the set cannot be added.

## Listing the Packages

`packages("python")` lists every package with its version and the names it is imported by. It reads the list without starting Python.

```python
import wasiverse

wanted = {"numpy", "pandas", "scikit-learn", "python-docx"}
for package in wasiverse.packages("python"):
    if package.name in wanted:
        print(package)
```

```text
numpy 2.5.4 (import numpy)
pandas 3.1.0 (import pandas)
python-docx 1.2.0 (import docx)
scikit-learn 1.9.1 (import sklearn)
```

A model that knows the list writes code that imports what exists. Put it in the prompt.

```python
# tell the model which packages it can import
packages = wasiverse.packages("python")
prompt = "Python packages you can import:\n" + "\n".join(map(str, packages))
```

Only `python` has a package listing. Asking another program raises `NotSupported`.

## How Python Differs Here

The Python program is upstream CPython, and most code runs unchanged. A few things work differently in the sandbox.

- **One thread.** Starting a thread raises `RuntimeError`. A library that would use several threads for speed uses one.
- **No processes or sockets.** Starting a process or opening a socket raises `OSError`, and a `urllib` request raises `URLError`. Loading compiled code at run time and mapping memory raise `OSError` too. A module that needs them may be missing.
- **Only the compiled packages built in.** A package with compiled code must be one of the built-in packages. A pure-Python package in a granted folder can be imported.
- **32-bit integers by default.** WebAssembly here is a 32-bit platform, and NumPy's default integer is 32-bit. Pass `dtype="int64"` where a sum may grow large.
- **Only the files you grant.** A file outside the grants does not exist for the program.
- **Matplotlib with no folder.** Matplotlib keeps its settings and a list of its fonts in a folder. A run that grants none draws all the same, and makes the list again each time it starts. To give it settings of yours, grant a folder that holds a `matplotlibrc` and name it in `MPLCONFIGDIR`, as `env={"MPLCONFIGDIR": "/mpl"}` with a grant at `/mpl`.
- **SQLite.** `sqlite3` locks a database it may write with a folder beside it, named for the database with `.lock` after it. A program that may not write that folder reads the database with no lock, unless another's lock is there. It then gets "database is locked". Beside a program that writes, a reader with no lock can get old and new rows in one answer, with no error. So give such a reader a copy of a database that is written meanwhile. A database in WAL mode opens only in a folder the program may write, and only when `PRAGMA locking_mode=EXCLUSIVE` is the first statement. Otherwise, run `PRAGMA journal_mode=DELETE` on it first, outside the sandbox. Temporary tables and large sorts go to a file in the folder that `TMPDIR` names, in `/tmp`, or in the working folder, as they do elsewhere. A program that may write none of these keeps them in memory. SQLite reads a database a page at a time, 4 KB in most, and each read counts against `max_file_calls`. A query that goes through 40 MB passes the default of 10,000, and so does a sort of 40 MB in a file. Raise the limit for a large database. `PRAGMA temp_store=MEMORY` keeps the sorts in memory.
- **Modules that are ready.** Python starts with the most used modules of the standard library in memory, among them `asyncio`, `datetime`, `json`, `logging`, `random`, `re`, and `typing`, so to import one costs almost nothing. `sys.modules` thus names more modules than in CPython. A file of yours with the name of one of them is not imported, even from a folder that the program puts first in `sys.path`. The same goes for the name `host`, the package that [tools](tool-protocol.md) come from. Give such a file another name. `sys.getrefcount` gives one large number for most objects that are there before your program starts, since they stay for the whole run.
- **The end of a run.** When the code ends, `atexit` handlers run, and then every object the program made that has a finalizer is finalized, wherever it is held. So a file left open is written, an archive gets its list of names, and a `__del__` runs. The modules stay as they are, since the program's whole memory is thrown away next. A `__del__` can thus still use every global and import a module, which it often cannot at the end of CPython. An object is finalized before those it holds, and a file after all objects that it does not hold. A session's end is the same. Close your files yourself all the same, and more so the writers of a C library such as `lxml`'s `xmlfile`, which may have no finalizer. A run that is stopped, by a limit or by you, finalizes nothing.
- **GB18030 pages.** `lxml` stops at the first character past ASCII in a page or a file that names GB18030 as its encoding. `pandas.read_html` can then return a table that is cut short, with no error. Decode the bytes first, as in `pandas.read_html(io.StringIO(data.decode("gb18030")))`, and every character is read.

## Code of Your Own

A pure-Python module or package of yours can be imported from a granted folder named in `import_path`, or from beside the program's script with `local_imports=True`. [Give a Program Files](files.md#import-your-own-modules) shows both.

## Values and Figures

With `results=True`, a run returns the value of the program's last expression and each display it shows. With `figures=True` as well, each Matplotlib figure arrives as a PNG. [Get Values and Figures Back](values-and-figures.md) shows both.
