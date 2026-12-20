# Get Values and Figures Back

A model often wants to see a result, not only printed text. The Python program can return the value of its last expression, each display it shows, and each Matplotlib figure as a PNG. This page shows how, in Python. Node, Bun, and Rust take the same options under their own names, as [In Node, Bun, and Rust](#in-node-bun-and-rust) shows. Node and Rust readers who have not run wasiverse yet can start with [Your First Run in Node and Bun](first-run-node.md) or [in Rust](first-run-rust.md).

## Get the Last Value

Pass `results=True`, and the run returns the value of the program's last expression as `done.value`, with each display the program shows in `done.displays`. Each holds the value's text and, where it has one, its HTML or picture.

```python
import wasiverse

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

## Get Each Figure

Add `figures=True`, and each Matplotlib figure the program shows arrives as a PNG in `done.displays`. `figures=True` needs `results=True`.

Matplotlib keeps its settings and a cache of its fonts in a folder it can write. Without a writable one, `import matplotlib` raises `OSError`. Give it one of these.

- Pass `root=True`, which gives the program a private writable `/` with an empty `/tmp`.
- Grant a writable folder and name it in `MPLCONFIGDIR`, as `env={"MPLCONFIGDIR": "/mpl"}` with a grant at `/mpl`.
- Start from a snapshot that imports Matplotlib. Make it with a writable folder, as `make_snapshot("python", packages=True, root=True)`. A run that starts from that snapshot imports Matplotlib without one.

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

## Keep Large Displays

The displays share the room `max_output_bytes` gives, and `done.displays_truncated` is true when one was cut to fit. With `max_output_bytes=None` they have no limit, and each is kept whole, as large as the program's memory can hold.

## In Node, Bun, and Rust

In Node and Bun, the options are `results: true` and `figures: true`, and the result has `value`, `displays`, and `displaysTruncated`, as [Results and Figures](node.md#results-and-figures) shows. In Rust, `results` is `Results::Values` or `Results::Figures`, as [Results](rust.md#results) shows. A figure's PNG there is `DisplayData::Bytes`.

## In One Line

Pass `results=True` for the last value and each display, and add `figures=True` with a writable folder for Matplotlib's charts as PNGs.
