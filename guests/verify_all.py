"""End-to-end verification suite for all 8 non-Python wasiverse guests.

Runs import validation (`guest_tool inspect`), functional and differential oracle checks,
sandbox refusal checks, canonical Host Door tests (`perl` and `js`), and deterministic
replay (exact bytes and `fuel_used`) inside `wasiverse.run_wasm`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile
import zipfile
from typing import Any

import _verify_oracles as oracles
import _verify_upstream as upstream
import wasiverse

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOWNLOADS_DIR = REPO_ROOT / "downloads"
OUT_DIR = REPO_ROOT / "build" / "guests"
GUEST_TOOL = REPO_ROOT / "target" / "release" / "guest_tool"

DET_CONFIG = wasiverse.Determinism(
    seed=bytes(range(32)),
    realtime_start_ns=1_700_000_000_000_000_000,
    monotonic_start_ns=1_000,
    tick_per_call_ns=1_000,
    sort_readdir=True,
    normalize_filestat=True,
    canonicalize_nans=True,
)


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _inspect(wasm_path: pathlib.Path, allow_door: bool) -> dict[str, Any]:
    proc = subprocess.run(
        [str(GUEST_TOOL), "inspect", str(wasm_path), "true" if allow_door else "false"],
        capture_output=True,
        text=True,
        check=True,
    )
    info: dict[str, Any] = json.loads(proc.stdout)
    assert info["valid"] is True, f"{wasm_path.name}: invalid imports: {info}"
    assert info["has_legacy_door"] is False, f"{wasm_path.name}: legacy door import present"
    assert info["has_door_import"] is allow_door, f"{wasm_path.name}: door mismatch: {info}"
    assert info["has_host_alloc"] is allow_door, f"{wasm_path.name}: host_alloc mismatch: {info}"
    return info


def _assert_replay(
    wasm: bytes,
    argv: list[str],
    *,
    stdin: bytes = b"",
    grants: list[wasiverse.Grant] | None = None,
    root: str | bool = False,
    env: dict[str, str] | None = None,
    host: Any = None,
    allow_host_call: bool = False,
) -> int:
    r1 = wasiverse.run_wasm(
        wasm,
        args=argv,
        stdin=stdin,
        grants=grants or (),
        root=root,
        env=env,
        on_host_call=host,
        allow_host_call=allow_host_call,
        determinism=DET_CONFIG,
    )
    r2 = wasiverse.run_wasm(
        wasm,
        args=argv,
        stdin=stdin,
        grants=grants or (),
        root=root,
        env=env,
        on_host_call=host,
        allow_host_call=allow_host_call,
        determinism=DET_CONFIG,
    )
    assert not r1.stopped and not r2.stopped
    assert r1.exit_code == r2.exit_code == 0, (r1.exit_code, r1.stderr, r2.exit_code, r2.stderr)
    assert r1.stdout == r2.stdout, (r1.stdout, r2.stdout)
    assert r1.stderr == r2.stderr, (r1.stderr, r2.stderr)
    assert r1.fuel_used == r2.fuel_used, (r1.fuel_used, r2.fuel_used)
    return int(r1.fuel_used)


def _artifact_record(
    name: str,
    wasm_name: str,
    notices_name: str,
    allow_door: bool,
    ref_fuel: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    wasm_path = OUT_DIR / wasm_name
    zst_path = OUT_DIR / f"{wasm_name}.zst"
    notices_path = OUT_DIR / notices_name
    assert wasm_path.is_file() and zst_path.is_file() and notices_path.is_file()
    info = _inspect(wasm_path, allow_door)
    notice_files = oracles.verify_notices_zip(name, notices_path)
    rec: dict[str, Any] = {
        "guest": name,
        "wasm": wasm_name,
        "raw_bytes": wasm_path.stat().st_size,
        "raw_sha256": _sha256(wasm_path),
        "zst_bytes": zst_path.stat().st_size,
        "zst_sha256": _sha256(zst_path),
        "notices_zip": notices_name,
        "notices_bytes": notices_path.stat().st_size,
        "notices_sha256": _sha256(notices_path),
        "notices_file_count": notice_files,
        "import_count": info["import_count"],
        "has_host_door": info["has_door_import"],
        "ref_fuel": ref_fuel,
    }
    if extra:
        rec.update(extra)
    return rec


def verify_awk(*, require_upstream: bool = False) -> dict[str, Any]:
    wasm = (OUT_DIR / "awk.wasm").read_bytes()
    csv_in = b'name,note\n"Alice","hello, world"\n"Bob","ok"\n'
    r_csv = wasiverse.run_wasm(wasm, args=["awk", "--csv", '{print $1 "=" $2}'], stdin=csv_in)
    assert r_csv.exit_code == 0 and not r_csv.stopped
    assert r_csv.stdout.decode() == "name=note\nAlice=hello, world\nBob=ok\n", r_csv.stdout

    # Trap-free system() and popen() refusals
    r_sys = wasiverse.run_wasm(wasm, args=["awk", 'BEGIN { rc = system("echo hi"); print rc }'])
    assert r_sys.exit_code == 0 and not r_sys.stopped and r_sys.stdout.decode().strip() == "-1"
    r_pipe = wasiverse.run_wasm(
        wasm, args=["awk", 'BEGIN { rc = ("echo hi" | getline x); print rc }']
    )
    assert not r_pipe.stopped and (r_pipe.exit_code != 0 or r_pipe.stdout.decode().strip() == "-1")

    up_pass, up_excl = oracles.verify_awk_upstream_slice(
        wasm, DOWNLOADS_DIR, require_upstream=require_upstream
    )
    fuel = _assert_replay(wasm, ["awk", 'BEGIN { srand(); printf "%.6f\\n", rand() }'])
    return _artifact_record(
        "awk",
        "awk.wasm",
        "awk-notices.zip",
        False,
        fuel,
        extra={"slice_passed": up_pass, "slice_excluded": up_excl},
    )


def verify_sed(*, require_upstream: bool = False) -> dict[str, Any]:
    wasm = (OUT_DIR / "sed.wasm").read_bytes()
    r = wasiverse.run_wasm(
        wasm, args=["sed", "-E", "s/([a-z]+)=([0-9]+)/\\2:\\1/g"], stdin=b"a=1 b=22\n"
    )
    assert r.exit_code == 0 and not r.stopped and r.stdout == b"1:a 22:b\n", r.stdout

    # GNU optional -i and -i.bak in-place edits
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / "one.txt").write_text("foo bar\n")
        (root / "two.txt").write_text("foo baz\n")
        g = [wasiverse.Grant(str(root), "/work", writable=True)]
        r1 = wasiverse.run_wasm(wasm, args=["sed", "-i", "s/foo/qux/", "/work/one.txt"], grants=g)
        assert r1.exit_code == 0 and (root / "one.txt").read_text() == "qux bar\n"
        r2 = wasiverse.run_wasm(
            wasm, args=["sed", "-i.bak", "s/foo/qux/", "/work/two.txt"], grants=g
        )
        assert r2.exit_code == 0 and (root / "two.txt").read_text() == "qux baz\n"
        assert (root / "two.txt.bak").read_text() == "foo baz\n"

    # Trap-free e and s///e refusals
    for expr in ("e echo hi", "s/a/echo hi/e"):
        re_ref = wasiverse.run_wasm(wasm, args=["sed", expr], stdin=b"a\n")
        assert (
            re_ref.exit_code != 0
            and not re_ref.stopped
            and "sandbox" in re_ref.stderr.decode().lower()
        )

    slice_passed = oracles.verify_sed_regression_slice(wasm)
    upstream_passed = upstream.verify_sed_freebsd_upstream(
        wasm, DOWNLOADS_DIR, require_upstream=require_upstream
    )
    fuel = _assert_replay(wasm, ["sed", "-E", "s/[0-9]+/N/g"], stdin=b"x1 y22 z333\n")
    return _artifact_record(
        "sed",
        "sed.wasm",
        "sed-notices.zip",
        False,
        fuel,
        extra={"slice_passed": slice_passed, "upstream_passed": upstream_passed},
    )


def verify_utils(*, require_upstream: bool = False) -> dict[str, Any]:
    del require_upstream
    wasm = (OUT_DIR / "wasiverse-utils.wasm").read_bytes()
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / "a.txt").write_text("alpha\nbeta\ngamma\n")
        (root / "b.txt").write_text("beta\ngamma\ndelta\n")
        g = [wasiverse.Grant(str(root), "/work", writable=True)]

        assert (
            b"a   b" in wasiverse.run_wasm(wasm, args=["column", "-t"], stdin=b"a b\n12 3\n").stdout
        )
        assert (
            wasiverse.run_wasm(wasm, args=["less", "/work/a.txt"], grants=g).stdout
            == b"alpha\nbeta\ngamma\n"
        )
        b64 = wasiverse.run_wasm(wasm, args=["base64"], stdin=b"hello").stdout
        assert wasiverse.run_wasm(wasm, args=["base64", "-d"], stdin=b64).stdout == b"hello"
        rdiff = wasiverse.run_wasm(
            wasm, args=["diff", "-u", "/work/a.txt", "/work/b.txt"], grants=g
        )
        assert rdiff.exit_code == 1 and b"-alpha" in rdiff.stdout and b"+delta" in rdiff.stdout
        assert (
            wasiverse.run_wasm(wasm, args=["cmp", "/work/a.txt", "/work/b.txt"], grants=g).exit_code
            == 1
        )
        assert (
            wasiverse.run_wasm(
                wasm, args=["ln", "-s", "a.txt", "/work/sym.txt"], grants=g
            ).exit_code
            == 0
        )
        assert (
            wasiverse.run_wasm(wasm, args=["realpath", "/work/sym.txt"], grants=g)
            .stdout.decode()
            .strip()
            == "/work/a.txt"
        )
        (root / "big.bin").write_bytes(b"x" * 2048)
        du_before = int(
            wasiverse.run_wasm(wasm, args=["du", "-sb", "/work"], grants=g)
            .stdout.decode()
            .split()[0]
        )
        assert (
            wasiverse.run_wasm(
                wasm, args=["ln", "/work/big.bin", "/work/hard.bin"], grants=g
            ).exit_code
            == 0
        )
        rdu = wasiverse.run_wasm(wasm, args=["du", "-sb", "/work"], grants=g)
        assert rdu.exit_code == 0 and int(rdu.stdout.decode().split()[0]) == du_before
        rdf = wasiverse.run_wasm(
            wasm, args=["df", "/work"], grants=g, env={"WASIVERSE_FS_QUOTA_BYTES": "1048576"}
        )
        assert rdf.exit_code == 0 and b"1024" in rdf.stdout
        # A run that uses up its fuel is returned, not raised, and keeps what it wrote.
        ry = wasiverse.run_wasm(wasm, args=["yes", "ok"], max_fuel=200_000, max_output_bytes=256)
        assert ry.stdout.startswith(b"ok\n")

    slice_passed = oracles.verify_utils_differential_slice(wasm)
    fuel = _assert_replay(wasm, ["sha256sum"], stdin=b"deterministic-payload\n")
    return _artifact_record(
        "utils",
        "wasiverse-utils.wasm",
        "wasiverse-utils-notices.zip",
        False,
        fuel,
        extra={"slice_passed": slice_passed},
    )


def verify_sqlite3(*, require_upstream: bool = False) -> dict[str, Any]:
    del require_upstream
    wasm = (OUT_DIR / "sqlite3.wasm").read_bytes()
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
    r = wasiverse.run_wasm(wasm, args=["sqlite3", "-batch", ":memory:", sql])
    assert (
        r.exit_code == 0
        and not r.stopped
        and r.stdout.decode().splitlines() == ["1", "20", "12.0", "1"]
    ), r.stdout

    # Persistent RW and RO mount enforcement
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        gw = [wasiverse.Grant(str(root), "/work", writable=True)]
        r1 = wasiverse.run_wasm(
            wasm,
            args=[
                "sqlite3",
                "-batch",
                "/work/t.db",
                "CREATE TABLE k(v); INSERT INTO k VALUES (99);",
            ],
            grants=gw,
        )
        assert r1.exit_code == 0
        gr = [wasiverse.Grant(str(root), "/work", writable=False)]
        r2 = wasiverse.run_wasm(
            wasm, args=["sqlite3", "-batch", "/work/t.db", "SELECT v FROM k;"], grants=gr
        )
        assert r2.exit_code == 0 and r2.stdout.decode().strip() == "99"
        r3 = wasiverse.run_wasm(
            wasm, args=["sqlite3", "-batch", "/work/t.db", "INSERT INTO k VALUES (100);"], grants=gr
        )
        assert r3.exit_code != 0 and not r3.stopped

    # Captured stdio is non-TTY: no interactive prompt even without -batch
    r_nb = wasiverse.run_wasm(wasm, args=["sqlite3", ":memory:", "SELECT 6 * 7;"])
    assert r_nb.exit_code == 0 and r_nb.stdout == b"42\n", (r_nb.exit_code, r_nb.stdout)

    slice_passed = oracles.verify_sqlite3_sql_and_refusals(wasm)
    fuel = _assert_replay(wasm, ["sqlite3", "-batch", ":memory:", "SELECT hex(randomblob(8));"])
    return _artifact_record(
        "sqlite3",
        "sqlite3.wasm",
        "sqlite3-notices.zip",
        False,
        fuel,
        extra={"slice_passed": slice_passed},
    )


def verify_rg(*, require_upstream: bool = False) -> dict[str, Any]:
    del require_upstream
    wasm = (OUT_DIR / "rg.wasm").read_bytes()
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        (root / ".git").mkdir()
        (root / ".gitignore").write_text("ignored.txt\n")
        (root / "a.txt").write_text("alpha needle\nbeta\nneedle two\n")
        (root / "ignored.txt").write_text("needle ignored\n")
        g = [wasiverse.Grant(str(root), "/work")]

        r1 = wasiverse.run_wasm(
            wasm, args=["rg", "-n", "--sort", "path", "-j", "4", "needle", "/work"], grants=g
        )
        assert (
            r1.exit_code == 0
            and "a.txt" in r1.stdout.decode()
            and "ignored.txt" not in r1.stdout.decode()
        )

        for bad_flag in (["--pre", "cat"], ["-z"], ["--search-zip"]):
            rb = wasiverse.run_wasm(wasm, args=["rg", *bad_flag, "needle", "/work/a.txt"], grants=g)
            assert rb.exit_code != 0 and not rb.stopped and "sandbox" in rb.stderr.decode().lower()

        fuel = _assert_replay(wasm, ["rg", "-n", "--sort", "path", "needle", "/work"], grants=g)
    # The version line names no commit: rg's bytes depend on its pinned source, not on the
    # commit of the folder it was built in.
    rv = wasiverse.run_wasm(wasm, args=["rg", "--version"])
    first = rv.stdout.decode().splitlines()[0] if rv.stdout else ""
    assert rv.exit_code == 0 and first == "ripgrep 16.0.0", first
    slice_passed = oracles.verify_rg_differential_slice(wasm)
    return _artifact_record(
        "rg", "rg.wasm", "rg-notices.zip", False, fuel, extra={"slice_passed": slice_passed}
    )


def verify_jq(*, require_upstream: bool = False) -> dict[str, Any]:
    wasm = (OUT_DIR / "jq.wasm").read_bytes()
    # Captured stdio is non-TTY: clean output with zero ANSI codes even without NO_COLOR
    r_plain = wasiverse.run_wasm(wasm, args=["jq", "-c", ".a + 1"], stdin=b'{"a":41}\n')
    assert r_plain.exit_code == 0 and r_plain.stdout == b"42\n" and b"\x1b[" not in r_plain.stdout

    env = {"NO_COLOR": "1"}
    r_yaml = wasiverse.run_wasm(
        wasm, args=["jq", "--from", "yaml", "-c", ".a.b"], stdin=b"a:\n  b: 42\n", env=env
    )
    assert r_yaml.exit_code == 0 and r_yaml.stdout.decode().strip() == "42"
    r_toml = wasiverse.run_wasm(
        wasm, args=["jq", "--from", "toml", "-c", ".k"], stdin=b"k = 9\n", env=env
    )
    assert r_toml.exit_code == 0 and r_toml.stdout.decode().strip() == "9"
    r_xml = wasiverse.run_wasm(
        wasm, args=["jq", "--from", "xml", "-c", "."], stdin=b"<a>hi</a>", env=env
    )
    assert r_xml.exit_code == 0 and "hi" in r_xml.stdout.decode()
    r_cbor = wasiverse.run_wasm(wasm, args=["jq", "--to", "cbor", "."], stdin=b"[1,2]", env=env)
    r_cbor2 = wasiverse.run_wasm(
        wasm, args=["jq", "--from", "cbor", "-c", "."], stdin=r_cbor.stdout, env=env
    )
    assert r_cbor2.exit_code == 0 and r_cbor2.stdout.decode().strip() == "[1,2]"
    r_raw = wasiverse.run_wasm(
        wasm, args=["jq", "--from", "raw", "--to", "raw0", "."], stdin=b"x\ny\n", env=env
    )
    assert r_raw.exit_code == 0 and r_raw.stdout == b"x\x00y\x00"

    slice_passed = oracles.verify_jq_formats_and_conformance(wasm)
    upstream_passed = upstream.verify_jaq_upstream_suite(
        wasm, DOWNLOADS_DIR, require_upstream=require_upstream
    )
    fuel = _assert_replay(wasm, ["jq", "-c", "map(. * 2)"], stdin=b"[1,2,3]\n", env=env)
    return _artifact_record(
        "jq",
        "jq.wasm",
        "jq-notices.zip",
        False,
        fuel,
        extra={"slice_passed": slice_passed, "upstream_passed": upstream_passed},
    )


def _unpack_perl_lib(dest: pathlib.Path) -> list[wasiverse.Grant]:
    with zipfile.ZipFile(OUT_DIR / "perl-lib.zip", "r") as zf:
        zf.extractall(dest)
    return [
        wasiverse.Grant(str(dest / "lib" / "perl5"), "/usr/local/lib/perl5", writable=False),
        wasiverse.Grant(str(dest / "dev"), "/dev", writable=False),
    ]


def _verify_perl_basics(cmd_wasm: bytes, work: pathlib.Path, grants: list[wasiverse.Grant]) -> None:
    r1 = wasiverse.run_wasm(
        cmd_wasm,
        args=["perl", "-lane", "print qq($F[0]=$F[1])", "/work/data.txt"],
        grants=grants,
        allow_host_call=True,
    )
    assert r1.exit_code == 0 and r1.stdout == b"alpha=1\nbeta=2\n", (r1.exit_code, r1.stderr)
    r_pi = wasiverse.run_wasm(
        cmd_wasm,
        args=["perl", "-pi", "-e", "s/alpha/ALPHA/", "/work/data.txt"],
        grants=grants,
        allow_host_call=True,
    )
    assert r_pi.exit_code == 0 and "ALPHA 1" in (work / "data.txt").read_text()

    xs_code = (
        "use Cpanel::JSON::XS qw(encode_json decode_json);use Text::CSV_XS;"
        "use MIME::Base64 qw(encode_base64 decode_base64);use Algorithm::Diff qw(diff);"
        "my $j = encode_json({k => [1,2]});"
        "my $csv = Text::CSV_XS->new({binary => 1}); $csv->parse('a,\"b,c\"');"
        "my @f = $csv->fields;"
        "print decode_base64(encode_base64($j)), '|', $f[1], '|', "
        "scalar(@{diff([qw(a b)], [qw(a c)])});"
    )
    r_xs = wasiverse.run_wasm(
        cmd_wasm, args=["perl", "-e", xs_code], grants=grants, allow_host_call=True
    )
    assert r_xs.exit_code == 0 and r_xs.stdout.decode() == '{"k":[1,2]}|b,c|1', (
        r_xs.exit_code,
        r_xs.stdout,
        r_xs.stderr,
    )


def _verify_perl_never_loads_pmc(
    cmd_wasm: bytes, work: pathlib.Path, grants: list[wasiverse.Grant]
) -> None:
    """A `.pmc` planted beside a module never runs in place of its source, and `-V` names the
    build switch that turns that lookup off."""
    (work / "Near.pm").write_text("package Near;\nsub word { 'source' }\n1;\n")
    (work / "Near.pmc").write_text("package Near;\nsub word { 'PLANTED' }\n1;\n")
    r = wasiverse.run_wasm(
        cmd_wasm,
        args=["perl", "-I/work", "-MNear", "-e", "print Near::word()"],
        grants=grants,
        allow_host_call=True,
    )
    assert (r.exit_code, r.stdout) == (0, b"source"), (r.stdout, r.stderr)
    v = wasiverse.run_wasm(cmd_wasm, args=["perl", "-V"], grants=grants, allow_host_call=True)
    options = v.stdout.split(b"Compile-time options:")[1].split(b"Built under")[0]
    assert v.exit_code == 0 and b"PERL_DISABLE_PMC" in options.split(), options


def verify_perl(*, require_upstream: bool = False) -> dict[str, Any]:
    cmd_wasm = (OUT_DIR / "perl.wasm").read_bytes()
    reactor_path = OUT_DIR / "perl-reactor.wasm"
    reactor_wasm = reactor_path.read_bytes()
    reactor_zst = OUT_DIR / "perl-reactor.wasm.zst"
    lib_zip = OUT_DIR / "perl-lib.zip"
    assert reactor_path.is_file() and reactor_zst.is_file() and lib_zip.is_file()
    reactor_info = _inspect(reactor_path, True)

    with tempfile.TemporaryDirectory() as td:
        base = pathlib.Path(td)
        lib_grants = _unpack_perl_lib(base / "perlroot")
        work = base / "work"
        work.mkdir()
        (work / "data.txt").write_text("alpha 1\nbeta 2\n")
        grants = [*lib_grants, wasiverse.Grant(str(work), "/work", writable=True)]

        _verify_perl_basics(cmd_wasm, work, grants)
        _verify_perl_never_loads_pmc(cmd_wasm, work, grants)
        _verify_perl_door_and_refusals(cmd_wasm, grants)
        escapes_passed = upstream.verify_perl_escapes_and_mounts(cmd_wasm, lib_grants)
        reactor_fuel = oracles.verify_perl_reactor_and_mounts(reactor_wasm, lib_grants, DET_CONFIG)

        native_perl = OUT_DIR / "perl-native" / "install" / "bin" / "perl"
        oneliner_pass, oneliner_total = (0, 0)
        if native_perl.is_file():
            oneliner_pass, oneliner_total = oracles.verify_perl_full_oneliners(
                cmd_wasm, lib_grants, native_perl, REPO_ROOT
            )
        elif require_upstream:
            raise AssertionError(f"native perl 5.42 oracle required at {native_perl}")
        t_pass, t_excl = oracles.verify_perl_base_t_suite(
            cmd_wasm, lib_grants, REPO_ROOT, require_upstream=require_upstream
        )
        fuel = _assert_replay(
            cmd_wasm,
            ["perl", "-e", "srand(1); printf '%.6f\\n', rand()"],
            grants=grants,
            allow_host_call=True,
        )

    return _artifact_record(
        "perl",
        "perl.wasm",
        "perl-notices.zip",
        True,
        fuel,
        extra={
            "reactor_bytes": reactor_path.stat().st_size,
            "reactor_sha256": _sha256(reactor_path),
            "reactor_zst_bytes": reactor_zst.stat().st_size,
            "reactor_zst_sha256": _sha256(reactor_zst),
            "reactor_import_count": reactor_info["import_count"],
            "reactor_ref_fuel": reactor_fuel,
            "lib_zip_bytes": lib_zip.stat().st_size,
            "lib_zip_sha256": _sha256(lib_zip),
            "oneliner_passed": oneliner_pass,
            "oneliner_total": oneliner_total,
            "perl_t_passed": t_pass,
            "perl_t_excluded": t_excl,
            "escapes_passed": escapes_passed,
        },
    )


def _verify_perl_door_and_refusals(cmd_wasm: bytes, grants: list[wasiverse.Grant]) -> None:
    r_door_ok = wasiverse.run_wasm(
        cmd_wasm,
        args=["perl", "-e", "use Host::Door; print Host::Door::call('ping');"],
        grants=grants,
        on_host_call=lambda b: b"pong:" + b,
    )
    assert r_door_ok.exit_code == 0 and r_door_ok.stdout == b"pong:ping", (
        r_door_ok.stdout,
        r_door_ok.stderr,
    )

    catch_code = "use Host::Door; eval { Host::Door::call('x') }; print $@ ? 'CAUGHT:' . $@ : 'OK';"
    r_door_none = wasiverse.run_wasm(
        cmd_wasm, args=["perl", "-e", catch_code], grants=grants, allow_host_call=True
    )
    assert (
        r_door_none.exit_code == 0 and not r_door_none.stopped and b"CAUGHT:" in r_door_none.stdout
    )

    def fail_host(_: bytes) -> bytes:
        raise RuntimeError("boom")

    r_door_err = wasiverse.run_wasm(
        cmd_wasm, args=["perl", "-e", catch_code], grants=grants, on_host_call=fail_host
    )
    assert r_door_err.exit_code == 0 and not r_door_err.stopped and b"CAUGHT:" in r_door_err.stdout

    for snippet in (
        "fork()",
        "system('echo hi')",
        "`echo hi`",
        "open(my $fh, '|-', 'cat')",
        "$SIG{INT} = sub {}",
    ):
        rr = wasiverse.run_wasm(
            cmd_wasm,
            args=["perl", "-e", f"eval {{ {snippet} }}; print $@ ? 'REFUSED' : 'ALLOWED';"],
            grants=grants,
            allow_host_call=True,
        )
        assert rr.exit_code == 0 and not rr.stopped and rr.stdout == b"REFUSED", (
            snippet,
            rr.stdout,
            rr.stderr,
        )


def _verify_js_apis(wasm: bytes) -> None:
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
        (root / "sample.test.ts").write_text(
            'import { test, expect } from "bun:test";\n'
            'test("math", () => { const n: number = 6 * 7; expect(n).toBe(42); });\n'
        )
        g = [wasiverse.Grant(str(root), "/work", writable=True)]
        rapp = wasiverse.run_wasm(
            wasm, args=["bun", "run", "/work/app.ts"], grants=g, allow_host_call=True
        )
        assert (
            rapp.exit_code == 0
            and not rapp.stopped
            and rapp.stdout.decode().strip() == "out.txt true"
        ), (rapp.exit_code, rapp.stdout, rapp.stderr)
        assert (root / "out.txt").read_text() == "56|quickjs oxc|ba7816bf|<span>wasiverse</span>"

        rtest = wasiverse.run_wasm(
            wasm, args=["bun", "test", "/work/sample.test.ts"], grants=g, allow_host_call=True
        )
        assert rtest.exit_code == 0 and "1 pass, 0 fail" in rtest.stdout.decode(), (
            rtest.stdout,
            rtest.stderr,
        )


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
        r = wasiverse.run_wasm(wasm, args=["node", "-e", code], stdin=stdin, allow_host_call=True)
        got = (r.exit_code, r.stdout.decode(), r.stderr.decode())
        assert got == (0, want, ""), (code, got)


def _verify_js_door_and_sandbox(wasm: bytes) -> None:
    ok_js = (
        'import { call } from "wasiverse:host"; '
        'console.log(new TextDecoder().decode(call(new TextEncoder().encode("hi"))));'
    )
    r_hok = wasiverse.run_wasm(wasm, args=["bun", "-e", ok_js], on_host_call=lambda b: b"ack:" + b)
    assert r_hok.exit_code == 0 and r_hok.stdout.decode().strip() == "ack:hi", (
        r_hok.stdout,
        r_hok.stderr,
    )

    catch_js = (
        'import { call } from "wasiverse:host"; '
        'try { call("x"); console.log("BAD"); } '
        'catch (e) { console.log("CAUGHT:" + e.message); }'
    )
    r_hnone = wasiverse.run_wasm(wasm, args=["bun", "-e", catch_js], allow_host_call=True)
    assert r_hnone.exit_code == 0 and not r_hnone.stopped and "CAUGHT:" in r_hnone.stdout.decode()

    def fail_host(_: bytes) -> bytes:
        raise RuntimeError("denied")

    r_herr = wasiverse.run_wasm(wasm, args=["bun", "-e", catch_js], on_host_call=fail_host)
    assert r_herr.exit_code == 0 and not r_herr.stopped and "CAUGHT:" in r_herr.stdout.decode()

    r_timer = wasiverse.run_wasm(
        wasm,
        args=[
            "node",
            "-e",
            'setTimeout(() => console.log("t1"), 1); setImmediate(() => console.log("t0"));',
        ],
        determinism=DET_CONFIG,
        allow_host_call=True,
    )
    assert r_timer.exit_code == 0 and r_timer.stdout.decode().splitlines() == ["t0", "t1"]

    r_stack = wasiverse.run_wasm(
        wasm,
        args=[
            "node",
            "-e",
            "try { function f() { return f(); } f(); } catch (e) { console.log(e.name); }",
        ],
        allow_host_call=True,
    )
    assert (
        r_stack.exit_code == 0
        and not r_stack.stopped
        and r_stack.stdout.decode().strip() == "RangeError"
    ), (r_stack.exit_code, r_stack.stopped, r_stack.stdout, r_stack.stderr)

    for code in (
        'try { require("node:child_process"); } catch (e) { console.log(e.message); }',
        'try { require("node:net"); } catch (e) { console.log(e.message); }',
        'try { Bun.spawn(["ls"]); } catch (e) { console.log(e.message); }',
        "try { Bun.serve({}); } catch (e) { console.log(e.message); }",
        'fetch("https://example.com").catch(e => console.log(e.message));',
    ):
        rr = wasiverse.run_wasm(wasm, args=["node", "-e", code], allow_host_call=True)
        assert rr.exit_code == 0 and not rr.stopped and "sandbox" in rr.stdout.decode().lower(), (
            code,
            rr.stdout,
            rr.stderr,
        )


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
        near = wasiverse.run_wasm(
            wasm, args=["node", "/work/near.mjs"], grants=g, allow_host_call=True
        )
        assert (near.exit_code, near.stdout) == (0, b"42\n"), near.stderr
        for main, said in (
            ("bare.mjs", b"Cannot find module 'helper.mjs'"),
            ("bare.cjs", b"Cannot find module 'helper.mjs'"),
            ("hidden.mjs", b"Cannot find module '.hidden.mjs'"),
            ("hidden.cjs", b"Cannot find module '.hidden.cjs'"),
            ("dots.mjs", b"Cannot find module '...'"),
            ("dots.cjs", b"Cannot find module '...'"),
            ("two.mjs", b"/work/helper.ts and /work/helper.mjs"),
            ("data.mjs", b"SyntaxError"),
        ):
            r = wasiverse.run_wasm(
                wasm, args=["node", f"/work/{main}"], grants=g, cwd="/work", allow_host_call=True
            )
            assert r.exit_code == 1 and r.stdout == b"" and said in r.stderr, (main, r.stderr)


def verify_js(*, require_upstream: bool = False) -> dict[str, Any]:
    wasm = (OUT_DIR / "js.wasm").read_bytes()
    for alias in ("bun", "node", "js", "qjs"):
        rv = wasiverse.run_wasm(wasm, args=[alias, "--version"], allow_host_call=True)
        assert rv.exit_code == 0 and not rv.stopped
        txt = rv.stdout.decode().strip()
        assert "wasiverse-js" in txt and "QuickJS-ng" in txt and alias in txt, txt

    r_ts = wasiverse.run_wasm(
        wasm,
        args=[
            "bun",
            "-e",
            "const add = (a: number, b: number): number => a + b; console.log(add(20, 22));",
        ],
        allow_host_call=True,
    )
    assert r_ts.exit_code == 0 and r_ts.stdout.decode().strip() == "42", (r_ts.stdout, r_ts.stderr)

    _verify_js_apis(wasm)
    _verify_js_stdin(wasm)
    _verify_js_door_and_sandbox(wasm)
    _verify_js_module_names(wasm)

    if subprocess.run(["which", "node"], capture_output=True).returncode == 0:
        expr = "console.log(JSON.stringify([3,1,2].map(x => x * x).sort((a,b) => a - b)))"
        nat = subprocess.run(["node", "-e", expr], capture_output=True)
        w = wasiverse.run_wasm(wasm, args=["node", "-e", expr], allow_host_call=True)
        assert nat.returncode == w.exit_code and nat.stdout == w.stdout

    if subprocess.run(["which", "bun"], capture_output=True).returncode == 0:
        ts_expr = "const xs: number[] = [4, 2, 9]; console.log(xs.reduce((a, b) => a + b, 0));"
        nat_b = subprocess.run(["bun", "-e", ts_expr], capture_output=True)
        w_b = wasiverse.run_wasm(wasm, args=["bun", "-e", ts_expr], allow_host_call=True)
        assert nat_b.returncode == w_b.exit_code and nat_b.stdout == w_b.stdout

    slice_passed = oracles.verify_js_conformance_and_regressions(wasm, DET_CONFIG)
    upstream_passed = upstream.verify_quickjs_upstream_suite(
        wasm, DOWNLOADS_DIR, require_upstream=require_upstream
    )
    fuel = _assert_replay(
        wasm, ["node", "-e", "console.log(Math.random().toFixed(12))"], allow_host_call=True
    )
    return _artifact_record(
        "js",
        "js.wasm",
        "js-notices.zip",
        True,
        fuel,
        extra={"slice_passed": slice_passed, "upstream_passed": upstream_passed},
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
    selected = args.guests or list(VERIFIERS.keys())
    results = []
    for name in selected:
        if name not in VERIFIERS:
            print(f"unknown guest: {name}", file=sys.stderr)
            return 2
        rec = VERIFIERS[name](require_upstream=args.require_upstream)
        results.append(rec)
        raw, zst, imps, fuel = (
            rec["raw_bytes"],
            rec["zst_bytes"],
            rec["import_count"],
            rec["ref_fuel"],
        )
        notes = rec["notices_file_count"]
        extra_bits = []
        if "slice_passed" in rec:
            excl = f"/{rec['slice_excluded']}excl" if "slice_excluded" in rec else ""
            extra_bits.append(f"slice={rec['slice_passed']}pass{excl}")
        if "upstream_passed" in rec:
            extra_bits.append(f"upstream={rec['upstream_passed']}pass")
        if "oneliner_passed" in rec:
            extra_bits.append(f"oneliners={rec['oneliner_passed']}/{rec['oneliner_total']}")
            extra_bits.append(f"t_base={rec['perl_t_passed']}pass/{rec['perl_t_excluded']}excl")
            extra_bits.append(f"escapes={rec['escapes_passed']}pass")
            extra_bits.append(f"reactor_fuel={rec['reactor_ref_fuel']}")
        suffix = (" " + " ".join(extra_bits)) if extra_bits else ""
        print(
            f"PASS {name}: raw={raw} zst={zst} imports={imps} notices={notes} fuel={fuel}{suffix}"
        )
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
