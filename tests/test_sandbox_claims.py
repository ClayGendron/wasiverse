"""What the sandbox pages promise, run through the Python library against this tree's programs:
a path or a symbolic link that climbs out of a grant is refused and a hard link is its file, a
read-only grant refuses each change, a fuel limit stops a run with exactly that fuel used, a
deadline stops a program that sleeps, a memory limit reaches each language as an allocation
failure, output past its limit is cut and named, a trap is a reason in the result and the next
run goes on, an import wasiverse does not supply is refused, and the rules for grants that share
a path.

Each check runs one script that prints what it saw, one line per case.
"""

from __future__ import annotations

import os
from pathlib import Path

from tests_wasiverse.first_examples import require_programs
from tests_wasiverse.page_examples import run_python

PRELUDE = "import os, wasiverse\nfrom wasiverse import Grant\n"


def run(tmp_path: Path, programs: tuple[str, ...], script: str) -> list[str]:
    require_programs(programs)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    done = run_python(tmp_path, programs, PRELUDE + script, b"", work)
    return done.stdout.decode().splitlines()


def test_a_path_or_a_symbolic_link_that_climbs_out_of_a_grant_is_refused(tmp_path: Path) -> None:
    work = tmp_path / "work"
    granted = work / "g"
    (granted / "sub").mkdir(parents=True)
    (work / "secret.txt").write_text("secret")
    (granted / "inside.txt").write_text("inside")
    os.symlink("../secret.txt", granted / "relative_out")
    os.symlink(str(work / "secret.txt"), granted / "absolute_out")
    os.symlink(str(granted / "inside.txt"), granted / "absolute_in")
    os.symlink("..", granted / "folder_out")
    os.symlink("../inside.txt", granted / "sub" / "relative_in")
    os.link(work / "secret.txt", granted / "hard")
    script = r'''
code = """
for path in ["/g/../secret.txt", "/g/sub/../../secret.txt", "/g/relative_out",
             "/g/absolute_out", "/g/absolute_in", "/g/folder_out/secret.txt",
             "/g/sub/relative_in", "/g/hard"]:
    try:
        print(path, open(path).read())
    except OSError as error:
        print(path, type(error).__name__)
"""
done = wasiverse.run("python", ["-c", code], grants=[Grant("g", "/g")])
print(done.stdout.decode(), end="")
'''
    assert run(tmp_path, ("python",), script) == [
        "/g/../secret.txt PermissionError",
        "/g/sub/../../secret.txt PermissionError",
        "/g/relative_out PermissionError",
        "/g/absolute_out PermissionError",
        "/g/absolute_in PermissionError",
        "/g/folder_out/secret.txt PermissionError",
        "/g/sub/relative_in inside",
        "/g/hard secret",
    ]


def test_a_read_only_grant_refuses_each_change_with_permission_error(tmp_path: Path) -> None:
    granted = tmp_path / "work" / "g"
    granted.mkdir(parents=True)
    (granted / "a.txt").write_text("a")
    script = r'''
code = """
import os
for label, change in [
    ("write", lambda: open("/g/a.txt", "w")),
    ("create", lambda: open("/g/b.txt", "x")),
    ("remove", lambda: os.remove("/g/a.txt")),
    ("mkdir", lambda: os.mkdir("/g/new")),
    ("rename", lambda: os.rename("/g/a.txt", "/g/c.txt")),
    ("symlink", lambda: os.symlink("a.txt", "/g/link")),
]:
    try:
        change()
        print(label, "allowed")
    except OSError as error:
        print(label, type(error).__name__)
"""
done = wasiverse.run("python", ["-c", code], grants=[Grant("g", "/g")])
print(done.stdout.decode(), end="")
'''
    lines = run(tmp_path, ("python",), script)
    assert lines == [
        f"{label} PermissionError"
        for label in ["write", "create", "remove", "mkdir", "rename", "symlink"]
    ]
    assert sorted(p.name for p in granted.iterdir()) == ["a.txt"]
    assert (granted / "a.txt").read_text() == "a"


def test_a_fuel_limit_stops_a_run_with_exactly_that_fuel_used(tmp_path: Path) -> None:
    script = r"""
for code in ["while True: pass", "import random\nd = {}\nwhile True: d[random.random()] = 1"]:
    for _ in range(2):
        done = wasiverse.run("python", ["-c", code], max_fuel=300_000_000)
        print(done.stopped, done.fuel_used, done.exit_code)
"""
    assert run(tmp_path, ("python",), script) == ["out of fuel 300000000 None"] * 4


def test_a_deadline_stops_a_program_while_it_sleeps(tmp_path: Path) -> None:
    # each sleeps for an hour, so only an interrupt ends it within the check
    script = r"""
for program, args in [
    ("python", ["-c", "from time import sleep as _guest_sleep; _guest_sleep(3600)"]),
    ("js", ["-e", "setTimeout(() => console.log('late'), 3600000)"]),
    ("perl", ["-e", "sleep 3600"]),
]:
    done = wasiverse.run(program, args, timeout_s=1)
    print(program, done.stopped, done.exit_code, done.stdout)
"""
    assert run(tmp_path, ("python", "js", "perl"), script) == [
        "python timeout None b''",
        "js timeout None b''",
        "perl timeout None b''",
    ]


def test_a_memory_limit_reaches_each_language_as_an_allocation_failure(tmp_path: Path) -> None:
    script = r"""
limit = 128 << 20
for program, args, said in [
    ("python", ["-c", "data = bytearray(512 << 20)"], "MemoryError"),
    ("js", ["-e", "new ArrayBuffer(512 * 1024 * 1024)"], "InternalError: out of memory"),
    ("perl", ["-e", "my $x = 'x' x (512 << 20); print length $x"], "Out of memory"),
]:
    done = wasiverse.run(program, args, max_memory_bytes=limit)
    print(program, done.stopped, done.exit_code != 0, said in done.stderr.decode())
"""
    assert run(tmp_path, ("python", "js", "perl"), script) == [
        "python None True True",
        "js None True True",
        "perl None True True",
    ]


def test_output_past_the_limit_is_cut_and_the_stream_named(tmp_path: Path) -> None:
    script = r"""
code = "print('x' * 10_000_000)"
for keep in ["head", "tail"]:
    done = wasiverse.run(
        "python", ["-c", code], max_output_bytes=1_000_000, output_keep=keep
    )
    print(keep, done.exit_code, len(done.stdout), done.stdout[-2:], done.truncated)
"""
    assert run(tmp_path, ("python",), script) == [
        "head 0 1000000 b'xx' ('stdout',)",
        "tail 0 1000000 b'x\\n' ('stdout',)",
    ]


# A module whose `_start` runs WebAssembly's `unreachable` instruction.
TRAP = "0061736d0100000001040160000003020100070a01065f737461727400000a05010300000b"

# A module that imports `env.f`, a function wasiverse does not supply.
FOREIGN = (
    "0061736d0100000001040160000002090103656e760166000003020100070a01065f737461727400010a040102000b"
)


def test_a_trap_is_a_reason_in_the_result_and_the_next_run_goes_on(tmp_path: Path) -> None:
    script = rf"""
done = wasiverse.run_wasm(bytes.fromhex({TRAP!r}), ["trap"])
print(done.exit_code, done.stopped)
deep = "import sys\nsys.setrecursionlimit(10**9)\ndef f(): f()\nf()"
done = wasiverse.run("python", ["-c", deep])
print(done.exit_code, done.stopped)
print(wasiverse.run("python", ["-c", "print('after')"]).stdout)
"""
    assert run(tmp_path, ("python",), script) == [
        "None wasm `unreachable` instruction executed",
        "None stack overflow",
        "b'after\\n'",
    ]


def test_an_import_wasiverse_does_not_supply_is_refused_before_the_start(tmp_path: Path) -> None:
    script = rf"""
try:
    wasiverse.run_wasm(bytes.fromhex({FOREIGN!r}), ["foreign"])
    print("ran")
except Exception as error:
    print(type(error).__name__, error)
"""
    assert run(tmp_path, ("python",), script) == [
        "RuntimeError disallowed import `env::f`: only wasi_snapshot_preview1 and the "
        "host call may be imported"
    ]


def test_which_grants_may_share_a_path(tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / "g" / "sub").mkdir(parents=True)
    (work / "other").mkdir()
    script = r"""
cases = {
    "same sandbox path": [Grant("g", "/g"), Grant("other", "/g")],
    "read-only inside writable": [Grant("g", "/a", writable=True), Grant("g/sub", "/b")],
    "read-only same as writable": [Grant("g", "/a", writable=True), Grant("g", "/b")],
    "writable store": [Grant(os.environ["WASIVERSE_STORE"], "/s", writable=True)],
    "nested sandbox paths": [Grant("g", "/g"), Grant("other", "/g/sub")],
    "nested read-only folders": [Grant("g", "/a"), Grant("g/sub", "/b")],
    "read-only store": [Grant(os.environ["WASIVERSE_STORE"], "/s")],
}
for label, grants in cases.items():
    try:
        wasiverse.run("python", ["-c", "pass"], grants=grants)
        print(label, "runs")
    except ValueError as e:
        print(label, "refused", *([e] if label == "same sandbox path" else []))
"""
    assert run(tmp_path, ("python",), script) == [
        "same sandbox path refused grants[1]: '/g' is already granted by grants[0]",
        "read-only inside writable refused",
        "read-only same as writable refused",
        "writable store refused",
        "nested sandbox paths runs",
        "nested read-only folders runs",
        "read-only store runs",
    ]


def test_mode_times_and_size_on_the_host_stay_as_they_were_under_a_read_only_grant(
    tmp_path: Path,
) -> None:
    granted = tmp_path / "work" / "g"
    (granted / "d").mkdir(parents=True)
    (granted / "a.txt").write_text("hello world")
    os.chmod(granted / "a.txt", 0o644)
    os.utime(granted / "a.txt", (1_000_000_000, 1_000_000_000))

    def state() -> list[tuple[int, int, int]]:
        found = [os.stat(p) for p in (granted, granted / "a.txt", granted / "d")]
        return [(s.st_mode, s.st_size, s.st_mtime_ns) for s in found]

    before = state()
    # WASI has no call that sets a mode, so chmod returns and changes nothing
    script = r'''
code = """
import os
def attempt(label, change):
    try:
        change()
        print(label, "returned")
    except OSError as error:
        print(label, type(error).__name__)
fd = os.open("/g/a.txt", os.O_RDONLY)
for label, change in [
    ("chmod", lambda: os.chmod("/g/a.txt", 0o777)),
    ("chmod folder", lambda: os.chmod("/g/d", 0o777)),
    ("utime", lambda: os.utime("/g/a.txt", (0, 0))),
    ("utime now", lambda: os.utime("/g/a.txt")),
    ("utime folder", lambda: os.utime("/g/d", (0, 0))),
    ("utime by descriptor", lambda: os.utime(fd, (0, 0))),
    ("truncate", lambda: os.truncate("/g/a.txt", 0)),
    ("truncate by descriptor", lambda: os.ftruncate(fd, 0)),
]:
    attempt(label, change)
"""
done = wasiverse.run("python", ["-c", code], grants=[Grant("g", "/g")])
print(done.stdout.decode(), end="")
'''
    assert run(tmp_path, ("python",), script) == [
        "chmod returned",
        "chmod folder returned",
        "utime PermissionError",
        "utime now PermissionError",
        "utime folder PermissionError",
        "utime by descriptor PermissionError",
        "truncate PermissionError",
        "truncate by descriptor PermissionError",
    ]
    assert state() == before
    assert (granted / "a.txt").read_text() == "hello world"
