"""Python's `sqlite3` reads a database it may not write, and sorts more than its cache holds with
no folder to write in, as the `sqlite3` program does.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import wasiverse

from tests._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


ROWS = 1000
READ = """
import sqlite3
for name in ("/d/sales.db", "file:/d/sales.db?mode=ro"):
    db = sqlite3.connect(name, uri=name.startswith("file:"), timeout=0)
    for sql in ("select count(*), sum(x) from t", "insert into t values (1)"):
        try:
            print(db.execute(sql).fetchall())
        except sqlite3.OperationalError as e:
            print(e)
    db.close()
"""


def sales(folder: Path) -> Path:
    path = folder / "sales.db"
    db = sqlite3.connect(path)
    db.execute("create table t(x)")
    db.executemany("insert into t values (?)", [(i,) for i in range(ROWS)])
    db.commit()
    db.close()
    return path


def printed(result: wasiverse.Completed) -> str:
    assert (result.exit_code, result.stderr) == (0, b""), result
    return result.stdout.decode()


@pytest.mark.parametrize("held", ["folder", "memory"])
def test_a_database_in_a_read_only_folder_is_read_and_not_written(
    held: str, tmp_path: Path, artifacts_ready: Path
) -> None:
    path = sales(tmp_path)
    mounts = (
        {"grants": [wasiverse.Grant(tmp_path, "/d")]}
        if held == "folder"
        else {
            "mounts": [
                wasiverse.Mount(wasiverse.MemorySource({"sales.db": path.read_bytes()}), "/d")
            ]
        }
    )
    read = f"[({ROWS}, {sum(range(ROWS))})]\nattempt to write a readonly database\n"
    assert printed(wasiverse.run("python", ["-c", READ], **mounts)) == read * 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sales.db"]


def test_a_reader_that_may_not_write_still_sees_anothers_lock(
    tmp_path: Path, artifacts_ready: Path
) -> None:
    sales(tmp_path)
    (tmp_path / "sales.db.lock").mkdir()
    done = wasiverse.run("python", ["-c", READ], grants=[wasiverse.Grant(tmp_path, "/d")])
    assert printed(done) == "database is locked\n" * 4
    assert (tmp_path / "sales.db.lock").is_dir()


def test_a_large_sort_needs_no_folder_to_write_in(artifacts_ready: Path) -> None:
    code = """
import sqlite3
db = sqlite3.connect(":memory:")
db.execute("create table t(a, b)")
rows = ((i * 7919 % 100003, "x" * 50) for i in range(100000))
db.executemany("insert into t values (?, ?)", rows)
got = [a for a, _ in db.execute("select a, b from t order by a")]
print(len(got), got == sorted(got))
"""
    assert printed(wasiverse.run("python", ["-c", code])) == "100000 True\n"
