"""Upstream, conformance, and differential oracle helpers for guest verification.

Provides reusable verification slices for all eight non-Python guest binaries:
notice-bundle audits, upstream `onetrueawk` `testdir/` programs, BSD/POSIX `sed`
regressions, `utils` native differentials, `sqlite3` SQL conformance and
pipe/shell refusals, `rg` flag/JSON differentials, `jq` 9-format and 25-filter
conformance, `perl` reactor + full one-liner corpus + `t/base/*.t`, and `js`
ES2023/Web/Node/Bun conformance plus SQLite/hook regressions.
"""

from __future__ import annotations

import base64
import json
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from typing import Any

import wasiverse

RUST_GUESTS = frozenset({"utils", "rg", "jq", "js"})
SELF_CELL_GUESTS = frozenset({"jq", "js"})
PERL_CPAN_DISTS = (
    "Cpanel-JSON-XS",
    "JSON-MaybeXS",
    "Text-CSV_XS",
    "Text-CSV",
    "Algorithm-Diff",
)

# Upstream onetrueawk testdir/p.* programs excluded from native differential
# comparison due to sandboxed pipes/system, host-dependent PRNG, or file writes.
AWK_P_EXCLUSIONS: dict[str, str] = {
    "p.18": "pipe output to external sort command refused by sandbox",
    "p.21": "pipe output to external command refused by sandbox",
    "p.21a": "pipe output to external command refused by sandbox",
    "p.22": "pipe output to external command refused by sandbox",
    "p.48": "pipe output to external command refused by sandbox",
    "p.48b": "host-dependent rand() sequence differs across awk implementations",
    "p.49": "system() invocation refused by sandbox",
    "p.50": "pipe output to external command refused by sandbox",
    "p.table": "pipe output and file redirection refused by sandbox",
}


def verify_notices_zip(name: str, notices_path: pathlib.Path) -> int:
    """Assert required runtime, third-party crate, and CPAN notices exist."""
    with zipfile.ZipFile(notices_path, "r") as zf:
        names = set(zf.namelist())
        assert any(n.startswith("runtime/wasi-libc") for n in names), f"{name}: missing wasi-libc"
        assert any(n.startswith("runtime/llvm") for n in names), f"{name}: missing llvm notice"
        if name in RUST_GUESTS:
            assert any(n.startswith("runtime/rust-std") for n in names), f"{name}: missing rust-std"
            assert "THIRD-PARTY-CRATES.txt" in names, f"{name}: missing THIRD-PARTY-CRATES.txt"
            crate_files = [n for n in names if n.startswith("crates/")]
            assert len(crate_files) >= 10, f"{name}: expected >=10 crate notices, got {crate_files}"
            if name in SELF_CELL_GUESTS:
                inv = zf.read("THIRD-PARTY-CRATES.txt").decode("utf-8")
                assert "self_cell 1.3.0" in inv and "Apache-2.0" in inv, (
                    f"{name}: missing explicit Apache-2.0 election for self_cell 1.3.0"
                )
        if name == "perl":
            assert "CPAN-LICENSES.txt" in names, "perl: missing CPAN-LICENSES.txt"
            for dist in PERL_CPAN_DISTS:
                assert any(n.startswith(f"cpan/{dist}-") for n in names), (
                    f"perl: missing bundled CPAN licence files for {dist}"
                )
        return len(names)


def verify_awk_upstream_slice(
    wasm: bytes, downloads_dir: pathlib.Path, *, require_upstream: bool = False
) -> tuple[int, int]:
    """Run upstream onetrueawk testdir/p.* programs against test.countries."""
    tb = downloads_dir / "onetrueawk-20261106.tar.gz"
    has_awk = subprocess.run(["which", "awk"], capture_output=True).returncode == 0
    if not tb.is_file() or not has_awk:
        if require_upstream:
            raise AssertionError(
                f"upstream awk suite required: tarball={tb.is_file()}, awk={has_awk}"
            )
        return (0, 0)
    passed = 0
    excluded = 0
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        with tarfile.open(tb, "r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile() or "/testdir/" not in member.name:
                    continue
                base = pathlib.Path(member.name).name
                if base.startswith("p.") or base in ("test.countries", "test.data"):
                    raw = tf.extractfile(member)
                    assert raw is not None
                    (root / base).write_bytes(raw.read())
        p_files = sorted(p.name for p in root.iterdir() if p.name.startswith("p."))
        for pname in p_files:
            if pname in AWK_P_EXCLUSIONS:
                excluded += 1
                if pname in ("p.49", "p.50"):
                    res = wasiverse.run_wasm(
                        wasm,
                        args=["awk", "-f", pname, "test.countries"],
                        root=str(root),
                    )
                    assert not res.stopped, f"awk {pname} trapped: {res.stopped}"
                continue
            nat = subprocess.run(
                ["awk", "-f", pname, "test.countries", "test.countries"],
                cwd=root,
                capture_output=True,
            )
            w = wasiverse.run_wasm(
                wasm,
                args=["awk", "-f", pname, "test.countries", "test.countries"],
                root=str(root),
            )
            assert not w.stopped, f"awk {pname} trapped"
            assert nat.returncode == w.exit_code, (pname, nat.returncode, w.exit_code, w.stderr)
            if pname == "p.43":
                assert sorted(nat.stdout.splitlines()) == sorted(w.stdout.splitlines()), (
                    pname,
                    nat.stdout,
                    w.stdout,
                )
            else:
                assert nat.stdout == w.stdout, (
                    pname,
                    nat.stdout[:200],
                    w.stdout[:200],
                    w.stderr[:200],
                )
            passed += 1
    assert passed >= 40, f"expected >=40 upstream awk p.* passes, got {passed}"
    return (passed, excluded)


def verify_sed_regression_slice(wasm: bytes) -> int:
    """Run a 20-case BSD/POSIX sed regression matrix differentially vs native sed."""
    has_nat = subprocess.run(["which", "sed"], capture_output=True).returncode == 0
    sample = b"alpha 1\nbeta 2\ngamma 3\ndelta 4\nepsilon 5\n"
    cases: list[tuple[list[str], bytes]] = [
        (["-n", "2,4p"], sample),
        (["-n", "/beta/,/delta/p"], sample),
        (["2,4d"], sample),
        (["2,4!d"], sample),
        (["s/ /:/"], sample),
        (["-E", "s/([a-z]+) ([0-9]+)/\\2-\\1/g"], sample),
        (["s/a/A/2"], b"banana\n"),
        (["-n", "s/alpha/ALPHA/p"], sample),
        (["s|beta|BETA|"], sample),
        (["y/aeiou/AEIOU/"], b"hello world\n"),
        (["="], b"x\ny\n"),
        (["2q"], sample),
        (["-e", "s/1/one/", "-e", "s/2/two/"], sample),
        (["1h;2H;3{g;s/\\n/|/g;}"], b"A\nB\nC\n"),
        (["1h;2x;3G"], b"one\ntwo\nthree\n"),
        (["N;s/\\n/,/"], b"a\nb\nc\nd\n"),
        (["-n", "N;P;D"], b"1\n2\n3\n"),
        (["-e", "/beta/b skip", "-e", "s/$/!/", "-e", ":skip"], sample),
        (["-e", "s/2/TWO/", "-e", "t done", "-e", "s/$/?/", "-e", ":done"], sample),
        (["-n", "/[135]$/{s/ /=/;p;}"], sample),
    ]
    for args, inp in cases:
        w = wasiverse.run_wasm(wasm, args=["sed", *args], stdin=inp)
        assert w.exit_code == 0 and not w.stopped, (args, w.exit_code, w.stderr)
        if has_nat:
            nat = subprocess.run(["sed", *args], input=inp, capture_output=True)
            assert nat.returncode == w.exit_code and nat.stdout == w.stdout, (
                args,
                nat.stdout,
                w.stdout,
            )
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / "script.sed").write_text("s/foo/FOO/g\nw /work/out.txt\n")
        (root / "ins.txt").write_text("INSERTED\n")
        g = [wasiverse.Grant(str(root), "/work", writable=True)]
        rf = wasiverse.run_wasm(
            wasm, args=["sed", "-f", "/work/script.sed"], stdin=b"foo bar foo\n", grants=g
        )
        assert rf.exit_code == 0 and rf.stdout == b"FOO bar FOO\n"
        assert (root / "out.txt").read_text() == "FOO bar FOO\n"
        rr = wasiverse.run_wasm(
            wasm, args=["sed", "1r /work/ins.txt"], stdin=b"line1\nline2\n", grants=g
        )
        assert rr.exit_code == 0 and rr.stdout == b"line1\nINSERTED\nline2\n"
    return len(cases) + 2


def verify_utils_differential_slice(wasm: bytes) -> int:
    """Verify native differentials, intermediate symlink realpath, and error paths."""
    checked = 0
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / "a.txt").write_text("alpha\nbeta\ngamma\n")
        (root / "b.txt").write_text("beta\ndelta\ngamma\n")
        (root / "realdir").mkdir()
        (root / "realdir" / "target.txt").write_text("ok\n")
        (root / "dirlink").symlink_to("realdir")
        (root / "nestlink").symlink_to("dirlink")
        g = [wasiverse.Grant(str(root), "/work", writable=True)]

        # Intermediate directory symlink resolution and chained symlinks
        r_mid = wasiverse.run_wasm(wasm, args=["realpath", "/work/dirlink/target.txt"], grants=g)
        assert r_mid.exit_code == 0 and r_mid.stdout.decode().strip() == "/work/realdir/target.txt"
        r_chain = wasiverse.run_wasm(
            wasm, args=["realpath", "/work/nestlink/../dirlink/target.txt"], grants=g
        )
        assert (
            r_chain.exit_code == 0 and r_chain.stdout.decode().strip() == "/work/realdir/target.txt"
        )
        checked += 2

        # Unknown command name fails cleanly without trap
        r_unk = wasiverse.run_wasm(wasm, args=["nonexistent-util"])
        assert r_unk.exit_code != 0 and not r_unk.stopped
        checked += 1

        # Differential checks against host Linux utilities when available
        diff_cmds: list[tuple[list[str], list[str], bytes]] = [
            (["comm", "-12", "/work/a.txt", "/work/b.txt"], ["comm", "-12", "a.txt", "b.txt"], b""),
            (["comm", "-23", "/work/a.txt", "/work/b.txt"], ["comm", "-23", "a.txt", "b.txt"], b""),
            (
                ["paste", "-d,", "/work/a.txt", "/work/b.txt"],
                ["paste", "-d,", "a.txt", "b.txt"],
                b"",
            ),
            (["rev"], ["rev"], b"hello\nworld\n"),
            (["base64"], ["base64"], b"wasiverse-utils-payload\n"),
            (["md5sum"], ["md5sum"], b"abc"),
            (["sha256sum"], ["sha256sum"], b"abc"),
            (["cmp", "/work/a.txt", "/work/a.txt"], ["cmp", "a.txt", "a.txt"], b""),
            (["readlink", "/work/dirlink"], ["readlink", "dirlink"], b""),
        ]
        for w_argv, h_argv, inp in diff_cmds:
            if subprocess.run(["which", h_argv[0]], capture_output=True).returncode != 0:
                continue
            nat = subprocess.run(h_argv, cwd=root, input=inp, capture_output=True)
            w = wasiverse.run_wasm(wasm, args=w_argv, stdin=inp, grants=g)
            assert nat.returncode == w.exit_code and nat.stdout == w.stdout, (
                w_argv,
                nat.returncode,
                w.exit_code,
                nat.stdout,
                w.stdout,
            )
            checked += 1
    return checked


def verify_sqlite3_sql_and_refusals(wasm: bytes) -> int:
    """Verify SQL conformance (CTEs, windows, triggers, STRICT) and CLI refusals."""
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
    r = wasiverse.run_wasm(wasm, args=["sqlite3", "-batch", ":memory:", sql])
    assert r.exit_code == 0 and not r.stopped, (r.exit_code, r.stderr)
    assert r.stdout.decode().splitlines() == [
        "0,1,1,2,3,5,8",
        "a|10",
        "a|40",
        "b|20",
        "3",
        "x|42",
    ], r.stdout

    refusals = (b".shell echo hi\n", b".system echo hi\n", b".output |cat\n", b".read |echo hi\n")
    for cmd in refusals:
        rr = wasiverse.run_wasm(wasm, args=["sqlite3", "-batch", ":memory:"], stdin=cmd)
        assert not rr.stopped, (cmd, rr.stopped)
        err_txt = rr.stderr.decode().lower()
        assert "not available" in err_txt or "error" in err_txt or "cannot" in err_txt, (
            cmd,
            rr.stdout,
            rr.stderr,
        )
    return 6 + len(refusals)


def verify_rg_differential_slice(wasm: bytes) -> int:
    """Run native ripgrep differential checks across flags and --json output."""
    has_nat = subprocess.run(["which", "rg"], capture_output=True).returncode == 0
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / ".git").mkdir()
        (root / ".gitignore").write_text("ignored.txt\n")
        (root / "src").mkdir()
        (root / "src" / "a.txt").write_text("alpha needle\nbeta NEEDLE\nneedles here\n")
        (root / "src" / "b.py").write_text("def needle():\n    return 'needle'\n")
        (root / "ignored.txt").write_text("needle ignored\n")

        flag_sets: list[list[str]] = [
            ["-n", "--sort", "path", "--no-heading", "needle", "."],
            ["-l", "--sort", "path", "needle", "."],
            ["-c", "--sort", "path", "needle", "."],
            ["-i", "-n", "--sort", "path", "--no-heading", "needle", "."],
            ["-w", "-n", "--sort", "path", "--no-heading", "needle", "."],
            ["-F", "-n", "--sort", "path", "--no-heading", "def needle():", "."],
            ["-v", "-n", "--sort", "path", "--no-heading", "needle", "src/a.txt"],
            ["-g", "*.py", "-n", "--sort", "path", "--no-heading", "needle", "."],
            ["-A", "1", "-n", "--sort", "path", "--no-heading", "alpha", "src/a.txt"],
        ]
        for args in flag_sets:
            w = wasiverse.run_wasm(wasm, args=["rg", *args], root=str(root))
            assert w.exit_code == 0 and not w.stopped, (args, w.exit_code, w.stderr)
            if has_nat:
                nat = subprocess.run(["rg", *args], cwd=root, capture_output=True)
                assert nat.returncode == w.exit_code and nat.stdout == w.stdout, (
                    args,
                    nat.stdout,
                    w.stdout,
                )

        # --json structured match events
        wj = wasiverse.run_wasm(
            wasm, args=["rg", "--json", "--sort", "path", "needle", "."], root=str(root)
        )
        assert wj.exit_code == 0 and not wj.stopped
        w_matches = [
            (ev["data"]["path"]["text"], ev["data"]["line_number"], ev["data"]["lines"]["text"])
            for line in wj.stdout.decode().splitlines()
            if (ev := json.loads(line))["type"] == "match"
        ]
        assert len(w_matches) == 4, w_matches
        if has_nat:
            nj = subprocess.run(
                ["rg", "--json", "--sort", "path", "needle", "."], cwd=root, capture_output=True
            )
            n_matches = [
                (ev["data"]["path"]["text"], ev["data"]["line_number"], ev["data"]["lines"]["text"])
                for line in nj.stdout.decode().splitlines()
                if (ev := json.loads(line))["type"] == "match"
            ]
            assert w_matches == n_matches, (w_matches, n_matches)
    return len(flag_sets) + 1


def verify_jq_formats_and_conformance(wasm: bytes) -> int:
    """Verify all 9 jaq formats (including CSV/TSV) plus 25-case jq differential."""
    env = {"NO_COLOR": "1"}
    # CSV & TSV round-trips (in addition to JSON/YAML/TOML/XML/CBOR/raw/raw0)
    r_csv_in = wasiverse.run_wasm(
        wasm, args=["jq", "--from", "csv", "-c", "."], stdin=b"a,b\n1,2\n", env=env
    )
    assert r_csv_in.exit_code == 0 and r_csv_in.stdout.decode().splitlines() == [
        '["a","b"]',
        "[1,2]",
    ], r_csv_in.stdout
    r_csv_out = wasiverse.run_wasm(
        wasm, args=["jq", "--to", "csv", "."], stdin=b'["x","y,z"]\n', env=env
    )
    assert r_csv_out.exit_code == 0 and r_csv_out.stdout.decode().strip() == '"x","y,z"'
    r_tsv_in = wasiverse.run_wasm(
        wasm, args=["jq", "--from", "tsv", "-c", "."], stdin=b"k\tv\n10\t20\n", env=env
    )
    assert r_tsv_in.exit_code == 0 and r_tsv_in.stdout.decode().splitlines() == [
        '["k","v"]',
        "[10,20]",
    ]
    r_tsv_out = wasiverse.run_wasm(
        wasm, args=["jq", "--to", "tsv", "."], stdin=b'["p","q"]\n', env=env
    )
    assert r_tsv_out.exit_code == 0 and r_tsv_out.stdout.decode().strip() == "p\tq"

    has_nat = subprocess.run(["which", "jq"], capture_output=True).returncode == 0
    cases: list[tuple[list[str], bytes]] = [
        (["-c", "."], b'{"a":1,"b":[true,null,"x"]}'),
        (["-c", ".a + .b"], b'{"a":10,"b":32}'),
        (["-c", "map(. * 3)"], b"[1,2,3]"),
        (["-c", "map(select(. % 2 == 0))"], b"[1,2,3,4,5,6]"),
        (["-c", "sort"], b"[3,1,4,1,5,9,2]"),
        (["-c", "unique"], b"[3,1,2,1,3]"),
        (["-c", "sort_by(.k) | map(.v)"], b'[{"k":2,"v":"b"},{"k":1,"v":"a"}]'),
        (["-c", "group_by(.g) | map(length)"], b'[{"g":1},{"g":2},{"g":1}]'),
        (["-c", "reduce .[] as $x (0; . + $x)"], b"[1,2,3,4,5]"),
        (["-c", "[foreach .[] as $x (0; . + $x; .)]"], b"[1,2,3]"),
        (["-c", "to_entries | from_entries"], b'{"x":1,"y":2}'),
        (["-c", "with_entries(.value += 1)"], b'{"a":1,"b":2}'),
        (["-c", "keys"], b'{"b":1,"a":2}'),
        (["-c", '[has("a"), has("z")]'], b'{"a":null}'),
        (["-c", "del(.b)"], b'{"a":1,"b":2,"c":3}'),
        (["-c", "flatten"], b"[1,[2,[3,4]],5]"),
        (["-c", "transpose"], b"[[1,2],[3,4]]"),
        (["-c", "add"], b'["a","b","c"]'),
        (["-c", "[min, max]"], b"[7,2,9,4]"),
        (["-c", '.missing // "fallback"'], b"{}"),
        (["-c", 'try error("boom") catch .'], b"null"),
        (["-r", '"hi \\(.name)"'], b'{"name":"wasiverse"}'),
        (["-c", 'split(",") | join("-")'], b'"a,b,c"'),
        (["-c", 'sub("foo"; "bar")'], b'"foo foo"'),
        (["-c", "--arg", "k", "v", "--argjson", "n", "7", "{($k): $n}"], b"null"),
    ]
    for args, inp in cases:
        w = wasiverse.run_wasm(wasm, args=["jq", *args], stdin=inp, env=env)
        assert w.exit_code == 0 and not w.stopped, (args, w.exit_code, w.stderr)
        if has_nat:
            nat = subprocess.run(["jq", *args], input=inp, capture_output=True)
            assert nat.returncode == w.exit_code and nat.stdout == w.stdout, (
                args,
                nat.stdout,
                w.stdout,
            )
    return 4 + len(cases)


def _populate_perl_dir(root: pathlib.Path, case: dict[str, Any], fixtures: dict[str, Any]) -> None:
    for fx in case.get("fixtures", []):
        _write_perl_entries(root, fixtures.get(fx, {}))
    _write_perl_entries(root, case.get("files", {}))


def _write_perl_entries(root: pathlib.Path, entries: dict[str, Any]) -> None:
    for fname, content in entries.items():
        if fname.endswith("/"):
            (root / fname).mkdir(parents=True, exist_ok=True)
            continue
        p = root / fname
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            p.write_text(content, encoding="utf-8")
        elif isinstance(content, dict) and "base64" in content:
            p.write_bytes(base64.b64decode(content["base64"]))


def _snapshot_tree(root: pathlib.Path) -> dict[str, bytes | None]:
    snap: dict[str, bytes | None] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        snap[rel] = None if p.is_dir() else p.read_bytes()
    return snap


def verify_perl_full_oneliners(
    cmd_wasm: bytes,
    lib_grants: list[wasiverse.Grant],
    native_perl: pathlib.Path,
    repo_root: pathlib.Path,
) -> tuple[int, int]:
    """Run all 226 migrated Perl one-liner cases (221 native differential + 5 CPAN)."""
    tests_dir = repo_root / "guests" / "perl" / "tests"
    cases_doc = tomllib.loads((tests_dir / "oneliner_cases.toml").read_text())
    diffs_doc = tomllib.loads((tests_dir / "known_differences.toml").read_text())
    known: dict[str, set[str]] = {}
    for d in diffs_doc.get("difference", []):
        hosts = d.get("hosts")
        if not hosts or sys.platform in hosts:
            known[d["id"]] = set(d.get("fields", []))
    fixtures = cases_doc.get("fixtures", {})
    cases = cases_doc.get("case", [])
    passed = 0
    for case in cases:
        cid = case["id"]
        stdin_bytes = case.get("stdin", "").encode("utf-8")
        case_env = case.get("env") or None
        with tempfile.TemporaryDirectory() as td:
            wasi_dir = pathlib.Path(td) / "wasi"
            wasi_dir.mkdir()
            _populate_perl_dir(wasi_dir, case, fixtures)
            w_argv = [a.replace("{work}", "/work") for a in case["argv"]]
            w_grants = [*lib_grants, wasiverse.Grant(str(wasi_dir), "/work", writable=True)]
            w = wasiverse.run_wasm(
                cmd_wasm,
                args=["perl", *w_argv],
                grants=w_grants,
                env=case_env,
                cwd="/work",
                stdin=stdin_bytes,
                allow_host_call=True,
            )
            assert not w.stopped, f"perl case {cid} trapped: {w.stopped}"
            if case.get("group") == "cpan":
                assert w.exit_code == 0 and len(w.stdout) > 0, (cid, w.exit_code, w.stderr)
                passed += 1
                continue
            nat_dir = pathlib.Path(td) / "nat"
            nat_dir.mkdir()
            _populate_perl_dir(nat_dir, case, fixtures)
            n_argv = [a.replace("{work}", str(nat_dir)) for a in case["argv"]]
            nat_env = {**(case_env or {})} if case_env else None
            nat = subprocess.run(
                [str(native_perl), *n_argv],
                cwd=nat_dir,
                env=nat_env,
                input=stdin_bytes,
                capture_output=True,
            )
            allowed = known.get(cid, set())
            n_out = nat.stdout.replace(str(nat_dir).encode(), b"/work")
            if "exit_code" not in allowed:
                assert nat.returncode == w.exit_code, (cid, nat.returncode, w.exit_code, w.stderr)
            if "stdout" not in allowed:
                assert n_out == w.stdout, (cid, n_out, w.stdout, w.stderr)
            if "files" not in allowed:
                assert _snapshot_tree(nat_dir) == _snapshot_tree(wasi_dir), cid
            passed += 1
    assert passed == len(cases) and passed >= 220, (passed, len(cases))
    return (passed, len(cases))


def verify_perl_base_t_suite(
    cmd_wasm: bytes,
    lib_grants: list[wasiverse.Grant],
    repo_root: pathlib.Path,
    *,
    require_upstream: bool = False,
) -> tuple[int, int]:
    """Run upstream perl-5.42.3/t/base/*.t honoring guests/perl/tests/exclusions.toml."""
    tb = repo_root / "downloads" / "perl-5.42.3.tar.xz"
    if not tb.is_file():
        if require_upstream:
            raise AssertionError(f"missing pinned Perl tarball for t/base suite: {tb}")
        return (0, 0)
    excl = tomllib.loads(
        (repo_root / "guests" / "perl" / "tests" / "exclusions.toml").read_text()
    ).get("files", {})
    passed = 0
    excluded = 0
    with tempfile.TemporaryDirectory() as td:
        tdir = pathlib.Path(td) / "t"
        (tdir / "base").mkdir(parents=True)
        with tarfile.open(tb, "r:xz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                if member.name.startswith("perl-5.42.3/t/base/") and member.name.endswith(".t"):
                    raw = tf.extractfile(member)
                    assert raw is not None
                    (tdir / "base" / pathlib.Path(member.name).name).write_bytes(raw.read())
        for tfile in sorted((tdir / "base").glob("*.t")):
            rel = f"base/{tfile.name}"
            r = wasiverse.run_wasm(
                cmd_wasm,
                args=["perl", rel],
                root=str(tdir),
                grants=lib_grants,
                allow_host_call=True,
            )
            assert not r.stopped, f"perl t/{rel} trapped: {r.stopped}"
            out_txt = r.stdout.decode("utf-8", errors="replace")
            combined = out_txt + r.stderr.decode("utf-8", errors="replace")
            ok_count = len(re.findall(r"^ok \d+", out_txt, flags=re.M))
            if rel in excl:
                entry = excl[rel]
                assert r.exit_code != 0, f"stale exclusion: {rel} passed!"
                assert ok_count >= int(entry.get("ok_at_least", 0)), (rel, ok_count, entry)
                sig = entry.get("shows", "is not available in the wasi-perl sandbox")
                assert re.search(sig, combined, flags=re.M), (rel, sig, combined)
                excluded += 1
            else:
                not_ok = re.search(r"^not ok\b", out_txt, flags=re.M)
                plan_m = re.search(r"^1\.\.(\d+)\b", out_txt, flags=re.M)
                plan_ok = plan_m is None or ok_count == int(plan_m.group(1))
                assert r.exit_code == 0 and ok_count > 0 and not_ok is None and plan_ok, (
                    rel,
                    r.exit_code,
                    ok_count,
                    out_txt,
                    r.stderr,
                )
                passed += 1
    assert passed >= 8 and excluded >= 1, (passed, excluded)
    return (passed, excluded)


def verify_perl_reactor_and_mounts(
    reactor_wasm: bytes,
    lib_grants: list[wasiverse.Grant],
    det_config: wasiverse.Determinism,
) -> int:
    """Verify perl-reactor.wasm under Entrypoint::ReactorRun + mount isolation."""
    with tempfile.TemporaryDirectory() as td:
        ro = pathlib.Path(td) / "ro"
        ro.mkdir()
        (ro / "keep.txt").write_text("readonly\n")
        grants = [*lib_grants, wasiverse.Grant(str(ro), "/ro", writable=False)]

        def run_rx(code: str, **kw: Any) -> wasiverse.Completed:
            return wasiverse.run_wasm(
                reactor_wasm, args=["perl", "-e", code], entrypoint="reactor", grants=grants, **kw
            )

        r_ok = run_rx("print 6 * 7", allow_host_call=True)
        assert r_ok.exit_code == 0 and not r_ok.stopped and r_ok.stdout == b"42", (
            r_ok.exit_code,
            r_ok.stopped,
            r_ok.stderr,
        )
        r_door = run_rx(
            "use Host::Door; print Host::Door::call('rx');", on_host_call=lambda b: b"ok:" + b
        )
        assert r_door.exit_code == 0 and r_door.stdout == b"ok:rx", (r_door.stdout, r_door.stderr)

        for snippet, expected in (
            (
                'open(my $f, ">", "/ro/new.txt") ? print("BAD") : print("RO_REFUSED");',
                b"RO_REFUSED",
            ),
            (
                'open(my $f, "<", "/ro/../../etc/passwd") ? print("BAD") : print("NO_ESC");',
                b"NO_ESC",
            ),
        ):
            r = run_rx(snippet, allow_host_call=True)
            assert r.exit_code == 0 and not r.stopped and r.stdout == expected, (snippet, r.stdout)

        replay_code = "srand(1); printf '%.6f\\n', rand()"
        rr1 = run_rx(replay_code, allow_host_call=True, determinism=det_config)
        rr2 = run_rx(replay_code, allow_host_call=True, determinism=det_config)
        assert not rr1.stopped and not rr2.stopped and rr1.exit_code == rr2.exit_code == 0
        assert rr1.stdout == rr2.stdout and rr1.fuel_used == rr2.fuel_used
        return int(rr1.fuel_used)


def _verify_js_regressions(wasm: bytes, det_config: wasiverse.Determinism) -> int:
    sqlite_reg = (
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
    rsq = wasiverse.run_wasm(wasm, args=["bun", "-e", sqlite_reg], allow_host_call=True)
    expected = "Error|TypeError|RangeError|true|true|true|9007199254740991"
    assert rsq.exit_code == 0 and not rsq.stopped and rsq.stdout.decode().strip() == expected, (
        rsq.exit_code,
        rsq.stopped,
        rsq.stdout,
        rsq.stderr,
    )

    rt = wasiverse.run_wasm(
        wasm,
        args=[
            "node",
            "-e",
            "setTimeout(() => console.log('nan'), NaN);"
            "setTimeout(() => console.log('neg'), -5);"
            "__wasi_sleep_ms(NaN); __wasi_sleep_ms(Infinity); __wasi_sleep_ms(-1);"
            "console.log('done');",
        ],
        determinism=det_config,
        allow_host_call=True,
    )
    assert rt.exit_code == 0 and not rt.stopped and "done" in rt.stdout.decode(), (
        rt.exit_code,
        rt.stdout,
        rt.stderr,
    )

    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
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
        rh = wasiverse.run_wasm(
            wasm, args=["bun", "test", "/work/hooks.test.ts"], grants=g, allow_host_call=True
        )
        assert (
            rh.exit_code == 0
            and "HOOKS:BA,BE,T1,AE,BE,T2,AE,AA" in rh.stdout.decode()
            and "2 pass, 0 fail" in rh.stdout.decode()
        ), (rh.exit_code, rh.stdout, rh.stderr)
    return 3


def _verify_js_es_and_apis(wasm: bytes) -> int:
    es_script = (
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
    w_es = wasiverse.run_wasm(wasm, args=["node", "-e", es_script], allow_host_call=True)
    assert w_es.exit_code == 0 and not w_es.stopped, (w_es.exit_code, w_es.stderr)
    if subprocess.run(["which", "node"], capture_output=True).returncode == 0:
        n_es = subprocess.run(["node", "-e", es_script], capture_output=True)
        assert n_es.returncode == w_es.exit_code and n_es.stdout == w_es.stdout, (
            n_es.stdout,
            w_es.stdout,
        )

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
    w_api = wasiverse.run_wasm(wasm, args=["bun", "-e", api_script], allow_host_call=True)
    assert w_api.exit_code == 0 and not w_api.stopped, (w_api.exit_code, w_api.stderr)
    parsed_api = json.loads(w_api.stdout.decode())
    assert parsed_api[0] == 1 and parsed_api[2] == "two" and parsed_api[3] == "hi!", parsed_api
    assert parsed_api[4] == "x:3" and parsed_api[6:10] == [True, True, True, -1], parsed_api
    return 18 + 10


def verify_js_conformance_and_regressions(wasm: bytes, det_config: wasiverse.Determinism) -> int:
    """Verify SQLite/hook/timer regressions and ES2023/Web/Node/Bun conformance."""
    return _verify_js_regressions(wasm, det_config) + _verify_js_es_and_apis(wasm)
