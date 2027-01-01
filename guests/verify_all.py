"""Check the eight programs other than Python after they are built.

    python guests/verify_all.py [--require-upstream] [program ...]

Each program is checked for its imports and its notices, for what it does, for what it refuses,
and for a replay that repeats byte for byte and fuel for fuel. The suites that need a pinned
download or a native Perl are in `_verify_upstream.py`.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import zipfile
from typing import Any

import _verify_upstream as upstream
import wasiverse

REPO_ROOT = upstream.REPO_ROOT
OUT_DIR = upstream.OUT_DIR
GUESTS = REPO_ROOT / "guests"
GUEST_TOOL = REPO_ROOT / "target" / "release" / "guest_tool"
# The rule every program's notices are held to is the build's own check, under scripts/.
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from buildcheck import notices  # noqa: E402

RUST_GUESTS = frozenset({"utils", "rg", "jq", "js"})
SELF_CELL_GUESTS = frozenset({"jq", "js"})
PERL_CPAN_DISTS = (
    "Cpanel-JSON-XS",
    "JSON-MaybeXS",
    "Text-CSV_XS",
    "Text-CSV",
    "Algorithm-Diff",
    "JSON-PP",
    "Time-Local",
)
NO_COLOR = {"NO_COLOR": "1"}

DET_CONFIG = wasiverse.Determinism(
    seed=bytes(range(32)),
    realtime_start_ns=1_700_000_000_000_000_000,
    monotonic_start_ns=1_000,
    tick_per_call_ns=1_000,
    sort_readdir=True,
    normalize_filestat=True,
    canonicalize_nans=True,
)


def run(wasm: bytes, argv: list[str], **kw: Any) -> wasiverse.Completed:
    """Run a program that must end by itself, whatever its status."""
    r = wasiverse.run_wasm(wasm, args=argv, **kw)
    assert not r.stopped, (argv, r.stopped, r.stderr)
    return r


def output(wasm: bytes, argv: list[str], **kw: Any) -> bytes:
    """What a run that succeeds prints."""
    r = run(wasm, argv, **kw)
    assert r.exit_code == 0, (argv, r.exit_code, r.stderr)
    return r.stdout


def same_as_host(
    wasm: bytes,
    argv: list[str],
    want: bytes,
    *,
    stdin: bytes = b"",
    host_argv: list[str] | None = None,
    host_cwd: pathlib.Path | None = None,
    **kw: Any,
) -> None:
    """The program prints the stored answer, and so does the host's own program where it has
    one."""
    got = output(wasm, argv, stdin=stdin, **kw)
    assert got == want, (argv, got, want)
    real = host_argv or argv
    if shutil.which(real[0]):
        nat = subprocess.run(real, input=stdin, cwd=host_cwd, capture_output=True)
        assert (nat.returncode, nat.stdout) == (0, want), (real, nat.returncode, nat.stdout)


def assert_replay(wasm: bytes, argv: list[str], **kw: Any) -> None:
    first, again = (run(wasm, argv, determinism=DET_CONFIG, **kw) for _ in range(2))
    assert first.exit_code == again.exit_code == 0, (argv, first.stderr, again.stderr)
    assert first.stdout == again.stdout, (first.stdout, again.stdout)
    assert first.stderr == again.stderr, (first.stderr, again.stderr)
    assert first.fuel_used == again.fuel_used, (first.fuel_used, again.fuel_used)


def inspect(wasm_path: pathlib.Path, allow_door: bool) -> None:
    """The file imports only what a program may, and the host door only if it is a program that
    takes one."""
    proc = subprocess.run(
        [str(GUEST_TOOL), "inspect", str(wasm_path), "true" if allow_door else "false"],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(proc.stdout)
    assert info["valid"] is True, f"{wasm_path.name}: invalid imports: {info}"
    assert info["has_legacy_door"] is False, f"{wasm_path.name}: legacy door import present"
    assert info["has_door_import"] is allow_door, f"{wasm_path.name}: door mismatch: {info}"
    assert info["has_host_alloc"] is allow_door, f"{wasm_path.name}: host_alloc mismatch: {info}"


def built(wasm_name: str, *, door: bool) -> bytes:
    path = OUT_DIR / wasm_name
    assert path.is_file() and (OUT_DIR / f"{wasm_name}.zst").is_file(), f"{wasm_name} not built"
    inspect(path, door)
    return path.read_bytes()


def verify_notices_zip(name: str, notices_path: pathlib.Path) -> int:
    """Hold a program's notices to the build's own rule, then to what this program bundles."""
    errors = notices.built_program_errors(name, notices_path, GUESTS)
    assert not errors, f"{name}: " + "; ".join(errors)
    with zipfile.ZipFile(notices_path, "r") as zf:
        names = set(zf.namelist())
        if name in RUST_GUESTS:
            crate_files = [n for n in names if n.startswith("crates/")]
            assert len(crate_files) >= 10, f"{name}: expected >=10 crate notices, got {crate_files}"
            if name in SELF_CELL_GUESTS:
                inv = zf.read("THIRD-PARTY-CRATES.txt").decode("utf-8")
                assert "self_cell 1.3.0" in inv and "Apache-2.0" in inv, (
                    f"{name}: missing explicit Apache-2.0 election for self_cell 1.3.0"
                )
        if name == "perl":
            for dist in PERL_CPAN_DISTS:
                assert any(n.startswith(f"cpan/{dist}-") for n in names), (
                    f"perl: missing bundled CPAN licence files for {dist}"
                )
        return len(names)


def verify_awk() -> None:
    wasm = built("awk.wasm", door=False)
    csv_in = b'name,note\n"Alice","hello, world"\n"Bob","ok"\n'
    got = output(wasm, ["awk", "--csv", '{print $1 "=" $2}'], stdin=csv_in)
    assert got == b"name=note\nAlice=hello, world\nBob=ok\n", got

    # A command is refused without a trap.
    assert output(wasm, ["awk", 'BEGIN { rc = system("echo hi"); print rc }']).strip() == b"-1"
    piped = run(wasm, ["awk", 'BEGIN { rc = ("echo hi" | getline x); print rc }'])
    assert piped.exit_code != 0 or piped.stdout.strip() == b"-1"

    assert_replay(wasm, ["awk", 'BEGIN { srand(); printf "%.6f\\n", rand() }'])


SED_LINES = b"alpha 1\nbeta 2\ngamma 3\ndelta 4\nepsilon 5\n"
# Arguments, input, and what BSD and GNU sed both print.
SED_CASES: tuple[tuple[list[str], bytes, bytes], ...] = (
    (["-n", "2,4p"], SED_LINES, b"beta 2\ngamma 3\ndelta 4\n"),
    (["-n", "/beta/,/delta/p"], SED_LINES, b"beta 2\ngamma 3\ndelta 4\n"),
    (["2,4d"], SED_LINES, b"alpha 1\nepsilon 5\n"),
    (["2,4!d"], SED_LINES, b"beta 2\ngamma 3\ndelta 4\n"),
    (["s/ /:/"], SED_LINES, b"alpha:1\nbeta:2\ngamma:3\ndelta:4\nepsilon:5\n"),
    (
        ["-E", "s/([a-z]+) ([0-9]+)/\\2-\\1/g"],
        SED_LINES,
        b"1-alpha\n2-beta\n3-gamma\n4-delta\n5-epsilon\n",
    ),
    (["s/a/A/2"], b"banana\n", b"banAna\n"),
    (["-n", "s/alpha/ALPHA/p"], SED_LINES, b"ALPHA 1\n"),
    (["s|beta|BETA|"], SED_LINES, b"alpha 1\nBETA 2\ngamma 3\ndelta 4\nepsilon 5\n"),
    (["y/aeiou/AEIOU/"], b"hello world\n", b"hEllO wOrld\n"),
    (["="], b"x\ny\n", b"1\nx\n2\ny\n"),
    (["2q"], SED_LINES, b"alpha 1\nbeta 2\n"),
    (
        ["-e", "s/1/one/", "-e", "s/2/two/"],
        SED_LINES,
        b"alpha one\nbeta two\ngamma 3\ndelta 4\nepsilon 5\n",
    ),
    (["1h;2H;3{g;s/\\n/|/g;}"], b"A\nB\nC\n", b"A\nB\nA|B\n"),
    (["1h;2x;3G"], b"one\ntwo\nthree\n", b"one\none\nthree\ntwo\n"),
    (["N;s/\\n/,/"], b"a\nb\nc\nd\n", b"a,b\nc,d\n"),
    (["-n", "N;P;D"], b"1\n2\n3\n", b"1\n2\n"),
    (
        ["-e", "/beta/b skip", "-e", "s/$/!/", "-e", ":skip"],
        SED_LINES,
        b"alpha 1!\nbeta 2\ngamma 3!\ndelta 4!\nepsilon 5!\n",
    ),
    (
        ["-e", "s/2/TWO/", "-e", "t done", "-e", "s/$/?/", "-e", ":done"],
        SED_LINES,
        b"alpha 1?\nbeta TWO\ngamma 3?\ndelta 4?\nepsilon 5?\n",
    ),
    (["-n", "/[135]$/{s/ /=/;p;}"], SED_LINES, b"alpha=1\ngamma=3\nepsilon=5\n"),
)


def verify_sed() -> None:
    wasm = built("sed.wasm", door=False)
    for args, stdin, want in SED_CASES:
        same_as_host(wasm, ["sed", *args], want, stdin=stdin)

    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / "one.txt").write_text("foo bar\n")
        (root / "two.txt").write_text("foo baz\n")
        (root / "script.sed").write_text("s/foo/FOO/g\nw /work/out.txt\n")
        (root / "ins.txt").write_text("INSERTED\n")
        g = [wasiverse.Grant(str(root), "/work", writable=True)]
        # -i with and without a suffix, as GNU sed takes it
        output(wasm, ["sed", "-i", "s/foo/qux/", "/work/one.txt"], grants=g)
        assert (root / "one.txt").read_text() == "qux bar\n"
        output(wasm, ["sed", "-i.bak", "s/foo/qux/", "/work/two.txt"], grants=g)
        assert (root / "two.txt").read_text() == "qux baz\n"
        assert (root / "two.txt.bak").read_text() == "foo baz\n"
        # a script file, and the w and r commands
        got = output(wasm, ["sed", "-f", "/work/script.sed"], stdin=b"foo bar foo\n", grants=g)
        assert got == b"FOO bar FOO\n"
        assert (root / "out.txt").read_text() == "FOO bar FOO\n"
        got = output(wasm, ["sed", "1r /work/ins.txt"], stdin=b"line1\nline2\n", grants=g)
        assert got == b"line1\nINSERTED\nline2\n"

    # The commands that start a shell are refused without a trap.
    for expr in ("e echo hi", "s/a/echo hi/e"):
        r = run(wasm, ["sed", expr], stdin=b"a\n")
        assert r.exit_code != 0 and "sandbox" in r.stderr.decode().lower(), (expr, r.stderr)

    assert_replay(wasm, ["sed", "-E", "s/[0-9]+/N/g"], stdin=b"x1 y22 z333\n")


def verify_utils() -> None:
    wasm = built("wasiverse-utils.wasm", door=False)
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / "a.txt").write_text("alpha\nbeta\ngamma\n")
        (root / "b.txt").write_text("beta\ndelta\ngamma\n")
        (root / "realdir").mkdir()
        (root / "realdir" / "target.txt").write_text("ok\n")
        (root / "dirlink").symlink_to("realdir")
        (root / "nestlink").symlink_to("dirlink")
        g = [wasiverse.Grant(str(root), "/work", writable=True)]

        def util(*argv: str, **kw: Any) -> bytes:
            return output(wasm, list(argv), grants=g, **kw)

        assert b"a   b" in util("column", "-t", stdin=b"a b\n12 3\n")
        assert util("less", "/work/a.txt") == b"alpha\nbeta\ngamma\n"
        assert util("base64", "-d", stdin=b"aGVsbG8=\n") == b"hello"
        r = run(wasm, ["diff", "-u", "/work/a.txt", "/work/b.txt"], grants=g)
        assert r.exit_code == 1 and b"-alpha" in r.stdout and b"+delta" in r.stdout, r.stdout
        assert run(wasm, ["cmp", "/work/a.txt", "/work/b.txt"], grants=g).exit_code == 1

        # links, through files and through folders
        util("ln", "-s", "a.txt", "/work/sym.txt")
        assert util("realpath", "/work/sym.txt").strip() == b"/work/a.txt"
        for path in ("/work/dirlink/target.txt", "/work/nestlink/../dirlink/target.txt"):
            assert util("realpath", path).strip() == b"/work/realdir/target.txt", path

        # a hard link adds nothing to what du counts
        (root / "big.bin").write_bytes(b"x" * 2048)
        before = int(util("du", "-sb", "/work").split()[0])
        util("ln", "/work/big.bin", "/work/hard.bin")
        assert int(util("du", "-sb", "/work").split()[0]) == before
        assert b"1024" in util("df", "/work", env={"WASIVERSE_FS_QUOTA_BYTES": "1048576"})

        for argv, stdin, want in (
            (["comm", "-12", "a.txt", "b.txt"], b"", b"beta\ngamma\n"),
            (["comm", "-23", "a.txt", "b.txt"], b"", b"alpha\n"),
            (["paste", "-d,", "a.txt", "b.txt"], b"", b"alpha,beta\nbeta,delta\ngamma,gamma\n"),
            (["rev"], b"hello\nworld\n", b"olleh\ndlrow\n"),
            (["base64"], b"wasiverse-utils-payload\n", b"d2FzaXZlcnNlLXV0aWxzLXBheWxvYWQK\n"),
            (["md5sum"], b"abc", b"900150983cd24fb0d6963f7d28e17f72  -\n"),
            (
                ["sha256sum"],
                b"abc",
                b"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad  -\n",
            ),
            (["cmp", "a.txt", "a.txt"], b"", b""),
            (["readlink", "dirlink"], b"", b"realdir\n"),
        ):
            guest = [f"/work/{a}" if a.endswith(".txt") or a == "dirlink" else a for a in argv]
            same_as_host(wasm, guest, want, stdin=stdin, host_argv=argv, host_cwd=root, grants=g)

        unknown = run(wasm, ["nonexistent-util"])
        assert unknown.exit_code != 0
        # A run that uses up its fuel is returned, not raised, and keeps what it wrote.
        ry = wasiverse.run_wasm(wasm, args=["yes", "ok"], max_fuel=200_000, max_output_bytes=256)
        assert ry.stdout.startswith(b"ok\n")

    assert_replay(wasm, ["sha256sum"], stdin=b"deterministic-payload\n")


def verify_sqlite3() -> None:
    wasm = built("sqlite3.wasm", door=False)
    # The extensions the build turns on.
    sql = (
        "CREATE VIRTUAL TABLE docs USING fts5(body);"
        "INSERT INTO docs VALUES ('wasiverse sandbox'), ('deterministic wasm');"
        "SELECT count(*) FROM docs WHERE docs MATCH 'sandbox';"
        "SELECT json_extract('{\"a\":[10,20]}', '$.a[1]');"
        "SELECT round(sqrt(144));"
        "CREATE VIRTUAL TABLE idx USING rtree(id, minX, maxX, minY, maxY);"
        "INSERT INTO idx VALUES (1, 0, 10, 0, 10);"
        "SELECT id FROM idx WHERE minX <= 5 AND maxX >= 5;"
    )
    got = output(wasm, ["sqlite3", "-batch", ":memory:", sql])
    assert got.decode().splitlines() == ["1", "20", "12.0", "1"], got

    # CTEs, windows, triggers, savepoints, STRICT, and generated columns
    sql = (
        "PRAGMA foreign_keys = ON;"
        "WITH RECURSIVE fib(n, a, b) AS ("
        "  SELECT 1, 0, 1 UNION ALL SELECT n+1, b, a+b FROM fib WHERE n < 7"
        ") SELECT group_concat(a, ',') FROM fib;"
        "CREATE TABLE sales(dept TEXT, amt INT) STRICT;"
        "CREATE TABLE audit(msg TEXT);"
        "CREATE TRIGGER trg_sale AFTER INSERT ON sales BEGIN "
        "  INSERT INTO audit VALUES (NEW.dept || ':' || NEW.amt); END;"
        "BEGIN; INSERT INTO sales VALUES ('a', 10), ('a', 30), ('b', 20);"
        "SAVEPOINT sp1; INSERT INTO sales VALUES ('b', 999); ROLLBACK TO sp1; COMMIT;"
        "SELECT dept, sum(amt) OVER (PARTITION BY dept ORDER BY amt) "
        "FROM sales ORDER BY dept, amt;"
        "SELECT count(*) FROM audit;"
        "CREATE TABLE kv(k TEXT PRIMARY KEY, v INT, v2 INT GENERATED ALWAYS AS (v*2) STORED) "
        "WITHOUT ROWID;"
        "INSERT INTO kv(k, v) VALUES ('x', 21); SELECT k, v2 FROM kv;"
    )
    got = output(wasm, ["sqlite3", "-batch", ":memory:", sql])
    assert got.decode().splitlines() == ["0,1,1,2,3,5,8", "a|10", "a|40", "b|20", "3", "x|42"], got

    # A database file persists, and a read-only mount takes no write.
    with tempfile.TemporaryDirectory() as td:
        writable = [wasiverse.Grant(td, "/work", writable=True)]
        read_only = [wasiverse.Grant(td, "/work", writable=False)]
        db = ["sqlite3", "-batch", "/work/t.db"]
        output(wasm, [*db, "CREATE TABLE k(v); INSERT INTO k VALUES (99);"], grants=writable)
        assert output(wasm, [*db, "SELECT v FROM k;"], grants=read_only).strip() == b"99"
        assert run(wasm, [*db, "INSERT INTO k VALUES (100);"], grants=read_only).exit_code != 0

    # Captured output is no terminal, so there is no prompt even without -batch.
    assert output(wasm, ["sqlite3", ":memory:", "SELECT 6 * 7;"]) == b"42\n"

    # The dot commands that start a command are refused.
    for cmd in (b".shell echo hi\n", b".system echo hi\n", b".output |cat\n", b".read |echo hi\n"):
        r = run(wasm, ["sqlite3", "-batch", ":memory:"], stdin=cmd)
        said = r.stderr.decode().lower()
        assert "not available" in said or "error" in said or "cannot" in said, (cmd, r.stderr)

    assert_replay(wasm, ["sqlite3", "-batch", ":memory:", "SELECT hex(randomblob(8));"])


SORTED = ["--sort", "path"]
SHOWN = ["-n", *SORTED, "--no-heading"]
PY_HITS = b"./src/b.py:1:def needle():\n./src/b.py:2:    return 'needle'\n"
# Arguments, and what ripgrep prints over the folder below. The first runs on four threads.
RG_CASES: tuple[tuple[list[str], bytes], ...] = (
    (
        [*SHOWN, "-j", "4", "needle", "."],
        b"./src/a.txt:1:alpha needle\n./src/a.txt:3:needles here\n" + PY_HITS,
    ),
    (["-l", *SORTED, "needle", "."], b"./src/a.txt\n./src/b.py\n"),
    (["-c", *SORTED, "needle", "."], b"./src/a.txt:2\n./src/b.py:2\n"),
    (
        ["-i", *SHOWN, "needle", "."],
        b"./src/a.txt:1:alpha needle\n./src/a.txt:2:beta NEEDLE\n./src/a.txt:3:needles here\n"
        + PY_HITS,
    ),
    (["-w", *SHOWN, "needle", "."], b"./src/a.txt:1:alpha needle\n" + PY_HITS),
    (["-F", *SHOWN, "def needle():", "."], b"./src/b.py:1:def needle():\n"),
    (["-v", *SHOWN, "needle", "src/a.txt"], b"2:beta NEEDLE\n"),
    (["-g", "*.py", *SHOWN, "needle", "."], PY_HITS),
    (["-A", "1", *SHOWN, "alpha", "src/a.txt"], b"1:alpha needle\n2-beta NEEDLE\n"),
)


def _rg_matches(events: bytes) -> list[tuple[str, int, str]]:
    return [
        (ev["data"]["path"]["text"], ev["data"]["line_number"], ev["data"]["lines"]["text"])
        for line in events.decode().splitlines()
        if (ev := json.loads(line))["type"] == "match"
    ]


def verify_rg() -> None:
    wasm = built("rg.wasm", door=False)
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / ".git").mkdir()
        (root / ".gitignore").write_text("ignored.txt\n")
        (root / "src").mkdir()
        (root / "src" / "a.txt").write_text("alpha needle\nbeta NEEDLE\nneedles here\n")
        (root / "src" / "b.py").write_text("def needle():\n    return 'needle'\n")
        (root / "ignored.txt").write_text("needle ignored\n")

        for args, want in RG_CASES:
            same_as_host(wasm, ["rg", *args], want, host_cwd=root, root=str(root))

        argv = ["rg", "--json", *SORTED, "needle", "."]
        matches = _rg_matches(output(wasm, argv, root=str(root)))
        assert len(matches) == 4, matches
        if shutil.which("rg"):
            nat = subprocess.run(argv, cwd=root, capture_output=True)
            assert matches == _rg_matches(nat.stdout), (matches, nat.stdout)

        # The flags that start another program are refused.
        g = [wasiverse.Grant(str(root), "/work")]
        for flag in (["--pre", "cat"], ["-z"], ["--search-zip"]):
            r = run(wasm, ["rg", *flag, "needle", "/work/src/a.txt"], grants=g)
            assert r.exit_code != 0 and "sandbox" in r.stderr.decode().lower(), (flag, r.stderr)

        assert_replay(wasm, ["rg", "-n", *SORTED, "needle", "/work"], grants=g)

    # The version line names no commit: rg's bytes depend on its pinned source, not on the
    # commit of the folder it was built in.
    first = output(wasm, ["rg", "--version"]).decode().splitlines()[0]
    assert first == "ripgrep 16.0.0", first


# Arguments, input, and what jq prints.
JQ_CASES: tuple[tuple[list[str], bytes, bytes], ...] = (
    (["-c", "."], b'{"a":1,"b":[true,null,"x"]}', b'{"a":1,"b":[true,null,"x"]}\n'),
    (["-c", ".a + .b"], b'{"a":10,"b":32}', b"42\n"),
    (["-c", "map(. * 3)"], b"[1,2,3]", b"[3,6,9]\n"),
    (["-c", "map(select(. % 2 == 0))"], b"[1,2,3,4,5,6]", b"[2,4,6]\n"),
    (["-c", "sort"], b"[3,1,4,1,5,9,2]", b"[1,1,2,3,4,5,9]\n"),
    (["-c", "unique"], b"[3,1,2,1,3]", b"[1,2,3]\n"),
    (["-c", "sort_by(.k) | map(.v)"], b'[{"k":2,"v":"b"},{"k":1,"v":"a"}]', b'["a","b"]\n'),
    (["-c", "group_by(.g) | map(length)"], b'[{"g":1},{"g":2},{"g":1}]', b"[2,1]\n"),
    (["-c", "reduce .[] as $x (0; . + $x)"], b"[1,2,3,4,5]", b"15\n"),
    (["-c", "[foreach .[] as $x (0; . + $x; .)]"], b"[1,2,3]", b"[1,3,6]\n"),
    (["-c", "to_entries | from_entries"], b'{"x":1,"y":2}', b'{"x":1,"y":2}\n'),
    (["-c", "with_entries(.value += 1)"], b'{"a":1,"b":2}', b'{"a":2,"b":3}\n'),
    (["-c", "keys"], b'{"b":1,"a":2}', b'["a","b"]\n'),
    (["-c", '[has("a"), has("z")]'], b'{"a":null}', b"[true,false]\n"),
    (["-c", "del(.b)"], b'{"a":1,"b":2,"c":3}', b'{"a":1,"c":3}\n'),
    (["-c", "flatten"], b"[1,[2,[3,4]],5]", b"[1,2,3,4,5]\n"),
    (["-c", "transpose"], b"[[1,2],[3,4]]", b"[[1,3],[2,4]]\n"),
    (["-c", "add"], b'["a","b","c"]', b'"abc"\n'),
    (["-c", "[min, max]"], b"[7,2,9,4]", b"[2,9]\n"),
    (["-c", '.missing // "fallback"'], b"{}", b'"fallback"\n'),
    (["-c", 'try error("boom") catch .'], b"null", b'"boom"\n'),
    (["-r", '"hi \\(.name)"'], b'{"name":"wasiverse"}', b"hi wasiverse\n"),
    (["-c", 'split(",") | join("-")'], b'"a,b,c"', b'"a-b-c"\n'),
    (["-c", 'sub("foo"; "bar")'], b'"foo foo"', b'"bar foo"\n'),
    (["-c", "--arg", "k", "v", "--argjson", "n", "7", "{($k): $n}"], b"null", b'{"v":7}\n'),
)


def verify_jq() -> None:
    wasm = built("jq.wasm", door=False)
    # Captured output is no terminal, so there is no colour even without NO_COLOR.
    assert output(wasm, ["jq", "-c", ".a + 1"], stdin=b'{"a":41}\n') == b"42\n"

    def jq(*args: str, stdin: bytes) -> bytes:
        return output(wasm, ["jq", *args], stdin=stdin, env=NO_COLOR)

    # The formats beside JSON
    assert jq("--from", "yaml", "-c", ".a.b", stdin=b"a:\n  b: 42\n").strip() == b"42"
    assert jq("--from", "toml", "-c", ".k", stdin=b"k = 9\n").strip() == b"9"
    assert b"hi" in jq("--from", "xml", "-c", ".", stdin=b"<a>hi</a>")
    cbor = jq("--to", "cbor", ".", stdin=b"[1,2]")
    assert jq("--from", "cbor", "-c", ".", stdin=cbor).strip() == b"[1,2]"
    assert jq("--from", "raw", "--to", "raw0", ".", stdin=b"x\ny\n") == b"x\x00y\x00"
    for fmt, stdin, rows in (
        ("csv", b"a,b\n1,2\n", [b'["a","b"]', b"[1,2]"]),
        ("tsv", b"k\tv\n10\t20\n", [b'["k","v"]', b"[10,20]"]),
    ):
        assert jq("--from", fmt, "-c", ".", stdin=stdin).splitlines() == rows, fmt
    assert jq("--to", "csv", ".", stdin=b'["x","y,z"]\n').strip() == b'"x","y,z"'
    assert jq("--to", "tsv", ".", stdin=b'["p","q"]\n').strip() == b"p\tq"

    for args, stdin, want in JQ_CASES:
        same_as_host(wasm, ["jq", *args], want, stdin=stdin, env=NO_COLOR)

    assert_replay(wasm, ["jq", "-c", "map(. * 2)"], stdin=b"[1,2,3]\n", env=NO_COLOR)

    # The definitions every filter begins with are in the program, read. To read them in each run
    # would take two million instructions more.
    least = run(wasm, ["jq", "-n", "1"], env=NO_COLOR)
    assert least.exit_code == 0 and least.fuel_used < 3_500_000, least


def _verify_perl_runs(wasm: bytes, work: pathlib.Path, grants: list[wasiverse.Grant]) -> None:
    def perl(*args: str, **kw: Any) -> bytes:
        return output(wasm, ["perl", *args], grants=grants, allow_host_call=True, **kw)

    got = perl("-lane", "print qq($F[0]=$F[1])", "/work/data.txt")
    assert got == b"alpha=1\nbeta=2\n", got
    perl("-pi", "-e", "s/alpha/ALPHA/", "/work/data.txt")
    assert "ALPHA 1" in (work / "data.txt").read_text()

    # the CPAN modules and the XS they are built with
    got = perl(
        "-e",
        "use Cpanel::JSON::XS qw(encode_json decode_json);use Text::CSV_XS;"
        "use MIME::Base64 qw(encode_base64 decode_base64);use Algorithm::Diff qw(diff);"
        "my $j = encode_json({k => [1,2]});"
        "my $csv = Text::CSV_XS->new({binary => 1}); $csv->parse('a,\"b,c\"');"
        "my @f = $csv->fields;"
        "print decode_base64(encode_base64($j)), '|', $f[1], '|', "
        "scalar(@{diff([qw(a b)], [qw(a c)])});",
    )
    assert got == b'{"k":[1,2]}|b,c|1', got

    # A `.pmc` planted beside a module never runs in place of its source, and `-V` names the
    # build switch that turns that lookup off.
    (work / "Near.pm").write_text("package Near;\nsub word { 'source' }\n1;\n")
    (work / "Near.pmc").write_text("package Near;\nsub word { 'PLANTED' }\n1;\n")
    assert perl("-I/work", "-MNear", "-e", "print Near::word()") == b"source"
    built_with = perl("-V").split(b"Compile-time options:")[1].split(b"Built under")[0]
    assert b"PERL_DISABLE_PMC" in built_with.split(), built_with


def _verify_perl_door(wasm: bytes, grants: list[wasiverse.Grant]) -> None:
    argv = ["perl", "-e", "use Host::Door; print Host::Door::call('ping');"]
    got = output(wasm, argv, grants=grants, on_host_call=lambda b: b"pong:" + b)
    assert got == b"pong:ping", got

    def fail_host(_: bytes) -> bytes:
        raise RuntimeError("boom")

    catch = "use Host::Door; eval { Host::Door::call('x') }; print $@ ? 'CAUGHT:' . $@ : 'OK';"
    for door in ({"allow_host_call": True}, {"on_host_call": fail_host}):
        assert b"CAUGHT:" in output(wasm, ["perl", "-e", catch], grants=grants, **door), door


def _verify_perl_refusals_and_escapes(wasm: bytes, lib_grants: list[wasiverse.Grant]) -> None:
    """No command, signal handler, write to a read-only mount, or path outside the grants."""
    with tempfile.TemporaryDirectory() as td:
        base = pathlib.Path(td)
        secret_dir = base / "outside"
        secret_dir.mkdir()
        secret_file = secret_dir / "secret.txt"
        secret_file.write_text("TOP_SECRET\n")

        ro_dir = base / "ro"
        ro_dir.mkdir()
        (ro_dir / "data.txt").write_text("ok\n")
        (ro_dir / "escape_abs").symlink_to(secret_file)
        (ro_dir / "escape_rel").symlink_to("../outside/secret.txt")

        rw_dir = base / "rw"
        rw_dir.mkdir()

        grants = [
            *lib_grants,
            wasiverse.Grant(str(ro_dir), "/ro", writable=False),
            wasiverse.Grant(str(rw_dir), "/rw", writable=True),
        ]

        checks = [
            'open(my $f, ">", "/ro/new.txt") ? die("ALLOW") : print("OK");',
            'unlink("/ro/data.txt") ? die("ALLOW") : print("OK");',
            'mkdir("/ro/sub") ? die("ALLOW") : print("OK");',
            'rename("/ro/data.txt", "/ro/x.txt") ? die("ALLOW") : print("OK");',
            'open(my $f, "<", "/etc/passwd") ? die("ALLOW") : print("OK");',
            'open(my $f, "<", "/ro/../../outside/secret.txt") ? die("ALLOW") : print("OK");',
            'open(my $f, "<", "/ro/escape_abs") ? die("ALLOW") : print("OK");',
            'open(my $f, "<", "/ro/escape_rel") ? die("ALLOW") : print("OK");',
            'symlink("/etc/passwd", "/rw/bad_abs") ? die("ALLOW") : print("OK");',
            'my $f; open($f, ">", "/rw/ok.txt") and print($f "hi") and close($f) and print("OK");',
        ]
        checks += [
            f"eval {{ {call} }}; print $@ ? 'OK' : 'ALLOWED';"
            for call in (
                "fork()",
                "system('echo hi')",
                "qx(echo hi)",
                'exec("echo", "hi")',
                'open(my $fh, "-|", "echo", "hi")',
                "open(my $fh, '|-', 'cat')",
                "$SIG{INT} = sub {}",
            )
        ]
        for code in checks:
            got = output(wasm, ["perl", "-e", code], grants=grants, allow_host_call=True)
            assert got == b"OK", (code, got)
        assert (rw_dir / "ok.txt").read_text() == "hi"
        assert (ro_dir / "data.txt").read_text() == "ok\n"


def _verify_perl_reactor(reactor: bytes, lib_grants: list[wasiverse.Grant]) -> None:
    with tempfile.TemporaryDirectory() as td:
        pathlib.Path(td, "keep.txt").write_text("readonly\n")
        kw: dict[str, Any] = {
            "entrypoint": "reactor",
            "grants": [*lib_grants, wasiverse.Grant(td, "/ro", writable=False)],
        }

        def rx(code: str, **door: Any) -> bytes:
            return output(reactor, ["perl", "-e", code], **kw, **door)

        assert rx("print 6 * 7", allow_host_call=True) == b"42"
        got = rx("use Host::Door; print Host::Door::call('rx');", on_host_call=lambda b: b"ok:" + b)
        assert got == b"ok:rx", got
        for code, want in (
            (
                'open(my $f, ">", "/ro/new.txt") ? print("BAD") : print("RO_REFUSED");',
                b"RO_REFUSED",
            ),
            (
                'open(my $f, "<", "/ro/../../etc/passwd") ? print("BAD") : print("NO_ESC");',
                b"NO_ESC",
            ),
        ):
            assert rx(code, allow_host_call=True) == want, code
        replay = ["perl", "-e", "srand(1); printf '%.6f\\n', rand()"]
        assert_replay(reactor, replay, allow_host_call=True, **kw)


def verify_perl() -> None:
    wasm = built("perl.wasm", door=True)
    reactor = built("perl-reactor.wasm", door=True)
    with tempfile.TemporaryDirectory() as td:
        base = pathlib.Path(td)
        lib_grants = upstream.perl_lib_grants(base / "perlroot")
        work = base / "work"
        work.mkdir()
        (work / "data.txt").write_text("alpha 1\nbeta 2\n")
        grants = [*lib_grants, wasiverse.Grant(str(work), "/work", writable=True)]

        _verify_perl_runs(wasm, work, grants)
        _verify_perl_door(wasm, grants)
        _verify_perl_refusals_and_escapes(wasm, lib_grants)
        _verify_perl_reactor(reactor, lib_grants)
        assert_replay(
            wasm,
            ["perl", "-e", "srand(1); printf '%.6f\\n', rand()"],
            grants=grants,
            allow_host_call=True,
        )


def _js(wasm: bytes, argv: list[str], **kw: Any) -> str:
    return output(wasm, argv, allow_host_call=True, **kw).decode()


def _verify_js_modules_and_tests(wasm: bytes) -> None:
    """TypeScript, TSX and CommonJS files that import each other, the Node and Bun modules, and
    `bun test`."""
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / "helper.cjs").write_text("module.exports = { mul: (a, b) => a * b };\n")
        (root / "view.tsx").write_text(
            "const React = { createElement: (tag: string, _p: unknown, ...c: string[]) => "
            "`<${tag}>${c.join('')}</${tag}>` };\n"
            "const name: string = 'wasiverse';\n"
            "export const rendered: string = <span>{name}</span>;\n"
        )
        (root / "app.ts").write_text(
            'import fs from "node:fs";\n'
            'import path from "node:path";\n'
            'import crypto from "node:crypto";\n'
            'import zlib from "node:zlib";\n'
            'import assert from "node:assert";\n'
            'import { Database } from "bun:sqlite";\n'
            'import { rendered } from "./view.tsx";\n'
            'const { mul } = require("./helper.cjs");\n'
            'const h = crypto.createHash("sha256").update("abc").digest("hex");\n'
            'const gz = zlib.gzipSync("hello-wasiverse");\n'
            'assert.strictEqual(zlib.gunzipSync(gz).toString(), "hello-wasiverse");\n'
            'const t = Bun.TOML.parse("x = 7\\n");\n'
            'const y = Bun.YAML.parse("y: 8\\n");\n'
            'const db = new Database(":memory:");\n'
            'db.exec("CREATE VIRTUAL TABLE d USING fts5(t);");\n'
            "db.exec(\"INSERT INTO d VALUES ('quickjs oxc');\");\n"
            'const rows = db.query("SELECT t FROM d WHERE d MATCH ?").all("oxc");\n'
            "const out = `${mul(t.x, y.y)}|${rows[0].t}|${h.slice(0,8)}|${rendered}`;\n"
            'fs.writeFileSync("/work/out.txt", out);\n'
            'const ok = Bun.semver.satisfies("1.4.2", "^1.2.0");\n'
            'console.log(path.basename("/work/out.txt"), ok);\n'
        )
        (root / "hooks.test.ts").write_text(
            "import { describe, test, expect, beforeAll, afterAll, beforeEach, afterEach } "
            'from "bun:test";\n'
            "const log: string[] = [];\n"
            'beforeAll(() => log.push("BA"));\n'
            'beforeEach(() => log.push("BE"));\n'
            'afterEach(() => log.push("AE"));\n'
            'afterAll(() => { log.push("AA"); console.log("HOOKS:" + log.join(",")); });\n'
            'describe("suite", () => {\n'
            '  test("one", () => { log.push("T1"); expect(1 + 1).toBe(2); });\n'
            '  test("two", () => { log.push("T2"); expect([1, 2]).toEqual([1, 2]); });\n'
            "});\n"
        )
        g = [wasiverse.Grant(str(root), "/work", writable=True)]
        said = _js(wasm, ["bun", "run", "/work/app.ts"], grants=g)
        assert said.strip() == "out.txt true", said
        assert (root / "out.txt").read_text() == "56|quickjs oxc|ba7816bf|<span>wasiverse</span>"

        said = _js(wasm, ["bun", "test", "/work/hooks.test.ts"], grants=g)
        assert "HOOKS:BA,BE,T1,AE,BE,T2,AE,AA" in said and "2 pass, 0 fail" in said, said


ES_SCRIPT = (
    "const res = ["
    "[10,20,30].at(-1),"
    "[1,2,3,4].findLast(x => x % 2 === 1),"
    "[3,1,2].toSorted((a,b) => a - b).join(','),"
    "[1,2,3].toReversed().join(','),"
    "Object.hasOwn({a:1}, 'a'),"
    "Object.fromEntries([['k', 9]]).k,"
    "(() => { class C { #v = 7; get() { return this.#v; } } return new C().get(); })(),"
    "(() => { function* g() { yield 1; yield 2; } return [...g()].join(':'); })(),"
    "new Proxy({x: 4}, { get: (t, k) => t[k] * 2 }).x,"
    "(10n ** 18n + 7n).toString(),"
    "'café'.match(/(?<w>\\p{L}+)/u).groups.w,"
    "structuredClone({a: [1, 2]}).a[1],"
    "new URL('https://example.com/p?x=1&y=2').searchParams.get('y'),"
    "atob(btoa('hello-js')),"
    "new TextDecoder().decode(new TextEncoder().encode('π')),"
    "(null ?? 'fb') + ':' + ({}?.a ?? 'ok')"
    "];"
    "Promise.all([Promise.resolve('P1'), Promise.resolve('P2')])"
    ".then(xs => console.log(JSON.stringify([...res, ...xs])));"
)
ES_WANT = (
    '[30,3,"1,2,3","3,2,1",true,9,7,"1:2",8,"1000000000000000007","café",2,"2",'
    '"hello-js","π","fb:ok","P1","P2"]\n'
).encode()


def _verify_js_language_and_apis(wasm: bytes) -> None:
    for alias in ("bun", "node", "js", "qjs"):
        said = _js(wasm, [alias, "--version"]).strip()
        assert "wasiverse-js" in said and "QuickJS-ng" in said and alias in said, said

    typed = "const add = (a: number, b: number): number => a + b; console.log(add(20, 22));"
    same_as_host(wasm, ["bun", "-e", typed], b"42\n", allow_host_call=True)
    same_as_host(wasm, ["node", "-e", ES_SCRIPT], ES_WANT, allow_host_call=True)

    api_script = (
        'import { EventEmitter } from "node:events";'
        'import qs from "node:querystring";'
        'import { Buffer } from "node:buffer";'
        'import crypto from "node:crypto";'
        'import util from "node:util";'
        'import os from "node:os";'
        "const ee = new EventEmitter(); let hits = 0;"
        'ee.once("e", () => hits++); ee.emit("e"); ee.emit("e");'
        'const hm = crypto.createHmac("sha256", "k").update("msg").digest("hex").slice(0, 12);'
        'const parsed = qs.parse("a=1&b=two");'
        'const b = Buffer.concat([Buffer.from("6869", "hex"), Buffer.from("!")]).toString();'
        'const bh = typeof Bun.hash("abc") === "bigint";'
        "const de = Bun.deepEquals({a:[1,2]}, {a:[1,2]});"
        'const gl = new Bun.Glob("src/**/*.ts").match("src/a/b.ts");'
        'const so = Bun.semver.order("1.2.0", "1.10.0");'
        'console.log(JSON.stringify([hits, hm, parsed.b, b, util.format("%s:%d", "x", 3), '
        "os.EOL.length, bh, de, gl, so]));"
    )
    got = json.loads(_js(wasm, ["bun", "-e", api_script]))
    assert got[0] == 1 and got[2] == "two" and got[3] == "hi!", got
    assert got[4] == "x:3" and got[6:10] == [True, True, True, -1], got


def _verify_js_stdin(wasm: bytes) -> None:
    """Standard input read as Node reads it: descriptor 0 and `/dev/stdin` in `readFileSync`,
    and `readSync(0, ...)`, which takes what one read gives."""
    cases = [
        (
            "process.stdout.write(require('fs').readFileSync(0, 'utf8'))",
            b"one\ntwo\n",
            "one\ntwo\n",
        ),
        ("console.log(require('fs').readFileSync('/dev/stdin').length)", b"12345", "5\n"),
        (
            "const fs = require('fs'); const b = Buffer.alloc(8, 46);"
            "const n = fs.readSync(0, b, 2, 3); console.log(n, b.toString());"
            "console.log(JSON.stringify(fs.readFileSync(0, 'utf8')))",
            b"abcdef",
            '3 ..abc...\n"def"\n',
        ),
        ("console.log(require('fs').readFileSync(0, 'utf8') === '')", b"", "true\n"),
        (
            "try { require('fs').readSync(5, Buffer.alloc(1)) } catch (e) { console.log(e.code) }",
            b"",
            "EBADF\n",
        ),
    ]
    for code, stdin, want in cases:
        r = run(wasm, ["node", "-e", code], stdin=stdin, allow_host_call=True)
        got = (r.exit_code, r.stdout.decode(), r.stderr.decode())
        assert got == (0, want, ""), (code, got)


def _verify_js_door(wasm: bytes) -> None:
    ok = (
        'import { call } from "wasiverse:host"; '
        'console.log(new TextDecoder().decode(call(new TextEncoder().encode("hi"))));'
    )
    said = output(wasm, ["bun", "-e", ok], on_host_call=lambda b: b"ack:" + b)
    assert said.strip() == b"ack:hi", said

    def fail_host(_: bytes) -> bytes:
        raise RuntimeError("denied")

    catch = (
        'import { call } from "wasiverse:host"; '
        'try { call("x"); console.log("BAD"); } '
        'catch (e) { console.log("CAUGHT:" + e.message); }'
    )
    for door in ({"allow_host_call": True}, {"on_host_call": fail_host}):
        assert b"CAUGHT:" in output(wasm, ["bun", "-e", catch], **door), door


def _verify_js_limits_and_refusals(wasm: bytes) -> None:
    timers = 'setTimeout(() => console.log("t1"), 1); setImmediate(() => console.log("t0"));'
    assert _js(wasm, ["node", "-e", timers], determinism=DET_CONFIG).splitlines() == ["t0", "t1"]
    # A delay that is no number, negative, or endless does not hang the run.
    said = _js(
        wasm,
        [
            "node",
            "-e",
            "setTimeout(() => console.log('nan'), NaN);"
            "setTimeout(() => console.log('neg'), -5);"
            "__wasi_sleep_ms(NaN); __wasi_sleep_ms(Infinity); __wasi_sleep_ms(-1);"
            "console.log('done');",
        ],
        determinism=DET_CONFIG,
    )
    assert "done" in said, said

    deep = "try { function f() { return f(); } f(); } catch (e) { console.log(e.name); }"
    assert _js(wasm, ["node", "-e", deep]).strip() == "RangeError"

    for code in (
        'try { require("node:child_process"); } catch (e) { console.log(e.message); }',
        'try { require("node:net"); } catch (e) { console.log(e.message); }',
        'try { Bun.spawn(["ls"]); } catch (e) { console.log(e.message); }',
        "try { Bun.serve({}); } catch (e) { console.log(e.message); }",
        'fetch("https://example.com").catch(e => console.log(e.message));',
    ):
        said = _js(wasm, ["node", "-e", code])
        assert "sandbox" in said.lower(), (code, said)

    # SQLite's bridge throws on a name it cannot take, and binds the numbers at its edges.
    sqlite = (
        'import { Database } from "bun:sqlite";'
        "const out = [];"
        'try { new Database(Symbol()); out.push("BAD1"); } catch (e) { out.push(e.name); }'
        'try { __sqlite_open(Symbol()); out.push("BAD2"); } catch (e) { out.push(e.name); }'
        'try { new Database({ toString() { throw new RangeError("x"); } }); out.push("BAD3"); }'
        "catch (e) { out.push(e.name); }"
        'const db = new Database(":memory:");'
        'const row = db.query("SELECT ? AS a, ? AS b, ? AS c, ? AS d")'
        ".get(1e20, NaN, Infinity, 9007199254740991);"
        "out.push(String(row.a > 1e19), String(row.b === null), "
        "String(row.c === Infinity), String(row.d));"
        'console.log(out.join("|"));'
    )
    said = _js(wasm, ["bun", "-e", sqlite]).strip()
    assert said == "Error|TypeError|RangeError|true|true|true|9007199254740991", said


def _verify_js_module_names(wasm: bytes) -> None:
    """A relative name resolves beside its file; a bare name, a name that matches two files and a
    `.json` file that is not data are refused, and nothing of the refused file runs."""
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        files = {
            "helper.mjs": "export const f = () => 42;\n",
            "helper.ts": 'console.log("PLANTED"); export const f = () => 0;\n',
            "cfg.json": '{"name": "cfg"}; console.log("PLANTED");\n',
            "near.mjs": 'import { f } from "./helper.mjs";\nconsole.log(f());\n',
            "bare.mjs": 'import { f } from "helper.mjs";\nconsole.log(f());\n',
            "bare.cjs": 'console.log(require("helper.mjs"));\n',
            ".hidden.mjs": "export const f = () => 42;\n",
            ".hidden.cjs": "module.exports = 42;\n",
            "hidden.mjs": 'import { f } from ".hidden.mjs";\nconsole.log(f());\n',
            "hidden.cjs": 'console.log(require(".hidden.cjs"));\n',
            "dots.mjs": 'import { f } from "...";\nconsole.log(f());\n',
            "dots.cjs": 'console.log(require("..."));\n',
            "two.mjs": 'import { f } from "./helper";\nconsole.log(f());\n',
            "data.mjs": 'import cfg from "./cfg.json" with { type: "json" };\nconsole.log(cfg);\n',
        }
        for name, body in files.items():
            (root / name).write_text(body)
        g = [wasiverse.Grant(str(root), "/work")]
        assert _js(wasm, ["node", "/work/near.mjs"], grants=g) == "42\n"
        for main_file, said in (
            ("bare.mjs", b"Cannot find module 'helper.mjs'"),
            ("bare.cjs", b"Cannot find module 'helper.mjs'"),
            ("hidden.mjs", b"Cannot find module '.hidden.mjs'"),
            ("hidden.cjs", b"Cannot find module '.hidden.cjs'"),
            ("dots.mjs", b"Cannot find module '...'"),
            ("dots.cjs", b"Cannot find module '...'"),
            ("two.mjs", b"/work/helper.ts and /work/helper.mjs"),
            ("data.mjs", b"SyntaxError"),
        ):
            argv = ["node", f"/work/{main_file}"]
            r = run(wasm, argv, grants=g, cwd="/work", allow_host_call=True)
            assert r.exit_code == 1 and r.stdout == b"" and said in r.stderr, (main_file, r.stderr)


def verify_js() -> None:
    wasm = built("js.wasm", door=True)
    _verify_js_language_and_apis(wasm)
    _verify_js_modules_and_tests(wasm)
    _verify_js_stdin(wasm)
    _verify_js_door(wasm)
    _verify_js_limits_and_refusals(wasm)
    _verify_js_module_names(wasm)
    assert_replay(
        wasm, ["node", "-e", "console.log(Math.random().toFixed(12))"], allow_host_call=True
    )


VERIFIERS = {
    "awk": verify_awk,
    "sed": verify_sed,
    "utils": verify_utils,
    "sqlite3": verify_sqlite3,
    "rg": verify_rg,
    "jq": verify_jq,
    "perl": verify_perl,
    "js": verify_js,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify built non-Python wasiverse guests.")
    parser.add_argument(
        "--require-upstream",
        action="store_true",
        help="Fail loudly if any pinned upstream test fixture or tarball is absent.",
    )
    parser.add_argument("guests", nargs="*", help="Subset of guests to verify (default: all).")
    args = parser.parse_args(argv)
    for name in args.guests or list(VERIFIERS):
        if name not in VERIFIERS:
            print(f"unknown guest: {name}", file=sys.stderr)
            return 2
        VERIFIERS[name]()
        verify_notices_zip(name, OUT_DIR / notices.PROGRAMS[name][0])
        if name in upstream.SUITES:
            upstream.SUITES[name](args.require_upstream)
        print(f"PASS {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
