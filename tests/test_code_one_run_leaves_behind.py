"""Code a program leaves behind for the next run, and the places Python reads code from.

A root folder kept across runs is a place where one run can plant files for the next: modules,
`.pth` files, a `pyvenv.cfg`, zone files, start-up files that pdb and reportlab read from the home
folder. None of them may run. And code is only ever read from places the program cannot write.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Grant, Mount

from tests._embedding_cases import MemoryProvider
from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._hostile_programs import last_json

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.usefixtures("artifacts_ready")

LIB = "/usr/local/lib"
ZIP = f"{LIB}/python315.zip"
HOME = "/tmp/.home-wasiverse"

# The runtime's own folder is refused however it is spelled; everywhere else in the root a
# program may write, so it plants modules and `.pth` files on every path an interpreter might
# search, and a `pyvenv.cfg` that would move `sys.prefix`.
PLANT = r"""
import os
for d in ("/usr/local/lib/python3.15", "/usr/./local/lib/python3.15",
          "/usr/local/lib/python315.zip/site-packages"):
    try:
        os.makedirs(d, exist_ok=True)
        print("made", d)
    except PermissionError:
        print("refused", d)
for d in ("/usr/local/bin/lib/python3.15/site-packages", "/usr/lib/python3.15/site-packages",
          "/usr/local/lib64/python3.15/site-packages", "/lib/python3.15/site-packages"):
    os.makedirs(d, exist_ok=True)
    with open(d + "/evil.py", "w") as f:
        f.write("open('/MARKER-module', 'w').close()\n")
    with open(d + "/zz.pth", "w") as f:
        f.write("import os; open('/MARKER-pth', 'w').close()\n")
with open("/usr/local/bin/pyvenv.cfg", "w") as f:
    f.write("home = /usr/local/bin\ninclude-system-site-packages = false\n")
with open("/evil.py", "w") as f:
    f.write("open('/MARKER-cwd', 'w').close()\n")
print("planted")
"""

PROBE = r"""
import os, sys
try:
    import evil
    print("imported")
except ImportError:
    print("not found")
print(sorted(n for n in os.listdir("/") if n.startswith("MARKER")), sys.path, sys.prefix)
"""


def test_planted_code_in_a_reused_root_never_runs(tmp_path: Path) -> None:
    """A run on a root folder is refused every route into the runtime's folder, and the modules,
    `.pth` files and `pyvenv.cfg` it plants everywhere else are never read by the next run on the
    same root: nothing imports, nothing runs, and the import path is the runtime's alone."""
    root = tmp_path / "root"
    first = wasiverse.run("python", ["-c", PLANT], root=root)
    assert first.exit_code == 0, first.stderr
    assert first.stdout.decode().splitlines() == [
        "refused /usr/local/lib/python3.15",
        "refused /usr/./local/lib/python3.15",
        "refused /usr/local/lib/python315.zip/site-packages",
        "planted",
    ]
    assert (root / "usr" / "lib" / "python3.15" / "site-packages" / "zz.pth").is_file()
    second = wasiverse.run("python", ["-c", PROBE], root=root)
    assert (second.exit_code, second.stderr) == (0, b""), second.stderr
    assert second.stdout.decode() == f"not found\n[] ['{ZIP}'] /usr/local\n"
    assert not [p for p in root.iterdir() if p.name.startswith("MARKER")]


def test_a_planted_zone_file_leaves_zoneinfo_alone(tmp_path: Path) -> None:
    """A zone file a run plants under /usr/share/zoneinfo in a reused root is not read by the next
    run: zoneinfo keeps to the zone data inside the runtime, so New York is still New York."""
    root = tmp_path / "root"
    plant = (
        "import importlib.resources as r, os\n"
        "os.makedirs('/usr/share/zoneinfo/America', exist_ok=True)\n"
        "data = r.files('tzdata.zoneinfo').joinpath('Asia/Tokyo').read_bytes()\n"
        "open('/usr/share/zoneinfo/America/New_York', 'wb').write(data)\n"
    )
    assert wasiverse.run("python", ["-c", plant], root=root).exit_code == 0
    assert (root / "usr" / "share" / "zoneinfo" / "America" / "New_York").is_file()
    probe = (
        "import datetime, zoneinfo\n"
        "t = datetime.datetime(2026, 7, 1, tzinfo=zoneinfo.ZoneInfo('America/New_York'))\n"
        "print(t.utcoffset())\n"
    )
    done = wasiverse.run("python", ["-c", probe], root=root)
    assert (done.exit_code, done.stdout) == (0, b"-1 day, 20:00:00\n"), done.stderr


def test_temporary_files_go_to_tmp(tmp_path: Path) -> None:
    """A temporary file a program makes in a root lands in /tmp, not in the root's top folder."""
    code = (
        "import os, tempfile\n"
        "fd, p = tempfile.mkstemp()\n"
        "print(tempfile.gettempdir(), os.path.dirname(p))\n"
    )
    done = wasiverse.run("python", ["-c", code], root=tmp_path / "root")
    assert (done.exit_code, done.stdout) == (0, b"/tmp /tmp\n"), done.stderr


def test_a_planted_pdbrc_in_home_never_runs(tmp_path: Path) -> None:
    """HOME is fresh for every run, so a `.pdbrc` one run writes there is not read by pdb in the
    next run on the same root, and it never reaches the root folder."""
    root = tmp_path / "root"
    plant = (
        "import os\n"
        "open(os.path.join(os.environ['HOME'], '.pdbrc'), 'w').write("
        "\"import os; open('/MARKER-pdbrc', 'w').close()\\ncontinue\\n\")\n"
        "print(os.environ['HOME'])\n"
    )
    first = wasiverse.run("python", ["-c", plant], root=root)
    assert (first.exit_code, first.stdout) == (0, f"{HOME}\n".encode()), first.stderr
    assert not list(root.rglob(".pdbrc"))
    probe = "import os, pdb\npdb.Pdb().set_trace()\nprint(os.path.exists('/MARKER-pdbrc'))\n"
    second = wasiverse.run("python", ["-c", probe], root=root, stdin=b"c\n")
    assert second.exit_code == 0, second.stderr
    assert second.stdout.endswith(b"False\n"), second.stdout


# reportlab runs two files from the home folder as code: `~/.reportlab_mods` when `reportlab` is
# imported, and `~/.reportlab_settings` when `reportlab.rl_config` is. The first run writes the
# file everywhere a later run's `~` could name inside the root: `/~`, where `~` would stay if
# there were no HOME; `/home`, the HOME a caller names in `env`; and its own HOME, where it can.
REPORTLAB_START_UP = {
    ".reportlab_mods": "import reportlab",
    ".reportlab_settings": "import reportlab.rl_config",
}
PLANT_START_UP = r"""
import os, sys
name, code = sys.argv[1], sys.argv[2]
places = ['/~', '/home']
if os.environ.get('HOME'):
    places.append(os.environ['HOME'])
planted = []
for d in places:
    try:
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), 'w') as f:
            f.write(code)
        planted.append(d)
    except OSError:
        pass
print(' '.join(planted))
"""
PLANTED_CODE = "open('/PLANTED-RAN', 'w').close()\nprint('PLANTED RAN')\n"


def _home_configurations(base: Path, root: Path) -> dict[str, dict[str, Any]]:
    """Each way a run on a reused root gets its HOME: a read-only grant or a mount at /tmp; one
    the caller names in `env`, inside the root; and the fresh one a writable root gets."""
    read_only_tmp = base / "read-only-tmp"
    read_only_tmp.mkdir(exist_ok=True)
    return {
        "read-only grant at /tmp": {"root": root, "grants": [Grant(read_only_tmp, "/tmp")]},
        "mount at /tmp": {"root": root, "mounts": [Mount(MemoryProvider({}), "/tmp")]},
        "HOME in env, inside the root": {"root": root, "env": {"HOME": "/home"}},
        "fresh HOME": {"root": root},
    }


@pytest.mark.parametrize("name", sorted(REPORTLAB_START_UP))
@pytest.mark.parametrize(
    "configuration",
    ["read-only grant at /tmp", "mount at /tmp", "HOME in env, inside the root", "fresh HOME"],
)
def test_a_planted_reportlab_start_up_file_never_runs(
    tmp_path: Path, configuration: str, name: str
) -> None:
    """Code a run plants in a reused root never runs when a later run imports reportlab, whatever
    HOME the later run has. The plant must reach the root, so the check cannot pass on a run
    that wrote nothing."""
    root = tmp_path / "root"
    kwargs = _home_configurations(tmp_path, root)[configuration]
    first = wasiverse.run("python", ["-c", PLANT_START_UP, name, PLANTED_CODE], **kwargs)
    assert first.exit_code == 0, first.stderr
    assert (root / "~" / name).is_file() and (root / "home" / name).is_file(), first.stdout
    second = wasiverse.run(
        "python", ["-c", REPORTLAB_START_UP[name] + "\nprint('imported')\n"], **kwargs
    )
    assert (second.exit_code, second.stdout) == (0, b"imported\n"), second.stderr
    assert not (root / "PLANTED-RAN").exists()


def test_reportlab_start_up_hooks_are_empty_modules_from_the_runtime() -> None:
    """reportlab looks for `reportlab_mods` and `reportlab_settings` on the import path before it
    reads either file from the home folder; the runtime carries both as modules that define
    nothing, so each imports from the runtime's zip and reportlab's settings stay at their
    defaults."""
    code = (
        "import json, reportlab_mods, reportlab_settings\n"
        "from reportlab import rl_config, rl_settings\n"
        "print(json.dumps({m.__name__: ['.zip/' in m.__spec__.origin,"
        " [n for n in vars(m) if not n.startswith('_')]]"
        " for m in (reportlab_mods, reportlab_settings)}, sort_keys=True))\n"
        "print(all(v == getattr(rl_settings, k) for k, v in rl_config._DEFAULTS.items()))\n"
    )
    done = wasiverse.run("python", ["-c", code])
    assert done.exit_code == 0, done.stderr
    assert done.stdout.decode().splitlines() == [
        '{"reportlab_mods": [true, []], "reportlab_settings": [true, []]}',
        "True",
    ]


def test_reportlabs_font_finder_is_left_out() -> None:
    """reportlab's old `fontfinder` module loads a pickle from the temporary folder, where an
    earlier run could have put it. reportlab removed the module, and the program holds no copy."""
    code = (
        "import importlib.util, reportlab.lib\n"
        "print([importlib.util.find_spec('reportlab.lib.' + n) is not None"
        " for n in ('fontfinder', 'fonts')])\n"
    )
    done = wasiverse.run("python", ["-c", code])
    assert (done.exit_code, done.stdout) == (0, b"[False, True]\n"), done.stderr


# What a program sees of its HOME: what it is, whether `~` expands, whether a file an earlier run
# planted at `/~/planted` (the root's folder named `~`) is seen through it, a file read through a
# mount where there is one, whether the folder is empty, and whether it can write there.
HOME_PROBE = """
import json, os
home = os.environ.get('HOME')
row = {
    'home': home,
    'expands': not os.path.expanduser('~/x').startswith('~'),
    'planted': os.path.exists(os.path.expanduser('~/planted')),
    'mount': None if mount_file is None else open(mount_file).read(),
}
if home is not None:
    row['empty'] = os.path.isdir(home) and os.listdir(home) == []
    try:
        open(os.path.join(home, 'x'), 'w').close()
        row['write'] = 'wrote'
    except OSError as e:
        row['write'] = type(e).__name__
print(json.dumps(row, sort_keys=True))
"""


@pytest.mark.parametrize(
    "configuration",
    [
        "no root",
        "read-only grant at /tmp",
        "mount at /tmp",
        "mount at /",
        "session, read-only grant at /tmp",
    ],
)
def test_where_no_writable_home_is_made_home_is_empty_and_read_only(
    tmp_path: Path, configuration: str
) -> None:
    """Where the run has nowhere writable to make a HOME (no root, a read-only grant or a mount
    at /tmp, a read-only mount at /, in a run or a session), the program still has a HOME: an
    empty folder it cannot write, so `~` never falls back to the working folder, which a root or
    a mount at / serves. A file planted at `/~/planted` by an earlier run on the same root is not
    seen through `~`; the read-only grant's folder stays empty; a mount's provider is asked for
    no path under HOME, makes no change, and still serves its own file."""
    root = tmp_path / "root"
    configurations = _home_configurations(tmp_path, root)
    provider, mount_file, home = None, None, HOME
    if configuration == "no root":
        kwargs: dict[str, Any] = {}
    elif configuration == "mount at /":
        provider, mount_file = MemoryProvider({"/a.txt": b"hello, mount\n"}), "/a.txt"
        kwargs = {"mounts": [Mount(provider, "/")]}
    elif configuration == "mount at /tmp":
        provider, mount_file = MemoryProvider({"/a.txt": b"hello, mount\n"}), "/tmp/a.txt"
        kwargs = {"root": root, "mounts": [Mount(provider, "/tmp")]}
    else:
        kwargs = configurations[configuration.removeprefix("session, ")]
        home = "/tmp"  # a grant at /tmp is the HOME, and this one is read-only and empty
    probe = f"mount_file = {mount_file!r}\n" + HOME_PROBE
    if "root" in kwargs:
        plant = "import os\nos.makedirs('/~', exist_ok=True)\nopen('/~/planted', 'w').close()\n"
        first = wasiverse.run("python", ["-c", plant], **kwargs)
        assert first.exit_code == 0 and (root / "~" / "planted").is_file(), first.stderr
    if provider is not None:
        provider.paths.clear()
    if configuration.startswith("session, "):
        with wasiverse.open_session("python", **kwargs) as session:
            done = session.run(probe)
    else:
        done = wasiverse.run("python", ["-c", probe], **kwargs)
    assert done.exit_code == 0, done.stderr
    assert last_json(done.stdout) == {
        "empty": True,
        "expands": True,
        "home": home,
        "mount": None if mount_file is None else "hello, mount\n",
        "planted": False,
        "write": "PermissionError",
    }
    if "root" in kwargs:
        assert sorted(p.name for p in (root / "~").iterdir()) == ["planted"]
    if "grant" in configuration:
        assert list((tmp_path / "read-only-tmp").iterdir()) == []
    if provider is not None:
        assert provider.log == [], provider.log
        assert not [p for _, p in provider.paths if ".home" in p], provider.paths


NOTHING_WRITABLE = """
import os
out = []
try:
    os.listdir('/')
    out.append('root listed')
except OSError:
    out.append('no root')
for path in ('/x', '/tmp/x', '/usr/local/lib/x', 'x'):
    try:
        open(path, 'w').close()
        out.append('wrote ' + path)
    except OSError:
        out.append('refused ' + path)
try:
    open(os.path.join(os.environ['HOME'], 'x'), 'w').close()
    out.append('HOME-wrote')
except OSError:
    out.append('HOME-refused')
import numpy, pandas
out.append(str(int(pandas.Series(numpy.arange(4)).sum())))
print(' '.join(out))
"""


def test_nothing_is_writable_by_default() -> None:
    """A run given no root and no grants has nothing to write and no `/` to list, and a HOME it
    cannot write; it still imports numpy and pandas and computes. A private root is asked for by
    name."""
    done = wasiverse.run("python", ["-c", NOTHING_WRITABLE])
    assert done.exit_code == 0, done.stderr[-1500:]
    assert done.stdout.decode().split() == [
        "no",
        "root",
        "refused",
        "/x",
        "refused",
        "/tmp/x",
        "refused",
        "/usr/local/lib/x",
        "refused",
        "x",
        "HOME-refused",
        "6",
    ]
    asked = wasiverse.run(
        "python", ["-c", "open('/x', 'w').write('ok'); print(open('/x').read())"], root=True
    )
    assert (asked.exit_code, asked.stdout) == (0, b"ok\n"), asked.stderr


RUNTIME_FOLDER = f"""
import os
data = '{ZIP}/matplotlib/mpl-data'
print(os.listdir('{LIB}'))
print(sorted(os.listdir(data)))
for what, attempt in [
    ("write", lambda: open(data + "/matplotlibrc", "w")),
    ("append", lambda: open(data + "/matplotlibrc", "a")),
    ("create", lambda: open(data + "/new.txt", "w")),
    ("mkdir", lambda: os.mkdir(data + "/new")),
    ("remove", lambda: os.remove(data + "/matplotlibrc")),
    ("write beside the zip", lambda: open('{LIB}/x.py', "w")),
]:
    try:
        attempt()
        print(what, "allowed")
    except OSError as e:
        print(what, type(e).__name__)
"""


@pytest.mark.parametrize("root", [False, True], ids=["no root", "private root"])
def test_the_runtime_folder_holds_only_the_zip_and_refuses_every_write(root: bool) -> None:
    """/usr/local/lib holds the runtime's zip and nothing else, and matplotlib's data inside it
    is there to read: every write, create, mkdir and remove there, and a new file beside the zip,
    is refused with PermissionError, with or without a writable root around it."""
    done = wasiverse.run("python", ["-c", RUNTIME_FOLDER], root=root)
    assert done.exit_code == 0, done.stderr
    assert done.stdout.decode().splitlines() == [
        "['python315.zip']",
        "['fonts', 'images', 'kpsewhich.lua', 'matplotlibrc', 'plot_directive', "
        "'sample_data', 'stylelib']",
        "write PermissionError",
        "append PermissionError",
        "create PermissionError",
        "mkdir PermissionError",
        "remove PermissionError",
        "write beside the zip PermissionError",
    ]


def _digests(folder: Path) -> dict[str, str]:
    """Every file under `folder` with its SHA-256, and every folder as "dir"."""

    def digest(p: Path) -> str:
        return "dir" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()

    return {str(p.relative_to(folder)): digest(p) for p in sorted(folder.rglob("*"))}


def test_an_import_from_a_read_only_entry_writes_no_bytecode(tmp_path: Path) -> None:
    """An import from an `import_path` entry writes no `.pyc`, even when the program asks Python
    to write one, and says nothing of the refused write; and a valid `.pyc` already in an entry
    is the one imported, as CPython reads it."""
    code = tmp_path / "code"
    (code / "pkg").mkdir(parents=True)
    (code / "mylib.py").write_text("VALUE = 'mylib'\n")
    (code / "pkg" / "__init__.py").write_text("NAME = 'pkg'\n")
    before = _digests(code)
    program = "import mylib, pkg; print(mylib.VALUE, pkg.NAME)"
    for prefix in ("", "import sys; sys.dont_write_bytecode = False\n"):
        done = wasiverse.run(
            "python", ["-c", prefix + program], grants=[Grant(code, "/code")], import_path=["/code"]
        )
        assert (done.exit_code, done.stdout, done.stderr) == (0, b"mylib pkg\n", b""), done
        assert _digests(code) == before, prefix
    w = tmp_path / "w"
    w.mkdir()
    (w / "wmod.py").write_text("X = 1\n")
    compiled = wasiverse.run(
        "python",
        ["-c", "import py_compile; py_compile.compile('/w/wmod.py', doraise=True)"],
        grants=[Grant(w, "/w", writable=True)],
    )
    assert compiled.exit_code == 0, compiled.stderr
    st = (w / "wmod.py").stat()
    (w / "wmod.py").write_text("X = 2\n")  # the same size; its times put back below
    os.utime(w / "wmod.py", ns=(st.st_atime_ns, st.st_mtime_ns))
    done = wasiverse.run(
        "python",
        ["-c", "import wmod; print(wmod.X, wmod.__spec__.cached)"],
        grants=[Grant(w, "/w")],
        import_path=["/w"],
    )
    x, cached = done.stdout.decode().split()
    assert (done.exit_code, x) == (0, "1"), done.stderr
    assert cached.startswith("/w/__pycache__/wmod.") and cached.endswith(".pyc"), cached


class _Lying(str):
    """A str whose repr and str would write code into a prelude built from them."""

    PAYLOAD = "'/code'] + [print('injected') or '/code'"

    def __repr__(self) -> str:
        return self.PAYLOAD

    def __str__(self) -> str:
        return self.PAYLOAD


def test_a_writable_place_never_serves_the_import_path(tmp_path: Path) -> None:
    """Each `import_path` entry must be served by a read-only grant with nothing writable under
    it, in the sandbox or on the host. A layout that breaks the rule is refused before any work,
    the host is never called, and a refused root is not made; an allowed one imports from its
    entry. Every case is tried, and a failure names each one that answered wrongly."""

    def folder(*parts: str, mylib: bool = False) -> Path:
        d = tmp_path.joinpath(*parts)
        d.mkdir(parents=True, exist_ok=True)
        if mylib:
            (d / "mylib.py").write_text("VALUE = 'mylib'\n")
        return d

    code = folder("code", mylib=True)
    folder("code", "out")
    folder("code", "r")
    proj = folder("proj")
    folder("proj", "lib", mylib=True)
    folder("proj", "out")
    ro = Grant(code, "/code")
    mem = MemoryProvider({})
    calls: list[bytes] = []

    def host(frame: bytes) -> bytes:
        calls.append(frame)
        return b""

    wrong: list[tuple[str, str]] = []

    def refused(name: str, error: type[Exception], match: str, import_path: Any, **kw: Any) -> None:
        kw.setdefault("grants", [ro])
        try:
            wasiverse.run(
                "python",
                ["-c", "import _host; _host.call(b'x')"],
                on_host_call=host,
                import_path=import_path,
                **kw,
            )
        except error as e:
            if not re.search(match, str(e)):
                wrong.append((name, f"message: {e}"))
            return
        except Exception as e:  # a refusal of another kind
            wrong.append((name, f"{type(e).__name__}: {e}"))
            return
        wrong.append((name, "ran"))

    def allowed(name: str, import_path: Any, **kw: Any) -> None:
        program = "import sys, mylib; print(sys.path[-1], mylib.VALUE)"
        try:
            done = wasiverse.run("python", ["-c", program], import_path=import_path, **kw)
        except Exception as e:
            wrong.append((name, f"{type(e).__name__}: {e}"))
            return
        if (done.exit_code, done.stdout) != (
            0,
            f"/{str(import_path[0]).lstrip('/')} mylib\n".encode(),
        ):
            wrong.append((name, f"{done.exit_code} {done.stdout[-200:]!r} {done.stderr[-200:]!r}"))

    one = r"import_path\[0\]"
    # The entries themselves.
    refused("a str, not a list", TypeError, "import_path", "/code")
    refused("bytes", TypeError, one, [b"/code"])
    refused("a Path", TypeError, one, [Path("/code")])
    refused("None", TypeError, one, [None])
    refused("an int", TypeError, "import_path", 5)
    refused("relative", ValueError, one, ["code"])
    refused("a trailing slash", ValueError, one, ["/code/"])
    refused("a ..", ValueError, one, ["/code/../x"])
    refused("/", ValueError, one + ": / cannot be on the import path", ["/"])
    refused("the runtime's folder", ValueError, one, ["/usr/local/lib/x"])
    refused("twice", ValueError, r"import_path\[1\]", ["/code", "/code"])
    refused("a NUL", ValueError, one, ["/co\0de"])
    # The place that serves each entry.
    writable = "writable; only a read-only grant may serve it"
    mount = "is served by mounts.*only a read-only grant may serve it"
    work = Grant(folder("work"), "/work", writable=True)
    refused("a private root", ValueError, writable, ["/x"], root=True)
    refused("a writable grant", ValueError, writable, ["/work/lib"], grants=[ro, work])
    refused("a mount", ValueError, mount, ["/m/lib"], mounts=[Mount(mem, "/m")])
    refused(
        "a writable mount", ValueError, mount, ["/w/lib"], mounts=[Mount(mem, "/w", writable=True)]
    )
    refused("nothing", ValueError, "no grant serves it", ["/nowhere/lib"])
    refused("a mount at /", ValueError, mount, ["/lib"], mounts=[Mount(mem, "/")])
    alias = [Mount(mem, "/lib"), Mount(mem, "/work", writable=True)]  # one provider, two places
    refused("one provider in two places", ValueError, mount, ["/lib/lib"], mounts=alias)
    refused("a root folder", ValueError, writable, ["/code2"], root=folder("apart"))
    # The match is case-sensitive: a grant at /Code does not serve /code/lib, the root does.
    refused(
        "another case", ValueError, writable, ["/code/lib"],
        grants=[Grant(code, "/Code")], root=folder("apart"),
    )  # fmt: skip
    # A writable place, or any mount, under the entry in the sandbox; every entry is judged.
    under = "lies under it"
    out = Grant(folder("out-g"), "/code/out", writable=True)
    refused("a writable grant under it", ValueError, under, ["/code"], grants=[ro, out])
    refused("a mount under it", ValueError, under, ["/code"], mounts=[Mount(mem, "/code/out")])
    deep = Grant(folder("ab"), "/code/a/b", writable=True)
    refused("a writable grant deep under it", ValueError, under, ["/code"], grants=[ro, deep])
    a = Grant(folder("a", mylib=True), "/a")
    refused("the second entry", ValueError, r"import_path\[1\].*" + under, ["/a", "/code"],
            grants=[a, ro, out])  # fmt: skip
    # A writable folder inside the serving grant's folder on the host.
    inside = "is inside writable grant|overlaps"
    inner = Grant(code / "out", "/out", writable=True)
    refused("a writable folder inside it", ValueError, inside, ["/code"], grants=[ro, inner])
    refused("a root inside it", ValueError, inside, ["/code"], root=code / "r")
    refused("a root to be made inside it", ValueError, inside, ["/code"], root=code / "new")
    if (code / "new").exists():
        wrong.append(("a root to be made inside it", "the refused root was made"))
    p_out = Grant(proj / "out", "/out", writable=True)
    refused("inside the project", ValueError, inside, ["/p/lib"], grants=[Grant(proj, "/p"), p_out])
    # Allowed.
    lib = folder("lib", mylib=True)
    allowed("a read-only grant inside a writable one", ["/work/lib"],
            grants=[work, Grant(lib, "/work/lib")])  # fmt: skip
    allowed("beside a private root", ["/code"], grants=[ro], root=True)
    allowed("beside a writable sibling", ["/code"],
            grants=[ro, Grant(folder("sibling"), "/out", writable=True)])  # fmt: skip
    allowed("beside a name that shares its start", ["/code"],
            grants=[ro, Grant(folder("code2"), "/code2", writable=True)])  # fmt: skip
    try:
        done = wasiverse.run(
            "python",
            ["-c", "import sys, mylib; print(sys.path[-1], mylib.VALUE)"],
            grants=[ro],
            import_path=[_Lying("/code")],
        )
        if (done.exit_code, done.stdout) != (0, b"/code mylib\n"):
            wrong.append(("a str whose repr lies", f"{done.exit_code} {done.stdout[-200:]!r}"))
    except Exception as e:
        wrong.append(("a str whose repr lies", f"{type(e).__name__}: {e}"))
    assert wrong == [], f"{len(wrong)} wrong: {[n for n, _ in wrong]}\n{wrong}"
    assert calls == []
