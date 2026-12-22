"""The test suites of the programs' own sources, run against the built programs.

Onetrueawk's `testdir/p.*`, FreeBSD's sed regressions, jaq's golden tests, quickjs-ng's scripts,
Perl's `t/base`, and the one-liners in `perl/tests/` compared with a native Perl. Each needs a
pinned download or a native build. One that is absent is skipped with a line that says so, unless
the caller requires it.
"""

from __future__ import annotations

import base64
import json
import pathlib
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import zipfile
from typing import Any

import wasiverse

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOWNLOADS_DIR = REPO_ROOT / "downloads"
OUT_DIR = REPO_ROOT / "build" / "guests"
ONELINERS = REPO_ROOT / "guests" / "perl" / "tests" / "oneliner_cases.toml"


def _absent(require: bool, suite: str, *needed: pathlib.Path) -> bool:
    """Whether a suite cannot run here, which fails a caller that requires it."""
    missing = [str(p) for p in needed if not p.is_file()]
    if not missing:
        return False
    assert not require, f"{suite} needs {', '.join(missing)}"
    print(f"SKIPPED {suite}: no {', '.join(missing)}")
    return True


def _unpack(tarball: pathlib.Path, folder: str, dest: pathlib.Path) -> None:
    """Write the files of one folder of a tarball under `dest`."""
    with tarfile.open(tarball) as tf:
        for member in tf.getmembers():
            if member.isfile() and member.name.startswith(folder):
                raw = tf.extractfile(member)
                assert raw is not None
                out = dest / member.name.removeprefix(folder)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(raw.read())


# The onetrueawk programs that cannot be compared with the host's awk.
AWK_EXCLUDED = {
    "p.18": "pipes to an external sort, which the sandbox refuses",
    "p.21": "pipes to a command",
    "p.21a": "pipes to a command",
    "p.22": "pipes to a command",
    "p.48": "pipes to a command",
    "p.48b": "rand() differs between awks",
    "p.49": "calls system()",
    "p.50": "pipes to a command",
    "p.table": "pipes and redirects to a file",
}


def awk(require: bool) -> None:
    tb = DOWNLOADS_DIR / "onetrueawk-20261106.tar.gz"
    if _absent(require, "onetrueawk testdir", tb):
        return
    if not shutil.which("awk"):
        assert not require, "onetrueawk testdir needs the host's awk"
        print("SKIPPED onetrueawk testdir: no awk on this host")
        return
    wasm = (OUT_DIR / "awk.wasm").read_bytes()
    passed = 0
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        with tarfile.open(tb) as tf:
            for member in tf.getmembers():
                base = pathlib.Path(member.name).name
                if member.isfile() and "/testdir/" in member.name:
                    if base.startswith("p.") or base in ("test.countries", "test.data"):
                        raw = tf.extractfile(member)
                        assert raw is not None
                        (root / base).write_bytes(raw.read())
        for name in sorted(p.name for p in root.iterdir() if p.name.startswith("p.")):
            argv = ["awk", "-f", name, "test.countries", "test.countries"]
            if name in AWK_EXCLUDED:
                # A refused command must still not trap.
                if name in ("p.49", "p.50"):
                    r = wasiverse.run_wasm(wasm, args=argv[:4], root=str(root))
                    assert not r.stopped, f"awk {name} trapped: {r.stopped}"
                continue
            nat = subprocess.run(argv, cwd=root, capture_output=True)
            r = wasiverse.run_wasm(wasm, args=argv, root=str(root))
            assert not r.stopped, f"awk {name} trapped"
            assert nat.returncode == r.exit_code, (name, nat.returncode, r.exit_code, r.stderr)
            # p.43 walks an array, whose order each awk chooses.
            order = sorted if name == "p.43" else list
            assert order(nat.stdout.splitlines()) == order(r.stdout.splitlines()), (
                name,
                nat.stdout[:200],
                r.stdout[:200],
                r.stderr[:200],
            )
            passed += 1
    assert passed >= 40, f"expected >=40 upstream awk p.* passes, got {passed}"


# FreeBSD's usr.bin/sed/tests/regress.sh: the case, its arguments, and its input when it is not
# regress.in. Each has a golden output, regress.<case>.out.
SED_CASES: tuple[tuple[str, list[str], bytes | None], ...] = (
    ("G", ["G"], None),
    ("P", ["P"], None),
    ("psl", ["$!g;P;D"], None),
    ("bcb", ["s/X/" + ("x" * 2043) + "\\\\zz/"], None),
    ("y", ["y/o/O/"], b"foo"),
    ("sg", ["s/,*/,/g"], b"foo\n"),
    ("s3", ["s/,*/,/3"], b"foo\n"),
    ("s4", ["s/,*/,/4"], b"foo\n"),
    ("s5", ["s/,*/,/5"], b"foo\n"),
    ("c0", ["c\\\nfoo\n"], None),
    ("c1", ["4,$c\\\nfoo\n"], None),
    ("c2", ["3,9c\\\nfoo\n"], None),
    ("c3", ["3,/no such string/c\\\nfoo\n"], None),
    ("b2a", ["2,3b\n1,2d"], None),
    ("icase1", ["/SED/Id"], None),
    ("icase2", ["s/SED/Foo/I"], None),
    ("icase3", ["s/SED/Foo/"], None),
    ("icase4", ["s/SED/Foo/i"], None),
)


def sed(require: bool) -> None:
    pinned = "freebsd-sed-14.2.0-test-"
    regress_in = DOWNLOADS_DIR / f"{pinned}regress.in"
    if _absent(require, "FreeBSD sed regressions", regress_in):
        return
    wasm = (OUT_DIR / "sed.wasm").read_bytes()

    def check(args: list[str], want: bytes, **kw: Any) -> None:
        r = wasiverse.run_wasm(wasm, args=["sed", *args], **kw)
        assert r.exit_code == 0 and not r.stopped, (args, r.exit_code, r.stopped, r.stderr)
        assert r.stdout == want, (args, r.stdout[:200], want[:200])

    def golden(name: str) -> bytes:
        return (DOWNLOADS_DIR / f"{pinned}regress.{name}.out").read_bytes()

    for name, args, stdin in SED_CASES:
        check(args, golden(name), stdin=regress_in.read_bytes() if stdin is None else stdin)

    for name, stdin in (("hanoi", b":abcd: : :\n"), ("math", b"4+7*3+2^7/3\n")):
        with tempfile.TemporaryDirectory() as td:
            shutil.copy(DOWNLOADS_DIR / f"{pinned}{name}.sed", pathlib.Path(td) / "s.sed")
            grants = [wasiverse.Grant(td, "/work", writable=False)]
            check(["-f", "/work/s.sed"], golden(name), stdin=stdin, grants=grants)

    # `not`: a repeated ! leaves line 1 unselected.
    check(["1!!s/foo/bar/"], b"foo\nbar\n", stdin=b"foo\nfoo\n")

    # `inplace`: -i edits each file by itself, and -I takes them as one stream.
    for expr in ("3,6d", "8,30d", "20,99d", "{;{;8,30d;};}", "3x;6G"):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bodies = ["".join(f"l{n}_{k}\n" for k in range(1, 10)).encode() for n in range(1, 6)]
            each = [f"lines.in.{n}" for n in range(1, 6)]
            joined = [f"lines._in.{n}" for n in range(1, 6)]
            for name, body in zip(each + joined, bodies + bodies, strict=True):
                (root / name).write_bytes(body)

            def reference(stdin: bytes, expr: str = expr) -> bytes:
                r = wasiverse.run_wasm(wasm, args=["sed", expr], stdin=stdin)
                assert r.exit_code == 0 and not r.stopped, (expr, r.stderr)
                return r.stdout

            g = [wasiverse.Grant(str(root), "/work", writable=True)]
            check(["-i", "", expr, *(f"/work/{n}" for n in each)], b"", grants=g)
            for name, body in zip(each, bodies, strict=True):
                assert (root / name).read_bytes() == reference(body), (expr, name)
            check(["-I", "", expr, *(f"/work/{n}" for n in joined)], b"", grants=g)
            got = b"".join((root / n).read_bytes() for n in joined)
            assert got == reference(b"".join(bodies)), (expr, got[:120])


# jaq's jaq/tests/golden.rs: name, arguments, input, and output.
JAQ_CASES: tuple[tuple[str, list[str], str, str], ...] = (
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


def _json_stream(text: str) -> list[object]:
    decoder = json.JSONDecoder()
    found: list[object] = []
    text = text.strip()
    while text:
        value, end = decoder.raw_decode(text)
        found.append(value)
        text = text[end:].lstrip()
    return found


def jq(require: bool) -> None:
    tb = DOWNLOADS_DIR / "jaq-v3.2.0.tar.gz"
    if _absent(require, "jaq tests", tb):
        return
    wasm = (OUT_DIR / "jq.wasm").read_bytes()

    def run(args: list[str], stdin: bytes, **kw: Any) -> str:
        r = wasiverse.run_wasm(wasm, args=["jq", *args], stdin=stdin, env={"NO_COLOR": "1"}, **kw)
        assert r.exit_code == 0 and not r.stopped, (args, r.exit_code, r.stderr)
        return r.stdout.decode()

    for name, args, inp, expected in JAQ_CASES:
        got = run(args, inp.encode()).replace("\r", "").strip()
        assert got == expected.strip(), (name, got, expected)

    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        _unpack(tb, "jaq-3.2.0/jaq/tests/", root / "jaq" / "tests")
        _unpack(tb, "jaq-3.2.0/jaq-fmts/tests/", root / "fmts")
        g = [wasiverse.Grant(str(root), "/work", writable=False)]

        # golden.rs: --rawfile, then a module that includes modules and data
        bytes_match = "($a | tobytes) == ([range(256)] | tobytes)"
        got = run(["--rawfile", "a", "/work/jaq/tests/256.bin", bytes_match], b"0", grants=g)
        assert got.strip() == "true", got
        got = run(["-c", "-L", "/work/jaq/tests", 'include "a"; [a, data, d]'], b"0", grants=g)
        assert got.strip() == '["bcddd",[1,2],3]', got

        for fmt, source in (("toml", "test.toml"), ("xml", "test.xhtml")):
            got = run(["--from", fmt, "-c", "."], (root / "fmts" / fmt / source).read_bytes())
            want = (root / "fmts" / fmt / "test.json").read_text(encoding="utf-8")
            assert _json_stream(got) == _json_stream(want), (fmt, got)


# quickjs-ng's tests of the language and its builtins. Left out are those that need the qjs:os or
# qjs:std modules, or the `with` statement, which strict mode forbids.
QUICKJS_TESTS = (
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


def js(require: bool) -> None:
    tb = DOWNLOADS_DIR / "quickjs-ng-v0.18.0.tar.gz"
    if _absent(require, "quickjs-ng tests", tb):
        return
    wasm = (OUT_DIR / "js.wasm").read_bytes()
    with tempfile.TemporaryDirectory() as td:
        _unpack(tb, "quickjs-0.18.0/tests/", pathlib.Path(td))
        grants = [wasiverse.Grant(td, "/work", writable=False)]
        for name in QUICKJS_TESTS:
            assert pathlib.Path(td, name).is_file(), f"missing quickjs upstream test {name}"
            r = wasiverse.run_wasm(
                wasm,
                args=["node", f"/work/{name}"],
                grants=grants,
                allow_host_call=True,
                max_fuel=500_000_000,
            )
            assert r.exit_code == 0 and not r.stopped, (
                name,
                r.exit_code,
                r.stopped,
                r.stdout[:200],
                r.stderr[:200],
            )


def perl_lib_grants(dest: pathlib.Path) -> list[wasiverse.Grant]:
    """Unpack the built library under `dest`, and grant it where Perl looks for it."""
    with zipfile.ZipFile(OUT_DIR / "perl-lib.zip") as zf:
        zf.extractall(dest)
    return [
        wasiverse.Grant(str(dest / "lib" / "perl5"), "/usr/local/lib/perl5", writable=False),
        wasiverse.Grant(str(dest / "dev"), "/dev", writable=False),
    ]


# The files of t/base that cannot pass, each with what its output must say and the fewest tests
# it must pass before it stops. One that passes is reported, so it leaves this list.
PERL_T_EXCLUDED = {
    "base/term.t": ("backticks is not available in the wasi-perl sandbox", 1),
}


def _perl_base_tests(wasm: bytes, lib: list[wasiverse.Grant], require: bool) -> None:
    tb = DOWNLOADS_DIR / "perl-5.42.3.tar.xz"
    if _absent(require, "Perl t/base", tb):
        return
    passed = 0
    excluded = 0
    with tempfile.TemporaryDirectory() as td:
        _unpack(tb, "perl-5.42.3/t/base/", pathlib.Path(td) / "base")
        for tfile in sorted(pathlib.Path(td, "base").glob("*.t")):
            rel = f"base/{tfile.name}"
            r = wasiverse.run_wasm(
                wasm, args=["perl", rel], root=td, grants=lib, allow_host_call=True
            )
            assert not r.stopped, f"perl t/{rel} trapped: {r.stopped}"
            out = r.stdout.decode("utf-8", errors="replace")
            ok = len(re.findall(r"^ok \d+", out, flags=re.M))
            if rel in PERL_T_EXCLUDED:
                says, at_least = PERL_T_EXCLUDED[rel]
                assert r.exit_code != 0, f"stale exclusion: {rel} passed!"
                assert ok >= at_least, (rel, ok, at_least)
                assert says in out + r.stderr.decode("utf-8", errors="replace"), (rel, says)
                excluded += 1
            else:
                plan = re.search(r"^1\.\.(\d+)\b", out, flags=re.M)
                assert (
                    r.exit_code == 0
                    and ok > 0
                    and not re.search(r"^not ok\b", out, flags=re.M)
                    and (plan is None or ok == int(plan.group(1)))
                ), (rel, r.exit_code, ok, out, r.stderr)
                passed += 1
    assert passed >= 8 and excluded >= 1, (passed, excluded)


def _write_files(root: pathlib.Path, entries: dict[str, Any]) -> None:
    for name, content in entries.items():
        path = root / name
        if name.endswith("/"):
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            path.write_text(content, encoding="utf-8")
        else:
            path.write_bytes(base64.b64decode(content["base64"]))


def _tree(root: pathlib.Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): None if p.is_dir() else p.read_bytes()
        for p in sorted(root.rglob("*"))
    }


def _perl_oneliners(wasm: bytes, lib: list[wasiverse.Grant], require: bool) -> None:
    """Each case prints and leaves on disk what the native Perl does. A case that stores its
    output uses a module the native Perl lacks, and is held to that instead."""
    native = OUT_DIR / "perl-native" / "install" / "bin" / "perl"
    compare = not _absent(require, "Perl one-liners against a native Perl", native)
    doc = tomllib.loads(ONELINERS.read_text(encoding="utf-8"))

    def files(root: pathlib.Path, case: dict[str, Any]) -> pathlib.Path:
        root.mkdir()
        for fixture in case.get("fixtures", []):
            _write_files(root, doc["fixtures"][fixture])
        _write_files(root, case.get("files", {}))
        return root

    for case in doc["case"]:
        stored = case.get("stdout")
        if stored is None and not compare:
            continue
        cid = case["id"]
        stdin = case.get("stdin", "").encode("utf-8")
        env = case.get("env")
        with tempfile.TemporaryDirectory() as td:
            guest = files(pathlib.Path(td) / "wasi", case)
            r = wasiverse.run_wasm(
                wasm,
                args=["perl", *(a.replace("{work}", "/work") for a in case["argv"])],
                grants=[*lib, wasiverse.Grant(str(guest), "/work", writable=True)],
                env=env,
                cwd="/work",
                stdin=stdin,
                allow_host_call=True,
            )
            assert not r.stopped, f"perl case {cid} trapped: {r.stopped}"
            if stored is not None:
                assert (r.exit_code, r.stdout) == (0, stored.encode()), (cid, r.stdout, r.stderr)
                continue
            host = files(pathlib.Path(td) / "nat", case)
            nat = subprocess.run(
                [str(native), *(a.replace("{work}", str(host)) for a in case["argv"])],
                cwd=host,
                env=env,
                input=stdin,
                capture_output=True,
            )
            said = nat.stdout.replace(str(host).encode(), b"/work")
            assert nat.returncode == r.exit_code, (cid, nat.returncode, r.exit_code, r.stderr)
            assert said == r.stdout, (cid, said, r.stdout, r.stderr)
            assert _tree(host) == _tree(guest), cid


def perl(require: bool) -> None:
    wasm = (OUT_DIR / "perl.wasm").read_bytes()
    with tempfile.TemporaryDirectory() as td:
        lib = perl_lib_grants(pathlib.Path(td))
        _perl_oneliners(wasm, lib, require)
        _perl_base_tests(wasm, lib, require)


SUITES = {"awk": awk, "sed": sed, "jq": jq, "perl": perl, "js": js}
