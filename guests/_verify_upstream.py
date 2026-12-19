"""Real upstream test-suite runners for sed, jaq, quickjs-ng, and perl sandbox isolation.

Executes pinned upstream tests directly against the built WASI guest binaries:
- FreeBSD 14.2.0 `usr.bin/sed/tests/` (all 26 regress.sh cases vs pinned golden outputs)
- `jaq` 3.2.0 `jaq/tests/golden.rs` (20 golden CLI/module tests) + `jaq-fmts/tests/{toml,xml}`
- `quickjs-ng` 0.18.0 `tests/*.js` (language, closure, loop, bigint, base64, microtask, bug tests)
- `perl` 5.42 sandbox escape & mount isolation matrix (RO grants, traversal, symlink escape, pipes)
"""

from __future__ import annotations

import json
import pathlib
import tarfile
import tempfile

import wasiverse

# Pinned FreeBSD 14.2.0 sed regress.sh cases comparing bit-for-bit against upstream regress.*.out.
_SED_FREEBSD_CASES: tuple[tuple[str, list[str], bytes | None, str], ...] = (
    ("G", ["G"], None, "regress.G.out"),
    ("P", ["P"], None, "regress.P.out"),
    ("psl", ["$!g;P;D"], None, "regress.psl.out"),
    ("bcb", ["s/X/" + ("x" * 2043) + "\\\\zz/"], None, "regress.bcb.out"),
    ("y", ["y/o/O/"], b"foo", "regress.y.out"),
    ("sg", ["s/,*/,/g"], b"foo\n", "regress.sg.out"),
    ("s3", ["s/,*/,/3"], b"foo\n", "regress.s3.out"),
    ("s4", ["s/,*/,/4"], b"foo\n", "regress.s4.out"),
    ("s5", ["s/,*/,/5"], b"foo\n", "regress.s5.out"),
    ("c0", ["c\\\nfoo\n"], None, "regress.c0.out"),
    ("c1", ["4,$c\\\nfoo\n"], None, "regress.c1.out"),
    ("c2", ["3,9c\\\nfoo\n"], None, "regress.c2.out"),
    ("c3", ["3,/no such string/c\\\nfoo\n"], None, "regress.c3.out"),
    ("b2a", ["2,3b\n1,2d"], None, "regress.b2a.out"),
    ("icase1", ["/SED/Id"], None, "regress.icase1.out"),
    ("icase2", ["s/SED/Foo/I"], None, "regress.icase2.out"),
    ("icase3", ["s/SED/Foo/"], None, "regress.icase3.out"),
    ("icase4", ["s/SED/Foo/i"], None, "regress.icase4.out"),
)


def verify_sed_freebsd_upstream(
    wasm: bytes,
    downloads_dir: pathlib.Path,
    *,
    require_upstream: bool = False,
) -> int:
    """Run all 26 FreeBSD 14.2.0 usr.bin/sed/tests/regress.sh tests against sed.wasm."""
    regress_in_path = downloads_dir / "freebsd-sed-14.2.0-test-regress.in"
    if not regress_in_path.is_file():
        if require_upstream:
            raise AssertionError(f"missing pinned FreeBSD sed test fixture: {regress_in_path}")
        return 0

    regress_in = regress_in_path.read_bytes()
    passed = 0

    for name, args, inp, out_name in _SED_FREEBSD_CASES:
        golden_path = downloads_dir / f"freebsd-sed-14.2.0-test-{out_name}"
        assert golden_path.is_file(), f"missing pinned FreeBSD sed golden: {golden_path}"
        expected = golden_path.read_bytes()
        r = wasiverse.run_wasm(
            wasm,
            args=["sed", *args],
            stdin=regress_in if inp is None else inp,
        )
        assert r.exit_code == 0 and not r.stopped, (name, r.exit_code, r.stopped, r.stderr)
        assert r.stdout == expected, (name, r.stdout[:200], expected[:200])
        passed += 1

    # FreeBSD hanoi.sed & math.sed script tests
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        for script_name, inp, out_name in (
            ("hanoi.sed", b":abcd: : :\n", "regress.hanoi.out"),
            ("math.sed", b"4+7*3+2^7/3\n", "regress.math.out"),
        ):
            src = downloads_dir / f"freebsd-sed-14.2.0-test-{script_name}"
            golden = downloads_dir / f"freebsd-sed-14.2.0-test-{out_name}"
            assert src.is_file() and golden.is_file(), (src, golden)
            (root / script_name).write_bytes(src.read_bytes())
            r = wasiverse.run_wasm(
                wasm,
                args=["sed", "-f", f"/work/{script_name}"],
                stdin=inp,
                grants=[wasiverse.Grant(str(root), "/work", writable=False)],
            )
            assert r.exit_code == 0 and not r.stopped, (script_name, r.exit_code, r.stderr)
            assert r.stdout == golden.read_bytes(), (script_name, r.stdout[:200])
            passed += 1

    # FreeBSD `not` test: `compile.c` sets `cmd->nonsel = 1` on repeated `!`, so line 1 is
    # unselected and line 2 is substituted.
    r_not = wasiverse.run_wasm(wasm, args=["sed", "1!!s/foo/bar/"], stdin=b"foo\nfoo\n")
    assert r_not.exit_code == 0 and not r_not.stopped and r_not.stdout == b"foo\nbar\n", (
        r_not.stdout
    )
    passed += 1

    # FreeBSD inplace1..5 tests (both `-i ""` per-file addressing and `-I ""` multi-file addressing)
    for expr in ("3,6d", "8,30d", "20,99d", "{;{;8,30d;};}", "3x;6G"):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ins_guest: list[str] = []
            _ins_guest: list[str] = []
            expected_per_file: dict[str, bytes] = {}
            concat_in = bytearray()
            for n in range(1, 6):
                body = "".join(f"l{n}_{k}\n" for k in range(1, 10)).encode("ascii")
                (root / f"lines.in.{n}").write_bytes(body)
                (root / f"lines._in.{n}").write_bytes(body)
                ins_guest.append(f"/work/lines.in.{n}")
                _ins_guest.append(f"/work/lines._in.{n}")
                concat_in.extend(body)
                r_ref = wasiverse.run_wasm(wasm, args=["sed", expr], stdin=body)
                assert r_ref.exit_code == 0 and not r_ref.stopped
                expected_per_file[f"lines.in.{n}"] = r_ref.stdout

            r_ref_all = wasiverse.run_wasm(wasm, args=["sed", expr], stdin=bytes(concat_in))
            assert r_ref_all.exit_code == 0 and not r_ref_all.stopped
            g = [wasiverse.Grant(str(root), "/work", writable=True)]

            r_i = wasiverse.run_wasm(wasm, args=["sed", "-i", "", expr, *ins_guest], grants=g)
            assert r_i.exit_code == 0 and not r_i.stopped, (expr, r_i.exit_code, r_i.stderr)
            for fname, exp in expected_per_file.items():
                assert (root / fname).read_bytes() == exp, (expr, fname)

            r_big_i = wasiverse.run_wasm(wasm, args=["sed", "-I", "", expr, *_ins_guest], grants=g)
            assert r_big_i.exit_code == 0 and not r_big_i.stopped, (expr, r_big_i.stderr)
            combined = b"".join((root / f"lines._in.{n}").read_bytes() for n in range(1, 6))
            assert combined == r_ref_all.stdout, (expr, combined[:120], r_ref_all.stdout[:120])
            passed += 1

    assert passed == 26, f"expected 26 FreeBSD sed regress.sh passes, got {passed}"
    return passed


# Upstream jaq-3.2.0/jaq/tests/golden.rs test cases.
_JAQ_GOLDEN_CASES: tuple[tuple[str, list[str], str, str], ...] = (
    ("no_args", [], "[0, 1]", "[\n  0,\n  1\n]"),
    ("one", ["1"], "0", "1"),
    ("sparse", ["."], "[2,3]", "[\n  2,\n  3\n]"),
    ("arg", ["--arg", "x", "y", "--arg", "a", "b", "$x + $a"], "0", '"yb"'),
    (
        "argjson",
        ["--argjson", "a", "[1,2,3]", "--argjson", "b", '"abc"', "$a,$b"],
        "0",
        '[\n  1,\n  2,\n  3\n]\n"abc"',
    ),
    (
        "args",
        ["-c", "--args", "--arg", "x", "y", "$ARGS", "a", "--", "--test", "--"],
        "0",
        '{"positional":["a","--test","--"],"named":{"x":"y"}}',
    ),
    ("join_output", ["-j", "."], '[] "foo" "bar" 1 2 {}', "[]foobar12{}"),
    ("raw_output", ["-r", "."], '"foo" "bar" ["baz"]', 'foo\nbar\n[\n  "baz"\n]'),
    (
        "compact",
        ["-c", "."],
        '[2,3]\n{"a":1,   "b":["c"   ]}',
        '[2,3]\n{"a":1,"b":["c"]}',
    ),
    ("sort_keys", ["-Sc", "."], '{"b": 1, "a": 2}', '{"a":2,"b":1}'),
    (
        "inputs",
        ["-c", '{".": .}, {input: input}'],
        "0\n1\n2\n3",
        '{".":0}\n{"input":1}\n{".":2}\n{"input":3}',
    ),
    (
        "null_input",
        ["-nc", '{".": .}, {inputs: [inputs]}'],
        "0\n1\n2\n3",
        '{".":null}\n{"inputs":[0,1,2,3]}',
    ),
    ("raw_input_slurp", ["-Rs"], "One\nTwo\nThree\n", '"One\\nTwo\\nThree\\n"'),
    ("raw_input", ["-R"], "One\nTwo\nThree\n", '"One"\n"Two"\n"Three"'),
    ("fmt_str", [], '"\\u0000\\u200b\\r\\t\\n asdf"', '"\\u0000\u200b\\r\\t\\n asdf"'),
    ("fmt_obj_key", ["-c"], '{"विश\\u094dव": 1}', '{"विश्व":1}'),
    (
        "non_str_key",
        ["-c"],
        '{1: 2, 3.1415: 4, ["foo"]: "bar", {true: false}: true}',
        '{1:2,3.1415:4,["foo"]:"bar",{true:false}:true}',
    ),
    (
        "yaml_compact",
        ["--to", "yaml", "-c"],
        '{1: 2, 3.1415: 4, ["foo"]: "bar", {true: false}: true}',
        "---\n{1: 2, 3.1415: 4, [foo]: bar, {true: false}: true}\n...",
    ),
    ("surrogate_pair", [], '"\\uD801\\uDC37"', '"𐐷"'),
)


def verify_jaq_upstream_suite(
    wasm: bytes,
    downloads_dir: pathlib.Path,
    *,
    require_upstream: bool = False,
) -> int:
    """Run upstream jaq-3.2.0 golden.rs + jaq-fmts/{toml,xml} tests against jq.wasm."""
    tb = downloads_dir / "jaq-v3.2.0.tar.gz"
    if not tb.is_file():
        if require_upstream:
            raise AssertionError(f"missing pinned jaq tarball: {tb}")
        return 0

    env = {"NO_COLOR": "1"}
    passed = 0
    for name, args, inp, expected in _JAQ_GOLDEN_CASES:
        r = wasiverse.run_wasm(wasm, args=["jq", *args], stdin=inp.encode("utf-8"), env=env)
        assert r.exit_code == 0 and not r.stopped, (name, r.exit_code, r.stderr)
        actual = r.stdout.decode("utf-8").replace("\r", "").strip()
        assert actual == expected.strip(), (name, actual, expected)
        passed += 1

    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        with tarfile.open(tb, "r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                if member.name.startswith("jaq-3.2.0/jaq/tests/") or member.name.startswith(
                    "jaq-3.2.0/jaq-fmts/tests/"
                ):
                    rel = member.name.removeprefix("jaq-3.2.0/")
                    dest = root / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    raw = tf.extractfile(member)
                    assert raw is not None
                    dest.write_bytes(raw.read())

        g = [wasiverse.Grant(str(root), "/work", writable=False)]

        # Upstream golden.rs: rawfile (`tests/256.bin`)
        r_rf = wasiverse.run_wasm(
            wasm,
            args=[
                "jq",
                "--rawfile",
                "a",
                "/work/jaq/tests/256.bin",
                "($a | tobytes) == ([range(256)] | tobytes)",
            ],
            stdin=b"0",
            grants=g,
            env=env,
        )
        assert r_rf.exit_code == 0 and r_rf.stdout.decode().strip() == "true", (
            r_rf.exit_code,
            r_rf.stdout,
            r_rf.stderr,
        )
        passed += 1

        # Upstream golden.rs: module resolution (`-L tests`, a.jq -> b.jq + data.json + mods/)
        r_mods = wasiverse.run_wasm(
            wasm,
            args=["jq", "-c", "-L", "/work/jaq/tests", 'include "a"; [a, data, d]'],
            stdin=b"0",
            grants=g,
            env=env,
        )
        assert r_mods.exit_code == 0 and r_mods.stdout.decode().strip() == '["bcddd",[1,2],3]', (
            r_mods.exit_code,
            r_mods.stdout,
            r_mods.stderr,
        )
        passed += 1

        def _parse_json_stream(text: str) -> list[object]:
            dec = json.JSONDecoder()
            objs: list[object] = []
            idx = 0
            n = len(text)
            while idx < n:
                while idx < n and text[idx].isspace():
                    idx += 1
                if idx >= n:
                    break
                obj, idx = dec.raw_decode(text, idx)
                objs.append(obj)
            return objs

        # Upstream jaq-fmts/tests/{toml,xml} round-trip vs upstream test.json
        for fmt, src_rel, exp_rel in (
            ("toml", "jaq-fmts/tests/toml/test.toml", "jaq-fmts/tests/toml/test.json"),
            ("xml", "jaq-fmts/tests/xml/test.xhtml", "jaq-fmts/tests/xml/test.json"),
        ):
            r_fmt = wasiverse.run_wasm(
                wasm,
                args=["jq", "--from", fmt, "-c", "."],
                stdin=(root / src_rel).read_bytes(),
                env=env,
            )
            assert r_fmt.exit_code == 0 and not r_fmt.stopped, (fmt, r_fmt.exit_code, r_fmt.stderr)
            expected_stream = _parse_json_stream((root / exp_rel).read_text(encoding="utf-8"))
            actual_stream = _parse_json_stream(r_fmt.stdout.decode("utf-8"))
            assert actual_stream == expected_stream, (fmt, actual_stream, expected_stream)
            passed += 1

    assert passed == 23, f"expected 23 upstream jaq tests, got {passed}"
    return passed


# Upstream quickjs-ng 0.18.0 language, ESM, TypedArray, iterator, WASI stack-limit, and regression
# tests (excluding qjs:os/qjs:std tests and sloppy-mode `with` statement tests disallowed under
# js.wasm's strict-mode OXC pipeline).
_QUICKJS_UPSTREAM_TESTS: tuple[str, ...] = (
    "array-fromasync-enumerable.js",
    "array-sort-identical-values.js",
    "bug1352.js",
    "bug1552.js",
    "bug1735.js",
    "bug1835.js",
    "bug488-upstream.js",
    "bug904.js",
    "callsite-isconstructor.js",
    "callsite-native-position.js",
    "destructured-export.js",
    "for-await-normal-close.js",
    "function_source.js",
    "global-reference-column.js",
    "iterator-filter-leak.js",
    "iterator-tostringtag-setter.js",
    "null_or_undefined.js",
    "parse-error-column.js",
    "reexport-error-module.js",
    "resize_array_buffer_index_valueOf.js",
    "str-pad-leak.js",
    "test_bigint.js",
    "test_domexception.js",
    "test_dynamic_import_line_numbers.js",
    "test_for_of_line_numbers.js",
    "test_string_exports.js",
    "typedarray-lastindexof-shrink.js",
    "typedarray-set-invalid-index.js",
    "typedarray-slice-overlap.js",
    "typedarray-subarray-species.js",
    "wasi-stack-limit.js",
)


def verify_quickjs_upstream_suite(
    wasm: bytes,
    downloads_dir: pathlib.Path,
    *,
    require_upstream: bool = False,
) -> int:
    """Run upstream quickjs-ng 0.18.0 language/builtin/regression scripts directly on js.wasm."""
    tb = downloads_dir / "quickjs-ng-v0.18.0.tar.gz"
    if not tb.is_file():
        if require_upstream:
            raise AssertionError(f"missing pinned quickjs-ng tarball: {tb}")
        return 0

    passed = 0
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        with tarfile.open(tb, "r:gz") as tf:
            for member in tf.getmembers():
                if not member.isfile() or not member.name.startswith("quickjs-0.18.0/tests/"):
                    continue
                rel = member.name.removeprefix("quickjs-0.18.0/tests/")
                if "/" in rel or not rel.endswith(".js"):
                    continue
                raw = tf.extractfile(member)
                assert raw is not None
                (root / rel).write_bytes(raw.read())

        g = [wasiverse.Grant(str(root), "/work", writable=False)]
        for test_name in _QUICKJS_UPSTREAM_TESTS:
            assert (root / test_name).is_file(), f"missing quickjs upstream test {test_name}"
            r = wasiverse.run_wasm(
                wasm,
                args=["node", f"/work/{test_name}"],
                grants=g,
                allow_host_call=True,
                max_fuel=500_000_000,
            )
            assert r.exit_code == 0 and not r.stopped, (
                test_name,
                r.exit_code,
                r.stopped,
                r.stdout[:200],
                r.stderr[:200],
            )
            passed += 1

    assert passed == len(_QUICKJS_UPSTREAM_TESTS)
    return passed


def verify_perl_escapes_and_mounts(
    cmd_wasm: bytes,
    lib_grants: list[wasiverse.Grant],
) -> int:
    """Verify Perl mount isolation, symlink escape refusal, and trap-free command refusal."""
    passed = 0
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
        (rw_dir / "existing.txt").write_text("orig\n")

        grants = [
            *lib_grants,
            wasiverse.Grant(str(ro_dir), "/ro", writable=False),
            wasiverse.Grant(str(rw_dir), "/rw", writable=True),
        ]

        checks: tuple[tuple[str, str], ...] = (
            ("ro_write", 'open(my $f, ">", "/ro/new.txt") ? die("ALLOW") : print("OK");'),
            ("ro_unlink", 'unlink("/ro/data.txt") ? die("ALLOW") : print("OK");'),
            ("ro_mkdir", 'mkdir("/ro/sub") ? die("ALLOW") : print("OK");'),
            ("ro_rename", 'rename("/ro/data.txt", "/ro/x.txt") ? die("ALLOW") : print("OK");'),
            ("abs_host", 'open(my $f, "<", "/etc/passwd") ? die("ALLOW") : print("OK");'),
            (
                "dotdot_escape",
                'open(my $f, "<", "/ro/../../outside/secret.txt") ? die("ALLOW") : print("OK");',
            ),
            (
                "symlink_abs_escape",
                'open(my $f, "<", "/ro/escape_abs") ? die("ALLOW") : print("OK");',
            ),
            (
                "symlink_rel_escape",
                'open(my $f, "<", "/ro/escape_rel") ? die("ALLOW") : print("OK");',
            ),
            (
                "symlink_create_abs",
                'symlink("/etc/passwd", "/rw/bad_abs") ? die("ALLOW") : print("OK");',
            ),
            ("qx_refused", 'eval { qx(echo hi) }; print $@ ? "OK" : "BAD";'),
            ("exec_refused", 'eval { exec("echo", "hi") }; print $@ ? "OK" : "BAD";'),
            (
                "pipe_read_refused",
                'eval { open(my $fh, "-|", "echo", "hi") }; print $@ ? "OK" : "BAD";',
            ),
            (
                "rw_ok",
                'my $f; open($f, ">", "/rw/ok.txt") and print($f "hi")'
                ' and close($f) and print("OK");',
            ),
        )
        for name, code in checks:
            r = wasiverse.run_wasm(
                cmd_wasm,
                args=["perl", "-e", code],
                grants=grants,
                allow_host_call=True,
            )
            assert r.exit_code == 0 and not r.stopped and r.stdout == b"OK", (
                name,
                r.exit_code,
                r.stopped,
                r.stdout,
                r.stderr,
            )
            passed += 1
        assert (rw_dir / "ok.txt").read_text() == "hi"
        assert (ro_dir / "data.txt").read_text() == "ok\n"
    return passed
