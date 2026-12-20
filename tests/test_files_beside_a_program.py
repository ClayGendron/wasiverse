"""Every interpreter loads the files beside its program, by its own language's rule.

JavaScript resolves a name that begins with `./`, `../` or `/` from the importing file, and refuses
a bare name, a name that matches two files, and a `.json` file that is not data. Perl finds a
module through `-I`, `PERL5LIB`, `use lib` or `FindBin`, and never loads a `.pmc` file. jq finds a
module through an import's `search` key or `-L`. Each rule is run through a read-only mount, a
writable mount and a grant, with a provider at `/` that records every call it answers.
"""

from __future__ import annotations

import hashlib
import re
import zipfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Grant, Mount

from tests_wasiverse import manual_examples
from tests_wasiverse._fixtures import (
    GUESTS_DIR,
    REPO_ROOT,
    REQUIRE_BUILT_GUESTS,
    REQUIRE_TREE_SET,
    _wasiverse_test_env,
    find_built_guests,
    require_built_guest,
    require_python_from_this_tree,
    require_staged_python_set,
)
from tests_wasiverse._stored_modules import SyncProvider

__all__ = ["_wasiverse_test_env"]

# The files under build/guests each guest's runs need.
GUEST_FILES = {
    "js": ("js.wasm",),
    "perl": ("perl.wasm", "perl-reactor.wasm", "perl-lib.zip"),
    "jq": ("jq.wasm",),
}
LAYOUTS = ("read-only mount", "writable mount", "grant")
WRITE_HALF = ("write", "mkdir", "remove", "rmdir", "rename")
PLANTED = b"PLANTED"


class WritableRecorder(SyncProvider):
    """A writable provider that records, and refuses, every call of the write half."""

    def _refuse(self, method: str, path: str) -> Any:
        self.calls.append((method, path))
        return wasiverse.Errno.EACCES

    def write(self, path: str, data: bytes) -> Any:
        return self._refuse("write", path)

    def mkdir(self, path: str) -> Any:
        return self._refuse("mkdir", path)

    def remove(self, path: str) -> Any:
        return self._refuse("remove", path)

    def rmdir(self, path: str) -> Any:
        return self._refuse("rmdir", path)

    def rename(self, src: str, dst: str) -> Any:
        return self._refuse("rename", src)


@dataclass
class Served:
    """The files of one check, served at /work in one layout."""

    kwargs: dict[str, Any]
    provider: SyncProvider | None

    @property
    def calls(self) -> list[tuple[str, str]]:
        return [] if self.provider is None else self.provider.calls


def _serve(layout: str, files: dict[str, bytes], tmp: Path) -> Served:
    if layout == "grant":
        root = tmp / "served"
        root.mkdir(exist_ok=True)
        for path, body in files.items():
            target = root / path.removeprefix("/work/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        return Served({"grants": [Grant(str(root), "/work", writable=False)]}, None)
    writable = layout == "writable mount"
    provider = WritableRecorder(files) if writable else SyncProvider(files)
    return Served({"mounts": [Mount(provider, "/", writable=writable)]}, provider)


def _check_record(served: Served) -> None:
    """No layout is written to, and no Perl lookup reaches for a `.pmc` file."""
    assert not [c for c in served.calls if c[0] in WRITE_HALF], served.calls
    assert not [c for c in served.calls if c[1].endswith(".pmc")], served.calls


def _ready(guest: str, monkeypatch: pytest.MonkeyPatch) -> None:
    require_built_guest(guest, GUEST_FILES[guest])
    find_built_guests(monkeypatch)


def _out(done: wasiverse.Completed) -> tuple[int, bytes]:
    return done.exit_code, done.stdout


# JavaScript. Criterion 1: relative names resolve from the importing file.

JS_FILES = {
    "/work/helper.mjs": b"export const f = () => 42;\n",
    "/work/tool.ts": (
        b'import { shared } from "./shared";\nexport const tool = (): string => "tool+" + shared;\n'
    ),
    "/work/shared.ts": b'export const shared: string = "shared";\n',
    "/work/cfg.json": b'{"name": "cfg"}\n',
    "/work/plain.mjs": (
        b'import { f } from "./helper.mjs";\nimport { tool } from "./tool.ts";\n'
        b'import cfg from "./cfg.json";\nconsole.log(f(), tool(), cfg.name);\n'
    ),
    "/work/attr.mjs": (
        b'import { f } from "./helper.mjs";\nimport { tool } from "./tool.ts";\n'
        b'import cfg from "./cfg.json" with { type: "json" };\n'
        b"console.log(f(), tool(), cfg.name);\n"
    ),
    "/work/helper.cjs": b"module.exports = { n: 42 };\n",
    "/work/lib/index.js": b'module.exports = { name: "index" };\n',
    "/work/main.cjs": (
        b'const h = require("./helper.cjs");\nconst lib = require("./lib");\n'
        b"console.log(h.n, lib.name);\n"
    ),
    "/work/app.ts": b'import { f } from "./helper.mjs";\nconst n: number = f();\nconsole.log(n);\n',
    "/work/x.test.ts": (
        b'import { test, expect } from "bun:test";\nimport { f } from "./helper.mjs";\n'
        b'test("f", () => { expect(f()).toBe(42); });\n'
    ),
}
ESM_READS = {"/work/helper.mjs", "/work/tool.ts", "/work/shared.ts", "/work/cfg.json"}
JS_RUNNERS = {"node": (), "bun": ("run",)}


def _js(name: str, argv: list[str], served: Served, **kw: Any) -> wasiverse.Completed:
    return wasiverse.run(name, argv, **served.kwargs, **kw)


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("name", sorted(JS_RUNNERS))
def test_javascript_resolves_a_relative_name_from_the_importing_file(
    name: str, layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    served = _serve(layout, JS_FILES, tmp_path)
    for main, reads in (
        ("plain.mjs", ESM_READS),
        ("attr.mjs", ESM_READS),
        ("main.cjs", {"/work/helper.cjs", "/work/lib/index.js"}),
    ):
        done = _js(name, [*JS_RUNNERS[name], f"/work/{main}"], served)
        want = b"42 index\n" if main.endswith(".cjs") else b"42 tool+shared cfg\n"
        assert _out(done) == (0, want), (main, done.stderr)
        if served.provider is not None:
            read = {c[1] for c in served.calls if c[0] == "read"}
            assert reads | {f"/work/{main}"} <= read, served.calls
            assert all(c[1].startswith("/work") for c in served.calls), served.calls
            served.provider.calls.clear()
    _check_record(served)


@pytest.mark.parametrize("layout", LAYOUTS)
def test_code_given_with_e_resolves_from_the_working_directory(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    served = _serve(layout, JS_FILES, tmp_path)
    code = 'console.log(require("./helper.cjs").n)'
    assert _out(_js("node", ["-e", code], served, cwd="/work")) == (0, b"42\n")
    without = _js("node", ["-e", code], served)
    assert without.exit_code != 0 and b"42" not in without.stdout
    _check_record(served)


@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_script_named_on_the_command_line_is_a_path_from_the_working_directory(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    served = _serve(layout, JS_FILES, tmp_path)
    node = _js("node", ["plain.mjs"], served, cwd="/work")
    assert _out(node) == (0, b"42 tool+shared cfg\n"), node.stderr
    assert _out(_js("bun", ["run", "app.ts"], served, cwd="/work")) == (0, b"42\n")
    tested = _js("bun", ["test", "x.test.ts"], served, cwd="/work")
    assert _out(tested) == (0, b"(pass) f\n1 pass, 0 fail\n"), tested.stderr
    _check_record(served)


# Criterion 2: what JavaScript refuses, with nothing of the refused file run.

BARE = {
    "/work/helper.mjs": b'console.log("PLANTED"); export const f = () => 1;\n',
    "/work/helper.cjs": b'console.log("PLANTED"); module.exports = { n: 1 };\n',
    "/work/.hidden.mjs": b'console.log("PLANTED"); export const f = () => 1;\n',
    "/work/.hidden.cjs": b'console.log("PLANTED"); module.exports = { n: 1 };\n',
    "/work/...": b'console.log("PLANTED"); export const f = () => 1;\n',
    "/work/bare.mjs": b'import { f } from "helper.mjs";\nconsole.log("RAN", f());\n',
    "/work/bare.cjs": b'const h = require("helper.cjs");\nconsole.log("RAN", h.n);\n',
    "/work/hidden.mjs": b'import { f } from ".hidden.mjs";\nconsole.log("RAN", f());\n',
    "/work/hidden.cjs": b'const h = require(".hidden.cjs");\nconsole.log("RAN", h.n);\n',
    "/work/dots.mjs": b'import { f } from "...";\nconsole.log("RAN", f());\n',
    "/work/dots.cjs": b'const h = require("...");\nconsole.log("RAN", h.n);\n',
    "/work/dynamic.mjs": b'const m = await import(".hidden.mjs");\nconsole.log("RAN", m.f());\n',
    "/work/reexport.mjs": b'export { f } from ".hidden.mjs";\nconsole.log("RAN");\n',
}
# A name is a path only when it begins with "./", "../" or "/", or is "." or ".." alone.
BARE_NAMES = [
    ("bare.mjs", "helper.mjs"),
    ("bare.cjs", "helper.cjs"),
    ("hidden.mjs", ".hidden.mjs"),
    ("hidden.cjs", ".hidden.cjs"),
    ("dots.mjs", "..."),
    ("dots.cjs", "..."),
    ("dynamic.mjs", ".hidden.mjs"),
    ("reexport.mjs", ".hidden.mjs"),
]


@pytest.mark.parametrize("cwd", [None, "/work"], ids=["no-cwd", "cwd"])
@pytest.mark.parametrize(("main", "name"), BARE_NAMES)
def test_a_bare_name_is_refused_with_no_file_call(
    main: str, name: str, cwd: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    served = _serve("read-only mount", BARE, tmp_path)
    done = _js("node", [f"/work/{main}"], served, cwd=cwd)
    assert done.exit_code == 1, done.stdout
    assert f"Cannot find module '{name}'".encode() in done.stderr, done.stderr
    assert PLANTED not in done.stdout and b"RAN" not in done.stdout
    # The program's own folder and file, and nothing the bare name could have named.
    allowed = {("read", f"/work/{main}"), ("stat", f"/work/{main}"), ("stat", "/work")}
    assert set(served.calls) <= allowed, served.calls


FOLDERS = {
    "/work/c/index.js": b'module.exports = "c/index.js";\n',
    "/work/c/main.cjs": b'console.log(require("."), require("./sub/up.cjs"));\n',
    "/work/c/sub/up.cjs": b'module.exports = require("..");\n',
    "/work/e/index.js": b'export default "e/index.js";\n',
    "/work/e/main.mjs": b'import a from ".";\nimport b from "./sub/up.mjs";\nconsole.log(a, b);\n',
    "/work/e/sub/up.mjs": b'import a from "..";\nexport default a;\n',
}


def test_a_dot_or_two_dots_alone_names_the_folder_and_loads_its_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    served = _serve("read-only mount", FOLDERS, tmp_path)
    assert _out(_js("node", ["/work/c/main.cjs"], served)) == (0, b"c/index.js c/index.js\n")
    assert _out(_js("node", ["/work/e/main.mjs"], served)) == (0, b"e/index.js e/index.js\n")


AMBIGUOUS = {
    "/work/helper.js": b"export const w = 'js';\n",
    "/work/helper.ts": b"console.log('PLANTED');\nexport const w = 'ts';\n",
    "/work/two/index.js": b"export const w = 'index.js';\n",
    "/work/two/index.ts": b"console.log('PLANTED');\nexport const w = 'index.ts';\n",
    "/work/lib.js": b"module.exports = 'lib.js';\n",
    "/work/lib/index.js": b"module.exports = 'lib/index.js';\n",
    "/work/shared.ts": b"export const s = 'ts';\n",
    "/work/cfg.json": b'{"name": "cfg"}; globalThis.ran = 1; console.log("PLANTED");\n',
    "/work/esm-helper.mjs": b'import { w } from "./helper";\nconsole.log("RAN", w);\n',
    "/work/cjs-helper.cjs": b'console.log("RAN", require("./helper").w);\n',
    "/work/esm-two.mjs": b'import { w } from "./two";\nconsole.log("RAN", w);\n',
    "/work/cjs-two.cjs": b'console.log("RAN", require("./two"));\n',
    "/work/named.mjs": b'import { w } from "./helper.js";\nconsole.log(w);\n',
    "/work/uses-lib.cjs": b'console.log(require("./lib"), require("./lib/"));\n',
    "/work/m.js": b"export default 'm.js';\n",
    "/work/m/index.js": b"export default 'm/index.js';\n",
    "/work/uses-m.mjs": b'import a from "./m";\nimport b from "./m/";\nconsole.log(a, b);\n',
    "/work/bom.json": b'\xef\xbb\xbf{"name": "bom"}\n',
    "/work/bom-import.mjs": (
        b'import cfg from "./bom.json" with { type: "json" };\nconsole.log(cfg.name);\n'
    ),
    "/work/bom-require.cjs": b'console.log(require("./bom.json").name);\n',
    "/work/json-twice.cjs": (
        b"for (const i of [1, 2]) {\n"
        b'  try { console.log("RAN", require("./cfg.json")); }\n'
        b"  catch (e) { console.log(i, e.name); }\n}\n"
    ),
    "/work/cycle.cjs": b'console.log(require("./cycle-a.cjs").seen);\n',
    "/work/cycle-a.cjs": b'exports.x = 1;\nexports.seen = require("./cycle-b.cjs").seen;\n',
    "/work/cycle-b.cjs": b'exports.seen = require("./cycle-a.cjs").x;\n',
    "/work/json-plain.mjs": b'import cfg from "./cfg.json";\nconsole.log("RAN", cfg);\n',
    "/work/json-attr.mjs": (
        b'import cfg from "./cfg.json" with { type: "json" };\nconsole.log("RAN", cfg);\n'
    ),
    "/work/json-require.cjs": b'console.log("RAN", require("./cfg.json"));\n',
    "/work/shared-js.mjs": b'import { s } from "./shared.js";\nconsole.log("RAN", s);\n',
}


def _refused(main: str, tmp: Path) -> tuple[wasiverse.Completed, Served]:
    served = _serve("read-only mount", AMBIGUOUS, tmp)
    done = _js("node", [f"/work/{main}"], served)
    assert done.exit_code == 1, (main, done.stdout, done.stderr)
    assert PLANTED not in done.stdout and b"RAN" not in done.stdout, (main, done.stdout)
    return done, served


@pytest.mark.parametrize(
    ("main", "both"),
    [
        ("esm-helper.mjs", ("/work/helper.js", "/work/helper.ts")),
        ("cjs-helper.cjs", ("/work/helper.js", "/work/helper.ts")),
        ("esm-two.mjs", ("/work/two/index.ts", "/work/two/index.js")),
        ("cjs-two.cjs", ("/work/two/index.ts", "/work/two/index.js")),
    ],
)
def test_a_name_that_matches_two_files_is_refused_naming_both(
    main: str, both: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    done, served = _refused(main, tmp_path)
    for path in both:
        assert path.encode() in done.stderr, done.stderr
    assert not [c for c in served.calls if c[0] == "read" and c[1] in both], served.calls


def test_a_name_given_whole_or_a_file_beside_a_folder_loads_that_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    served = _serve("read-only mount", AMBIGUOUS, tmp_path)
    assert _out(_js("node", ["/work/named.mjs"], served)) == (0, b"js\n")
    assert _out(_js("node", ["/work/uses-lib.cjs"], served)) == (0, b"lib.js lib/index.js\n")
    assert _out(_js("node", ["/work/uses-m.mjs"], served)) == (0, b"m.js m/index.js\n")


def test_a_json_file_may_begin_with_a_byte_order_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    served = _serve("read-only mount", AMBIGUOUS, tmp_path)
    assert _out(_js("node", ["/work/bom-import.mjs"], served)) == (0, b"bom\n")
    assert _out(_js("node", ["/work/bom-require.cjs"], served)) == (0, b"bom\n")


def test_a_module_that_failed_to_load_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    served = _serve("read-only mount", AMBIGUOUS, tmp_path)
    twice = _js("node", ["/work/json-twice.cjs"], served)
    assert _out(twice) == (0, b"1 SyntaxError\n2 SyntaxError\n"), twice.stderr
    # A module that requires itself in a cycle still sees the exports made so far.
    assert _out(_js("node", ["/work/cycle.cjs"], served)) == (0, b"1\n")


@pytest.mark.parametrize("main", ["json-plain.mjs", "json-attr.mjs", "json-require.cjs"])
def test_a_json_file_that_holds_a_statement_fails_to_import_and_runs_nothing(
    main: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("js", monkeypatch)
    done, _ = _refused(main, tmp_path)
    assert b"SyntaxError" in done.stderr, done.stderr


def test_a_js_name_does_not_load_a_ts_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ready("js", monkeypatch)
    _, served = _refused("shared-js.mjs", tmp_path)
    assert ("read", "/work/shared.ts") not in served.calls


# Perl. Criterion 3: the forms Perl has, from both modules.

PERL_FILES = {
    "/work/main.pl": (
        b"use strict; use warnings;\nuse Helper;\nuse Pkg::Tool;\n"
        b"print Helper::double(21), ' ', Pkg::Tool::name(), qq{\\n};\n"
    ),
    "/work/Helper.pm": b"package Helper;\nsub double { 2 * $_[0] }\n1;\n",
    "/work/Pkg/Tool.pm": (
        b"package Pkg::Tool;\nuse Pkg::Shared;\nsub name { 'tool+' . $Pkg::Shared::TAG }\n1;\n"
    ),
    "/work/Pkg/Shared.pm": b"package Pkg::Shared;\nour $TAG = 'shared';\n1;\n",
    "/work/findbin.pl": (
        b"use FindBin;\nuse lib $FindBin::Bin;\nuse Helper;\nprint Helper::double(21), qq{\\n};\n"
    ),
    "/work/uselib.pl": b"use lib '/work';\nuse Helper;\nprint Helper::double(21), qq{\\n};\n",
    "/work/uselibdot.pl": b"use lib '.';\nuse Helper;\nprint Helper::double(21), qq{\\n};\n",
    "/work/reqrel.pl": b"require './old.pl';\nprint old_double(21), qq{\\n};\n",
    "/work/dorel.pl": b"do './old.pl';\nprint old_double(21), qq{\\n};\n",
    "/work/old.pl": b"sub old_double { 2 * $_[0] }\n1;\n",
    "/work/bare.pl": b"use Helper;\nprint Helper::double(21), qq{\\n};\n",
}
PERL_MODULES = ("catalog", "perl.wasm")
# The folders the runtime puts in @INC, and nothing else.
RUNTIME_INC = (
    "/usr/local/lib/perl5/5.42/site_perl/wasm32-wasi",
    "/usr/local/lib/perl5/5.42/site_perl",
    "/usr/local/lib/perl5/5.42/wasm32-wasi",
    "/usr/local/lib/perl5/5.42",
)


def _library_grants(tmp: Path) -> list[Grant]:
    """perl.wasm's library, unpacked and granted where the catalog's run mounts it."""
    root = tmp / "perl-lib"
    if not root.is_dir():
        with zipfile.ZipFile(GUESTS_DIR / "perl-lib.zip") as zf:
            zf.extractall(root)
    grants = [Grant(str(root), "/usr/local", writable=False)]
    if (root / "dev").is_dir():
        grants.append(Grant(str(root / "dev"), "/dev", writable=False))
    return grants


def _perl(
    module: str, argv: list[str], served: Served, tmp: Path, **kw: Any
) -> wasiverse.Completed:
    if module == "catalog":
        done = wasiverse.run("perl", argv, **served.kwargs, **kw)
    else:
        kwargs = dict(served.kwargs)
        kwargs["grants"] = [*kwargs.get("grants", []), *_library_grants(tmp)]
        done = wasiverse.run_wasm(
            GUESTS_DIR / "perl.wasm", ["perl", *argv], allow_host_call=True, **kwargs, **kw
        )
    _check_record(served)
    return done


PERL_FORMS = {
    "-I/work": (["-I/work", "/work/main.pl"], {}, None, b"42 tool+shared\n"),
    "PERL5LIB": (["/work/main.pl"], {"PERL5LIB": "/work"}, None, b"42 tool+shared\n"),
    "use lib with a path": (["/work/uselib.pl"], {}, None, b"42\n"),
    "FindBin, the script named absolutely": (["/work/findbin.pl"], {}, None, b"42\n"),
    "FindBin, the script named relatively": (["findbin.pl"], {}, "/work", b"42\n"),
}


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("module", PERL_MODULES)
def test_perl_finds_a_module_beside_the_program_by_its_own_forms(
    module: str, layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("perl", monkeypatch)
    served = _serve(layout, PERL_FILES, tmp_path)
    for form, (argv, env, cwd, want) in PERL_FORMS.items():
        done = _perl(module, argv, served, tmp_path, env=env, cwd=cwd)
        assert _out(done) == (0, want), (form, done.stderr)


PERL_CWD_FORMS = {
    "-I.": ["-I.", "/work/main.pl"],
    "use lib '.'": ["/work/uselibdot.pl"],
    "require './old.pl'": ["/work/reqrel.pl"],
    "do './old.pl'": ["/work/dorel.pl"],
}


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("module", PERL_MODULES)
def test_perls_working_directory_forms_work_under_cwd_and_fail_without_it(
    module: str, layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("perl", monkeypatch)
    served = _serve(layout, PERL_FILES, tmp_path)
    for form, argv in PERL_CWD_FORMS.items():
        under = _perl(module, argv, served, tmp_path, cwd="/work")
        assert under.exit_code == 0 and under.stdout.startswith(b"42"), (form, under.stderr)
        without = _perl(module, argv, served, tmp_path)
        assert without.exit_code != 0 and b"42" not in without.stdout, (form, without.stdout)


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("module", PERL_MODULES)
def test_a_bare_use_fails_and_names_only_the_runtimes_four_folders(
    module: str, layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("perl", monkeypatch)
    served = _serve(layout, PERL_FILES, tmp_path)
    done = _perl(module, ["/work/bare.pl"], served, tmp_path, cwd="/work")
    assert done.exit_code != 0 and done.stdout == b""
    checked = re.search(rb"\(@INC entries checked: ([^)]*)\)", done.stderr)
    assert checked is not None, done.stderr
    assert tuple(checked[1].decode().split(" ")) == RUNTIME_INC


# Criterion 4: Perl never loads a `.pmc` file, and its lookups cost one call fewer.


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("module", PERL_MODULES)
def test_a_planted_pmc_beside_a_module_never_runs(
    module: str, layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("perl", monkeypatch)
    planted = {**PERL_FILES, "/work/Helper.pmc": b"package Helper;\nsub double { 'PLANTED' }\n1;\n"}
    served = _serve(layout, planted, tmp_path)
    done = _perl(module, ["-I/work", "/work/main.pl"], served, tmp_path)
    assert _out(done) == (0, b"42 tool+shared\n"), done.stderr


@pytest.mark.parametrize("module", PERL_MODULES)
def test_perl_v_lists_the_switch_that_turns_pmc_files_off(
    module: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("perl", monkeypatch)
    done = _perl(module, ["-V"], _serve("read-only mount", {}, tmp_path), tmp_path)
    assert done.exit_code == 0
    options = done.stdout.split(b"Compile-time options:")[1].split(b"Built under")[0]
    assert b"PERL_DISABLE_PMC" in options.split(), options


@pytest.mark.parametrize("module", PERL_MODULES)
def test_the_four_module_layout_costs_12_stat_and_4_read(
    module: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("perl", monkeypatch)
    served = _serve("read-only mount", PERL_FILES, tmp_path)
    done = _perl(module, ["-I/work", "/work/main.pl"], served, tmp_path)
    assert _out(done) == (0, b"42 tool+shared\n"), done.stderr
    assert Counter(c[0] for c in served.calls) == {"stat": 12, "read": 4}, served.calls


# jq. Criterion 5: the `search` key and `-L`, under both names.

JQ_FILES = {
    "/work/helper.jq": b"def double: . * 2;\n",
    "/work/inc.jq": b"def inc_one: . + 1;\n",
    "/work/meta.jq": (
        b'import "helper" as h {search: "./"};\ninclude "inc" {search: "./"};\n'
        b"h::double | inc_one\n"
    ),
    "/work/chain.jq": b'import "mid" as m {search: "./"};\nm::f\n',
    "/work/mid.jq": b'import "helper" as h {search: "./"};\ndef f: h::double | . + 1;\n',
    "/work/sub/helper.jq": b"def triple: . * 3;\n",
    "/work/sub/meta.jq": (
        b'import "helper" as h {search: "./"};\nimport "helper" as p {search: "../"};\n'
        b"(h::triple), (p::double)\n"
    ),
    "/work/dotslash.jq": b'import "./helper" as h;\nh::double\n',
}
JQ_CASES = {
    "a file with the search key": (["-f", "/work/meta.jq"], None, b"41\n"),
    "a module that itself imports": (["-f", "/work/chain.jq"], None, b"41\n"),
    "beside itself and from its parent": (["-c", "-f", "/work/sub/meta.jq"], None, b"60\n40\n"),
    "a filter on the command line": (
        ['import "helper" as h {search: "./"}; h::double'],
        "/work",
        b"40\n",
    ),
    "-L with a bare name": (["-L", "/work", 'import "helper" as h; h::double'], None, b"40\n"),
}


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("name", ["jq", "jaq"])
def test_jq_finds_a_module_by_the_search_key_and_by_l(
    name: str, layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("jq", monkeypatch)
    served = _serve(layout, JQ_FILES, tmp_path)
    for case, (argv, cwd, want) in JQ_CASES.items():
        done = wasiverse.run(name, argv, stdin=b"20\n", cwd=cwd, **served.kwargs)
        assert _out(done) == (0, want), (case, done.stderr)
    plain = wasiverse.run(name, ["-f", "/work/dotslash.jq"], stdin=b"20\n", **served.kwargs)
    assert plain.exit_code != 0 and b"file not found" in plain.stderr, plain.stderr
    _check_record(served)


# Criterion 7: the environment names code, as the security page says.

ENV_PLANTS = {
    "/work/planted/Helper.pm": b'package Helper;\nprint "PLANTED\\n";\n1;\n',
    "/work/home/.jq/helper.jq": b'def double: "PLANTED";\n',
}


@pytest.mark.parametrize(
    ("variable", "value", "argv"),
    [
        ("PERL5LIB", "/work/planted", ["-e", "use Helper; print qq(ok\\n)"]),
        ("PERLLIB", "/work/planted", ["-e", "use Helper; print qq(ok\\n)"]),
        ("PERL5OPT", "-I/work/planted -MHelper", ["-e", "print qq(ok\\n)"]),
    ],
)
def test_a_perl_variable_in_the_environment_loads_a_planted_file(
    variable: str, value: str, argv: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ready("perl", monkeypatch)
    served = _serve("read-only mount", ENV_PLANTS, tmp_path)
    done = _perl("catalog", argv, served, tmp_path, env={variable: value})
    assert _out(done) == (0, b"PLANTED\nok\n"), done.stderr
    assert ("read", "/work/planted/Helper.pm") in served.calls


def test_home_names_a_folder_jq_searches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ready("jq", monkeypatch)
    served = _serve("read-only mount", ENV_PLANTS, tmp_path)
    filt = 'import "helper" as h; h::double'
    done = wasiverse.run("jq", [filt], stdin=b"20\n", env={"HOME": "/work/home"}, **served.kwargs)
    assert _out(done) == (0, b'"PLANTED"\n'), done.stderr
    assert ("read", "/work/home/.jq/helper.jq") in served.calls


def test_the_security_page_names_every_variable_that_names_code() -> None:
    page = (REPO_ROOT / "docs" / "wasiverse" / "security.md").read_text(encoding="utf-8")
    section = page.partition("## A Call's Environment")[2].split("\n## ")[0]
    for variable in ("PERL5LIB", "PERLLIB", "PERL5OPT", "HOME"):
        assert f"`{variable}`" in section, variable


# The table on the programs page: each row is run, and loads the file it names.

PROGRAMS_PAGE = REPO_ROOT / "docs" / "wasiverse" / "programs.md"
FROM_HELPER = b"from helper\n"


@dataclass(frozen=True)
class Row:
    """How to run one row of the table: the guest, the program and its files."""

    guest: str
    program: str
    argv: tuple[str, ...]
    main: str
    body: str  # the program's text, with the row's line where `{line}` stands
    helper: bytes
    kwargs: tuple[tuple[str, Any], ...] = ()


ROWS = {
    "import helper": Row(
        "python",
        "python",
        ("/work/main.py",),
        "/work/main.py",
        "{line}\nprint(helper.f())\n",
        b"def f():\n    return 'from helper'\n",
        (("local_imports", True),),
    ),
    'import { f } from "./helper.mjs";': Row(
        "js",
        "node",
        ("/work/main.mjs",),
        "/work/main.mjs",
        "{line}\nconsole.log(f());\n",
        b'export const f = () => "from helper";\n',
    ),
    'const h = require("./helper.cjs");': Row(
        "js",
        "node",
        ("/work/main.cjs",),
        "/work/main.cjs",
        "{line}\nconsole.log(h.f());\n",
        b'module.exports = { f: () => "from helper" };\n',
    ),
    'import { f } from "./helper";': Row(
        "js",
        "bun",
        ("run", "/work/main.ts"),
        "/work/main.ts",
        "{line}\nconst s: string = f();\nconsole.log(s);\n",
        b'export const f = (): string => "from helper";\n',
    ),
    "use FindBin; use lib $FindBin::Bin; use Helper;": Row(
        "perl",
        "perl",
        ("/work/main.pl",),
        "/work/main.pl",
        '{line}\nprint Helper::f(), "\\n";\n',
        b'package Helper;\nsub f { "from helper" }\n1;\n',
    ),
    'import "helper" as h {search: "./"};': Row(
        "jq",
        "jq",
        ("-n", "-r", "-f", "/work/main.jq"),
        "/work/main.jq",
        "{line}\nh::f\n",
        b'def f: "from helper";\n',
    ),
}


def _table_rows() -> list[tuple[str, str]]:
    """The (line, file it loads) of each row of the table under "Files Beside a Program"."""
    page = PROGRAMS_PAGE.read_text(encoding="utf-8")
    section = page.partition("## Files Beside a Program")[2].split("\n## ")[0]
    rows = []
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 3 and cells[1].startswith("`") and cells[2].startswith("`/work/"):
            rows.append((cells[1].strip("`"), cells[2].strip("`")))
    return rows


TABLE = _table_rows()


def test_every_row_of_the_table_has_a_run() -> None:
    assert [line for line, _ in TABLE] == list(ROWS)


@pytest.mark.parametrize(("line", "loads"), TABLE, ids=[loads for _, loads in TABLE])
def test_each_row_of_the_table_loads_the_file_it_names(
    line: str, loads: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = ROWS[line]
    if row.guest == "python":
        require_staged_python_set()
        require_python_from_this_tree()
    else:
        _ready(row.guest, monkeypatch)
    files = {row.main: row.body.format(line=line).encode(), loads: row.helper}
    served = _serve("read-only mount", files, tmp_path)
    done = wasiverse.run(row.program, list(row.argv), **served.kwargs, **dict(row.kwargs))
    assert _out(done) == (0, FROM_HELPER), done.stderr
    assert ("read", loads) in served.calls


# The three manuals: each carries an example that loads a file from the fixture folder.

MANUAL_EXAMPLES = {
    "perl.txt": ("perl", "-I/examples", "-MHelper"),
    "jq.txt": ("jq", "-L", "/examples"),
    "js.txt": ("js", "/examples/uses-helper.mjs"),
}


@pytest.mark.parametrize("file", sorted(MANUAL_EXAMPLES))
def test_the_manual_example_loads_a_file_beside_it(
    file: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    guest = file.removesuffix(".txt")
    require_built_guest(guest, GUEST_FILES[guest])
    examples = manual_examples.parse_examples(file, manual_examples.read_manual(file))
    start = MANUAL_EXAMPLES[file]
    assert [ex for ex in examples if ex.argv[: len(start)] == start], examples
    ran, failures = manual_examples.run_manuals([file], GUESTS_DIR)
    assert failures == [] and ran == len(examples)


# The release's guest job runs these checks, and test_cwd's, against the guests it built.

RELEASE = REPO_ROOT / ".github" / "workflows" / "release.yml"
GUEST_CHECKS = "tests_wasiverse/test_cwd.py tests_wasiverse/test_files_beside_a_program.py"
SESSION_CHECKS = "tests_wasiverse/test_program_sessions.py"


def _all_guests_branch() -> str:
    """The lines the release's guest step runs when it builds every guest."""
    text = RELEASE.read_text(encoding="utf-8")
    step = text.split("uv run --no-sync python guests/verify_all.py --require-upstream\n")[1]
    return step.split("\n            fi\n")[0]


def test_the_release_runs_the_guest_checks_with_absence_a_failure() -> None:
    branch = _all_guests_branch()
    run = (
        f'{REQUIRE_BUILT_GUESTS}=1 {REQUIRE_TREE_SET}="$python_set" \\\n'
        f"                uv run --no-sync pytest {GUEST_CHECKS} \\\n"
        f"                {SESSION_CHECKS} -q"
    )
    assert run in branch
    # The sessions of the programs this job built run from Rust too, by name.
    assert (
        f"{REQUIRE_BUILT_GUESTS}=1 cargo test --locked -p wasiverse --test real_programs" in branch
    )
    # The Python variants require the tree's set exactly when this job built one.
    assert 'python_set=""\n              if [ "$BUILD_PYTHON" = "true" ]; then\n' in branch
    assert '                python_set="1"\n              fi\n' in branch
    assert "--floor 21" in branch


def test_an_absent_guest_fails_where_the_guests_were_just_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REQUIRE_BUILT_GUESTS, "1")
    with pytest.raises(pytest.fail.Exception) as failed:
        require_built_guest("js", ("js.wasm",), tmp_path)
    assert str(failed.value) == "the js guest is not built: js.wasm absent under build/guests/"


def test_an_absent_guest_skips_on_a_developers_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(REQUIRE_BUILT_GUESTS, raising=False)
    with pytest.raises(pytest.skip.Exception) as skipped:
        require_built_guest("js", ("js.wasm",), tmp_path)
    assert str(skipped.value) == "the js guest is not built: js.wasm absent under build/guests/"
    (tmp_path / "js.wasm").write_bytes(b"")
    require_built_guest("js", ("js.wasm",), tmp_path)


def test_just_built_guests_are_run_by_their_own_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wasiverse import _artifacts

    (tmp_path / "jq.wasm").write_bytes(b"built by this job")
    # Python's set is pinned by its own manifest, never by this folder.
    (tmp_path / "python.wasm").write_bytes(b"built by this job")
    built = hashlib.sha256(b"built by this job").hexdigest()

    def pinned(name: str) -> set[str]:
        return {str(f["sha256"]) for f in _artifacts._catalog().by_name[name]["files"]}

    monkeypatch.delenv(REQUIRE_BUILT_GUESTS, raising=False)
    find_built_guests(monkeypatch, tmp_path)
    assert built not in pinned("jaq")
    monkeypatch.setenv(REQUIRE_BUILT_GUESTS, "1")
    find_built_guests(monkeypatch, tmp_path)
    assert built in pinned("jaq")
    assert _artifacts._catalog().by_name["jq"] is _artifacts._catalog().by_name["jaq"]
    assert built not in pinned("python")
