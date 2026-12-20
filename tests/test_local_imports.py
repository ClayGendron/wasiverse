"""A Python program imports the files beside it: `local_imports` on `run`, `run_async` and
`Session`.

With the switch on, the program's own folder is the last entry of the import path: a script's
folder, or the working directory for `-c`, `-m`, standard input and a session, and never `/`. Every
directory that was not on the path when the run started is then served from `.py` source alone, so
a bytecode file planted beside a stored program never runs in its place. With the switch off the
import path and the path hooks are what they always were.
"""

from __future__ import annotations

import asyncio
import base64
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Grant, Mount

from tests_wasiverse._fixtures import (
    _wasiverse_test_env,
    artifacts_ready,
    python_from_this_tree,
)
from tests_wasiverse._stored_modules import SyncProvider

__all__ = ["_wasiverse_test_env", "artifacts_ready", "python_from_this_tree"]

FLAG = "-Xhost-local-imports"

# A stored program's layout: a script, a sibling module, a package with a relative import, and a
# sub-package that imports from its parent.
LAYOUT = {
    "/work/main.py": (
        b"import helper\nfrom pkg import tool\nfrom pkg.sub import deep\n"
        b"print(helper.double(21), tool.name(), deep.where())\n"
        b"print(helper.__file__)\n"
    ),
    "/work/helper.py": b"def double(x):\n    return 2 * x\n",
    "/work/pkg/__init__.py": b"",
    "/work/pkg/tool.py": (
        b"from . import shared\ndef name():\n    return 'tool+' + shared.TAG\n"
        b"if __name__ == '__main__':\n    print(name())\n"
    ),
    "/work/pkg/shared.py": b"TAG = 'shared'\n",
    "/work/pkg/sub/__init__.py": b"",
    "/work/pkg/sub/deep.py": b"from ..shared import TAG\ndef where():\n    return 'deep+' + TAG\n",
}
MODULES = [p for p in LAYOUT if p != "/work/main.py"]
PRINTED = b"42 tool+shared deep+shared\n/work/helper.py\n"
PATH = "import sys; print(sys.path)"


class WritableProvider(SyncProvider):
    """A writable `FileProvider` over a dict that records every call, the write half included."""

    def write(self, path: str, data: bytes) -> Any:
        self.calls.append(("write", path))
        self.files[path] = data

    def mkdir(self, path: str) -> Any:
        self.calls.append(("mkdir", path))

    def remove(self, path: str) -> Any:
        self.calls.append(("remove", path))
        self.files.pop(path, None)

    def rmdir(self, path: str) -> Any:
        self.calls.append(("rmdir", path))

    def rename(self, src: str, dst: str) -> Any:
        self.calls.append(("rename", src))
        self.files[dst] = self.files.pop(src)


def _on_disk(root: Path, files: dict[str, bytes]) -> None:
    for name, body in files.items():
        dest = root / name.lstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)


def _stdlib() -> list[str]:
    """The guest's import path as it starts: the standard library alone."""
    done = wasiverse.run("python", ["-c", PATH])
    return eval(done.stdout)  # noqa: S307 -- a list of str the guest printed


def _run(
    argv: list[str], files: dict[str, bytes], *, program: str = "python", **kw: Any
) -> tuple[Any, SyncProvider]:
    provider = SyncProvider(files)
    return wasiverse.run(program, argv, mounts=[Mount(provider, "/")], **kw), provider


def _bytecode(source_path: str, files: dict[str, bytes], body: str, *, sourceless: bool) -> bytes:
    """A bytecode file made by the guest's own interpreter, its code `body`. Unless `sourceless`,
    its header holds the size and time the guest reads for `source_path`, as a file the stock
    finder accepts in place of that source must."""
    head = (
        "struct.pack('<III', 0, 0, 0)"
        if sourceless
        else f"(lambda st: struct.pack('<III', 0, int(st.st_mtime) & 0xFFFFFFFF, "
        f"st.st_size & 0xFFFFFFFF))(os.stat({source_path!r}))"
    )
    make = (
        "import base64, importlib.util, marshal, os, struct, sys\n"
        f"code = compile({body!r}, {source_path!r}, 'exec')\n"
        f"data = importlib.util.MAGIC_NUMBER + {head} + marshal.dumps(code)\n"
        "sys.stdout.write(base64.b64encode(data).decode())\n"
    )
    done, _ = _run(["-c", make], files)
    assert done.exit_code == 0, done.stderr
    return base64.b64decode(done.stdout)


# Criterion 1: the layout imports from any place that serves the folder.


@pytest.mark.parametrize("place", ["mount", "writable-mount", "grant", "writable-root"])
def test_the_layout_imports_from_every_kind_of_place(
    python_from_this_tree: Path, tmp_path: Path, place: str
) -> None:
    kw: dict[str, Any] = {"local_imports": True}
    if place == "mount":
        kw["mounts"] = [Mount(SyncProvider(LAYOUT), "/")]
    elif place == "writable-mount":
        kw["mounts"] = [Mount(WritableProvider(LAYOUT), "/", writable=True)]
    elif place == "grant":
        _on_disk(tmp_path, LAYOUT)
        kw["grants"] = [Grant(str(tmp_path / "work"), "/work", writable=False)]
    else:
        _on_disk(tmp_path, LAYOUT)
        kw["root"] = str(tmp_path)
    done = wasiverse.run("python", ["/work/main.py"], **kw)
    assert (done.exit_code, done.stderr) == (0, b"")
    assert done.stdout == PRINTED


def test_a_script_named_relatively_under_cwd_imports_from_its_folder(
    python_from_this_tree: Path,
) -> None:
    done, _ = _run(["main.py"], LAYOUT, cwd="/work", local_imports=True)
    assert (done.exit_code, done.stdout) == (0, PRINTED), done.stderr


def test_run_async_takes_the_switch(python_from_this_tree: Path) -> None:
    provider = SyncProvider(LAYOUT)
    done = asyncio.run(
        wasiverse.run_async(
            "python", ["/work/main.py"], mounts=[Mount(provider, "/")], local_imports=True
        )
    )
    assert (done.exit_code, done.stdout) == (0, PRINTED), done.stderr


# Criterion 2: with the switch off nothing changes; an import-path entry keeps its finder.


def test_with_the_switch_off_the_layout_fails_and_the_path_is_the_stdlib_alone(
    artifacts_ready: Path,
) -> None:
    files = {**LAYOUT, "/work/main.py": f"{PATH}\n".encode() + LAYOUT["/work/main.py"]}
    done, provider = _run(["/work/main.py"], files)
    assert done.exit_code == 1
    assert b"ModuleNotFoundError: No module named 'helper'" in done.stderr
    printed = eval(done.stdout.splitlines()[0])  # noqa: S307
    assert printed == _stdlib() and len(printed) == 1 and printed[0].endswith(".zip")
    assert ("read", "/work/helper.py") not in provider.calls


def _sourceless_entry(tmp_path: Path) -> tuple[list[Grant], list[str]]:
    """A read-only grant at /work holding the layout, and in it /work/lib, an import-path entry
    that holds only a bytecode file, `emb.pyc`."""
    pyc = _bytecode("/work/lib/emb.py", LAYOUT, "VALUE = 'emb from bytecode'\n", sourceless=True)
    _on_disk(tmp_path, {**LAYOUT, "/work/lib/emb.pyc": pyc})
    return [Grant(str(tmp_path / "work"), "/work", writable=False)], ["/work/lib"]


def test_an_entry_under_the_folder_that_holds_only_bytecode_still_imports(
    python_from_this_tree: Path, tmp_path: Path
) -> None:
    grants, entry = _sourceless_entry(tmp_path)
    off = wasiverse.run(
        "python", ["-c", "import emb; print(emb.VALUE)"], grants=grants, import_path=entry
    )
    assert (off.exit_code, off.stdout) == (0, b"emb from bytecode\n"), off.stderr
    code = "import emb, helper; print(emb.VALUE, helper.double(21))"
    on = wasiverse.run(
        "python", ["-c", code], grants=grants, import_path=entry, cwd="/work", local_imports=True
    )
    assert (on.exit_code, on.stdout) == (0, b"emb from bytecode 42\n"), on.stderr
    with wasiverse.open_session(
        "python", grants=grants, import_path=entry, cwd="/work", local_imports=True
    ) as session:
        turn = session.run(code)
        assert (turn.exit_code, turn.stdout) == (0, b"emb from bytecode 42\n"), turn.stderr


# Criterion 3: -c, -m and a session take the working directory, fixed at the start.


def test_c_and_m_import_from_the_working_directory_after_a_chdir(
    python_from_this_tree: Path,
) -> None:
    code = "import os; os.chdir('/'); import helper; print(helper.double(21), os.getcwd())"
    done, _ = _run(["-c", code], LAYOUT, cwd="/work", local_imports=True)
    assert (done.exit_code, done.stdout) == (0, b"42 /\n"), done.stderr
    done, _ = _run(["-m", "pkg.tool"], LAYOUT, cwd="/work", local_imports=True)
    assert (done.exit_code, done.stdout) == (0, b"tool+shared\n"), done.stderr
    done, _ = _run(
        ["-"], LAYOUT, cwd="/work", local_imports=True, stdin=b"import helper\nprint(1)\n"
    )
    assert (done.exit_code, done.stdout) == (0, b"1\n"), done.stderr


def test_a_session_imports_from_its_folder_and_a_restored_one_keeps_it(
    python_from_this_tree: Path,
) -> None:
    provider = SyncProvider({**LAYOUT, "/other/x": b""})
    mounts = [Mount(provider, "/")]
    with wasiverse.open_session("python", mounts=mounts, cwd="/work", local_imports=True) as s:
        assert s.run("import helper; print(helper.double(21))").stdout == b"42\n"
        assert s.run("import os; os.chdir('/other')").exit_code == 0
        image = s.snapshot()
    with wasiverse.open_session(
        "python", mounts=mounts, snapshot=image, local_imports=True
    ) as restored:
        done = restored.run("import os, sys, pkg.tool; print(os.getcwd(), sys.path[-1])")
        assert (done.exit_code, done.stdout) == (0, b"/other /work\n"), done.stderr


def test_without_cwd_or_for_a_top_level_script_the_path_gains_nothing(
    python_from_this_tree: Path,
) -> None:
    stdlib = _stdlib()
    done, _ = _run(["-c", PATH], LAYOUT, local_imports=True)
    assert eval(done.stdout) == stdlib  # noqa: S307
    done, _ = _run(["/main.py"], {"/main.py": PATH.encode()}, local_imports=True)
    assert eval(done.stdout) == stdlib  # noqa: S307
    with wasiverse.open_session(
        "python", mounts=[Mount(SyncProvider(LAYOUT), "/")], local_imports=True
    ) as s:
        assert eval(s.run(PATH).stdout) == stdlib  # noqa: S307


# Criterion 4: the order is the standard library, the import-path entries, the folder.


def _lib(tmp_path: Path, files: dict[str, bytes]) -> list[Grant]:
    lib = tmp_path / "lib"
    lib.mkdir()
    for name, body in files.items():
        (lib / name).write_bytes(body)
    return [Grant(str(lib), "/lib", writable=False)]


def test_the_folder_comes_after_the_import_path_in_every_mode(
    python_from_this_tree: Path, tmp_path: Path
) -> None:
    grants = _lib(tmp_path, {"same.py": b"WHERE = 'entry'\n"})
    files = {
        **LAYOUT,
        "/work/same.py": b"WHERE = 'folder'\n",
        "/work/random.py": b"raise SystemExit('the stored random.py ran')\n",
        "/work/show.py": f"{PATH}\nimport random, same; print(same.WHERE)\n".encode(),
    }
    mounts = [Mount(SyncProvider(files), "/")]
    kw: dict[str, Any] = {"grants": grants, "mounts": mounts, "import_path": ["/lib"]}
    want = [*_stdlib(), "/lib", "/work"]
    for argv in (["/work/show.py"], ["-c", f"{PATH}\nimport random, same; print(same.WHERE)"]):
        done = wasiverse.run("python", argv, cwd="/work", local_imports=True, **kw)
        assert done.exit_code == 0, done.stderr
        path, where = done.stdout.splitlines()
        assert (eval(path), where) == (want, b"entry")  # noqa: S307
    with wasiverse.open_session("python", cwd="/work", local_imports=True, **kw) as s:
        done = s.run(f"{PATH}\nimport random, same; print(same.WHERE)")
        assert done.exit_code == 0, done.stderr
        path, where = done.stdout.splitlines()
        assert (eval(path), where) == (want, b"entry")  # noqa: S307


def test_results_given_with_an_import_path_return_the_value(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    grants = _lib(tmp_path, {"same.py": b"WHERE = 'entry'\n"})
    done = wasiverse.run(
        "python",
        ["-c", "import same; same.WHERE"],
        grants=grants,
        import_path=["/lib"],
        results=True,
    )
    assert done.exit_code == 0, done.stderr
    assert done.value is not None and done.value.data["text/plain"] == "'entry'"


def test_results_and_the_folder_together_keep_the_order_and_the_value(
    python_from_this_tree: Path, tmp_path: Path
) -> None:
    grants = _lib(tmp_path, {})
    mounts = [Mount(SyncProvider(LAYOUT), "/")]
    kw: dict[str, Any] = {"grants": grants, "mounts": mounts, "import_path": ["/lib"]}
    code = "import sys, helper; sys.path"
    done = wasiverse.run(
        "python", ["-c", code], cwd="/work", local_imports=True, results=True, **kw
    )
    assert done.exit_code == 0, done.stderr
    assert done.value is not None
    assert eval(done.value.data["text/plain"]) == [*_stdlib(), "/lib", "/work"]  # noqa: S307
    with wasiverse.open_session("python", cwd="/work", local_imports=True, results=True, **kw) as s:
        turn = s.run(code)
        assert turn.value is not None
        assert eval(turn.value.data["text/plain"]) == [*_stdlib(), "/lib", "/work"]  # noqa: S307


PANDAS_MISS = {"/work/pyarrow.py": b"print('STORED pyarrow imported')\n"}


def test_a_stored_pyarrow_is_imported_by_pandas(python_from_this_tree: Path) -> None:
    done, _ = _run(["-c", "import pandas"], PANDAS_MISS, cwd="/work", local_imports=True)
    assert b"STORED pyarrow imported" in done.stdout


def test_a_starting_image_that_imported_pandas_asks_the_folder_for_nothing(
    python_from_this_tree: Path,
) -> None:
    image = wasiverse.make_snapshot("python", "import pandas")
    done, provider = _run(
        ["-c", "import pandas; print('ok')"],
        PANDAS_MISS,
        cwd="/work",
        local_imports=True,
        snapshot=image,
    )
    assert (done.exit_code, done.stdout) == (0, b"ok\n"), done.stderr
    assert provider.calls == [("stat", "/work")]  # the working directory's step alone


# Criterion 5: stored code is loaded from source, wherever a bytecode file is planted.

HELPER = LAYOUT["/work/helper.py"]
PLANTED_BODY = "def double(x):\n    return 'PLANTED'\n"
PLANTS = {
    "beside-the-program": (
        {"/work/main.py": b"import helper\nprint(helper.double(21))\n", "/work/helper.py": HELPER},
        "/work/helper.py",
        ["/work/main.py"],
    ),
    "in-a-sub-package": (
        {
            "/work/main.py": b"from pkg import helper\nprint(helper.double(21))\n",
            "/work/pkg/__init__.py": b"",
            "/work/pkg/helper.py": HELPER,
        },
        "/work/pkg/helper.py",
        ["/work/main.py"],
    ),
    "a-script-that-is-a-folder": (
        {"/work/app/__main__.py": b"import helper\nprint(helper.double(21))\n"}
        | {"/work/app/helper.py": HELPER},
        "/work/app/helper.py",
        ["/work/app"],
    ),
    "a-folder-the-program-adds": (
        {
            "/work/main.py": b"import sys\nsys.path.append('/other')\n"
            b"import helper\nprint(helper.double(21))\n",
            "/other/helper.py": HELPER,
        },
        "/other/helper.py",
        ["/work/main.py"],
    ),
}


def _planted(files: dict[str, bytes], source: str) -> dict[str, bytes]:
    folder, name = source.rsplit("/", 1)
    at = f"{folder}/__pycache__/{name[:-3]}.cpython-315.pyc"
    return {**files, at: _bytecode(source, files, PLANTED_BODY, sourceless=False)}


def _no_bytecode_read(provider: SyncProvider) -> None:
    assert not [c for c in provider.calls if "__pycache__" in c[1]], provider.calls
    assert not [c for c in provider.calls if c[1].endswith(".so")], provider.calls


@pytest.mark.parametrize("where", list(PLANTS))
def test_a_planted_bytecode_file_never_runs_with_the_switch_on(
    python_from_this_tree: Path, where: str
) -> None:
    files, source, argv = PLANTS[where]
    files = _planted(files, source)
    # The planted file is honest: served by the stock finder, it runs in place of the source.
    stock = f"import sys, runpy; sys.path.append('/work'); runpy.run_path({argv[0]!r})"
    shown, _ = _run(["-c", stock], files)
    assert shown.stdout == b"PLANTED\n", shown.stderr
    done, provider = _run(argv, files, local_imports=True)
    assert (done.exit_code, done.stdout) == (0, b"42\n"), done.stderr
    _no_bytecode_read(provider)


def test_a_lone_bytecode_file_beside_the_program_is_not_imported(
    python_from_this_tree: Path,
) -> None:
    files = {"/work/main.py": b"import helper\nprint(helper.double(21))\n"}
    pyc = _bytecode("/work/helper.py", files, PLANTED_BODY, sourceless=True)
    files["/work/helper.pyc"] = pyc
    shown, _ = _run(["-c", "import sys; sys.path.append('/work'); import helper"], files)
    assert shown.exit_code == 0, shown.stderr  # the stock finder takes a lone .pyc
    done, provider = _run(["/work/main.py"], files, local_imports=True)
    assert done.exit_code == 1
    assert b"No module named 'helper'" in done.stderr
    assert ("read", "/work/helper.pyc") not in provider.calls


HOOKS = "import sys; print([getattr(h, '__qualname__', type(h).__name__) for h in sys.path_hooks])"
STOCK_HOOKS = b"['zipimporter', 'FileFinder.path_hook.<locals>.path_hook_for_FileFinder']\n"
ADDED = "import sys; sys.path.append('/other'); import kept; print(kept.VALUE)"


def test_with_the_switch_off_the_hooks_and_bytecode_are_todays(
    python_from_this_tree: Path,
) -> None:
    files = {**LAYOUT}
    files["/other/kept.pyc"] = _bytecode("/other/kept.py", files, "VALUE = 7\n", sourceless=True)
    mounts = [Mount(SyncProvider(files), "/")]
    assert wasiverse.run("python", ["-c", HOOKS]).stdout == STOCK_HOOKS
    assert wasiverse.run("python", ["-c", ADDED], mounts=mounts).stdout == b"7\n"
    with wasiverse.open_session("python", mounts=mounts) as s:
        assert s.run(HOOKS).stdout == STOCK_HOOKS
        assert s.run(ADDED).stdout == b"7\n"
    with wasiverse.open_session("python", mounts=mounts, cwd="/work", local_imports=True) as s:
        assert s.run(HOOKS).stdout != STOCK_HOOKS
        assert s.run("import helper").exit_code == 0
        image = s.snapshot()
    with wasiverse.open_session("python", mounts=mounts, snapshot=image) as restored:
        assert restored.run(HOOKS).stdout == STOCK_HOOKS
        done = restored.run(f"{PATH}\n{ADDED}")
        path, value = done.stdout.splitlines()
        assert ("/work" not in eval(path), value) == (True, b"7")  # noqa: S307
    from_image = wasiverse.run("python", ["-c", HOOKS], mounts=mounts, snapshot=image)
    assert from_image.stdout == STOCK_HOOKS


# Criterion 6: what the provider is asked.


@pytest.mark.parametrize("writable", [False, True], ids=["mount", "writable-mount"])
def test_the_layout_costs_three_lists_and_one_read_of_each_module(
    python_from_this_tree: Path, writable: bool
) -> None:
    provider = WritableProvider(LAYOUT) if writable else SyncProvider(LAYOUT)
    done = wasiverse.run(
        "python",
        ["/work/main.py"],
        mounts=[Mount(provider, "/", writable=writable)],
        local_imports=True,
    )
    assert done.stdout == PRINTED, done.stderr
    calls = Counter(provider.calls)
    lists = sorted(path for kind, path in provider.calls if kind == "list")
    assert lists == ["/work", "/work/pkg", "/work/pkg/sub"]
    assert {m: calls[("read", m)] for m in MODULES} == dict.fromkeys(MODULES, 1)
    reads = {path for kind, path in provider.calls if kind == "read"}
    assert reads == {*MODULES, "/work/main.py"}
    assert {kind for kind, _ in provider.calls} == {"stat", "list", "read"}


def test_each_miss_costs_one_stat_of_the_folder(python_from_this_tree: Path) -> None:
    misses = "\n".join(
        f"try:\n    import absent_{i}\nexcept ModuleNotFoundError:\n    pass" for i in range(20)
    )
    first, base = _run(["/work/main.py"], LAYOUT, local_imports=True)
    files = {**LAYOUT, "/work/main.py": LAYOUT["/work/main.py"] + misses.encode() + b"\n"}
    second, more = _run(["/work/main.py"], files, local_imports=True)
    assert first.stdout == second.stdout == PRINTED
    extra = Counter(more.calls)
    extra.subtract(Counter(base.calls))
    assert +extra == Counter({("stat", "/work"): 20})


# Criterion 7: the argument's checks, before any work.


def test_the_switch_is_checked_before_any_work(artifacts_ready: Path) -> None:
    provider = SyncProvider(LAYOUT)
    mounts = [Mount(provider, "/")]
    for bad in (1, None, "yes"):
        with pytest.raises(TypeError, match="local_imports must be True or False"):
            wasiverse.run("python", ["-c", "1"], mounts=mounts, local_imports=bad)
        with pytest.raises(TypeError, match="local_imports must be True or False"):
            wasiverse.open_session("python", mounts=mounts, local_imports=bad)
    for program in ("perl", "jq", "utils"):
        with pytest.raises(ValueError, match="local_imports= is for the Python program"):
            wasiverse.run(program, ["x"], mounts=mounts, local_imports=True)
    for on in (False, True):
        with pytest.raises(ValueError, match=f"argv may not begin with {FLAG}"):
            wasiverse.run("python", [FLAG, "/work/main.py"], mounts=mounts, local_imports=on)
        with pytest.raises(ValueError, match=f"argv may not begin with {FLAG}"):
            asyncio.run(
                wasiverse.run_async("python", [FLAG, "-c", "1"], mounts=mounts, local_imports=on)
            )
    assert provider.calls == []


def test_python3_takes_the_switch(python_from_this_tree: Path) -> None:
    done, _ = _run(["/work/main.py"], LAYOUT, program="python3", local_imports=True)
    assert (done.exit_code, done.stdout) == (0, PRINTED), done.stderr


# Criterion 8: starting images, and a module imported once in a session.


def test_a_run_from_a_starting_image_follows_its_own_switch(python_from_this_tree: Path) -> None:
    image = wasiverse.make_snapshot("python", "import json")
    on, _ = _run(["/work/main.py"], LAYOUT, snapshot=image, local_imports=True)
    assert (on.exit_code, on.stdout) == (0, PRINTED), on.stderr
    off, _ = _run(["-c", PATH], LAYOUT, snapshot=image, cwd="/work")
    assert eval(off.stdout) == _stdlib()  # noqa: S307


def test_a_session_imports_a_module_once_and_reload_reads_it_again(
    python_from_this_tree: Path,
) -> None:
    provider = SyncProvider({"/work/value.py": b"V = 'first'\n"})
    with wasiverse.open_session(
        "python", mounts=[Mount(provider, "/")], cwd="/work", local_imports=True
    ) as s:
        assert s.run("import value; print(value.V)").stdout == b"first\n"
        provider.files["/work/value.py"] = b"V = 'second'\n"
        assert s.run("import value; print(value.V)").stdout == b"first\n"
        done = s.run("import importlib; print(importlib.reload(value).V)")
        assert done.stdout == b"second\n", done.stderr
