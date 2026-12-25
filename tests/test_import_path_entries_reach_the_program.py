"""Folders and zips a read-only grant serves, named in `import_path`, are on `sys.path` after the
standard library in every way a program can be started; they never shadow a name the runtime
has; and a program that imports nothing from them runs exactly as it does without them."""

from __future__ import annotations

import ast
import asyncio
import zipfile
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Grant

from tests._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

CODE_FILES = {
    "mylib.py": "VALUE = 'mylib from the grant'\n",
    "pkg/__init__.py": "",
    "pkg/__main__.py": "import sys\nprint('pkg main', sys.argv)\n",
    "main.py": "import sys, mylib\nprint(sys.argv, mylib.VALUE)\nraise SystemExit(3)\n",
    "boom.py": "def f():\n    return 1 / 0\n\n\nf()\n",
    "s_eval.py": "eval('1/0')\n",
    "s_exec.py": "exec('x = 1/0')\n",
}
ORIG_ARGV = "import sys; print(sys.orig_argv, sorted(k for k in dir() if not k.startswith('__')))"
STUB = "import sys\nsys.stderr.write('HIT {name}\\n')\n"


def _folder(base: Path, name: str, files: dict[str, str]) -> Path:
    folder = base / name
    for rel, text in files.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(text)
    return folder


def _run(args: list[str], **options: Any) -> wasiverse.Completed:
    return wasiverse.run("python", args, **options)


def test_an_entry_is_on_sys_path_after_the_stdlib_in_every_mode(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """An entry a read-only grant serves follows the standard library's zip on `sys.path`, and
    its modules import under `-c`, `-m`, a script, standard input and `run_async`. A name with a
    quote and a double quote reaches `sys.path` exactly."""
    code = _folder(tmp_path, "code", CODE_FILES)
    on: dict[str, Any] = {"grants": [Grant(str(code), "/code")], "import_path": ["/code"]}
    plain = _run(["-c", "import sys; print(sys.path)"], grants=on["grants"])
    zip_entry = ast.literal_eval(plain.stdout.decode())[0]
    want = f"{[zip_entry, '/code']} mylib from the grant\n".encode()
    done = _run(["-c", "import sys, mylib; print(sys.path, mylib.VALUE)"], **on)
    assert (done.exit_code, done.stdout) == (0, want), done
    done = _run(["-m", "pkg", "x", "y"], **on)
    assert done.stdout == b"pkg main ['/code/pkg/__main__.py', 'x', 'y']\n", done
    done = _run(["/code/main.py", "s1"], **on)
    assert (done.exit_code, done.stdout) == (3, b"['/code/main.py', 's1'] mylib from the grant\n")
    done = _run([], stdin=b"import mylib; print(mylib.VALUE)\n", **on)
    assert (done.exit_code, done.stdout) == (0, b"mylib from the grant\n"), done
    awaited = asyncio.run(
        wasiverse.run_async(
            "python", ["-c", "import sys, mylib; print(sys.path, mylib.VALUE)"], **on
        )
    )
    assert (awaited.exit_code, awaited.stdout) == (0, want), awaited
    odd = _folder(tmp_path, "odd", {"odd.py": "WHO = 'odd'\n"})
    name = "/a'b\"c"
    done = _run(
        ["-c", "import sys, odd; print(sys.path[-1] == " + repr(name) + ", odd.WHO)"],
        grants=[Grant(str(odd), name)],
        import_path=[name],
    )
    assert (done.exit_code, done.stdout) == (0, b"True odd\n"), done


SAME = [
    (["-V"], None),
    (["-u", "-c", "print(1)"], None),
    (["-c", "import sys; sys.exit(7)"], None),
    (["-c", "raise SystemExit('bye')"], None),
    (["-c", "1/0"], None),
    (["/code/boom.py"], None),
    (["/code/nope.py"], None),
    (["-c", ORIG_ARGV], None),
    (["/code/s_eval.py"], None),
    (["/code/s_exec.py"], None),
    ([], b"eval('1/0')\n"),
]


@pytest.mark.parametrize(("args", "stdin"), SAME, ids=[str(a or "stdin") for a, _ in SAME])
def test_a_program_answers_the_same_with_an_import_path_as_without(
    artifacts_ready: Path, tmp_path: Path, args: list[str], stdin: bytes | None
) -> None:
    """A version banner, exits, tracebacks of every kind and `sys.orig_argv` are byte for byte
    the same whether or not an import path is given: nothing the runtime adds to set the path
    shows."""
    code = _folder(tmp_path, "code", CODE_FILES)
    grants = [Grant(str(code), "/code")]
    without = _run(args, grants=grants, stdin=stdin)
    with_path = _run(args, grants=grants, stdin=stdin, import_path=["/code"])
    assert (with_path.exit_code, with_path.stdout, with_path.stderr) == (
        without.exit_code,
        without.stdout,
        without.stderr,
    )


def test_an_entry_never_shadows_the_runtime_and_the_first_entry_wins(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A module or package of an entry named like one the runtime has (json, math, numpy, csv,
    uuid, host) is never the one imported; of two entries with the same module, the one named
    first is."""
    shadows = {f"{n}/__init__.py": f"SHADOW = '{n}'\n" for n in ("json", "numpy", "csv", "host")}
    shadows |= {"uuid.py": "SHADOW = 'uuid'\n", "math.py": "SHADOW = 'math'\n"}
    code = _folder(tmp_path, "code", shadows)
    program = (
        "import json, math, numpy, csv, uuid, host\n"
        "print([m.__name__ for m in (json, math, numpy, csv, uuid, host) if hasattr(m, 'SHADOW')])"
    )
    done = _run(["-c", program], grants=[Grant(str(code), "/code")], import_path=["/code"])
    assert (done.exit_code, done.stdout) == (0, b"[]\n"), done
    a = _folder(tmp_path, "a", {"same.py": "WHO = 'a'\n"})
    b = _folder(tmp_path, "b", {"same.py": "WHO = 'b'\n"})
    both = [Grant(str(a), "/a"), Grant(str(b), "/b")]
    for order, want in ((["/a", "/b"], b"a\n"), (["/b", "/a"], b"b\n")):
        done = _run(["-c", "import same; print(same.WHO)"], grants=both, import_path=order)
        assert (done.exit_code, done.stdout) == (0, want), (order, done)


def test_a_module_the_runtime_lacks_is_looked_for_once_on_the_path(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """pandas looks once for its optional pyarrow, which the set lacks, and finds an entry's
    stub, which it survives; `hashlib`, imported anew, looks once for `_hashlib`, and a stub of
    it ends the program with the `AttributeError` its missing names cause."""
    pyarrow = _folder(
        tmp_path, "pa", {"pyarrow.py": STUB.format(name="pyarrow") + "raise ImportError\n"}
    )
    done = _run(["-c", "import pandas"], grants=[Grant(str(pyarrow), "/e")], import_path=["/e"])
    assert done.exit_code == 0, done
    assert done.stderr.decode().count("HIT pyarrow") == 1, done.stderr
    hashlib = _folder(tmp_path, "hl", {"_hashlib.py": STUB.format(name="_hashlib")})
    anew = "import sys; sys.modules.pop('hashlib', None); import hashlib"
    done = _run(["-c", anew], grants=[Grant(str(hashlib), "/e")], import_path=["/e"])
    err = done.stderr.decode()
    assert done.exit_code == 1 and err.count("HIT _hashlib") == 1, done
    assert err.strip().splitlines()[-1].startswith("AttributeError"), err


def test_a_zip_on_the_import_path_imports_and_reads(artifacts_ready: Path, tmp_path: Path) -> None:
    """A zip inside a read-only grant, named as an entry, imports, and its resources and
    metadata read, as a folder's do; a missing zip entry is skipped as CPython skips one."""
    code = _folder(tmp_path, "code", {"mylib.py": "VALUE = 'mylib'\n"})
    with zipfile.ZipFile(code / "lib.zip", "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("zmod.py", "VALUE = 'zmod'\n")
        z.writestr("zpkg/__init__.py", "")
        z.writestr("zpkg/data.txt", "resource in a zip\n")
        z.writestr(
            "zdist-1.2.dist-info/METADATA", "Metadata-Version: 2.1\nName: zdist\nVersion: 1.2\n"
        )
    (code / "ddist-3.4.dist-info").mkdir()
    (code / "ddist-3.4.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: ddist\nVersion: 3.4\n"
    )
    grants = [Grant(str(code), "/code")]
    program = (
        "import zmod, importlib.resources as r, importlib.metadata as m\n"
        "print(zmod.__file__)\n"
        "print(r.files('zpkg').joinpath('data.txt').read_text(), end='')\n"
        "print(m.version('zdist'), m.version('ddist'))\n"
    )
    done = _run(["-c", program], grants=grants, import_path=["/code", "/code/lib.zip"])
    assert (done.exit_code, done.stdout) == (
        0,
        b"/code/lib.zip/zmod.py\nresource in a zip\n1.2 3.4\n",
    ), done
    program = "import sys, mylib; print(sys.path_importer_cache.get('/code/missing.zip'))"
    done = _run(["-c", program], grants=grants, import_path=["/code/missing.zip", "/code"])
    assert (done.exit_code, done.stdout) == (0, b"None\n"), done
