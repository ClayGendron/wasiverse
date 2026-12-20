"""A call names its working directory: `cwd` on `run`, `run_async`, `run_wasm`,
`run_wasm_async` and `Session`.

Each catalog program enters the directory as its first act, with one counted `stat`, and a
relative name then resolves against it, through any root, grant or mount. A directory that cannot
be entered ends the run with status 125 and one line on stderr. A bad `cwd`, `PWD` in `env`, or a
directory nothing serves is refused before any module is compiled or loaded.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Grant, Mount

from tests_wasiverse._fixtures import (
    PYTHON_START_RECIPES,
    REPO_ROOT,
    REQUIRE_BUILT_GUESTS,
    REQUIRE_TREE_SET,
    TEST_ARTIFACTS_DIR,
    _wasiverse_test_env,
    artifacts_ready,
    find_built_guests,
    python_from_this_tree,
    python_set_predates_tree,
    require_built_guest,
    require_python_from_this_tree,
    require_staged_python_set,
)
from tests_wasiverse._stored_modules import SyncProvider, cat_module, with_nonce

__all__ = ["_wasiverse_test_env", "artifacts_ready", "python_from_this_tree"]

GUESTS = REPO_ROOT / "build" / "guests"
ENV_PRINT = REPO_ROOT / "conformance" / "fixtures" / "env_print.wat"
LINE = b"wasiverse: cannot enter working directory "
NINE = ("utils", "awk", "sed", "sqlite3", "perl", "js", "jq", "rg", "python")


@dataclass(frozen=True)
class Read:
    """One program reading `data.txt` by a relative name."""

    program: str
    argv: tuple[str, ...]
    content: bytes
    stdout: bytes
    # A command that touches no file, for the runs that count file calls.
    quiet: tuple[str, ...]
    quiet_stdin: bytes = b""


READS = {
    "utils": Read("rev", ("data.txt",), b"abc\n", b"cba\n", (), b"abc\n"),
    "awk": Read("awk", ("{print}", "data.txt"), b"abc\n", b"abc\n", ("BEGIN { print 1 }",)),
    "sed": Read("sed", ("-n", "p", "data.txt"), b"abc\n", b"abc\n", ("-n", "p"), b"abc\n"),
    "sqlite3": Read(
        "sqlite3", (":memory:", ".read data.txt"), b"select 'abc';\n", b"abc\n", (":memory:",)
    ),
    "perl": Read("perl", ("data.txt",), b"print qq(abc\\n);\n", b"abc\n", ("-e", "print 1")),
    "js": Read("js", ("data.txt",), b"console.log('abc');\n", b"abc\n", ("-e", "1")),
    "jq": Read("jq", ("-r", ".", "data.txt"), b'"abc"\n', b"abc\n", ("-n", "1")),
    "rg": Read("rg", ("abc", "data.txt"), b"abc\n", b"abc\n", ("--version",)),
    "python": Read("python", ("data.txt",), b"print('abc')\n", b"abc\n", ("-c", "1")),
}


# The files under `build/guests` each of the eight other programs' catalog runs needs. Python's
# variants need only the staged Python set.
GUEST_FILES = {
    "utils": ("wasiverse-utils.wasm",),
    "awk": ("awk.wasm",),
    "sed": ("sed.wasm",),
    "sqlite3": ("sqlite3.wasm",),
    "perl": ("perl.wasm", "perl-reactor.wasm", "perl-lib.zip"),
    "js": ("js.wasm",),
    "jq": ("jq.wasm",),
    "rg": ("rg.wasm",),
}


@dataclass
class Variant:
    """A way to start one of the nine: the catalog entry, or another binary or module."""

    name: str
    read: Read
    kwargs: dict[str, Any] = field(default_factory=dict)
    command_module: Path | None = None  # perl.wasm, run as a stored module with its library
    guest_files: tuple[str, ...] = ()  # what it needs under build/guests; none for Python


def _variants() -> list[Variant]:
    out = [Variant(name, READS[name], guest_files=GUEST_FILES.get(name, ())) for name in NINE]
    out.append(Variant("python-import-path", READS["python"], {"import_path": ["/lib"]}))
    out.append(
        Variant(
            "perl-command",
            READS["perl"],
            command_module=GUESTS / "perl.wasm",
            guest_files=("perl.wasm", "perl-lib.zip"),
        )
    )
    return out


VARIANTS = _variants()
IDS = [v.name for v in VARIANTS]


def _guest(v: Variant) -> str:
    """The one of the nine `v` starts."""
    return next(name for name in NINE if READS[name] is v.read)


def _catalog_for(v: Variant, monkeypatch: pytest.MonkeyPatch, tmp: Path) -> Path:
    """Find the variant's own guest in `build/guests`, or Python in `build/artifacts`, as built
    here; a variant skips only for its own guest's files."""
    if v.read.program == "python":
        require_staged_python_set()
    require_built_guest(_guest(v), v.guest_files, GUESTS)
    find_built_guests(monkeypatch, GUESTS)
    (tmp / "lib").mkdir(exist_ok=True)  # the folder granted at /lib for the import-path case
    return tmp


@pytest.fixture
def catalog(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Path:
    return _catalog_for(request.node.callspec.params["v"], monkeypatch, tmp_path)


def _library_grants(tmp: Path) -> list[Grant]:
    """perl.wasm's library, unpacked and granted where `run` mounts it."""
    root = tmp / "perl-lib"
    if not root.is_dir():
        with zipfile.ZipFile(GUESTS / "perl-lib.zip") as zf:
            zf.extractall(root)
    grants = [Grant(str(root), "/usr/local", writable=False)]
    if (root / "dev").is_dir():
        grants.append(Grant(str(root / "dev"), "/dev", writable=False))
    return grants


def _start(
    v: Variant, argv: tuple[str, ...], tmp: Path, *, grants: list[Grant] | None = None, **kw: Any
) -> wasiverse.Completed:
    grants = list(grants or [])
    kwargs = {**v.kwargs, **kw}
    if "import_path" in kwargs:
        grants.append(Grant(str(tmp / "lib"), "/lib"))
    if v.command_module is not None:
        return wasiverse.run_wasm(
            v.command_module,
            ["perl", *argv],
            allow_host_call=True,
            grants=[*grants, *_library_grants(tmp)],
            **kwargs,
        )
    return wasiverse.run(v.read.program, list(argv), grants=grants, **kwargs)


def _needs_the_step(v: Variant) -> None:
    """A Python variant shows the step only on a Python set built from this tree's start recipes."""
    if v.read.program == "python":
        require_python_from_this_tree()


def _provider(v: Variant, folder: str = "/work") -> SyncProvider:
    return SyncProvider({f"{folder}/data.txt": v.read.content})


# The plain interpreter looks for its own files under its install prefix while it starts, before
# any code runs; with a provider at "/" those absolute lookups reach it whatever `cwd` is.
RUNTIME_PREFIXES = ("/usr/local/", "/usr/lib/python3")


def _program_calls(calls: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [c for c in calls if not c[1].startswith(RUNTIME_PREFIXES)]


def _assert_entered_once(calls: list[tuple[str, str]], cwd: str = "/work") -> None:
    """The step's one call comes before any other call of the program, and it is the only
    `stat` of the directory."""
    assert _program_calls(calls)[0] == ("stat", cwd), calls
    assert calls.count(("stat", cwd)) == 1, calls


# Criterion 1: a relative name reaches the provider under cwd, for every program.


@pytest.mark.parametrize("v", VARIANTS, ids=IDS)
def test_a_relative_name_resolves_under_cwd_with_one_stat(v: Variant, catalog: Path) -> None:
    _needs_the_step(v)
    provider = _provider(v)
    done = _start(v, v.read.argv, catalog, mounts=[Mount(provider, "/")], cwd="/work")
    assert (done.exit_code, done.stopped, done.stdout) == (0, None, v.read.stdout), done.stderr
    _assert_entered_once(provider.calls)
    assert ("read", "/work/data.txt") in provider.calls
    assert not [c for c in provider.calls if c[1] == "/data.txt"], provider.calls


# Criterion 2: the same read through a grant or a root, and the edges of a grant-only layout.


@pytest.mark.parametrize("v", VARIANTS, ids=IDS)
def test_the_read_works_under_a_grant_and_under_a_root(v: Variant, catalog: Path) -> None:
    _needs_the_step(v)
    data = catalog / "data" / "work"
    data.mkdir(parents=True)
    (data / "data.txt").write_bytes(v.read.content)
    under_grant = _start(
        v,
        v.read.argv,
        catalog,
        grants=[Grant(str(catalog / "data"), "/data")],
        cwd="/data/work",
    )
    assert (under_grant.exit_code, under_grant.stdout) == (0, v.read.stdout), under_grant.stderr
    under_root = _start(v, v.read.argv, catalog, root=str(catalog / "data"), cwd="/work")
    assert (under_root.exit_code, under_root.stdout) == (0, v.read.stdout), under_root.stderr


def test_a_cwd_inside_a_fresh_root_serves_a_relative_name(python_from_this_tree: Path) -> None:
    code = "open('/tmp/d.txt', 'w').write('abc'); print(open('d.txt').read())"
    done = wasiverse.run("python", ["-c", code], root=True, cwd="/tmp")
    assert (done.exit_code, done.stdout) == (0, b"abc\n"), done.stderr


@pytest.mark.parametrize("v", VARIANTS, ids=IDS)
def test_cwd_root_beside_one_grant_costs_no_file_call(v: Variant, catalog: Path) -> None:
    _needs_the_step(v)
    (catalog / "data").mkdir()
    grant = [Grant(str(catalog / "data"), "/data")]
    stdin = v.read.quiet_stdin
    # Where the program starts with no file call of its own, a budget of none shows it.
    unset = _start(v, v.read.quiet, catalog, grants=grant, max_file_calls=0, stdin=stdin)
    if unset.stopped is None:
        assert unset.exit_code == 0, unset.stderr
        at_root = _start(
            v, v.read.quiet, catalog, grants=grant, cwd="/", max_file_calls=0, stdin=stdin
        )
        assert (at_root.exit_code, at_root.stopped) == (0, None), at_root.stderr
        spent = _start(
            v, v.read.quiet, catalog, grants=grant, cwd="/data", max_file_calls=0, stdin=stdin
        )
        assert (spent.exit_code, spent.stopped) == (None, "out of file calls")
    else:
        assert v.name == "perl-command"  # it reads its library through a grant as it starts
    # And a recording provider beside the root sees the step only when there is one to take.
    records = []
    for cwd in (None, "/", "/data"):
        provider = SyncProvider({"/data/x": b""})
        done = _start(
            v, v.read.quiet, catalog, mounts=[Mount(provider, "/data")], cwd=cwd, stdin=stdin
        )
        assert (done.exit_code, done.stopped) == (0, None), done.stderr
        records.append(provider.calls)
    assert records == [[], [], [("stat", "/")]]  # a mount sees paths from its own root


@pytest.mark.parametrize("v", VARIANTS, ids=IDS)
def test_a_cwd_outside_the_grant_is_refused_before_any_work(v: Variant, catalog: Path) -> None:
    (catalog / "data").mkdir()
    provider = _provider(v)
    before = wasiverse.stats()
    with pytest.raises(ValueError, match="no root, grant or mount of this call serves it"):
        _start(
            v,
            v.read.argv,
            catalog,
            grants=[Grant(str(catalog / "data"), "/data")],
            mounts=[Mount(provider, "/m")],
            cwd="/elsewhere",
        )
    after = wasiverse.stats()
    assert provider.calls == []
    assert (after["compiled"], after["loaded_from_cache"]) == (
        before["compiled"],
        before["loaded_from_cache"],
    )


def test_a_folder_that_only_holds_two_grants_is_served_by_nothing(tmp_path: Path) -> None:
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    grants = [Grant(str(tmp_path / "a"), "/data/a"), Grant(str(tmp_path / "b"), "/data/b")]
    with pytest.raises(ValueError, match="serves it"):
        wasiverse.run_wasm(_env_print(), grants=grants, cwd="/data")


# Criterion 3: with cwd unset nothing changes, and the environment holds no PWD.


def _env_print() -> bytes:
    import wasmtime

    return bytes(wasmtime.wat2wasm(ENV_PRINT.read_text(encoding="utf-8")))


def test_cwd_unset_sets_no_pwd_and_makes_no_call() -> None:
    printed = wasiverse.run_wasm(_env_print(), env={"FOO": "1"})
    assert printed.stdout == b"FOO=1\n"
    provider = SyncProvider({"/data.txt": b"abc\n"})
    done = wasiverse.run_wasm(cat_module(), mounts=[Mount(provider, "/")])
    assert done.stdout == b"abc\n"
    assert provider.calls == [("read", "/data.txt")]


@pytest.mark.parametrize("v", VARIANTS, ids=IDS)
def test_cwd_unset_reads_from_root_with_no_step(v: Variant, catalog: Path) -> None:
    provider = SyncProvider({"/data.txt": v.read.content})
    done = _start(v, v.read.argv, catalog, mounts=[Mount(provider, "/")])
    assert (done.exit_code, done.stdout) == (0, v.read.stdout), done.stderr
    assert ("read", "/data.txt") in provider.calls
    assert ("stat", "/") not in provider.calls


def test_python_sees_no_pwd_without_cwd_and_pwd_with_it(python_from_this_tree: Path) -> None:
    code = "import os; print(os.environ.get('PWD'), os.getcwd())"
    assert wasiverse.run("python", ["-c", code]).stdout == b"None /\n"
    assert wasiverse.run("python", ["-c", code], cwd="/").stdout == b"/ /\n"
    provider = SyncProvider({"/work/x": b""})
    entered = wasiverse.run("python", ["-c", code], mounts=[Mount(provider, "/")], cwd="/work")
    assert entered.stdout == b"/work /work\n"


# Criterion 4: a directory that cannot be entered ends the run with 125 and the one line.


@pytest.mark.parametrize("v", VARIANTS, ids=IDS)
@pytest.mark.parametrize(
    ("cwd", "reason"),
    [("/nowhere", b"No such file or directory"), ("/work/data.txt", b"Not a directory")],
)
def test_a_missing_folder_or_a_file_ends_the_run_with_125(
    v: Variant, cwd: str, reason: bytes, catalog: Path
) -> None:
    _needs_the_step(v)
    provider = _provider(v)
    done = _start(v, v.read.argv, catalog, mounts=[Mount(provider, "/")], cwd=cwd)
    assert (done.exit_code, done.stopped, done.stdout) == (125, None, b"")
    assert done.stderr == LINE + cwd.encode() + b": " + reason + b"\n"
    assert _program_calls(provider.calls) == [("stat", cwd)]
    if v.name != "python-plain":
        assert provider.calls == [("stat", cwd)]


@pytest.mark.parametrize("v", VARIANTS, ids=IDS)
def test_no_file_calls_at_all_traps_before_the_step_reports(v: Variant, catalog: Path) -> None:
    _needs_the_step(v)
    provider = _provider(v)
    done = _start(
        v, v.read.argv, catalog, mounts=[Mount(provider, "/")], cwd="/work", max_file_calls=0
    )
    assert (done.exit_code, done.stopped) == (None, "out of file calls")
    assert LINE not in done.stderr


# Criterion 5: refusals before any module is compiled or loaded.

REFUSED: list[tuple[Any, dict[str, str] | None, type[Exception], str]] = [
    ("work", None, ValueError, "absolute"),
    ("/a/../b", None, ValueError, "plain sandbox path"),
    ("/work/", None, ValueError, "plain sandbox path"),
    (b"/work", None, TypeError, "cwd must be a str"),
    (7, None, TypeError, "cwd must be a str"),
    (None, {"PWD": "/work"}, ValueError, "name the working directory with cwd"),
    ("/work", {"PWD": "/work"}, ValueError, "name the working directory with cwd"),
]


def _entries(provider: SyncProvider) -> dict[str, Callable[..., Any]]:
    module = with_nonce(cat_module())
    mounts = [Mount(provider, "/")]
    return {
        "run": lambda **kw: wasiverse.run("python", ["-c", "1"], mounts=mounts, **kw),
        "run_async": lambda **kw: asyncio.run(
            wasiverse.run_async("python", ["-c", "1"], mounts=mounts, **kw)
        ),
        "run_wasm": lambda **kw: wasiverse.run_wasm(module, mounts=mounts, **kw),
        "run_wasm_async": lambda **kw: asyncio.run(
            wasiverse.run_wasm_async(module, mounts=mounts, **kw)
        ),
        "Session": lambda **kw: wasiverse.open_session("python", mounts=mounts, **kw),
    }


ENTRIES = ["run", "run_async", "run_wasm", "run_wasm_async", "Session"]


class _Reached(Exception):
    """A spy on the path that resolves, compiles or loads a module was called."""


@pytest.fixture
def module_work(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Spy on each call that finds the guest's files, compiles a module or loads one: a run's
    start at the front door (a stored module's compile among them), a session's opening and a
    snapshot's making. Each records its name and raises, so a run that reaches one cannot go
    on, whatever ran before it."""
    from wasiverse import _run

    reached: list[str] = []

    def spy(name: str) -> Callable[..., Any]:
        def called(*args: Any, **kwargs: Any) -> Any:
            reached.append(name)
            raise _Reached(name)

        return called

    monkeypatch.setattr(_run, "start", spy("front door start"))
    monkeypatch.setattr(_run, "open_session", spy("front door session"))
    monkeypatch.setattr(_run, "make_snapshot", spy("front door snapshot"))
    return reached


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize(("cwd", "env", "exc", "words"), REFUSED)
def test_each_bad_cwd_is_refused_with_no_call_and_no_module(
    entry: str,
    cwd: Any,
    env: dict[str, str] | None,
    exc: type[Exception],
    words: str,
    request: pytest.FixtureRequest,
) -> None:
    """A `cwd` of the wrong kind is Python's refusal, made before the front door is called. A
    value the front door does not allow is its refusal, made before it loads or compiles any
    module, so the spies stay off for those: the call must reach the front door."""
    reached = request.getfixturevalue("module_work") if exc is TypeError else []
    provider = SyncProvider({"/work/data.txt": b"abc\n"})
    before = wasiverse.stats()
    with pytest.raises(exc, match=words) as refused:
        _entries(provider)[entry](cwd=cwd, env=env)
    after = wasiverse.stats()
    assert type(refused.value) is exc
    assert reached == []
    assert provider.calls == []
    assert (after["compiled"], after["loaded_from_cache"]) == (
        before["compiled"],
        before["loaded_from_cache"],
    )


@pytest.mark.parametrize("entry", ENTRIES)
def test_the_spies_sit_on_the_path_an_accepted_cwd_takes(
    entry: str, module_work: list[str]
) -> None:
    provider = SyncProvider({"/work/data.txt": b"abc\n"})
    with pytest.raises(_Reached):
        _entries(provider)[entry](cwd="/work")
    assert len(module_work) == 1, module_work


def test_the_counters_do_see_a_stored_module_compiled() -> None:
    before = wasiverse.stats()["compiled"]
    wasiverse.run_wasm(with_nonce(cat_module()))
    assert wasiverse.stats()["compiled"] == before + 1


def test_the_reserved_runtime_path_is_refused_for_python() -> None:
    before = wasiverse.stats()
    with pytest.raises(ValueError) as refused:
        wasiverse.run("python", ["-c", "1"], root=True, cwd="/usr/local/lib")
    after = wasiverse.stats()
    assert str(refused.value) == (
        "mounting the library of 'python' failed: sandbox path '/usr/local/lib' is reserved "
        "for Python's library (/usr/local/lib)"
    )
    assert (after["compiled"], after["loaded_from_cache"]) == (
        before["compiled"],
        before["loaded_from_cache"],
    )


MAKERS = {
    "make_snapshot": lambda **kw: wasiverse.make_snapshot("python", "x = 1", **kw),
    "make_snapshot of packages": lambda **kw: wasiverse.make_snapshot(
        "python", packages=True, **kw
    ),
}


@pytest.mark.parametrize("maker", list(MAKERS))
def test_the_snapshot_makers_refuse_pwd(maker: str) -> None:
    """The front door refuses `PWD` before it reads a package or loads a module."""
    before = wasiverse.stats()
    with pytest.raises(ValueError) as refused:
        MAKERS[maker](env={"PWD": "/work"})
    after = wasiverse.stats()
    assert type(refused.value) is ValueError
    assert str(refused.value) == "env must not set PWD; name the working directory with cwd"
    assert (after["compiled"], after["loaded_from_cache"]) == (
        before["compiled"],
        before["loaded_from_cache"],
    )
    assert (after["snapshots_made"], after["sessions_open"]) == (
        before["snapshots_made"],
        before["sessions_open"],
    )


@pytest.mark.parametrize("maker", list(MAKERS))
def test_the_spies_sit_on_the_path_a_snapshot_maker_takes(
    maker: str, module_work: list[str]
) -> None:
    with pytest.raises(_Reached):
        MAKERS[maker](env={"HOME_ALIKE": "/work"})
    assert module_work == ["front door snapshot"]


# Criterion 6: a session's directory is set once, at its opening.


def test_a_session_keeps_its_directory_across_turns_and_checkpoints(
    python_from_this_tree: Path,
) -> None:
    provider = SyncProvider({"/work/data.txt": b"abc", "/work/sub/x": b""})
    mounts = [Mount(provider, "/")]
    where = "import os; print(os.getcwd(), os.environ['PWD'])"
    with wasiverse.open_session("python", mounts=mounts, cwd="/work") as s:
        assert s.run("print(open('data.txt').read())").stdout == b"abc\n"
        assert provider.calls[0] == ("stat", "/work")
        assert s.run("import os; os.chdir('sub')").exit_code == 0
        assert s.run(where).stdout == b"/work/sub /work\n"
        image = s.snapshot()
    with wasiverse.open_session("python", mounts=mounts, snapshot=image) as restored:
        assert restored.run("import os; print(os.getcwd())").stdout == b"/work/sub\n"
    with wasiverse.open_session("python", mounts=mounts, snapshot=image, cwd="/") as at_root:
        assert at_root.run("import os; print(os.getcwd())").stdout == b"/\n"


def test_a_session_on_a_missing_folder_ends_at_its_first_run(python_from_this_tree: Path) -> None:
    provider = SyncProvider({"/work/data.txt": b"abc"})
    s = wasiverse.open_session("python", mounts=[Mount(provider, "/")], cwd="/nowhere")
    with pytest.raises(wasiverse.SessionEnded) as caught:
        s.run("open('/work/data.txt').read()")
    reason = "wasiverse: cannot enter working directory /nowhere: No such file or directory"
    assert caught.value.reason == reason
    assert s.ended_reason == reason
    assert provider.calls == [("stat", "/nowhere")]  # the turn's code never ran
    with pytest.raises(wasiverse.SessionEnded):
        s.run("1")


@pytest.mark.parametrize("first", [True, False], ids=["first-turn", "later-turn"])
def test_a_turn_that_exits_125_is_not_taken_for_the_step(
    artifacts_ready: Path, first: bool
) -> None:
    provider = SyncProvider({"/work/data.txt": b"abc"})
    with wasiverse.open_session("python", mounts=[Mount(provider, "/")], cwd="/work") as s:
        if not first:
            assert s.run("1").exit_code == 0
        # The line names another directory in the first turn, and the session's own in a later.
        named = "/elsewhere" if first else "/work"
        line = f"wasiverse: cannot enter working directory {named}: No such file or directory"
        done = s.run(f"import sys; sys.stderr.write({line + chr(10)!r}); exit(125)")
        assert done.exit_code == 125
        assert s.ended_reason == "quit"


# Criterion 7: a stored module is given PWD and nothing more.


def test_a_stored_module_that_reads_pwd_enters_it_and_one_that_does_not_stays_at_root() -> None:
    require_built_guest("utils", ("wasiverse-utils.wasm",), GUESTS)
    utils = GUESTS / "wasiverse-utils.wasm"
    files = {"/work/data.txt": b"abc\n", "/data.txt": b"root\n"}
    reads_pwd = SyncProvider(files)
    entered = wasiverse.run_wasm(
        utils, ["rev", "data.txt"], mounts=[Mount(reads_pwd, "/")], cwd="/work"
    )
    assert entered.stdout == b"cba\n"
    assert reads_pwd.calls == [("stat", "/work"), ("read", "/work/data.txt")]
    ignores_pwd = SyncProvider(files)
    stays = wasiverse.run_wasm(cat_module(), mounts=[Mount(ignores_pwd, "/")], cwd="/work")
    assert stays.stdout == b"root\n"
    assert ("stat", "/work") not in ignores_pwd.calls
    printed = wasiverse.run_wasm(_env_print(), mounts=[Mount(ignores_pwd, "/")], cwd="/work")
    assert printed.stdout == b"PWD=/work\n"


# Criterion 9: nothing loads code from the working directory at start.

PLANTED = b"PLANTED"
PLANTS: dict[str, dict[str, bytes]] = {
    "python": {
        "sitecustomize.py": b"print('PLANTED')\n",
        "usercustomize.py": b"print('PLANTED')\n",
        "planted.pth": b"import sys; print('PLANTED')\n",
        "json.py": b"print('PLANTED')\n",
        "__main__.py": b"print('PLANTED')\n",
        "pyvenv.cfg": b"home = /work\n",
    },
    "perl": {
        "strict.pm": b"print qq(PLANTED\\n); 1;\n",
        "strict.pmc": b"print qq(PLANTED\\n); 1;\n",
        "warnings.pm": b"print qq(PLANTED\\n); 1;\n",
        "sitecustomize.pl": b"print qq(PLANTED\\n);\n",
        ".perldb": b"print qq(PLANTED\\n);\n",
    },
    "sqlite3": {".sqliterc": b"select 'PLANTED';\n"},
    "jq": {".jq": b'def planted: "PLANTED";\n'},
    "rg": {".ripgreprc": b"--replace=PLANTED\n"},
    "js": {
        "package.json": b'{"type": "module", "main": "index.js"}\n',
        "index.js": b"console.log('PLANTED');\n",
        "node_modules/x/index.js": b"console.log('PLANTED');\n",
    },
    "awk": {".awkrc": b'BEGIN { print "PLANTED" }\n'},
    "sed": {".sedrc": b"s/.*/PLANTED/\n"},
    "utils": {".revrc": b"PLANTED\n"},
}
# Each runs code that uses what a planted file would shadow, and reads nothing itself.
PLANT_RUNS = {
    "python": ("-c", "import json; print('ok')"),
    "perl": ("-e", "use strict; use warnings; print qq(ok\\n)"),
    "sqlite3": (":memory:", "select 'ok';"),
    "jq": ("-n", '"ok"'),
    "rg": ("ok", "-"),
    "js": ("-e", "console.log('ok')"),
    "awk": ('BEGIN { print "ok" }',),
    "sed": ("-n", "p"),
    "utils": (),
}


@pytest.mark.parametrize("v", VARIANTS, ids=IDS)
def test_no_program_loads_code_from_its_working_directory(v: Variant, catalog: Path) -> None:
    _needs_the_step(v)
    family = "python" if v.name.startswith("python") else "perl" if "perl" in v.name else v.name
    files = {f"/work/{name}": body for name, body in PLANTS[family].items()}
    provider = SyncProvider(files)
    stdin = b"ok\n" if family in ("rg", "sed") else b"ko\n" if family == "utils" else b""
    done = _start(
        v, PLANT_RUNS[family], catalog, mounts=[Mount(provider, "/")], cwd="/work", stdin=stdin
    )
    assert done.exit_code == 0, done.stderr
    assert PLANTED not in done.stdout + done.stderr
    assert b"ok" in done.stdout
    assert not [c for c in provider.calls if c[0] == "read" and c[1] in files], provider.calls


def test_the_planted_names_cover_all_nine() -> None:
    assert set(PLANTS) == set(PLANT_RUNS) == set(NINE)


# The provenance check the Python step tests rely on.


def test_a_python_set_from_other_start_recipes_skips_with_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The skip as a developer's machine takes it, also where CI turns it into a failure.
    monkeypatch.delenv(REQUIRE_TREE_SET, raising=False)
    staged = TEST_ARTIFACTS_DIR / "MANIFEST"
    built_here = [
        f"recipe {hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()} {rel}"
        for rel in PYTHON_START_RECIPES
    ]
    lines = built_here
    if staged.is_file() and python_set_predates_tree(staged) is None:
        lines = staged.read_text(encoding="utf-8").splitlines()  # the real format, whole
    same = tmp_path / "same" / "MANIFEST"
    same.parent.mkdir()
    same.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert python_set_predates_tree(same) is None
    other = tmp_path / "other" / "MANIFEST"
    other.parent.mkdir()
    bootstrap = PYTHON_START_RECIPES[0]
    changed = [
        f"recipe {'0' * 64} {bootstrap}" if line.endswith(" " + bootstrap) else line
        for line in lines
    ]
    other.write_text("\n".join(changed) + "\n", encoding="utf-8")
    with pytest.raises(pytest.skip.Exception) as skipped:
        require_python_from_this_tree(other)
    assert str(skipped.value) == (
        f"the staged Python set was built from another {bootstrap} than this tree's; "
        "a Python set built from this tree, staged in its place, runs this test"
    )


# With no other guest built, the Python variants still run and every other variant skips,
# naming its guest.


def test_with_no_other_guest_built_only_the_python_variants_run(
    python_from_this_tree: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The skip as a developer's machine takes it, also where the release turns it into a failure.
    monkeypatch.delenv(REQUIRE_BUILT_GUESTS, raising=False)
    empty = tmp_path / "no-guests"
    empty.mkdir()
    monkeypatch.setattr(sys.modules[__name__], "GUESTS", empty)
    ran, skipped = [], {}
    for v in VARIANTS:
        tmp = tmp_path / v.name
        tmp.mkdir()
        try:
            folder = _catalog_for(v, monkeypatch, tmp)
        except pytest.skip.Exception as skip:
            skipped[v.name] = (_guest(v), str(skip))
            continue
        provider = _provider(v)
        done = _start(v, v.read.argv, folder, mounts=[Mount(provider, "/")], cwd="/work")
        assert (done.exit_code, done.stdout) == (0, v.read.stdout), (v.name, done.stderr)
        ran.append(v.name)
    assert sorted(ran) == ["python", "python-import-path"]
    assert len(skipped) == len(VARIANTS) - 2 == 9
    for name, (guest, reason) in skipped.items():
        assert reason.startswith(f"the {guest} guest is not built: "), (name, reason)
