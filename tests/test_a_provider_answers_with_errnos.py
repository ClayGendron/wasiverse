"""How a mount provider's answers reach the program: each `Errno` member is the program's
errno of that name, an `OSError` the provider raises answers as its errno would (or its class,
when the errno cannot), what cannot answer is an EIO and a recorded fault, and a provider's
exception text never reaches the program."""

from __future__ import annotations

import errno
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import wasiverse
from wasiverse import Errno, Mount, Stat

from tests_wasiverse._embedding_cases import MemoryProvider
from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

STAT_EACH = r"""
import errno, json, os, sys
names = json.loads(sys.argv[1])
same = {name: getattr(errno, name) for name in names}
raised = {}
for base in sys.argv[2:]:
    for name in names:
        try:
            os.stat(f"{base}/{name}")
            raised[f"{base}/{name}"] = None
        except OSError as e:
            raised[f"{base}/{name}"] = e.errno
print(json.dumps([same, raised]))
"""
NAMES = [e.name for e in Errno]


class _Returns:
    """Answers `stat` of /NAME with `Errno[NAME]`."""

    def stat(self, path: str) -> Stat | Errno:
        return Stat("dir") if path == "/" else Errno[path.strip("/")]

    def list(self, path: str) -> list[tuple[str, str]]:
        return []

    def read(self, path: str) -> Errno:
        return Errno.ENOENT


SECRET = "a-provider-secret-061"


class _Raises(_Returns):
    """Raises `OSError` with the host's own number for /NAME, and a message holding a secret."""

    def stat(self, path: str) -> Stat | Errno:
        if path == "/":
            return Stat("dir")
        name = path.strip("/")
        raise OSError(getattr(errno, name), f"{name}: {SECRET}")


def test_each_errno_is_the_programs_errno_of_that_name(artifacts_ready: Path) -> None:
    """Each `Errno` member has the value of the program's own errno of that name, and a provider
    that answers it makes the program raise OSError with that errno."""
    done = wasiverse.run(
        "python", ["-c", STAT_EACH, json.dumps(NAMES), "/work"], mounts=[Mount(_Returns(), "/work")]
    )
    assert done.exit_code == 0, done
    same, raised = json.loads(done.stdout)
    assert same == {e.name: e.value for e in Errno}
    assert raised == {f"/work/{e.name}": e.value for e in Errno}


def test_a_raised_oserror_is_the_answer_of_its_errno(artifacts_ready: Path) -> None:
    """A provider that raises `OSError` with the host's own errno number for each name gives the
    program exactly what one returning `Errno[name]` gives (matched by name, since the numbers
    differ between the host and the program), with no fault, and the exception's message reaches
    neither the program nor the result."""
    done = wasiverse.run(
        "python",
        ["-c", STAT_EACH, json.dumps(NAMES), "/r", "/o"],
        mounts=[Mount(_Returns(), "/r"), Mount(_Raises(), "/o")],
    )
    assert done.exit_code == 0, done
    _, raised = json.loads(done.stdout)
    for base in ("/r", "/o"):
        got = {name: raised[f"{base}/{name}"] for name in NAMES}
        assert got == {e.name: e.value for e in Errno}, (base, got)
    assert done.files.faults == (), done.files.faults
    assert done.files.calls["stat_path"] == 2 * len(NAMES), done.files.calls
    assert SECRET.encode() not in done.stdout + done.stderr
    assert SECRET not in repr(done)


class _CountStr(FileNotFoundError):
    """A raise whose `__str__` counts: mapping it to an errno must never format it."""

    calls: list[int] = []

    def __str__(self) -> str:
        _CountStr.calls.append(1)
        return "counted"


class _UserNotFound(FileNotFoundError):
    pass


def _kind_raises(path: str) -> Stat:
    """A `Stat` whose `kind` raises: an answer object's own code failing."""

    class KindRaises(Stat):
        @property  # type: ignore[misc]
        def kind(self) -> str:  # type: ignore[override]
            raise FileNotFoundError(errno.ENOENT, "from an answer object")

        @kind.setter
        def kind(self, value: str) -> None:
            pass  # keeps nothing the runner reads

    return KindRaises("file", 1)


def _raising(make: Callable[[], BaseException]) -> Callable[[str], Any]:
    def how(path: str) -> Any:
        raise make()

    return how


# (name, method, how, action, expected): `how` raises or answers for the method; the program
# does `action` on base/x and reports its errno, or for "open" whether it got a folder.
CLASS_CASES: list[tuple[str, str, Callable[[str], Any], str, object]] = [
    ("FileNotFoundError('x')", "stat", _raising(lambda: FileNotFoundError("x")), "stat", 44),
    ("FileExistsError('x')", "stat", _raising(lambda: FileExistsError("x")), "stat", 20),
    ("NotADirectoryError('x')", "stat", _raising(lambda: NotADirectoryError("x")), "stat", 54),
    ("PermissionError('x')", "stat", _raising(lambda: PermissionError("x")), "stat", 2),
    ("TimeoutError('timed out')", "stat", _raising(lambda: TimeoutError("timed out")), "stat", 73),
    ("a FileNotFoundError subclass", "stat", _raising(lambda: _UserNotFound("x")), "stat", 44),
    (
        "PermissionError(EPERM)",
        "stat",
        _raising(lambda: PermissionError(errno.EPERM, "x")),
        "stat",
        63,
    ),
    (
        "FileNotFoundError(EACCES)",
        "stat",
        _raising(lambda: FileNotFoundError(errno.EACCES, "x")),
        "stat",
        2,
    ),
    ("OSError(EOPNOTSUPP)", "stat", _raising(lambda: OSError(errno.EOPNOTSUPP, "x")), "stat", 58),
    (
        "IsADirectoryError('x') at read",
        "read",
        _raising(lambda: IsADirectoryError("x")),
        "open",
        "dir",
    ),
    ("EISDIR returned at read", "read", lambda path: Errno.EISDIR, "open", "dir"),
    ("a counting __str__", "stat", _raising(lambda: _CountStr(errno.ENOENT, "x")), "stat", 44),
    (
        "FileNotFoundError(EINTR)",
        "stat",
        _raising(lambda: FileNotFoundError(errno.EINTR, "x")),
        "stat",
        29,
    ),
    ("TimeoutError(99999)", "stat", _raising(lambda: TimeoutError(99999, "x")), "stat", 29),
    ("a Stat whose kind raises", "stat", _kind_raises, "stat", 29),
    ("InterruptedError('x')", "stat", _raising(lambda: InterruptedError("x")), "stat", 29),
    ("BlockingIOError('x')", "stat", _raising(lambda: BlockingIOError("x")), "stat", 29),
    (
        "ConnectionRefusedError('x')",
        "stat",
        _raising(lambda: ConnectionRefusedError("x")),
        "stat",
        29,
    ),
    ("OSError('x')", "stat", _raising(lambda: OSError("x")), "stat", 29),
]


class _Answers:
    """A provider whose one `method` answers as `how` says; the others answer a small tree."""

    def __init__(self, method: str, how: Callable[[str], Any]) -> None:
        self.method, self.how = method, how
        self.calls = {"stat": 0, "list": 0, "read": 0}

    def _answer(self, method: str, path: str, normal: Any) -> Any:
        self.calls[method] += 1
        return self.how(path) if method == self.method and path != "/" else normal

    def stat(self, path: str) -> Any:
        return self._answer("stat", path, Stat("dir" if path == "/" else "file", 1))

    def list(self, path: str) -> Any:
        return self._answer("list", path, [("x", "file")])

    def read(self, path: str) -> Any:
        return self._answer("read", path, Errno.EISDIR if path == "/" else b"x")


CLASS_PROGRAM = r"""
import json, os, stat, sys
out = {}
for i, (name, action) in enumerate(json.loads(sys.argv[1])):
    path = f"/c{i}/x"
    try:
        if action == "open":
            fd = os.open(path, os.O_RDONLY)
            out[name] = "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
            os.close(fd)
        else:
            os.stat(path)
            out[name] = "answered"
    except OSError as e:
        out[name] = e.errno
print(json.dumps(out))
"""


def test_an_oserrors_class_answers_when_its_errno_cannot(artifacts_ready: Path) -> None:
    """With no errno at all, six classes answer (a `PermissionError` is EACCES); a present
    errno always wins, and one outside the closed set is EIO and a fault whatever the class; an
    `IsADirectoryError` raised at `read` is the EISDIR answer (a folder); an error from an answer
    object's own code is a fault; and a raise is never formatted to find its answer."""
    providers = [_Answers(method, how) for _, method, how, _, _ in CLASS_CASES]
    _CountStr.calls.clear()
    done = wasiverse.run(
        "python",
        [
            "-c",
            CLASS_PROGRAM,
            json.dumps([[name, action] for name, _, _, action, _ in CLASS_CASES]),
        ],
        mounts=[Mount(p, f"/c{i}") for i, p in enumerate(providers)],
    )
    assert (done.exit_code, done.stopped, done.stderr) == (0, None, b""), done
    assert json.loads(done.stdout) == {name: want for name, _, _, _, want in CLASS_CASES}
    assert _CountStr.calls == [], "the provider's exception was formatted"
    assert done.files is not None
    faulty = [name for name, _, _, _, want in CLASS_CASES if want == 29]
    assert len(done.files.faults) == len(faulty) == 7, done.files.faults
    folders = [i for i, (_, _, _, action, _) in enumerate(CLASS_CASES) if action == "open"]
    assert len(folders) == 2, folders
    for i in folders:  # a folder found by its content: one read each, no list
        assert providers[i].calls == {"stat": 0, "list": 0, "read": 1}, providers[i].calls


WRITE_RAISED = r"""
import json, os
out = {}
for base in ("/o", "/r"):
    def attempt(key, fn):
        try:
            fn()
            out[base + key] = None
        except OSError as e:
            out[base + key] = e.errno
    def closed():
        f = open(base + "/closed", "wb")
        f.write(b"data")
        f.close()
    attempt("/create", lambda: open(base + "/created", "wb").close())
    attempt("/close", closed)
    attempt("/mkdir", lambda: os.mkdir(base + "/made"))
    attempt("/rename", lambda: os.rename(base + "/a.txt", base + "/moved.txt"))
    attempt("/remove", lambda: os.remove(base + "/b.txt"))
    fd = os.open(base + "/left", os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    os.write(fd, b"x")  # left open for the ending's write-back
print(json.dumps(out))
"""


def test_a_write_halfs_raised_oserror_is_a_refusal(artifacts_ready: Path) -> None:
    """A writable mount's provider that raises `OSError` (the host's numbers) at a create, a
    close, a `mkdir`, a `rename`, a `remove` and the ending's write-back gives the program and
    the record exactly what a provider returning the same members gives, and no fault. The
    record holds a `RefusedWrite` with cause "refused" for the create it refused, the close, and
    the ending; EEXIST, EXDEV and EISDIR are answers the program handles, not refusals."""

    def content_only(make: Callable[[], BaseException]) -> Callable[[str, bytes], None]:
        def how(path: str, data: bytes) -> None:
            if data:
                raise make()

        return how

    def content_only_returns(member: Errno) -> Callable[[str, bytes], Errno | None]:
        return lambda path, data: member if data else None

    raised, returned = MemoryProvider(), MemoryProvider()
    raised.answers.update(
        {
            ("write", "/created"): PermissionError(errno.EACCES, "no create"),
            ("write", "/closed"): content_only(lambda: OSError(errno.ENOSPC, "full")),
            ("mkdir", "/made"): FileExistsError(errno.EEXIST, "there"),
            ("rename", "/a.txt"): OSError(errno.EXDEV, "elsewhere"),
            ("remove", "/b.txt"): IsADirectoryError("a folder"),
            ("write", "/left"): content_only(lambda: OSError(errno.EDQUOT, "quota")),
        }
    )
    returned.answers.update(
        {
            ("write", "/created"): Errno.EACCES,
            ("write", "/closed"): content_only_returns(Errno.ENOSPC),
            ("mkdir", "/made"): Errno.EEXIST,
            ("rename", "/a.txt"): Errno.EXDEV,
            ("remove", "/b.txt"): Errno.EISDIR,
            ("write", "/left"): content_only_returns(Errno.EDQUOT),
        }
    )
    done = wasiverse.run(
        "python",
        ["-c", WRITE_RAISED],
        mounts=[Mount(raised, "/o", writable=True), Mount(returned, "/r", writable=True)],
    )
    assert done.exit_code == 0, done
    answers = json.loads(done.stdout)
    want = {"/create": 2, "/close": 51, "/mkdir": 20, "/rename": 75, "/remove": 31}
    for base in ("/o", "/r"):
        assert {k: answers[base + k] for k in want} == want, answers
    assert done.files.faults == (), done.files.faults
    refused = {
        base: [
            (r.method, tuple(p.removeprefix(base) for p in r.paths), r.errno, r.at, r.cause)
            for r in done.files.refused
            if r.mount == base
        ]
        for base in ("/o", "/r")
    }
    assert refused["/o"] == refused["/r"], refused
    assert refused["/o"] == [
        ("open", ("/created",), Errno.EACCES, "call", "refused"),
        ("close", ("/closed",), Errno.ENOSPC, "close", "refused"),
        ("close", ("/left",), Errno.EDQUOT, "exit", "refused"),
    ], refused
