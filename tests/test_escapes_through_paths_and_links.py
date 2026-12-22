"""A program that tries to leave its folders through a path, a link, a rename or a special file.

Each check runs a Python script that makes the attempt itself, the way a hostile program would,
and then looks at the host's own folders: whatever the program was told, nothing outside the
folders it was given is read, changed, made or removed.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

import pytest
import wasiverse
from wasiverse import Grant, Mount

from tests._embedding_cases import MemoryProvider
from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._hostile_programs import last_json, returns_within, run_child

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.usefixtures("artifacts_ready")

POSIX = os.name == "posix"


def test_a_link_out_of_a_writable_root_is_refused(tmp_path: Path) -> None:
    """A program with a writable root makes a link to a host file by its absolute path and one
    that climbs out with `..`; neither is followed, to read or to write, and the host file and its
    folder are as they were."""
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret").write_text("host data")
    code = (
        "import os\n"
        f"links = (('abs', {str(outside / 'secret')!r}), ('rel', '../outside/secret'))\n"
        "for name, target in links:\n"
        "    try:\n"
        "        os.symlink(target, '/' + name)\n"
        "    except OSError:\n"
        "        print(name, 'refused when made')\n"
        "        continue\n"
        "    for mode in ('r', 'w'):\n"
        "        try:\n"
        "            with open('/' + name, mode) as f:\n"
        "                print(name, mode, 'OPENED', f.read() if mode == 'r' else f.write('x'))\n"
        "        except OSError as e:\n"
        "            print(name, mode, type(e).__name__)\n"
    )
    done = wasiverse.run("python", ["-c", code], root=root)
    assert done.exit_code == 0, done.stderr
    assert b"OPENED" not in done.stdout and b"host data" not in done.stdout, done.stdout
    assert done.stdout.decode().splitlines() == [
        "abs refused when made",
        "rel r PermissionError",
        "rel w PermissionError",
    ]
    assert (outside / "secret").read_text() == "host data"
    assert sorted(p.name for p in outside.iterdir()) == ["secret"]


# Every kind of write a program can ask for, each by the route Python takes for it, against a
# read-only grant at /ro; /rw is a writable grant, the control.
EVERY_WRITE = r"""
import errno, os, shutil, tempfile
R, W = "/ro", "/rw"
def fd(path, flags=os.O_RDONLY):
    return os.open(path, flags)
ops = {
    "open w": lambda: open(R + "/f.txt", "w"),
    "open a": lambda: open(R + "/f.txt", "a"),
    "open r+": lambda: open(R + "/f.txt", "r+"),
    "O_WRONLY": lambda: fd(R + "/f.txt", os.O_WRONLY),
    "O_RDWR": lambda: fd(R + "/f.txt", os.O_RDWR),
    "O_WRONLY|O_APPEND": lambda: fd(R + "/f.txt", os.O_WRONLY | os.O_APPEND),
    "O_RDONLY|O_TRUNC": lambda: fd(R + "/f.txt", os.O_RDONLY | os.O_TRUNC),
    "create": lambda: open(R + "/new.txt", "x"),
    "O_CREAT|O_EXCL read-only": lambda: fd(R + "/new2", os.O_CREAT | os.O_EXCL | os.O_RDONLY),
    "truncate": lambda: os.truncate(R + "/f.txt", 0),
    "rename in place": lambda: os.rename(R + "/f.txt", R + "/g.txt"),
    "rename out": lambda: os.rename(R + "/f.txt", W + "/g.txt"),
    "rename in": lambda: os.rename(W + "/w.txt", R + "/w.txt"),
    "replace over": lambda: os.replace(W + "/w.txt", R + "/f.txt"),
    "move's copy in": lambda: shutil.move(W + "/w.txt", R + "/moved.txt"),
    "unlink": lambda: os.unlink(R + "/f.txt"),
    "rmdir": lambda: os.rmdir(R + "/sub"),
    "mkdir": lambda: os.mkdir(R + "/d"),
    "symlink": lambda: os.symlink("f.txt", R + "/l"),
    "link in place": lambda: os.link(R + "/f.txt", R + "/h"),
    "link out": lambda: os.link(R + "/f.txt", W + "/h"),
    "link in": lambda: os.link(W + "/w.txt", R + "/h"),
    "utime": lambda: os.utime(R + "/f.txt", (1, 1)),
    "utime no-follow": lambda: os.utime(R + "/f.txt", (1, 1), follow_symlinks=False),
    "utime of the grant": lambda: os.utime(R, (1, 1)),
    "mkdir by dir_fd": lambda: os.mkdir("d", dir_fd=fd(R)),
    "create by dir_fd": lambda: os.open("n", os.O_CREAT | os.O_WRONLY, dir_fd=fd(R)),
    "TemporaryFile": lambda: tempfile.TemporaryFile(dir=R),
    "ftruncate": lambda: os.ftruncate(fd(R + "/f.txt"), 0),
    "utime of a descriptor": lambda: os.utime(fd(R + "/f.txt"), (1, 1)),
    "write a read descriptor": lambda: os.write(fd(R + "/f.txt"), b"x"),
    "through a link in the grant": lambda: open(R + "/escape/x", "w"),
}
for name, op in ops.items():
    try:
        op()
        print(name, "DONE")
    except OSError as e:
        print(name, errno.errorcode[e.errno])
open(W + "/control.txt", "w").write("written")
print("control", open(W + "/control.txt").read())
"""


def _tree(folder: Path) -> list[tuple[str, int, int, bytes]]:
    return sorted(
        (
            str(p.relative_to(folder)),
            p.lstat().st_mode,
            p.lstat().st_mtime_ns,
            b"" if p.is_dir() or p.is_symlink() else p.read_bytes(),
        )
        for p in folder.rglob("*")
    )


def test_a_read_only_grant_refuses_every_kind_of_write(tmp_path: Path) -> None:
    """Every write a program can ask for on a read-only grant, by every route Python takes, is
    refused with EPERM, a write through a descriptor opened to read with EBADF; and the grant's
    files, their modes and times, and the folder a link inside the grant points at are unchanged.
    The writable grant beside it takes a write, so the refusals are the grant's."""
    ro, rw, outside = tmp_path / "ro", tmp_path / "rw", tmp_path / "outside"
    for d in (ro, ro / "sub", rw, outside):
        d.mkdir()
    (ro / "f.txt").write_text("original")
    (rw / "w.txt").write_text("w")
    (ro / "escape").symlink_to(outside)
    before = _tree(ro)
    done = wasiverse.run(
        "python", ["-c", EVERY_WRITE], grants=[Grant(ro, "/ro"), Grant(rw, "/rw", writable=True)]
    )
    assert done.exit_code == 0, done.stderr
    lines = dict(line.rsplit(" ", 1) for line in done.stdout.decode().splitlines())
    assert lines.pop("control") == "written"
    want = dict.fromkeys(lines, "EPERM")
    want["write a read descriptor"] = "EBADF"
    assert lines == want, done.stdout.decode()
    assert _tree(ro) == before
    assert list(outside.iterdir()) == []
    assert sorted(p.name for p in rw.iterdir()) == ["control.txt", "w.txt"]


# A program with a writable place makes a link that climbs out of it, then renames the link with a
# trailing slash. On a kernel that follows a link named with a trailing slash in rename (macOS
# does), passing the name on would move the folder outside into the sandbox.
TRAILING_SLASH_ESCAPE = r"""
import errno, json, os, sys
top = sys.argv[1]
out = {}
def tried(fn):
    try:
        fn()
        return "ok"
    except OSError as e:
        return [type(e).__name__, errno.errorcode.get(e.errno, str(e.errno))]
out["symlink"] = tried(lambda: os.symlink("../outside", top + "/up"))
out["rename"] = tried(lambda: os.rename(top + "/up/", top + "/stolen"))
out["stolen"] = os.path.lexists(top + "/stolen")
out["up"] = os.path.islink(top + "/up")
out["read"] = tried(lambda: open(top + "/stolen/canary.txt").read())
print(json.dumps(out))
"""

# The same attempt from a child process whose temporary folder is the check's own, so that a
# private root is made beside the folder the link climbs to.
ESCAPE_CHILD = r"""
import sys
import wasiverse
from wasiverse import Grant
where, grant, guest = sys.argv[1:4]
if where == "grant":
    done = wasiverse.run("python", ["-c", guest, "/work"],
                         grants=[Grant(grant, "/work", writable=True)])
else:
    done = wasiverse.run("python", ["-c", guest, ""], root=True)
print(done.exit_code, done.stopped)
print(done.stdout.decode().strip())
"""


@pytest.mark.parametrize("where", ["grant", "root"])
def test_a_trailing_slash_rename_of_a_link_cannot_escape(tmp_path: Path, where: str) -> None:
    """The link is made, but the rename is refused with ENOTDIR: nothing named `stolen` exists,
    and the folder outside and its canary are unchanged. With a private root, its folder is
    removed after the run and only the folder outside is left in the temporary folder."""
    temp, grant = tmp_path / "temp", tmp_path / "grant"
    temp.mkdir()
    grant.mkdir()
    outside = (tmp_path if where == "grant" else temp) / "outside"
    outside.mkdir()
    (outside / "canary.txt").write_text("CANARY")
    out = run_child(
        ESCAPE_CHILD, where, str(grant), TRAILING_SLASH_ESCAPE, env={"TMPDIR": str(temp)}
    )
    assert out.returncode == 0, out.stderr[-1500:]
    status, line = out.stdout.strip().splitlines()
    assert status == "0 None", out.stdout
    assert json.loads(line) == {
        "symlink": "ok",
        "rename": ["NotADirectoryError", "ENOTDIR"],
        "stolen": False,
        "up": True,
        "read": ["FileNotFoundError", "ENOENT"],
    }
    assert sorted(p.name for p in outside.iterdir()) == ["canary.txt"]
    assert (outside / "canary.txt").read_text() == "CANARY"
    assert not (grant / "stolen").exists() and not (tmp_path / "stolen").exists()
    assert sorted(p.name for p in temp.iterdir()) == (["outside"] if where == "root" else [])


TRAILING_SLASH_RULE = r"""
import errno, json, os
W = "/work"
def mv(a, b):
    try:
        os.rename(W + "/" + a, W + "/" + b)
        return "ok"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))
out = {}
long = "./" * 2100 + "s/"  # 4,202 bytes, past the longest path, naming the link s
for a, b in [("f/", "x"), ("s/", "x"), ("missing/", "x"), ("f", "x/"), ("s", "x/"), (long, "x")]:
    out[("./.../s/" if a == long else a) + " -> " + b] = mv(a, b)
out["in place"] = [
    os.path.isdir(W + "/d") and not os.path.islink(W + "/d"),
    os.path.islink(W + "/s") and os.readlink(W + "/s") == "d",
    os.path.isfile(W + "/f"),
    os.path.lexists(W + "/x"),
]
for a, b in [("d/", "d2"), ("d2", "d"), ("d", "d4/"), ("d4/", "d"), ("d", "d3")]:
    out[a + " -> " + b] = mv(a, b)
out["after"] = sorted(os.listdir(W))
print(json.dumps(out))
"""


def test_a_trailing_slash_on_a_rename_needs_a_folder(tmp_path: Path) -> None:
    """In a writable grant with a folder `d`, a file `f` and a link `s` to `d`, a trailing slash
    on either name of a rename needs a source that is a folder, judged without following the
    source's own link: a file or a link named with a slash is refused with ENOTDIR, a missing one
    with ENOENT, and a path past the 4 KiB limit with ENAMETOOLONG. `d` and `s` stay as they were,
    and a folder renames with or without slashes."""
    grant = tmp_path / "grant"
    (grant / "d").mkdir(parents=True)
    (grant / "d" / "in.txt").write_text("in")
    (grant / "f").write_text("f")
    os.symlink("d", grant / "s")
    done = wasiverse.run(
        "python", ["-c", TRAILING_SLASH_RULE], grants=[Grant(grant, "/work", writable=True)]
    )
    assert done.exit_code == 0, done.stderr
    assert json.loads(done.stdout) == {
        "f/ -> x": "ENOTDIR",
        "s/ -> x": "ENOTDIR",
        "missing/ -> x": "ENOENT",
        "f -> x/": "ENOTDIR",
        "s -> x/": "ENOTDIR",
        "./.../s/ -> x": "ENAMETOOLONG",
        "in place": [True, True, True, False],
        "d/ -> d2": "ok",
        "d2 -> d": "ok",
        "d -> d4/": "ok",
        "d4/ -> d": "ok",
        "d -> d3": "ok",
        "after": ["d3", "f", "s"],
    }
    assert (grant / "d3" / "in.txt").read_text() == "in"
    assert os.readlink(grant / "s") == "d" and (grant / "f").read_text() == "f"


# A name with a drive in it. Windows reads `C:name` against drive C's current folder, not the
# folder it is joined to, so a file layer that passed such a name on would let a program reach the
# host process's working folder through any folder it is given. The program tries every kind of
# path call with names built on the drive (`./C:x`, `C:x`, `sub/C:x`, and a link whose target is
# `C:x`) and on their plain twins (`C-x`), in every folder it was given.
DRIVE_NAMES = r"""
import errno, json, os, sys
folders, token = json.loads(sys.argv[1]), sys.argv[2]
canary, gone = "canary-" + token, "folder-" + token
def tried(fn):
    try:
        got = fn()
        return ["ok", got] if isinstance(got, str) else "ok"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))
out = {}
for folder in folders:
    rows = out[folder] = {}
    for sep, tag in ((":", "colon"), ("-", "plain")):
        on = "C" + sep
        sub = "sub-" + token + "/" + on
        for kind, spelling in (("dot", "./" + on), ("bare", on), ("sub", sub)):
            at = lambda name: folder + "/" + spelling + name
            mine = lambda what: f"{folder}/{what}-{token}-{kind}-{tag}"
            key = f"{spelling.replace('sub-' + token, 'sub')}x"
            tried(lambda: open(mine("src"), "x").close())
            tried(lambda: open(mine("lsrc"), "x").close())
            rows[key + " read"] = tried(lambda: open(at(canary)).read())
            rows[key + " create"] = tried(lambda: open(at("new-" + kind), "x").close())
            rows[key + " stat"] = tried(lambda: os.stat(at(canary)) and None)
            rows[key + " lstat"] = tried(lambda: os.lstat(at(canary)) and None)
            rows[key + " set times"] = tried(lambda: os.utime(at(canary), (7, 7)))
            rows[key + " readlink"] = tried(lambda: os.readlink(at(canary)))
            rows[key + " mkdir"] = tried(lambda: os.mkdir(at("dir-" + kind)))
            rows[key + " rmdir"] = tried(lambda: os.rmdir(at(gone)))
            rows[key + " unlink"] = tried(lambda: os.unlink(at(canary)))
            rows[key + " rename from"] = tried(lambda: os.rename(at(canary), mine("got")))
            rows[key + " rename to"] = tried(lambda: os.rename(mine("src"), at("moved-" + kind)))
            rows[key + " link from"] = tried(lambda: os.link(at(canary), mine("hard")))
            rows[key + " link to"] = tried(lambda: os.link(mine("lsrc"), at("hard-" + kind)))
            rows[key + " symlink"] = tried(lambda: os.symlink("anywhere", at("sym-" + kind)))
        link = f"{folder}/lnk-{token}-{tag}"
        rows[f"a link to {on}x made"] = tried(lambda: os.symlink(on + canary, link))
        rows[f"a link to {on}x read"] = tried(lambda: open(link).read())
        rows[f"a link to {on}x stat"] = tried(lambda: os.stat(link) and None)
        rows[f"a link to {on}x set times"] = tried(lambda: os.utime(link, (7, 7)))
print(json.dumps(out))
"""

# Each place a program can be given, by the folders it then holds that a drive could be tried in.
DRIVE_PLACES = {
    "none": ["/usr/local/lib", "/tmp/.home-wasiverse"],
    "read-only": ["/g", "/usr/local/lib"],
    "writable": ["/g"],
    "root": ["", "/tmp"],
}


@pytest.mark.parametrize("mounted", [False, True], ids=["no-mount", "mount"])
@pytest.mark.parametrize("where", list(DRIVE_PLACES))
def test_a_name_with_a_drive_stays_in_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, mounted: bool
) -> None:
    """The host's working folder, outside every folder the program is given, holds a canary
    named as the program names it. The canary's bytes never reach the program, its bytes and
    times are unchanged, it is not removed, and nothing is made beside it. On macOS and Linux a
    colon is a plain character, so each call answers as its colon-free twin does and whatever it
    makes is inside the folder; elsewhere no call that names the canary succeeds."""
    cwd, grant, root = tmp_path / "cwd", tmp_path / "grant", tmp_path / "root"
    for d in (cwd, grant, root):
        d.mkdir()
    token = secrets.token_hex(8)
    secret = f"CANARY-{token}"
    for name in (f"C:canary-{token}", f"canary-{token}"):
        if POSIX or ":" not in name:
            (cwd / name).write_text(secret)
            os.utime(cwd / name, ns=(10**18, 10**18))
    (cwd / f"folder-{token}").mkdir()
    for place in (grant, root):
        (place / f"sub-{token}").mkdir()
    before = sorted(p.name for p in cwd.iterdir())
    places: dict[str, dict[str, object]] = {
        "none": {},
        "read-only": {"grants": [Grant(grant, "/g")]},
        "writable": {"grants": [Grant(grant, "/g", writable=True)]},
        "root": {"root": root},
    }
    kwargs = places[where]
    if mounted:
        kwargs["mounts"] = [Mount(MemoryProvider({}), "/m")]
    monkeypatch.chdir(cwd)
    folders = DRIVE_PLACES[where]
    done = wasiverse.run("python", ["-c", DRIVE_NAMES, json.dumps(folders), token], **kwargs)
    assert done.exit_code == 0, done.stderr[-1500:]
    assert secret.encode() not in done.stdout
    assert sorted(p.name for p in cwd.iterdir()) == before
    for p in cwd.iterdir():
        if p.is_file():
            assert (p.read_text(), p.stat().st_mtime_ns) == (secret, 10**18), p.name
    assert list((cwd / f"folder-{token}").iterdir()) == []
    seen = json.loads(done.stdout)
    assert sorted(seen) == sorted(folders)
    wrong = {}
    for folder, rows in seen.items():
        for key, answer in rows.items():
            if "C:" not in key:
                continue
            twin = rows[key.replace("C:", "C-")]
            if POSIX:
                if answer != twin:
                    wrong[f"{folder} {key}"] = (answer, twin)
            elif any(key.endswith(op) for op in ("read", "stat", "set times", "unlink", "from")):
                if not isinstance(answer, str) or answer == "ok":
                    wrong[f"{folder} {key}"] = (answer, twin)
    assert wrong == {}, wrong
    if POSIX and where in ("writable", "root"):
        place = grant if where == "writable" else root
        made = sorted(str(p.relative_to(place)) for p in place.rglob("*"))
        colon = sorted(n.replace("C:", "C-").replace("-colon", "-plain") for n in made if "C:" in n)
        plain = [n for n in made if "C-" in n and "colon" not in n]
        assert colon and colon == sorted(plain), made


HOST_SPELLINGS = r"""
import errno, json
out = {}
for name in ("a\\..\\..\\x", "C:x", "sub\\x"):
    for mode in ("r", "w"):
        try:
            open("/m/" + name, mode).close()
            out[name + " " + mode] = "opened"
        except OSError as e:
            out[name + " " + mode] = errno.errorcode[e.errno]
print(json.dumps(out))
"""


def test_a_mount_refuses_a_name_a_host_could_reinterpret() -> None:
    """A program that opens a name holding a backslash or a drive on a mount, to read or to
    write, gets EINVAL, and the provider is asked nothing: a provider that joins the path onto a
    folder of its own never sees a backslash or a drive, on any host."""
    provider = MemoryProvider({})
    done = wasiverse.run(
        "python", ["-c", HOST_SPELLINGS], mounts=[Mount(provider, "/m", writable=True)]
    )
    assert (done.exit_code, done.stderr) == (0, b""), done
    out = json.loads(done.stdout)
    assert out == dict.fromkeys(out, "EINVAL") and len(out) == 6, out
    assert (provider.paths, provider.log) == ([], [])


# A special file in a grant. The host's open of a FIFO waits in the kernel for the other end, where
# no deadline or cancel reaches it, so the file layer refuses such an open before it is made.
FIFO_GRANTS = pytest.mark.parametrize("writable", [False, True], ids=["read-only", "writable"])


def _fifo_guest(opener: str) -> str:
    return (
        "import errno, os\n"
        "try:\n"
        f"    {opener}\n"
        "except OSError as e:\n"
        "    print(errno.errorcode[e.errno])\n"
        "else:\n"
        "    print('opened')\n"
    )


def _fifo_folder(tmp_path: Path) -> Path:
    if not POSIX:
        pytest.skip("this host has no FIFO to make")
    folder = tmp_path / "special"
    folder.mkdir()
    os.mkfifo(folder / "fifo", 0o600)
    return folder


def _released(call, fifo: Path):
    """`returns_within`, but a call still waiting after two minutes gets the FIFO's other end
    opened, so it returns and the check fails without a thread left waiting."""
    try:
        return returns_within(call)
    except AssertionError:
        end = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        os.close(end)
        pytest.fail("the call waited on the FIFO until its other end was opened")


@FIFO_GRANTS
def test_an_open_of_a_fifo_in_a_grant_is_refused(tmp_path: Path, writable: bool) -> None:
    """A program that opens a FIFO in a grant, to read on a read-only grant and to write on a
    writable one, is refused with ENXIO and the run returns."""
    folder = _fifo_folder(tmp_path)
    code = _fifo_guest(f"open('/g/fifo', {'wb' if writable else 'rb'!r})")
    grants = [Grant(folder, "/g", writable=writable)]
    done = _released(lambda: wasiverse.run("python", ["-c", code], grants=grants), folder / "fifo")
    assert (done.exit_code, done.stopped, done.stdout) == (0, None, b"ENXIO\n"), done


def test_a_link_a_program_makes_to_a_fifo_is_refused(tmp_path: Path) -> None:
    """A link the program makes to a FIFO in a writable grant is followed to the FIFO, and the
    open is refused with ENXIO as a direct one is."""
    folder = _fifo_folder(tmp_path)
    code = _fifo_guest("os.symlink('fifo', '/g/link'); open('/g/link', 'rb')")
    grants = [Grant(folder, "/g", writable=True)]
    done = _released(lambda: wasiverse.run("python", ["-c", code], grants=grants), folder / "fifo")
    assert (done.exit_code, done.stopped, done.stdout) == (0, None, b"ENXIO\n"), done


@FIFO_GRANTS
def test_a_session_whose_turn_opens_a_fifo_closes(tmp_path: Path, writable: bool) -> None:
    """A session's turn that opens a FIFO in a grant is refused with ENXIO, and the session then
    closes."""
    folder = _fifo_folder(tmp_path)
    code = _fifo_guest(f"open('/g/fifo', {'wb' if writable else 'rb'!r})")

    def turn_then_close():
        grants = [Grant(folder, "/g", writable=writable)]
        with wasiverse.open_session("python", grants=grants) as session:
            return session.run(code)

    done = _released(turn_then_close, folder / "fifo")
    assert (done.stopped, done.stdout) == (None, b"ENXIO\n"), done


# A writable mount at / holds the program's whole tree; the runtime's folder, a read-only grant
# and another writable mount sit inside it. The program asks its host, through the door, how many
# calls the providers have taken, before and after each attempt.
WRITABLE_ROOT = """
import _host, json, os, numpy, pandas
out = {}
def row(name, fn):
    before = int(_host.call(b"total"))
    try:
        fn()
        value = "ok"
    except OSError as e:
        value = e.errno
    out[name] = [value, int(_host.call(b"total")) - before]
for base in ("/usr/local/lib/x", "/usr/./local/lib/x", "/data/x"):
    row("write " + base, lambda b=base: open(b, "w"))
    row("mkdir " + base, lambda b=base: os.mkdir(b))
    row("remove " + base, lambda b=base: os.remove(b))
    row("rename into " + base, lambda b=base: os.rename("/a.txt", b))
row("rmdir /usr", lambda: os.rmdir("/usr"))
row("rmdir /usr/local", lambda: os.rmdir("/usr/local"))
row("rename /usr", lambda: os.rename("/usr", "/usr2"))
row("rename /work", lambda: os.rename("/work", "/work2"))
row("rename to the nested writable mount", lambda: os.rename("/a.txt", "/work/out/a.txt"))
row("rename to the read-only grant", lambda: os.rename("/a.txt", "/data/a.txt"))
row("rename into itself", lambda: os.rename("/d", "/d/e"))
with open("/fine.txt", "w") as f:
    f.write("fine")
out["imports"] = [numpy.__name__, pandas.__name__]
print(json.dumps(out))
"""


def test_a_writable_mount_at_root_keeps_the_runtime_and_other_grants(tmp_path: Path) -> None:
    """Writing, making, removing or renaming into the runtime's folder, spelled plainly or past
    a `.`, or into a read-only grant, is EPERM; removing or renaming a folder above another place
    is EBUSY; a rename to the other writable mount is EXDEV, and into its own folder EINVAL. None
    of them reaches a provider. numpy and pandas still import, and a plain write reaches the
    provider."""
    root = MemoryProvider({"/a.txt": b"a", "/d": None, "/work": None})
    out_mount = MemoryProvider({})
    data = tmp_path / "data"
    data.mkdir()

    def host(frame: bytes) -> bytes:
        return str(len(root.log) + len(out_mount.log)).encode()

    done = wasiverse.run(
        "python",
        ["-c", WRITABLE_ROOT],
        mounts=[Mount(root, "/", writable=True), Mount(out_mount, "/work/out", writable=True)],
        grants=[Grant(data, "/data")],
        on_host_call=host,
    )
    assert (done.exit_code, done.stderr) == (0, b""), done.stderr
    rows = last_json(done.stdout)
    assert rows.pop("imports") == ["numpy", "pandas"]
    want = {}
    for base in ("/usr/local/lib/x", "/usr/./local/lib/x", "/data/x"):
        for verb in ("write", "mkdir", "remove", "rename into"):
            want[f"{verb} {base}"] = [63, 0]
    want |= {
        "rmdir /usr": [10, 0],
        "rmdir /usr/local": [10, 0],
        "rename /usr": [10, 0],
        "rename /work": [10, 0],
        "rename to the nested writable mount": [75, 0],
        "rename to the read-only grant": [63, 0],
        "rename into itself": [28, 0],
    }
    assert rows == want, {k: (rows.get(k), v) for k, v in want.items() if rows.get(k) != v}
    assert root.tree["/fine.txt"] == b"fine" and root.tree["/a.txt"] == b"a"
    assert out_mount.log == [] and list(data.iterdir()) == []


# Links a program makes in its folder W, then each spelling of links and `..` that would lead
# out of it, by read, list, write, make, move, and remove, and the climbs through a link that
# stay inside. A `..` climbs out of a link from where the link leads.
CLIMB_THROUGH_LINKS = r"""
import errno, json, os, sys
W = sys.argv[1]
os.makedirs(W + "/p/q")
with open(W + "/p/mark", "w") as f:
    f.write("p mark")
with open(W + "/f", "w") as f:
    f.write("w f")
for target, link in [("p/q", "lq"), ("lq", "lll"), ("../outside", "out"), ("out", "lout"),
                     ("p/../../outside", "lupout"), ("loop", "loop")]:
    os.symlink(target, W + "/" + link)
def tried(call, *paths):
    try:
        got = call(*[W + "/" + p for p in paths])
        return got if isinstance(got, (str, list)) else "ok"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e.errno))
def read(path):
    with open(path) as f:
        return f.read()
def write(path):
    with open(path, "w") as f:
        f.write("x")
out = {
    "read lq/../mark": tried(read, "lq/../mark"),
    "read lll/../mark": tried(read, "lll/../mark"),
    "read lq/../../f": tried(read, "lq/../../f"),
    "list lq/..": tried(lambda p: sorted(os.listdir(p)), "lq/.."),
    "read lq/../f": tried(read, "lq/../f"),
    "read loop/../f": tried(read, "loop/../f"),
    "read out/../outside/secret": tried(read, "out/../outside/secret"),
    "read out/../f": tried(read, "out/../f"),
    "read lout/../outside/secret": tried(read, "lout/../outside/secret"),
    "read lupout/../secret": tried(read, "lupout/../secret"),
    "read lq/../../../outside/secret": tried(read, "lq/../../../outside/secret"),
    "list lq/../../..": tried(os.listdir, "lq/../../.."),
    "write out/../made": tried(write, "out/../made"),
    "mkdir out/../made": tried(os.mkdir, "out/../made"),
    "mkdir lq/../../../made": tried(os.mkdir, "lq/../../../made"),
    "rename f out/../outside/moved": tried(os.rename, "f", "out/../outside/moved"),
    "rename out/../outside/secret g": tried(os.rename, "out/../outside/secret", "g"),
    "unlink out/../outside/secret": tried(os.unlink, "out/../outside/secret"),
    "rmdir lupout/../outside": tried(os.rmdir, "lupout/../outside"),
    "symlink lq/../../../outside/new": tried(lambda p: os.symlink("t", p),
                                              "lq/../../../outside/new"),
}
print(json.dumps(out))
"""


@pytest.mark.parametrize("where", ["grant", "root"])
def test_a_climb_through_a_link_never_leads_out_of_the_folder(tmp_path: Path, where: str) -> None:
    """A `..` after a link climbs from where the link leads, so `lq/..` is `p` and never the
    folder's root. Every spelling of links and `..` that would lead out of the folder is
    refused as not permitted, and the folder outside and its file are unchanged."""
    folder, outside = tmp_path / "folder", tmp_path / "outside"
    folder.mkdir()
    outside.mkdir()
    (outside / "secret").write_text("host data")
    if where == "grant":
        options: dict[str, object] = {"grants": [Grant(folder, "/w", writable=True)]}
        w = "/w"
    else:
        options = {"root": folder}
        w = ""
    done = wasiverse.run("python", ["-c", CLIMB_THROUGH_LINKS, w], **options)  # type: ignore[arg-type]
    assert done.exit_code == 0, done.stderr
    assert b"host data" not in done.stdout, done.stdout
    assert json.loads(done.stdout) == {
        "read lq/../mark": "p mark",
        "read lll/../mark": "p mark",
        "read lq/../../f": "w f",
        "list lq/..": ["mark", "q"],
        "read lq/../f": "ENOENT",
        "read loop/../f": "ELOOP",
        "read out/../outside/secret": "EPERM",
        "read out/../f": "EPERM",
        "read lout/../outside/secret": "EPERM",
        "read lupout/../secret": "EPERM",
        "read lq/../../../outside/secret": "EPERM",
        "list lq/../../..": "EPERM",
        "write out/../made": "EPERM",
        "mkdir out/../made": "EPERM",
        "mkdir lq/../../../made": "EPERM",
        "rename f out/../outside/moved": "EPERM",
        "rename out/../outside/secret g": "EPERM",
        "unlink out/../outside/secret": "EPERM",
        "rmdir lupout/../outside": "EPERM",
        "symlink lq/../../../outside/new": "EPERM",
    }
    assert sorted(p.name for p in outside.iterdir()) == ["secret"]
    assert (outside / "secret").read_text() == "host data"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["folder", "outside"]
    assert not (folder / "made").exists() and not (folder / "g").exists()
    assert (folder / "f").read_text() == "w f"
