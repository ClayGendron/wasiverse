"""Python's `sqlite3` reads a database it may not write. It sorts more than its cache holds in a
file where it has a folder to write one in, and in memory where it has none.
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


@pytest.mark.parametrize("held", ["folder", "memory"])
def test_a_temporary_table_needs_no_folder_to_write_in_where_the_working_folder_is_read_only(
    held: str, tmp_path: Path, artifacts_ready: Path
) -> None:
    """More rows than the cache holds go into the table. Nothing is asked of the folder that it
    would refuse, so the record of the run names no refusal."""
    code = """
import sqlite3
db = sqlite3.connect(":memory:")
db.execute("create temp table t(a)")
db.executemany("insert into t values (?)", (("x" * 500,) for _ in range(20000)))
db.commit()
db.execute("vacuum")
print(*db.execute("select count(*) from t").fetchone())
"""
    mounts = (
        {"grants": [wasiverse.Grant(tmp_path, "/d")]}
        if held == "folder"
        else {"mounts": [wasiverse.Mount(wasiverse.MemorySource({"a.txt": b"a"}), "/d")]}
    )
    done = wasiverse.run("python", ["-c", code], cwd="/d", **mounts)
    assert printed(done) == "20000\n"
    assert done.files.refused_total == 0, done


def test_a_database_in_wal_mode_opens_once_its_mode_is_changed(
    tmp_path: Path, artifacts_ready: Path
) -> None:
    db = sqlite3.connect(sales(tmp_path))
    alone = "db.execute('pragma locking_mode=exclusive')\n"
    for mode, writable, first in [
        ("wal", False, ""),
        ("wal", False, alone),
        ("wal", True, ""),
        ("wal", True, alone),
        ("delete", False, ""),
    ]:
        db.execute(f"pragma journal_mode={mode}")
        db.commit()
        db.close()
        code = f"import sqlite3\ndb = sqlite3.connect('/d/sales.db')\n{first}"
        code += "print(db.execute('select count(*) from t').fetchall())"
        grant = wasiverse.Grant(tmp_path, "/d", writable=writable)
        done = wasiverse.run("python", ["-c", code], grants=[grant])
        if mode == "delete" or (writable and first):
            assert printed(done) == f"[({ROWS},)]\n"
        else:
            assert done.stderr.endswith(b"OperationalError: unable to open database file\n"), done
        db = sqlite3.connect(tmp_path / "sales.db")
    db.close()


LARGE_SORT = """
import sqlite3
db = sqlite3.connect(":memory:")
rows = db.execute(
    "with recursive n(i) as (select 1 union all select i + 1 from n where i < 200000)"
    " select i * 7919 % 200003 as a, hex(zeroblob(100)) from n order by a"
)
got = [a for a, _ in rows]
print(len(got), got == sorted(got))
"""


def test_a_large_sort_goes_to_a_file_where_there_is_a_folder_for_one(artifacts_ready: Path) -> None:
    """Forty megabytes are sorted. In a file they leave the memory to the program, as they do in
    CPython, so a run whose memory limit is lower than the sort is large still ends well."""
    held, filed = (
        wasiverse.run("python", ["-c", LARGE_SORT], root=root, max_file_calls=100_000)
        for root in (False, True)
    )
    assert printed(held) == printed(filed) == "200000 True\n"
    assert filed.peak_memory_bytes < held.peak_memory_bytes - (30 << 20), (held, filed)
