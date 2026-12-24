"""Python snapshots: one made from code with `make_snapshot`, and one taken from a live session
with `session.snapshot()`. Each run or session started from one gets a private copy of its
memory, with its own folders, environment, import path, tools, clock and randomness."""

from __future__ import annotations

import ast
import asyncio
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import wasiverse

from tests._fixtures import _wasiverse_test_env, artifacts_ready, release_tag
from tests._python_session_cases import FUEL

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

MODEL = (
    "import pandas as pd\n"
    "from sklearn.tree import DecisionTreeClassifier\n"
    "df = pd.DataFrame({'x': [1, 2, 3, 4], 'y': [0, 0, 1, 1]})\n"
    "model = DecisionTreeClassifier(random_state=0).fit(df[['x']], df.y)\n"
    "n = 7\n"
)
SEEN = "print(n, list(df.columns), model.predict(df[['x']]).tolist())"
FIRST_DRAW = "0.13436424411240122"  # random.seed(1); random.random()
NAMESPACE_CODE = "x = 1\ndef f():\n    return x\n"
SALES = "region,total\nnorth,10\nsouth,5\nnorth,7\neast,3\n"
PROBE_CODE = (
    "import pandas as pd\n"
    "from sklearn.datasets import load_iris\n"
    "from sklearn.tree import DecisionTreeClassifier\n"
    "df = pd.read_csv('/data/sales.csv')\n"
    "iris = load_iris()\n"
    "model = DecisionTreeClassifier(random_state=0).fit(iris.data, iris.target)\n"
    "def summarize(frame):\n"
    "    return frame.describe().round(3).to_string()\n"
)
PROBE_PROGRAM = (
    "print(summarize(df))\n"
    "print(model.predict(iris.data[[0, 60, 120]]))\n"
    "print(df.groupby('region').total.sum())\n"
)
# Every generator a package keeps of its own, and the name sequence of `tempfile`.
DRAWS = (
    "import random, tempfile, numpy.random, sympy.core.random, more_itertools.recipes\n"
    "import faker.generator\n"
    "print(random.random(), numpy.random.random(), sympy.core.random.rng.random(),"
    " next(tempfile._get_candidate_names()), more_itertools.recipes._private_randrange(0, 10**9),"
    " faker.generator.random.random())\n"
)


def _ok(done: wasiverse.Completed) -> str:
    assert (done.exit_code, done.stopped) == (0, None), done
    return done.stdout.decode()


@pytest.fixture
def namespace_snapshot(artifacts_ready: Path) -> wasiverse.Snapshot:
    return wasiverse.make_snapshot("python", NAMESPACE_CODE)


# A snapshot taken from a live session


def test_a_frame_and_a_model_carry_to_every_start_and_changes_stay_apart(
    artifacts_ready: Path,
) -> None:
    """A snapshot after a turn that made a frame and fitted a model starts two sessions and a
    run that see them; what one fork changes, the other, the run and the live session never
    see, and each start reports the memory it came from."""
    with wasiverse.open_session("python", max_fuel=FUEL) as live:
        _ok(live.run(MODEL))
        made = live.snapshot()
        o = made.origin
        assert (o.made_from, o.parent_memory_sha256, o.code_fuel_used) == ("session", None, None)
        with (
            wasiverse.open_session("python", snapshot=made, max_fuel=FUEL) as a,
            wasiverse.open_session("python", snapshot=made, max_fuel=FUEL) as b,
        ):
            changed = a.run("n += 1\ndf['z'] = 1\n" + SEEN)
            seen = b.run(SEEN)
        called = wasiverse.run("python", ["-c", SEEN], snapshot=made, max_fuel=FUEL)
        after = live.run(SEEN)
    assert _ok(changed) == "8 ['x', 'y', 'z'] [0, 0, 1, 1]\n"
    assert _ok(seen) == _ok(called) == _ok(after) == "7 ['x', 'y'] [0, 0, 1, 1]\n"
    assert seen.snapshot_memory_sha256 == called.snapshot_memory_sha256 == o.memory_sha256


def test_randomness_and_the_environment_are_each_starts_own(artifacts_ready: Path) -> None:
    """Taking a snapshot changes nothing in the live session: its next draw follows its own
    seed and its environment keeps the turn's change. Each start reseeds the module generators
    and reads its own environment; a generator held in a name draws the same in each."""
    with wasiverse.open_session("python", env={"K": "0"}, max_fuel=FUEL) as live:
        _ok(
            live.run(
                "import os, random\nimport numpy as np\n"
                "rng = np.random.default_rng()\nrandom.seed(1)\nos.environ['K'] = '1'\n"
            )
        )
        made = live.snapshot()
        draw = "print(random.random(), rng.random(), os.environ.get('K'))"
        mine = _ok(live.run(draw)).split()
        with (
            wasiverse.open_session("python", snapshot=made, max_fuel=FUEL) as a,
            wasiverse.open_session("python", snapshot=made, env={"K": "start"}) as b,
        ):
            first, second = _ok(a.run(draw)).split(), _ok(b.run(draw)).split()
    ran = _ok(wasiverse.run("python", ["-c", draw], snapshot=made)).split()
    assert (mine[0], mine[2]) == (FIRST_DRAW, "1"), mine
    assert first[0] != second[0], (first, second)
    assert first[1] == second[1] == ran[1] == mine[1], (first, second, ran, mine)
    assert (first[2], second[2], ran[2]) == ("None", "start", "None"), (first, second, ran)


# What a module read or drew when it was imported, which a start must read or draw again.
FRESH = """
import logging, os, random, secrets, tempfile, uuid
print(logging.LogRecord("a", 20, "p", 1, "m", (), None).relativeCreated < 60_000)
print(random.random(), random.Random().random(), secrets.token_hex(8), uuid.uuid4())
print(next(tempfile._get_candidate_names()), os.urandom(4).hex())
"""


@pytest.mark.parametrize("code", [None, "import logging, random, tempfile, uuid"])
def test_a_module_the_start_holds_is_as_if_just_imported(
    artifacts_ready: Path, code: str | None
) -> None:
    """The starting image, and a snapshot, hold modules that were imported long before the run. A
    log record counts from this start, and nothing random is the same in two starts."""
    made = wasiverse.make_snapshot("python", code) if code is not None else None
    runs = [_ok(wasiverse.run("python", ["-c", FRESH], snapshot=made)).split() for _ in range(2)]
    assert runs[0][0] == runs[1][0] == "True"
    assert len(runs[0]) == 7
    assert not [a for a, b in zip(runs[0][1:], runs[1][1:], strict=True) if a == b]


def test_a_file_left_open_refuses_the_snapshot_and_the_session_goes_on(
    artifacts_ready: Path,
) -> None:
    """A file a turn left open refuses the snapshot, with no output since no code ran for it,
    and the session goes on; once the turn closes the file, the snapshot is taken."""
    with wasiverse.open_session("python", root=True, max_fuel=FUEL) as live:
        _ok(live.run("f = open('/tmp/kept.txt', 'w')\nf.write('x')\n"))
        with pytest.raises(wasiverse.SnapshotFailed) as refused:
            live.snapshot()
        assert refused.value.reason == "open file" and refused.value.completed is None
        assert "1 file open" in str(refused.value), str(refused.value)
        assert live.ended_reason is None
        assert _ok(live.run("f.close()\nprint(open('/tmp/kept.txt').read())")) == "x\n"
        made = live.snapshot()
    with wasiverse.open_session("python", snapshot=made, root=True) as fork:
        assert _ok(fork.run("print(f.closed)")) == "True\n"


def test_a_fork_imports_from_its_own_path_only(artifacts_ready: Path, tmp_path: Path) -> None:
    """A start's import path is its own: a fork granted writing where the session imported from
    cannot import a module planted there, since the session's path is gone."""
    lib, plant = tmp_path / "lib", tmp_path / "plant"
    lib.mkdir(), plant.mkdir()
    (lib / "shipped.py").write_text("WHERE = 'shipped'\n")
    (plant / "planted.py").write_text("WHERE = 'planted'\n")
    with wasiverse.open_session(
        "python", grants=[wasiverse.Grant(lib, "/lib")], import_path=["/lib"]
    ) as live:
        _ok(live.run("import shipped\nimport sys"))
        made = live.snapshot()
    granted = [wasiverse.Grant(plant, "/lib", writable=True)]
    with wasiverse.open_session("python", snapshot=made, grants=granted) as fork:
        done = fork.run("print(shipped.WHERE, '/lib' in sys.path)\nimport planted")
    assert done.stdout == b"shipped False\n", done
    assert done.exit_code == 1 and b"No module named 'planted'" in done.stderr, done


def test_the_monotonic_clock_never_runs_backwards_across_a_snapshot(artifacts_ready: Path) -> None:
    """After a turn that slept two seconds, a fork's monotonic clock reads no time below the
    session's last, and a short sleep there ends well inside a one-second limit. The turn
    sleeps for two seconds of real time."""
    with wasiverse.open_session("python") as live:
        slept = "import time\nclock = getattr(time, 'monotonic')\ntime.sleep(2)\nlast = clock()"
        _ok(live.run(slept))
        made = live.snapshot()
    with wasiverse.open_session("python", snapshot=made, timeout_s=1) as fork:
        done = fork.run("now = clock()\ntime.sleep(0.01)\nprint(now >= last, clock() > now)")
    assert _ok(done) == "True True\n"


def test_a_snapshot_of_a_fork_holds_both_turns_and_names_its_parent(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    with wasiverse.open_session("python") as live:
        _ok(live.run("a = 1"))
        first = live.snapshot()
    with wasiverse.open_session("python", snapshot=first) as fork:
        _ok(fork.run("b = 2"))
        second = fork.snapshot()
    assert second.origin.parent_memory_sha256 == first.origin.memory_sha256
    assert second.origin.home == first.origin.home
    path = tmp_path / "fork.snapshot"
    second.save(path)
    loaded = wasiverse.Snapshot.load(path)
    assert loaded.origin == second.origin
    loaded.check()
    with wasiverse.open_session("python", snapshot=loaded) as again:
        done = again.run("print(a, b)")
    called = wasiverse.run("python", ["-c", "print(a, b)"], snapshot=loaded)
    assert _ok(done) == _ok(called) == "1 2\n"


def test_a_hook_carries_and_the_tools_are_each_starts_own(artifacts_ready: Path) -> None:
    """A turn's hook on `print` runs in every fork. A fork's tools are its own caller's: a tool
    only the session had is not offered, as in a fresh session, and the fork's own tool is. A
    function the program kept from before the snapshot still calls by name, and the fork's
    caller answers that it has no such tool."""

    def ping() -> str:
        """Answer pong."""
        return "pong"

    def other() -> str:
        """Answer other."""
        return "other"

    hook = (
        "import builtins\nfrom host import tools\n_print = builtins.print\n"
        "def hooked(*a, **k):\n    _print('hooked', *a, **k)\n"
        "builtins.print = hooked\nkept = tools.ping\nprint(tools.ping())"
    )
    with wasiverse.open_session("python", tools=[ping]) as live:
        assert _ok(live.run(hook)) == "hooked pong\n"
        made = live.snapshot()
    with wasiverse.open_session("python", snapshot=made, tools=[other]) as fork:
        done = fork.run("try:\n    tools.ping()\nexcept AttributeError as e:\n    print(e)")
        assert _ok(done).startswith("hooked module 'host.tools' has no tool 'ping'"), done
        assert "this run offers: other" in _ok(done)
        assert _ok(fork.run("print(tools.other())")) == "hooked other\n"
        done = fork.run("try:\n    kept()\nexcept Exception as e:\n    print(e.kind)")
        assert _ok(done) == "hooked unknown_tool\n"
    code = "print(tools.other())\nprint(hasattr(tools, 'ping'))"
    done = wasiverse.run("python", ["-c", code], snapshot=made, tools=[other])
    assert _ok(done) == "hooked other\nhooked False\n"


# A snapshot made from code


def test_a_run_from_a_snapshot_prints_what_one_fresh_run_prints(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A frame, a fitted model and a function made by the snapshot's code, used by a program
    started from it, print exactly what one program of both prints, for a tenth of the fuel."""
    (tmp_path / "sales.csv").write_text(SALES)
    grants = [wasiverse.Grant(tmp_path, "/data")]
    made = wasiverse.make_snapshot("python", PROBE_CODE, grants=grants)
    restored = wasiverse.run(
        "python", ["-c", PROBE_PROGRAM], grants=grants, snapshot=made, max_fuel=FUEL
    )
    fresh = wasiverse.run(
        "python", ["-c", PROBE_CODE + PROBE_PROGRAM], grants=grants, max_fuel=FUEL, timeout_s=None
    )
    assert _ok(restored) == _ok(fresh) and "north" in _ok(restored)
    assert restored.snapshot_memory_sha256 == made.origin.memory_sha256
    assert fresh.snapshot_memory_sha256 is None
    assert (restored.fuel_used or 0) < (fresh.fuel_used or 0) // 10, (restored, fresh)


def test_a_run_sees_no_other_runs_changes(artifacts_ready: Path) -> None:
    made = wasiverse.make_snapshot(
        "python",
        "import builtins, sys\nimport numpy\nimport pandas\n"
        "items = [1]\nframe = pandas.DataFrame({'a': [1, 2]})\n",
    )
    first = wasiverse.run(
        "python",
        [
            "-c",
            "items.append(2); frame['b'] = 3; numpy.sum = None\n"
            "del sys.modules['pandas']; builtins.LEAK = 1\nprint(items, list(frame.columns))",
        ],
        snapshot=made,
    )
    assert _ok(first) == "[1, 2] ['a', 'b']\n"
    second = wasiverse.run(
        "python",
        [
            "-c",
            "print(items, list(frame.columns), numpy.sum is None, 'pandas' in sys.modules,"
            " hasattr(builtins, 'LEAK'))",
        ],
        snapshot=made,
    )
    assert _ok(second) == "[1] ['a'] False True False\n"


def test_code_that_leaves_a_file_open_is_refused(artifacts_ready: Path, tmp_path: Path) -> None:
    (tmp_path / "sales.csv").write_text(SALES)
    with pytest.raises(wasiverse.SnapshotFailed) as failed:
        wasiverse.make_snapshot(
            "python",
            "kept = open('/data/sales.csv')\n",
            grants=[wasiverse.Grant(tmp_path, "/data")],
        )
    assert failed.value.reason == "open file", failed.value
    assert "1 file open" in str(failed.value), str(failed.value)
    assert failed.value.completed is not None and failed.value.completed.exit_code == 0


def test_a_failed_snapshot_says_why(artifacts_ready: Path) -> None:
    """Code that raises is refused with its status and its error; code stopped by its fuel is
    refused as stopped, with the stop in its output."""
    with pytest.raises(wasiverse.SnapshotFailed) as failed:
        wasiverse.make_snapshot("python", "import no_such_module\n")
    assert failed.value.reason == "exit", failed.value
    assert failed.value.completed is not None
    assert b"no_such_module" in failed.value.completed.stderr
    assert "No module named 'no_such_module'" in str(failed.value), str(failed.value)
    waits = (
        "import time\nclock = getattr(time, 'monotonic')\nstart = clock()\n"
        "while clock() - start < 1:\n    pass\n"
    )
    with pytest.raises(wasiverse.SnapshotFailed) as looped:
        wasiverse.make_snapshot("python", waits, max_fuel=10**8)
    assert looped.value.reason != "exit", looped.value
    assert looped.value.completed is not None
    assert looped.value.completed.stopped == "out of fuel"


def test_a_run_does_not_keep_the_makings_import_path(artifacts_ready: Path, tmp_path: Path) -> None:
    """A module the code imported from the making's import path stays imported, but the path is
    gone, from `sys.path` and from the importer cache: a run granted writing where it was
    cannot import a module planted there."""
    src, planted = tmp_path / "src", tmp_path / "planted"
    src.mkdir(), planted.mkdir()
    (src / "mod_a.py").write_text("NAME = 'a'\n")
    (planted / "extra.py").write_text("print('planted code ran')\n")
    made = wasiverse.make_snapshot(
        "python", "import mod_a\n", grants=[wasiverse.Grant(src, "/src")], import_path=["/src"]
    )
    done = wasiverse.run(
        "python",
        [
            "-c",
            "import sys\nprint('/src' in sys.path, '/src' in sys.path_importer_cache, mod_a.NAME)\n"
            "import extra\n",
        ],
        grants=[wasiverse.Grant(planted, "/src", writable=True)],
        snapshot=made,
    )
    assert done.exit_code == 1 and done.stdout == b"False False a\n", done
    assert b"ModuleNotFoundError: No module named 'extra'" in done.stderr, done


def test_a_program_shares_the_codes_namespace(
    artifacts_ready: Path, namespace_snapshot: wasiverse.Snapshot
) -> None:
    """A program runs in the module the code ran in: what it rebinds, the code's functions see,
    as in one program of both, and as in a session's next turn."""
    program = "x = 2; print(f())"
    restored = wasiverse.run("python", ["-c", program], snapshot=namespace_snapshot)
    one = wasiverse.run("python", ["-c", NAMESPACE_CODE + program])
    assert _ok(restored) == _ok(one) == "2\n"
    with wasiverse.open_session("python") as session:
        _ok(session.run(NAMESPACE_CODE))
        assert _ok(session.run(program)) == "2\n"


def test_home_is_the_snapshots_and_each_runs_own(artifacts_ready: Path, tmp_path: Path) -> None:
    """A run from a snapshot has the home the code saw, and a file one run writes there is gone
    for the next run, even in a shared root, which keeps no home folder."""
    made = wasiverse.make_snapshot("python", "import os\nmade_home = os.environ['HOME']\n")
    first = wasiverse.run(
        "python",
        ["-c", "print(made_home == os.environ['HOME'])\nopen(os.path.expanduser('~/mark'), 'w')"],
        root=tmp_path,
        snapshot=made,
    )
    second = wasiverse.run(
        "python",
        [
            "-c",
            "print(os.environ['HOME'] == made_home, os.path.exists(os.path.expanduser('~/mark')))",
        ],
        root=tmp_path,
        snapshot=made,
    )
    assert _ok(first) == "True\n"
    assert _ok(second) == "True False\n"
    home = made.origin.home
    assert home and not (tmp_path / home.lstrip("/")).exists(), sorted(tmp_path.rglob("*"))


def test_folders_granted_in_another_order_are_each_at_its_own_path(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A run from a snapshot is granted its own folders: in another order than the making's,
    and one more, each is read at its own path, and the code's listing of the making's
    folders is kept."""
    folders = {}
    for name in "abc":
        folders[name] = tmp_path / name
        folders[name].mkdir()
        (folders[name] / "which.txt").write_text(name)
    made = wasiverse.make_snapshot(
        "python",
        "import os\nseen = os.listdir('/a') + os.listdir('/b')\n",
        grants=[wasiverse.Grant(folders["a"], "/a"), wasiverse.Grant(folders["b"], "/b")],
    )
    later = [wasiverse.Grant(folders[n], f"/{n}") for n in "bac"]
    program = "print(*(open(f'/{n}/which.txt').read() for n in 'abc'), seen)"
    done = wasiverse.run("python", ["-c", program], grants=later, snapshot=made)
    assert _ok(done) == "a b c ['which.txt', 'which.txt']\n"


def test_each_run_from_a_snapshot_draws_its_own_randomness(artifacts_ready: Path) -> None:
    """The generators of `random`, numpy, sympy, more-itertools and Faker, and `tempfile`'s
    names, are seeded afresh in each run from a snapshot: two runs draw differently."""
    made = wasiverse.make_snapshot("python", DRAWS)
    a = _ok(wasiverse.run("python", ["-c", DRAWS], snapshot=made)).split()
    b = _ok(wasiverse.run("python", ["-c", DRAWS], snapshot=made)).split()
    names = ("random", "numpy", "sympy", "tempfile", "more_itertools", "faker")
    assert len(a) == len(b) == len(names), (a, b)
    same = [n for n, x, y in zip(names, a, b, strict=True) if x == y]
    assert same == [], (same, a, b)


def test_the_clock_the_code_saw_is_never_in_a_runs_future(artifacts_ready: Path) -> None:
    """The code of a snapshot reads a fixed clock and fixed entropy, so nothing of the making's
    time is kept, and a run's monotonic clock is never behind the time the code read."""
    made = wasiverse.make_snapshot(
        "python", "import os, time\nT = (time.time(), time.monotonic(), os.urandom(4))\n"
    )
    again = wasiverse.make_snapshot(
        "python", "import os, time\nT = (time.time(), time.monotonic(), os.urandom(4))\n"
    )
    program = "import time; print(T, time.monotonic() >= T[1], time.time() > T[0])"
    a = _ok(wasiverse.run("python", ["-c", program], snapshot=made))
    b = _ok(wasiverse.run("python", ["-c", program], snapshot=again))
    assert a == b and a.endswith(" True True\n"), (a, b)


def test_the_making_reads_the_hosts_files_as_they_are(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """While the clock and entropy are fixed for the code, file details stay the host's: two
    files are two files, and copying one over the other works."""
    (tmp_path / "p.txt").write_text("from p")
    (tmp_path / "q.txt").write_text("from q")
    made = wasiverse.make_snapshot(
        "python",
        "import os, shutil\n"
        "p, q = os.stat('/w/p.txt'), os.stat('/w/q.txt')\n"
        "two = (p.st_dev, p.st_ino) != (q.st_dev, q.st_ino)\n"
        "shutil.copyfile('/w/p.txt', '/w/q.txt')\n"
        "copied = open('/w/q.txt').read()\n",
        grants=[wasiverse.Grant(tmp_path, "/w", writable=True)],
    )
    done = wasiverse.run("python", ["-c", "print(two, copied)"], snapshot=made)
    assert _ok(done) == "True from p\n"
    assert (tmp_path / "q.txt").read_text() == "from p"


def test_a_run_from_a_snapshot_keeps_what_its_program_left_open(
    artifacts_ready: Path, namespace_snapshot: wasiverse.Snapshot, tmp_path: Path
) -> None:
    """At the end of a run from a snapshot, a file the program left open beside a function it
    defined keeps its bytes, a zip file left open is finished, and a file hung on a module the
    snapshot holds is written out."""
    grants = [wasiverse.Grant(tmp_path, "/out", writable=True)]
    left = "def g():\n    pass\nf = open('/out/kept.bin', 'wb'); f.write(b'x' * 100)"
    _ok(wasiverse.run("python", ["-c", left], grants=grants, snapshot=namespace_snapshot))
    assert (tmp_path / "kept.bin").read_bytes() == b"x" * 100
    zipped = (
        "import zipfile\nz = zipfile.ZipFile('/out/out.zip', 'w')\nz.writestr('a.txt', 'x' * 100)\n"
        "def g():\n    pass\n"
    )
    _ok(wasiverse.run("python", ["-c", zipped], grants=grants, snapshot=namespace_snapshot))
    with zipfile.ZipFile(tmp_path / "out.zip") as z:
        assert {n: z.read(n) for n in z.namelist()} == {"a.txt": b"x" * 100}
    json_snapshot = wasiverse.make_snapshot("python", "import json\n")
    hung = "import json\nf = open('/out/hung.txt', 'w')\nf.write('x' * 100)\njson.kept = f\ndel f\n"
    _ok(wasiverse.run("python", ["-c", hung], grants=grants, snapshot=json_snapshot))
    assert (tmp_path / "hung.txt").read_text() == "x" * 100


def test_exit_handlers_of_the_snapshot_and_the_run_both_run(artifacts_ready: Path) -> None:
    made = wasiverse.make_snapshot("python", "import atexit\natexit.register(print, 'snapshot')\n")
    done = wasiverse.run(
        "python", ["-c", "import atexit; atexit.register(print, 'run')"], snapshot=made
    )
    assert _ok(done) == "run\nsnapshot\n"


def test_a_session_closed_before_any_turn_shuts_down(artifacts_ready: Path) -> None:
    with wasiverse.open_session("python") as plain:
        pass
    assert (plain.ended_reason, plain.shutdown_outcome) == ("closed", "finished")


def test_a_session_closed_before_any_turn_runs_its_snapshots_exit_handlers(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A session that never ran a turn still ends as a program does: the exit handlers its
    snapshot's code registered run, as a close's shutdown runs them after a turn."""
    made = wasiverse.make_snapshot(
        "python",
        "import atexit\n"
        "def bye():\n"
        "    with open('/out/bye.txt', 'w') as f:\n"
        "        f.write('bye')\n"
        "atexit.register(bye)\n",
    )
    grants = [wasiverse.Grant(tmp_path, "/out", writable=True)]
    with wasiverse.open_session("python", snapshot=made, grants=grants) as s:
        pass
    assert s.shutdown_outcome == "finished"
    assert (tmp_path / "bye.txt").read_text() == "bye"


SEEN_AT_EXIT = (
    "import atexit, os, random\n"
    "def bye():\n"
    "    with open('/out/seen.txt', 'w') as f:\n"
    "        f.write(repr((os.environ.get('K'), os.getcwd(), random.random())))\n"
    "    with open('rel.txt', 'w') as f:\n"
    "        f.write('rel')\n"
    "atexit.register(bye)\n"
)


def _closed_copy(
    made: wasiverse.Snapshot, folder: Path, *, turn: bool, **options: object
) -> tuple[str | None, tuple[str, str, float], list[str]]:
    """A session from `made` with K=copy and /out as its working directory, closed with or
    without a turn: its shutdown's outcome, what its exit handler saw, and where its relative
    write landed."""
    (folder / "w").mkdir(parents=True)
    grants = [wasiverse.Grant(folder, "/out", writable=True)]
    with wasiverse.open_session(
        "python", snapshot=made, grants=grants, env={"K": "copy"}, cwd="/out", **options
    ) as s:
        if turn:
            _ok(s.run("pass"))
    seen = ast.literal_eval((folder / "seen.txt").read_text())
    landed = sorted(p.relative_to(folder).as_posix() for p in folder.rglob("rel.txt"))
    return s.shutdown_outcome, seen, landed


def _made_in(folder: Path) -> wasiverse.Snapshot:
    """A snapshot of a session opened with K=maker in /out/w, whose turn registered the handler."""
    (folder / "w").mkdir(parents=True)
    grants = [wasiverse.Grant(folder, "/out", writable=True)]
    with wasiverse.open_session("python", grants=grants, env={"K": "maker"}, cwd="/out/w") as live:
        _ok(live.run(SEEN_AT_EXIT))
        return live.snapshot()


def test_exit_handlers_of_a_copy_closed_before_any_turn_see_the_copys_own_session(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A copy closed before any turn starts as its first turn would before its handlers run: they
    see its environment and working directory, a relative write lands in its folder, and its
    random numbers are its own, as in a copy closed after a turn."""
    made = _made_in(tmp_path / "maker")
    for name, turn in (("closed", False), ("turned", True)):
        outcome, (k, cwd, _), landed = _closed_copy(made, tmp_path / name, turn=turn)
        assert (outcome, k, cwd, landed) == ("finished", "copy", "/out", ["rel.txt"]), name
    draws = {_closed_copy(made, tmp_path / f"d{i}", turn=False)[1][2] for i in range(3)}
    assert len(draws) == 3, draws


def test_a_copy_closed_before_any_turn_on_a_missing_folder_runs_no_exit_handler(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A copy whose working directory cannot be entered ends before its handlers, as its first
    turn would: none runs, and its shutdown is skipped."""
    made = _made_in(tmp_path / "maker")
    (tmp_path / "lost").mkdir()
    grants = [wasiverse.Grant(tmp_path / "lost", "/out", writable=True)]
    with wasiverse.open_session(
        "python", snapshot=made, grants=grants, env={"K": "copy"}, cwd="/out/nowhere"
    ) as s:
        pass
    assert (s.shutdown_outcome, sorted((tmp_path / "lost").rglob("*"))) == ("skipped", [])


def test_seeded_copies_closed_before_any_turn_draw_the_seeds_numbers(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """With a seed, a copy closed before any turn draws what a copy closed after a turn draws."""
    made = _made_in(tmp_path / "maker")
    pinned = wasiverse.Determinism(seed=bytes(range(32)))
    draws = [
        _closed_copy(made, tmp_path / f"{turn}{i}", turn=turn, determinism=pinned)[1][2]
        for turn in (False, True)
        for i in range(2)
    ]
    assert len(set(draws)) == 1, draws


def test_a_session_from_a_snapshot_starts_with_its_memory_and_shuts_down(
    artifacts_ready: Path, namespace_snapshot: wasiverse.Snapshot, tmp_path: Path
) -> None:
    with wasiverse.open_session("python", snapshot=namespace_snapshot) as first:
        a = first.run("y = f() + 41\nprint(y)")
        b = first.run("print(y)")
    with wasiverse.open_session("python", snapshot=namespace_snapshot) as second:
        c = second.run("print(f(), 'y' in globals())")
    assert (_ok(a), _ok(b), _ok(c)) == ("42\n", "42\n", "1 False\n")
    assert a.snapshot_memory_sha256 == namespace_snapshot.origin.memory_sha256
    assert first.shutdown_outcome == "finished"
    grants = [wasiverse.Grant(tmp_path, "/out", writable=True)]
    with wasiverse.open_session("python", snapshot=namespace_snapshot, grants=grants) as s:
        _ok(s.run("def g():\n    pass\nf = open('/out/kept.txt', 'w')\nf.write('x' * 100)\n"))
    assert s.shutdown_outcome == "finished"
    assert (tmp_path / "kept.txt").stat().st_size == 100


def test_the_same_code_makes_the_same_snapshot(artifacts_ready: Path) -> None:
    code = "import json\nTABLE = {'a': [1, 2, 3]}\ndef f():\n    return TABLE\n"
    one = wasiverse.make_snapshot("python", code)
    two = wasiverse.make_snapshot("python", code)
    assert one.origin.memory_sha256 == two.origin.memory_sha256
    assert one.origin.memory_bytes == two.origin.memory_bytes


def test_a_saved_snapshot_loads_and_runs(
    artifacts_ready: Path, namespace_snapshot: wasiverse.Snapshot, tmp_path: Path
) -> None:
    path = tmp_path / "app.snapshot"
    namespace_snapshot.save(path)
    loaded = wasiverse.Snapshot.load(path)
    loaded.check()
    assert loaded.origin == namespace_snapshot.origin
    here = wasiverse.run("python", ["-c", "print(f())"], snapshot=namespace_snapshot)
    there = wasiverse.run("python", ["-c", "print(f())"], snapshot=loaded)
    assert _ok(there) == _ok(here) == "1\n"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the system has no fork")
def test_a_saved_snapshot_loaded_before_a_fork_serves_the_workers(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A server may load its snapshot once and fork its workers after, since a load runs no
    program."""
    wasiverse.make_snapshot("python", "x = 41").save(tmp_path / "saved")
    script = """
import os, sys, wasiverse
snapshot = wasiverse.Snapshot.load(sys.argv[1])
for _ in range(2):
    worker = os.fork()
    if not worker:
        done = wasiverse.run("python", ["-c", "print(x + 1)"], snapshot=snapshot)
        os._exit(0 if done.stdout == b"42\\n" else 3)
    assert os.waitstatus_to_exitcode(os.waitpid(worker, 0)[1]) == 0
"""
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", script, str(tmp_path / "saved")],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert (done.returncode, done.stderr) == (0, "")


def test_a_snapshot_is_checked_in_the_store_it_was_made_from(
    artifacts_ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default store is empty here, so a check that looked there would find no program. A
    snapshot loaded from a file names no `Wasiverse`, and it is checked in the default store."""
    program = Path(release_tag("js")) / "js"
    shutil.copytree(Path(os.environ["WASIVERSE_STORE"]) / program, tmp_path / "own" / program)
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("WASIVERSE_STORE", str(tmp_path / "empty"))
    own = wasiverse.Wasiverse(store=tmp_path / "own")
    made = own.make_snapshot("js", "globalThis.n = 7")
    made.check()
    with own.open_session("js", snapshot=made) as session:
        session.run("n += 1")
        session.snapshot().check()
    made.save(tmp_path / "js.snapshot")
    with pytest.raises(wasiverse.NotDownloaded):
        wasiverse.Snapshot.load(tmp_path / "js.snapshot").check()
    shutil.rmtree(tmp_path / "own")
    with pytest.raises(wasiverse.NotDownloaded):
        made.check()


def test_concurrent_runs_share_one_snapshot(
    artifacts_ready: Path, namespace_snapshot: wasiverse.Snapshot
) -> None:
    async def four() -> list[wasiverse.Completed]:
        return await asyncio.gather(
            *(
                wasiverse.run_async(
                    "python",
                    ["-c", "import sys; print(sys.argv[1], f())", str(i)],
                    snapshot=namespace_snapshot,
                )
                for i in range(4)
            )
        )

    for i, d in enumerate(asyncio.run(four())):
        assert _ok(d) == f"{i} 1\n"


def test_a_run_from_a_snapshot_pays_only_for_its_own_work(artifacts_ready: Path) -> None:
    before = wasiverse.stats()
    made = wasiverse.make_snapshot("python", "pass\n")
    restored = wasiverse.run("python", ["-c", "print('hello')"], snapshot=made, max_fuel=FUEL)
    own = wasiverse.run("python", ["-c", "print('hello')"], max_fuel=FUEL)
    assert _ok(restored) == _ok(own) == "hello\n"
    assert (restored.fuel_used or 0) < (own.fuel_used or 0), (restored, own)
    after = wasiverse.stats()
    assert after["snapshots_made"] >= before["snapshots_made"] + 1
    assert after["snapshot_starts"] >= before["snapshot_starts"] + 1


PLOT = (
    "import io\nimport matplotlib\nmatplotlib.use('Agg')\nimport matplotlib.pyplot as plt\n"
    "fig, ax = plt.subplots()\nax.plot([1, 2, 3], [3, 1, 2])\nbuf = io.BytesIO()\n"
    "fig.savefig(buf, format='png')\nprint(buf.getvalue()[:8] == b'\\x89PNG\\r\\n\\x1a\\n')\n"
)


def test_a_snapshot_of_every_package_runs_a_hello_and_a_plot(artifacts_ready: Path) -> None:
    """A snapshot that imports every package the program lists, made with a writable root for
    Matplotlib's cache: a hello from it costs only its own work, and pyplot draws. A snapshot
    of one distribution holds the modules a caller meets, which the package itself loads only
    when they are asked for."""
    every = wasiverse.make_snapshot("python", packages=True, root=True, max_fuel=10**13)
    hello = wasiverse.run(
        "python", ["-c", "print('hello')"], snapshot=every, root=True, max_fuel=FUEL
    )
    plot = wasiverse.run("python", ["-c", PLOT], snapshot=every, root=True)
    assert (_ok(hello), _ok(plot)) == ("hello\n", "True\n")
    assert (hello.fuel_used or 0) < 10**8, hello.fuel_used
    [listed] = [p for p in wasiverse.packages("python") if p.name == "scikit-learn"]
    assert listed.imports, listed
    learn = wasiverse.make_snapshot("python", packages=["scikit-learn"])
    names = repr([*listed.imports, "sklearn.linear_model", "sklearn.model_selection"])
    imported = wasiverse.run(
        "python",
        ["-c", f"import sys; print(all(n in sys.modules for n in {names}))"],
        snapshot=learn,
    )
    assert _ok(imported) == "True\n"
