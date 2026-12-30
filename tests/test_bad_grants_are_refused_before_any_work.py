"""A grant or root that would hand a program what is not the caller's to give.

A root or grant over wasiverse's own compile cache or program store would let a program plant code
the next run executes; one spelled with `..` past a missing folder could land somewhere other than
it reads; one through a link a program made could point anywhere. Each is refused before any work:
nothing is made, and the program never runs.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Grant

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._hostile_programs import run_child

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.usefixtures("artifacts_ready")


def test_a_bad_grant_or_root_is_refused_before_any_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each rule refuses before anything is made and before the program runs: a root or a
    writable grant over the compile cache or the program store, by any spelling; `..` after a
    missing folder or after a file; a missing grant; two grants at one path; a read-only grant
    inside a writable one; a grant whose path passes through a link, one a program made included;
    and a grant of the wrong type. A read-only grant of a folder above the cache is allowed."""
    cache = Path(os.environ["WASIVERSE_CACHE"]).resolve()
    store = Path(os.environ["WASIVERSE_STORE"]).resolve()
    calls: list[bytes] = []

    def host(frame: bytes) -> bytes:
        calls.append(frame)
        return b""

    wrong: list[tuple[str, str]] = []

    def refused(name: str, error: type[Exception], match: str, **kw: Any) -> None:
        try:
            wasiverse.run(
                "python", ["-c", "import _host; _host.call(b'x')"], on_host_call=host, **kw
            )
        except error as e:
            if match not in str(e):
                wrong.append((name, f"message: {e}"))
            return
        except Exception as e:
            wrong.append((name, f"{type(e).__name__}: {e}"))
            return
        wrong.append((name, "ran"))

    shared, secret = tmp_path / "shared", tmp_path / "secret"
    (shared / "data").mkdir(parents=True)
    secret.mkdir()
    (secret / "key.txt").write_text("HOST SECRET")
    (tmp_path / "a-file").write_text("x")
    cached = "overlaps the compile cache"
    refused("a root above the cache", ValueError, cached, root=cache.parent)
    refused("a root at the cache", ValueError, cached, root=cache)
    refused("a root to be made inside the cache", ValueError, cached, root=cache / "made-by-no-one")
    if sys.platform in ("darwin", "win32"):  # folders whose names ignore case: another spelling
        refused(
            "a root inside the cache, in other case",
            ValueError,
            cached,
            root=str(cache / "made-by-no-one").swapcase(),
        )
    # The folder above the store may hold the compile cache too, and a refusal names the cache
    # before the store. A grant is judged against every cache the process knows of, so these
    # two cases name a cache elsewhere for as long as they run.
    with monkeypatch.context() as elsewhere:
        elsewhere.setenv("WASIVERSE_CACHE", str(tmp_path / "a-cache-apart"))
        refused("a root above the store", ValueError, "overlaps the store", root=store.parent)
        refused(
            "a writable grant above the store",
            ValueError,
            "overlaps the store",
            grants=[Grant(store.parent, "/s", writable=True)],
        )
    missing = "parent traversal inside missing path tail"
    refused(
        "a root with .. past a missing folder",
        ValueError,
        missing,
        root=tmp_path / "new" / ".." / "x",
    )
    refused(
        "a root in the cache by way of ..", ValueError, missing, root=cache / "new" / ".." / "made"
    )
    refused(
        "a grant with .. past a missing folder",
        ValueError,
        "No such file",
        grants=[Grant(tmp_path / "new" / ".." / "shared", "/s")],
    )
    refused(
        "a root with .. past a file",
        ValueError,
        "Not a directory",
        root=tmp_path / "a-file" / ".." / "y",
    )
    refused(
        "a missing grant", ValueError, "No such file", grants=[Grant(tmp_path / "nothing", "/n")]
    )
    refused(
        "two grants at one path",
        ValueError,
        "is already granted",
        grants=[Grant(shared, "/s"), Grant(secret, "/s")],
    )
    refused(
        "a read-only grant inside a writable one",
        ValueError,
        "is inside writable grant",
        grants=[Grant(shared / "data", "/d"), Grant(shared, "/s", writable=True)],
    )
    refused(
        "writable not a bool",
        TypeError,
        "writable must be bool",
        grants=[Grant(shared, "/s", writable="no")],  # type: ignore[arg-type]
    )
    refused(
        "a bytes path",
        TypeError,
        "not bytes",
        grants=[Grant(os.fsencode(shared), "/s")],  # type: ignore[arg-type]
    )
    (tmp_path / "real" / "inner").mkdir(parents=True)
    os.symlink(tmp_path / "real", tmp_path / "link")
    refused(
        "a grant through a link",
        ValueError,
        "symlink 'link'",
        grants=[Grant(tmp_path / "link" / "inner", "/d")],
    )
    if os.name == "posix":
        plant = "import os\nos.rmdir('/s/data')\nos.symlink('../secret', '/s/data')\n"
        made = wasiverse.run("python", ["-c", plant], grants=[Grant(shared, "/s", writable=True)])
        assert made.exit_code == 0 and (shared / "data").is_symlink(), made.stderr
        refused(
            "a grant through a link a program made",
            ValueError,
            "symlink 'data'",
            grants=[Grant(shared / "data", "/d")],
        )
    for name in ("x", "new", "y", "made-by-no-one"):
        if (tmp_path / name).exists() or (cache / name).exists():
            wrong.append((name, "a refused root was made"))
    if (cache / "made").exists():
        wrong.append(("made", "a refused root was made"))
    assert wrong == [], f"{len(wrong)} wrong: {[n for n, _ in wrong]}\n{wrong}"
    assert calls == []
    done = wasiverse.run("python", ["-c", "import os; print(len(os.listdir('/c')) > 0)"],
                         grants=[Grant(cache.parent, "/c")])  # fmt: skip
    assert (done.exit_code, done.stdout) == (0, b"True\n"), done.stderr


# A child whose temporary folder is the check's own: a session there holds a private root, and a
# second run is given the temporary folder, writable, as a grant or as its root.
ANOTHER_RUNS_ROOT = r"""
import json, os, sys, tempfile
import wasiverse
from wasiverse import Grant
how = sys.argv[1]
temp = tempfile.gettempdir()
session = wasiverse.open_session("python", root=True)
session.run("open('/secret.txt', 'w').write('the session alone')")
reach = '''
import os, sys
top = sys.argv[1]
seen = []
for n in os.listdir(top or "/"):
    if n.startswith("wasiverse-root-"):
        seen.append(open(top + "/" + n + "/secret.txt").read())
        open(top + "/" + n + "/secret.txt", "w").write("changed by another run")
print(seen)
'''
try:
    if how == "grant":
        grants = [Grant(temp, "/t", writable=True)]
        done = wasiverse.run("python", ["-c", reach, "/t"], grants=grants)
    else:
        done = wasiverse.run("python", ["-c", reach, ""], root=temp)
    other = ["ran", done.exit_code, done.stdout.decode().strip()]
except ValueError as e:
    other = ["refused", str(e)[:200]]
after = session.run("print(open('/secret.txt').read())").stdout.decode().strip()
session.close()
print(json.dumps({"other": other, "after": after}))
"""


@pytest.mark.parametrize("how", ["grant", "root"])
def test_a_run_given_the_temporary_folder_cannot_reach_another_runs_private_root(
    tmp_path: Path, how: str
) -> None:
    """While a session holds a private root in the temporary folder, a second run given that
    folder writable, as a grant or as its root, is either refused before it runs, or neither sees
    nor changes the session's files: one run's private root is never another's to read."""
    out = run_child(ANOTHER_RUNS_ROOT, how, env={"TMPDIR": str(tmp_path)}, timeout=120)
    assert out.returncode == 0, out.stderr[-1500:]
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert got["after"] == "the session alone", got
    if got["other"][0] == "ran":
        assert got["other"][2] == "[]", got
    assert not [p for p in tmp_path.iterdir() if p.name.startswith("wasiverse-root-")]


# A child whose temporary folder is inside a folder it grants read-only: a session there holds a
# private root, and a second run that knows the root's name looks for it every way it can.
ROOTS_BELOW_A_READ_ONLY_GRANT = r"""
import json, os, tempfile
import wasiverse
from wasiverse import Grant
temp = tempfile.gettempdir()
above = os.path.dirname(temp)
session = wasiverse.open_session("python", root=True)
session.run("open('/secret.txt', 'w').write('the session alone')")
name, = [n for n in os.listdir(temp) if n.startswith("wasiverse-root-")]
os.symlink(os.path.join("..", "temp", name), os.path.join(above, "work", "made-here"))
look = '''
import os, sys
name = sys.argv[1]
os.symlink("../temp/" + name, "/w/l")
ways = {
    "path": "/t/temp/" + name + "/root/secret.txt",
    "case": "/t/temp/" + name.upper() + "/root/secret.txt",
    "folder": "/t/temp/" + name,
    "lock": "/t/temp/" + name + "/lock",
    "climb": "/t/temp/" + name + "/root/../root/secret.txt",
    "a link the program made": "/t/work/l/root/secret.txt",
    "a link on the host": "/t/work/made-here/root/secret.txt",
    "a link to the folder": "/t/work/made-here",
}
seen = {}
for way, path in ways.items():
    for how in (os.stat, os.listdir, lambda p: open(p).read()):
        try:
            found = str(how(path))
        except FileNotFoundError:
            continue
        seen.setdefault(way, []).append(found)
listed = sorted(os.listdir("/t/temp"))
walked = [n for _, dirs, _ in os.walk("/t") for n in dirs if n.startswith("wasiverse-root-")]
print(repr((seen, listed, walked, open("/t/temp/kept.txt").read(), os.listdir("/tmp"))))
'''
done = wasiverse.run(
    "python", ["-c", look, name], root=True,
    grants=[Grant(above, "/t"), Grant(os.path.join(above, "work"), "/w", writable=True)],
)
session.close()
print(json.dumps([done.exit_code, done.stdout.decode().strip(), done.stderr.decode()]))
"""


def test_a_read_only_grant_above_the_temporary_folder_hides_the_private_roots_there(
    tmp_path: Path,
) -> None:
    """A read-only grant of a folder that holds the temporary folder shows all of it but the
    private roots there, by any path and through any link, the run's own root among them."""
    for folder in ("temp", "work"):
        (tmp_path / folder).mkdir()
    (tmp_path / "temp" / "kept.txt").write_text("kept", encoding="utf-8")
    out = run_child(
        ROOTS_BELOW_A_READ_ONLY_GRANT, env={"TMPDIR": str(tmp_path / "temp")}, timeout=120
    )
    assert out.returncode == 0, out.stderr[-1500:]
    code, stdout, stderr = json.loads(out.stdout.strip().splitlines()[-1])
    assert (code, stdout) == (0, repr(({}, ["kept.txt"], [], "kept", []))), stderr


NO_GRANT = r"""
import wasiverse
done = wasiverse.run("python", ["-c", "print(1)"])
print(done.exit_code, done.stdout.decode().strip())
"""


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a mode that binds")
def test_a_call_with_no_grant_runs_when_the_temporary_folder_cannot_be_walked(
    tmp_path: Path,
) -> None:
    """The temporary folder is judged only for a call that has a grant or a root to judge, so a
    temporary folder under a folder no one may enter does not stop a call with neither."""
    shut = tmp_path / "shut"
    (shut / "temp").mkdir(parents=True)
    shut.chmod(0)
    try:
        out = run_child(NO_GRANT, env={"TMPDIR": str(shut / "temp")}, timeout=120)
    finally:
        shut.chmod(0o700)
    assert out.returncode == 0, out.stderr[-1500:]
    assert out.stdout.strip().splitlines()[-1] == "0 1", out.stdout
