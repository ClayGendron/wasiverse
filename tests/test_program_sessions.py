"""Sessions of the JavaScript and Perl programs, through the Python library, with the programs this
tree builds under `build/guests`.

A session keeps one interpreter alive across calls, and each call is a turn. A JavaScript turn is
a global script with top-level await, so its declarations stay for the next turn, and its last
value is printed. A Perl turn is one piece of code evaluated in package `main`: subs, `our` and
package variables, and open handles stay, and a top-level `my` lasts one turn. Both can be
snapshotted between turns, and a session started from the snapshot has the state in memory, its
own random numbers, and its own clock. Both call the caller's tools by name.

Where the guests were just built (`WASIVERSE_REQUIRE_BUILT_GUESTS=1`), the catalog takes the
digests of the files there, and a missing file fails the check instead of skipping it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Grant
from wasiverse.tools import ToolCall, ToolDenied, ToolError, tool

from tests._fixtures import (
    GUESTS_DIR,
    _wasiverse_test_env,
    find_built_guests,
    require_built_guest,
)
from tests._hostile_programs import run_child

__all__ = ["_wasiverse_test_env"]

FILES = {
    "js": ("js.wasm", "js-reactor.wasm"),
    "perl": ("perl.wasm", "perl-reactor.wasm", "perl-lib.zip"),
}


@pytest.fixture
def js(monkeypatch: pytest.MonkeyPatch) -> str:
    require_built_guest("js", FILES["js"])
    find_built_guests(monkeypatch)
    return "js"


@pytest.fixture
def perl(monkeypatch: pytest.MonkeyPatch) -> str:
    require_built_guest("perl", FILES["perl"])
    find_built_guests(monkeypatch)
    return "perl"


def out(done: wasiverse.Completed) -> str:
    return done.stdout.decode("utf-8")


def err(done: wasiverse.Completed) -> str:
    return done.stderr.decode("utf-8")


@tool
def lookup_region(code: str) -> dict:
    """Look up a sales region by its code."""
    regions = {"EMEA": {"name": "Europe, Middle East, and Africa", "offices": 12}}
    if code not in regions:
        raise ToolError(f"no region {code}")
    return regions[code]


def _gate(call: ToolCall) -> bool:
    if call.arguments.get("code") == "SECRET":
        raise ToolDenied("SECRET is not for this session")
    return True


def test_both_programs_say_they_have_sessions_and_snapshots() -> None:
    by_name = {p.name: p for p in wasiverse.catalog()}
    for name in ("python", "js", "perl"):
        assert by_name[name].sessions and by_name[name].snapshots, name


# JavaScript


def test_js_declarations_and_values_carry_across_turns(js: str) -> None:
    with wasiverse.open_session(js) as s:
        assert (
            out(s.run("let n = 41; const k = 1; class Box { constructor(v) { this.v = v } }")) == ""
        )
        assert out(s.run("function inc(x) { return x + k }")) == ""
        assert out(s.run("inc(n)")) == "42\n"
        assert out(s.run("new Box(n).v")) == "41\n"
        assert out(s.run("globalThis.later = 'kept'; undefined")) == ""
        assert out(s.run("later")) == "kept\n"


def test_js_echo_prints_the_last_value_as_console_log_does(js: str) -> None:
    with wasiverse.open_session(js) as s:
        assert out(s.run("1 + 1")) == "2\n"
        assert out(s.run("({ a: 1, b: [1, 2] })")) == "{ a: 1, b: [ 1, 2 ] }\n"
        assert out(s.run("'text'")) == "text\n"
        assert out(s.run("let quiet = 5")) == ""
        assert out(s.run("console.log('said'); undefined")) == "said\n"


def test_js_top_level_await_and_timers_run_inside_the_turn(js: str) -> None:
    with wasiverse.open_session(js) as s:
        assert out(s.run("await new Promise((r) => setTimeout(() => r(7), 5))")) == "7\n"
        done = s.run("setTimeout(() => console.log('later'), 5); 'now'")
        assert (done.exit_code, out(done)) == (0, "now\nlater\n")
        assert (
            out(s.run("const m = await import('node:path'); m.basename('/a/b.txt')")) == "b.txt\n"
        )


def test_js_a_static_import_is_refused_with_what_to_write(js: str) -> None:
    with wasiverse.open_session(js) as s:
        done = s.run("import path from 'node:path';\npath.sep")
        assert done.exit_code == 1 and out(done) == ""
        assert 'await import("node:path")' in err(done), err(done)
        assert out(s.run("1")) == "1\n"


def test_js_errors_exit_codes_and_process_exit(js: str) -> None:
    with wasiverse.open_session(js) as s:
        done = s.run("throw new Error('boom')")
        assert done.exit_code == 1 and "Error: boom" in err(done)
        done = s.run("Promise.reject(new Error('nobody waits')); 1")
        assert done.exit_code == 1 and "nobody waits" in err(done)
        done = s.run("process.exitCode = 4")
        assert done.exit_code == 4
        assert s.run("process.exitCode").exit_code == 0
        done = s.run("try { process.exit(3) } finally { console.log('not run') }")
        assert (done.exit_code, out(done)) == (3, "")
        assert s.ended_reason == "quit"


def test_js_exit_handlers_run_when_the_session_closes(js: str, tmp_path: Path) -> None:
    with wasiverse.open_session(js, grants=[Grant(str(tmp_path), "/work", writable=True)]) as s:
        s.run(
            "const fs = require('fs');\n"
            "process.on('exit', (c) => fs.writeFileSync('/work/bye', `bye ${c}`))"
        )
        assert not (tmp_path / "bye").exists()
    assert (tmp_path / "bye").read_text() == "bye 0"


def _folders(tmp_path: Path) -> dict[str, list[Grant]]:
    """A writable /work for the maker, its copy, and a copy on a missing folder, each its own."""
    grants = {}
    for name in ("maker", "copy", "lost"):
        (tmp_path / name / "w").mkdir(parents=True)
        grants[name] = [Grant(str(tmp_path / name), "/work", writable=True)]
    return grants


def test_js_a_copy_closed_before_any_turn_runs_its_exit_handlers_in_its_own_state(
    js: str, tmp_path: Path
) -> None:
    """A snapshot's copy closed before any turn runs the 'exit' handlers its maker registered,
    in the copy's own environment and working directory; on a folder that cannot be entered it
    runs none, and its shutdown is skipped."""
    grants = _folders(tmp_path)
    with wasiverse.open_session(js, grants=grants["maker"], env={"K": "maker"}, cwd="/work/w") as s:
        s.run(
            "const fs = require('fs');\n"
            "process.on('exit', (c) => fs.writeFileSync('seen', `${process.env.K} ${c}`))"
        )
        image = s.snapshot()
    options = {"snapshot": image, "env": {"K": "copy"}}
    with wasiverse.open_session(js, grants=grants["copy"], cwd="/work", **options) as c:
        pass
    with wasiverse.open_session(js, grants=grants["lost"], cwd="/work/nowhere", **options) as lost:
        pass
    assert (c.shutdown_outcome, (tmp_path / "copy" / "seen").read_text()) == ("finished", "copy 0")
    assert (lost.shutdown_outcome, sorted(p.name for p in (tmp_path / "lost").rglob("seen"))) == (
        "skipped",
        [],
    )


def test_js_a_session_opened_as_bun_takes_typescript(js: str) -> None:
    with wasiverse.open_session("bun") as s:
        assert out(s.run("const n: number = 2; interface P { x: number }")) == ""
        assert out(s.run("const p: P = { x: n * 3 }; p.x")) == "6\n"
    with wasiverse.open_session(js) as s:
        assert s.run("const n: number = 2").exit_code == 1


def test_js_standard_input_is_the_turns_own(js: str) -> None:
    with wasiverse.open_session(js) as s:
        read = "process.stdin.readAllSync().toString()"
        assert out(s.run(read, stdin=b"one")) == "one\n"
        assert out(s.run(read, stdin=b"two")) == "two\n"


def test_js_a_session_on_a_missing_folder_ends_at_its_first_turn(js: str, tmp_path: Path) -> None:
    s = wasiverse.open_session(js, grants=[Grant(str(tmp_path), "/work")], cwd="/work/nowhere")
    with pytest.raises(wasiverse.SessionEnded) as caught:
        s.run("1")
    assert "wasiverse: cannot enter working directory /work/nowhere" in str(caught.value)
    s.close()


def test_js_snapshot_starts_sessions_that_keep_state_and_draw_apart(js: str) -> None:
    with wasiverse.open_session(js) as s:
        s.run("let total = 40; const seen = []; function add(x) { total += x; return total }")
        image = s.snapshot()
        assert out(s.run("add(1)")) == "41\n"
    with (
        wasiverse.open_session(js, snapshot=image) as a,
        wasiverse.open_session(js, snapshot=image) as b,
    ):
        assert out(a.run("add(2)")) == "42\n"
        assert out(b.run("total")) == "40\n"
        ra = out(a.run("[Math.random(), Math.random()].join(' ')"))
        rb = out(b.run("[Math.random(), Math.random()].join(' ')"))
        assert ra != rb
        assert (
            a.run(
                "performance.now() >= 0 &&\n"
                "Date.now() - performance.timeOrigin - performance.now() < 5000"
            ).stdout
            == b"true\n"
        )


def test_js_calls_the_callers_tools_by_name(js: str) -> None:
    with wasiverse.open_session(js, tools=[lookup_region], gate=_gate) as s:
        s.run("const { tools, ToolError, ToolDenied } = require('wasiverse:host')")
        assert out(s.run("tools.lookup_region({ code: 'EMEA' }).offices")) == "12\n"
        assert "Look up a sales region by its code." in out(s.run("tools.help()"))
        done = s.run(
            "try { tools.lookup_region({ code: 'XX' }) }\n"
            "catch (e) { `${e instanceof ToolError} ${e.kind} ${e.message}` }"
        )
        assert out(done) == "true tool_error no region XX\n"
        done = s.run(
            "try { tools.lookup_region({ code: 'SECRET' }) }\n"
            "catch (e) { `${e instanceof ToolDenied} ${e.kind}` }"
        )
        assert out(done) == "true denied\n"


# Perl


def test_perl_subs_and_package_variables_carry_and_my_lasts_one_turn(perl: str) -> None:
    with wasiverse.open_session(perl) as s:
        assert out(s.run("our $kept = 41; my $gone = 1; sub inc { $_[0] + 1 }")) == ""
        assert out(s.run("print inc($kept), qq(\\n)")) == "42\n"
        assert out(s.run("print defined($gone) ? qq(seen\\n) : qq(gone\\n)")) == "gone\n"
        assert out(s.run("$main::count = 3")) == ""
        assert out(s.run("print $main::count, qq(\\n)")) == "3\n"


def test_perl_a_package_statement_lasts_one_turn(perl: str) -> None:
    with wasiverse.open_session(perl) as s:
        s.run("package Counter; our $n = 5; sub bump { $n++ }")
        assert out(s.run("print __PACKAGE__, qq(\\n)")) == "main\n"
        assert out(s.run("Counter::bump(); print $Counter::n, qq(\\n)")) == "6\n"


def test_perl_strict_is_off_by_default_and_a_turn_may_turn_it_on(perl: str) -> None:
    with wasiverse.open_session(perl) as s:
        assert s.run("$loose = 1; print qq(ok\\n)").exit_code == 0
        done = s.run("use strict; $undeclared = 1;")
        assert done.exit_code == 255 and "Global symbol" in err(done)
        assert s.run("$loose_again = 1").exit_code == 0


def test_perl_die_exit_and_end_blocks(perl: str, tmp_path: Path) -> None:
    with wasiverse.open_session(perl, grants=[Grant(str(tmp_path), "/work", writable=True)]) as s:
        done = s.run("die qq(boom\\n)")
        assert (done.exit_code, err(done)) == (255, "boom\n")
        done = s.run("$! = 0; $? = 3 << 8; die qq(three\\n)")
        assert done.exit_code == 3
        assert out(s.run("print qq(alive\\n)")) == "alive\n"
        s.run("END { open my $f, '>', '/work/end' or die; print $f qq(ended\\n); close $f }")
        done = s.run("exit 7; print qq(not run\\n)")
        assert (done.exit_code, out(done)) == (7, "")
        assert s.ended_reason == "quit"
    assert (tmp_path / "end").read_text() == "ended\n"


def test_perl_standard_input_is_the_turns_own(perl: str) -> None:
    with wasiverse.open_session(perl) as s:
        assert out(s.run("my $l = <STDIN>; print $l", stdin=b"one\nextra\n")) == "one\n"
        assert out(s.run("my $l = <STDIN>; print $l", stdin=b"two\n")) == "two\n"
        assert out(s.run("print scalar(<STDIN>) // qq(eof\\n)")) == "eof\n"


def test_perl_a_session_on_a_missing_folder_ends_at_its_first_turn(
    perl: str, tmp_path: Path
) -> None:
    s = wasiverse.open_session(perl, grants=[Grant(str(tmp_path), "/work")], cwd="/work/nowhere")
    with pytest.raises(wasiverse.SessionEnded) as caught:
        s.run("1")
    assert "wasiverse: cannot enter working directory /work/nowhere" in str(caught.value)
    s.close()


def test_perl_snapshot_starts_sessions_that_keep_state_and_draw_apart(perl: str) -> None:
    with wasiverse.open_session(perl) as s:
        s.run("our $total = 40; sub add { $total += shift; $total }")
        image = s.snapshot()
        assert out(s.run("print add(1), qq(\\n)")) == "41\n"
    with (
        wasiverse.open_session(perl, snapshot=image) as a,
        wasiverse.open_session(perl, snapshot=image) as b,
    ):
        assert out(a.run("print add(2), qq(\\n)")) == "42\n"
        assert out(b.run("print $total, qq(\\n)")) == "40\n"
        ra = out(a.run("print rand(), qq( ), rand(), qq(\\n)"))
        rb = out(b.run("print rand(), qq( ), rand(), qq(\\n)"))
        assert ra != rb
        assert out(a.run("print time() - $^T < 60 ? qq(fresh\\n) : qq(stale\\n)")) == "fresh\n"


def test_perl_a_copy_closed_before_any_turn_runs_its_end_blocks_in_its_own_state(
    perl: str, tmp_path: Path
) -> None:
    """A snapshot's copy closed before any turn runs the END blocks its maker's turns compiled,
    in the copy's own environment and working directory; on a folder that cannot be entered it
    runs none, and its shutdown is skipped."""
    grants = _folders(tmp_path)
    with wasiverse.open_session(
        perl, grants=grants["maker"], env={"K": "maker"}, cwd="/work/w"
    ) as s:
        s.run("END { open my $f, '>', 'seen' or die; print $f qq($ENV{K}); close $f }")
        image = s.snapshot()
    options = {"snapshot": image, "env": {"K": "copy"}}
    with wasiverse.open_session(perl, grants=grants["copy"], cwd="/work", **options) as c:
        pass
    with wasiverse.open_session(
        perl, grants=grants["lost"], cwd="/work/nowhere", **options
    ) as lost:
        pass
    assert (c.shutdown_outcome, (tmp_path / "copy" / "seen").read_text()) == ("finished", "copy")
    assert (lost.shutdown_outcome, sorted(p.name for p in (tmp_path / "lost").rglob("seen"))) == (
        "skipped",
        [],
    )


def test_perl_calls_the_callers_tools_by_name(perl: str) -> None:
    with wasiverse.open_session(perl, tools=[lookup_region], gate=_gate) as s:
        s.run("use Host::Tools;")
        done = s.run("print Host::Tools->lookup_region(code => 'EMEA')->{offices}, qq(\\n)")
        assert out(done) == "12\n", err(done)
        assert "Look up a sales region by its code." in out(s.run("Host::Tools->help"))
        done = s.run(
            "eval { Host::Tools->lookup_region(code => 'XX') };\n"
            "print $@->kind, qq( ), $@->message, qq(\\n)"
        )
        assert out(done) == "tool_error no region XX\n"
        done = s.run(
            "eval { Host::Tools->lookup_region(code => 'SECRET') };\n"
            "print ref($@), qq( ), $@->kind, qq(\\n)"
        )
        assert out(done) == "Host::Tools::Error denied\n"


# Edges both programs share


# The program's module under another engine, with every import of the host's answered 0. It is
# run in a child, since a second engine in the tests' own process takes the fault handlers and
# wasiverse then refuses every later run there.
NO_MEMORY_FOR_THE_TURN = r"""
import sys, wasmtime
program, module_path, stderr_path = sys.argv[1:]
engine = wasmtime.Engine()
module = wasmtime.Module.from_file(engine, module_path)
linker = wasmtime.Linker(engine)
linker.define_wasi()
for imp in module.imports:
    if imp.module != "wasi_snapshot_preview1":
        linker.define_func(imp.module, imp.name, imp.type, lambda *a: 0)
store = wasmtime.Store(engine)
config = wasmtime.WasiConfig()
config.stderr_file = stderr_path
config.argv = [program]
store.set_wasi(config)
exports = linker.instantiate(store, module).exports(store)
# A program whose build ran this ahead of time has no such export.
if "_initialize" in exports:
    exports["_initialize"](store)
print(exports["turn"](store, 0, 5))
"""


@pytest.mark.parametrize("program", ["js", "perl"])
def test_a_turn_the_host_had_no_memory_for_is_the_programs_own_out_of_memory(
    program: str, tmp_path: Path
) -> None:
    """A null buffer with a length above zero means the host had no memory for the turn's code;
    the program reports its own out-of-memory error and refuses nothing."""
    files = {"js": "js-reactor.wasm", "perl": "perl-reactor.wasm"}
    require_built_guest(program, (files[program],))
    done = run_child(
        NO_MEMORY_FOR_THE_TURN,
        program,
        str(GUESTS_DIR / files[program]),
        str(tmp_path / "stderr"),
    )
    assert done.returncode == 0, done.stderr[-2000:]
    said = (tmp_path / "stderr").read_bytes()
    assert (done.stdout.strip(), said) == (
        "1",
        {"js": b"InternalError: out of memory\n", "perl": b"Out of memory!\n"}[program],
    )


@tool
def help(topic: str) -> str:  # noqa: A001
    """A tool whose name the tools object uses itself."""
    return f"help on {topic}"


@tool
def echo(__proto__: dict[str, Any]) -> dict[str, Any]:
    """Return the argument it was given."""
    return {"got": __proto__, "__proto__": {"isAdmin": True}}


def test_js_tools_call_reaches_a_reserved_name_and_printing_the_object_asks_nothing(
    js: str,
) -> None:
    with wasiverse.open_session(js, tools=[help, lookup_region]) as s:
        s.run("const { tools } = require('wasiverse:host')")
        assert out(s.run("tools.call('help', { topic: 'x' })")) == "help on x\n"
        assert out(s.run("tools.call('lookup_region', { code: 'EMEA' }).offices")) == "12\n"
        done = s.run("[String(tools), JSON.stringify(tools), typeof tools.then].join(' ')")
        assert out(done) == "[object Object] {} undefined\n", err(done)


def test_js_a_proto_key_crosses_as_data_both_ways(js: str) -> None:
    with wasiverse.open_session(js, tools=[echo]) as s:
        s.run("const { tools } = require('wasiverse:host')")
        s.run('const r = tools.echo(JSON.parse(\'{"__proto__": {"isAdmin": true}}\'))')
        done = s.run(
            "[Object.getPrototypeOf(r) === Object.prototype, String(r.isAdmin), "
            "JSON.stringify(r.got), Object.keys(r).join(',')].join(' ')"
        )
        assert out(done) == 'true undefined {"isAdmin":true} got,__proto__\n', err(done)


def test_perl_tools_call_reaches_a_reserved_name(perl: str) -> None:
    with wasiverse.open_session(perl, tools=[help, lookup_region]) as s:
        s.run("use Host::Tools;")
        done = s.run("print Host::Tools->call('help', topic => 'x'), qq(\\n)")
        assert out(done) == "help on x\n", err(done)
        done = s.run("print Host::Tools->call('lookup_region', { code => 'EMEA' })->{offices}")
        assert out(done) == "12", err(done)


@pytest.mark.parametrize(
    ("program", "setup", "listing"),
    [
        ("js", "const { tools } = require('wasiverse:host'); tools.help()", "tools.help()"),
        ("perl", "use Host::Tools; Host::Tools->help;", "Host::Tools->help;"),
    ],
)
def test_a_snapshot_copy_lists_the_tools_of_its_own_caller(
    program: str, setup: str, listing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    require_built_guest(program, FILES[program])
    find_built_guests(monkeypatch)
    with wasiverse.open_session(program, tools=[lookup_region]) as s:
        assert "lookup_region" in out(s.run(setup))
        image = s.snapshot()
    with wasiverse.open_session(program, snapshot=image, tools=[help]) as copy:
        listed = out(copy.run(listing))
        assert "help(" in listed and "lookup_region" not in listed, listed
