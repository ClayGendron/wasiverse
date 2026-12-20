# Python and Its Packages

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
- **No processes or sockets.** Starting a process or opening a socket raises `OSError`, and a `urllib` request raises `URLError`.
- **32-bit integers by default.** WebAssembly here is a 32-bit platform, and NumPy's default integer is 32-bit. Pass `dtype="int64"` where a sum may grow large.
- **Only the files you grant.** A file outside the grants does not exist for the program.
- **A writable folder for Matplotlib.** Matplotlib keeps its settings and a cache of its fonts in a folder it can write. Without a writable one, `import matplotlib` raises `OSError`. Pass `root=True`, which gives the program a private writable `/` with an empty `/tmp`. Or grant a writable folder and name it in `MPLCONFIGDIR`, as `env={"MPLCONFIGDIR": "/mpl"}` with a grant at `/mpl`. A snapshot that imports Matplotlib needs a writable folder when it is made, as `make_snapshot("python", packages=True, root=True)`. A run that starts from that snapshot imports Matplotlib without one.

## Code of Your Own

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

## Values and Figures

A model often wants to see a result, not only printed text. Pass `results=True`, and the run returns the value of the program's last expression as `done.value`, with each display the program shows in `done.displays`. Each holds the value's text and, where it has one, its HTML or picture. Add `figures=True`, and each Matplotlib figure the program shows arrives as a PNG in `done.displays`. `figures=True` needs `results=True`, and Matplotlib needs its writable folder.

```python
# the last expression's value, as the interactive interpreter would show it
code = "import pandas as pd\npd.Series({'east': 165, 'west': 80}).sort_values()"
done = wasiverse.run("python", ["-c", code], results=True)
print(done.value.data["text/plain"])
```

```text
west     80
east    165
dtype: int64
```

```python
# root=True gives Matplotlib a writable /tmp, and the chart comes back as a PNG
code = "import matplotlib.pyplot as plt\nplt.bar(['east', 'west'], [165, 80])\nplt.show()"
done = wasiverse.run("python", ["-c", code], results=True, figures=True, root=True)
png = done.displays[0].data["image/png"]
print(len(done.displays), "figure,", png[:4])
```

```text
1 figure, b'\x89PNG'
```

The displays share the room `max_output_bytes` gives, and `done.displays_truncated` is true when one was cut to fit. With `max_output_bytes=None` they have no limit, and each is kept whole, as large as the program's memory can hold.

## In One Line

Python in wasiverse is CPython with its scientific and document packages compiled in, a fixed set you can list for a model, and room for pure-Python code of your own.
