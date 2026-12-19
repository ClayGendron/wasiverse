"""Run unmodified legacy `tests/checks/` tests directly against the `wasiverse` engine.

Injects a `wasi_python` compatibility shim backed by `wasiverse` and routes `harness.guest.run`
through `wasiverse`'s Rust `SandboxEngine` (without editing a single byte in `src/` or `tests/`).

Usage:
    uv run --no-sync python tests_wasiverse/run_legacy_parity.py --fast
    uv run --no-sync python tests_wasiverse/run_legacy_parity.py --upstream
    uv run --no-sync python tests_wasiverse/run_legacy_parity.py tests/checks/test_v1_4_results.py
"""

from __future__ import annotations

import importlib.machinery
import itertools
import os
import sys
import types
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"

# Curated cross-section of real unmodified legacy `tests/checks/` node IDs spanning sealed
# isolation, hostile-guest containment, data stack, matplotlib, zip directory reader, end-of-call
# teardown, embedding, results, sessions, checkpointing, and starting-image snapshots.
FAST_LEGACY_NODES: tuple[str, ...] = (
    "tests/checks/test_v1_2_portable_and_sealed.py::test_guest_runs_here[snapshot]",
    "tests/checks/test_v1_2_hostile_guest.py::test_a_read_only_grant_refuses_every_write[snapshot]",
    "tests/checks/test_v1_2_hostile_guest.py::test_nothing_is_writable_by_default[snapshot]",
    "tests/checks/test_v1_2_hostile_guest.py::test_a_call_that_raises_writes_nothing_back",
    "tests/checks/test_v1_2_hostile_guest.py::test_a_provider_fault_never_escapes[snapshot]",
    "tests/checks/test_v1_2_hostile_guest.py::test_a_write_half_fault_never_escapes[snapshot]",
    "tests/checks/test_v1_2_hostile_guest.py::test_a_writable_place_never_serves_the_import_path[snapshot]",
    "tests/checks/test_v1_2_hostile_guest.py::test_a_drive_prefixed_name_stays_in_its_folder[read-only-no-mount]",
    "tests/checks/test_v1_3_data_stack.py::test_numpy_and_pandas_are_builtin_at_manifest_versions[snapshot]",
    "tests/checks/test_v1_3_matplotlib.py::test_matplotlib_finds_its_data_through_the_runner",
    "tests/checks/test_v1_3_the_zips_directory.py::test_the_zip_reader_is_ours_from_the_first_import[snapshot]",
    "tests/checks/test_v1_3_the_zips_directory.py::test_resources_read_as_zipfile_reads_them[snapshot]",
    "tests/checks/test_v1_3_upstream_suites.py::test_every_compiled_family_has_its_smoke_cover",
    "tests/checks/test_v1_3_upstream_suites.py::test_upstream_files_are_well_formed",
    "tests/checks/test_v1_4_the_end_of_a_call.py::test_a_failed_new_in_teardown_ends_as_native[snapshot]",
    "tests/checks/test_v1_4_embedding.py::test_door_without_a_host_says_so[snapshot]",
    "tests/checks/test_v1_4_embedding.py::test_door_round_trips_bytes_through_a_host[snapshot]",
    "tests/checks/test_v1_4_embedding.py::test_run_returns_the_exit_code[snapshot]",
    "tests/checks/test_v1_4_embedding.py::test_run_reads_argv_and_environment_each_call[snapshot]",
    "tests/checks/test_v1_4_embedding.py::test_main_starts_as_native[snapshot]",
    "tests/checks/test_v1_4_embedding.py::test_uncaught_errors_print_as_native[snapshot]",
    "tests/checks/test_v1_4_embedding.py::test_runner_runs_a_program_in_one_call",
    "tests/checks/test_v1_4_embedding.py::test_runner_binds_a_host",
    "tests/checks/test_v1_4_embedding.py::test_runner_stops_a_runaway_guest_by_fuel",
    "tests/checks/test_v1_4_embedding.py::test_runner_caps_memory",
    "tests/checks/test_v1_4_embedding.py::test_a_writable_mount_serves_writes[snapshot]",
    "tests/checks/test_v1_4_embedding.py::test_a_mount_at_the_root[snapshot]",
    "tests/checks/test_v1_4_embedding.py::test_a_write_halfs_raised_oserror_is_a_refusal",
    "tests/checks/test_v1_4_embedding.py::test_cancelling_run_async_cancels_an_async_tool",
    "tests/checks/test_v1_4_embedding.py::test_cancelling_an_async_call_during_a_tool_call",
    "tests/checks/test_v1_4_embedding.py::test_a_gate_that_allows_late_runs_no_tool[timeout]",
    "tests/checks/test_v1_4_results.py::test_a_c_programs_last_expression_is_its_value",
    "tests/checks/test_v1_4_results.py::test_a_display_falls_between_two_prints",
    "tests/checks/test_v1_4_results.py::test_figures_are_sent_at_show_and_at_the_end_of_a_cell",
    "tests/checks/test_v1_4_results.py::test_without_results_stdout_is_todays",
    "tests/checks/test_v1_4_sessions.py::test_state_crosses_turns",
    "tests/checks/test_v1_4_sessions.py::test_the_last_expression_is_echoed",
    "tests/checks/test_v1_4_sessions.py::test_an_exception_or_an_exit_keeps_the_session",
    "tests/checks/test_v1_4_sessions.py::test_os_exit_and_a_trap_end_the_session",
    "tests/checks/test_v1_4_sessions.py::test_sessions_share_nothing",
    "tests/checks/test_v1_4_sessions.py::test_per_turn_limits_are_per_turn",
    "tests/checks/test_v1_4_sessions.py::test_close_runs_python_shutdown",
    "tests/checks/test_v1_4_sessions.py::test_mounts_and_grants_across_turns",
    "tests/checks/test_v1_4_checkpoint.py::test_names_a_frame_and_a_model_carry_to_every_start",
    "tests/checks/test_v1_4_checkpoint.py::test_an_open_file_is_refused_and_the_session_goes_on",
    "tests/checks/test_v1_4_starting_image.py::test_a_snapshot_saved_and_loaded_runs",
    "tests/checks/test_v1_4_starting_image.py::test_a_session_starts_from_a_snapshot",
)

_RUN_IDS = itertools.count()

# wasi_python's `run`, `run_async`, `packages` and `Session` mean Python and take no program's
# name; wasiverse's take the program's name first. The legacy checks call the first form, so the
# shim turns it into the second.
_LEGACY_RUN_SOURCE = """
import os as _os
from dataclasses import dataclass as _dataclass
from pathlib import Path as _Path

import wasiverse as _wasiverse


@_dataclass(frozen=True)
class Artifacts:
    snapshot: _Path
    plain: _Path
    stdlib_zip: _Path
    manifest: _Path


def artifact_dir():
    # The staged Python set: the folder the artifacts variable names, as the checks stage it.
    found = _os.environ.get("WASI_PYTHON_ARTIFACTS") or _os.environ.get("WASIVERSE_STORE")
    if not found or not (_Path(found) / "MANIFEST").is_file():
        raise _wasiverse.NotDownloaded(f"no staged Python set in {found!r}")
    return _Path(found).resolve()


def artifacts():
    d = artifact_dir()
    return Artifacts(
        d / "python-snapshot.wasm", d / "python.wasm", d / "python-stdlib.zip", d / "MANIFEST"
    )

ArtifactsMissing = _wasiverse.NotDownloaded
NotInstalled = _wasiverse.NotDownloaded
DeterminismConfig = _wasiverse.Determinism

# wasi_python's keyword arguments, by the name wasiverse gives each.
_OLD_KEYWORDS = {
    "fuel": "max_fuel",
    "deadline_s": "timeout_s",
    "memory_bytes": "max_memory_bytes",
    "output_bytes": "max_output_bytes",
    "host": "on_host_call",
    "max_tool_calls": "max_tool_requests",
    "max_host_request_bytes": "max_host_call_bytes",
    "idle_s": "idle_timeout_s",
    "shutdown_s": "shutdown_timeout_s",
    "allow_host_door": "allow_host_call",
}

# The words wasi_python says for a stop, a session's end and a failed snapshot, where
# wasiverse's differ. A tool call's own outcome keeps its word: it is not here.
_OLD_STOP_WORDS = {"timeout": "deadline"}
_OLD_SNAPSHOT_REASONS = {"timeout": "deadline", "stopped": "trapped"}
_OLD_ORIGIN_KINDS = {"session": "checkpoint", "code": "prelude"}


def _renamed(kwargs):
    # A keyword in wasi_python's name, under wasiverse's.
    return {_OLD_KEYWORDS.get(k, k): v for k, v in kwargs.items()}


class Mount(_wasiverse.Mount):
    # wasi_python names the mount's files `provider`, by position or by keyword.
    def __init__(self, source=None, sandbox_path=None, writable=False, *, provider=None):
        given = provider if provider is not None else source
        super().__init__(given, sandbox_path, writable=writable)


HandleMount = Mount


def _old_name(cls, old, new, words=None):
    # A read-only alias, in wasi_python's name, of a field wasiverse names otherwise.
    if old in cls.__dict__:
        return

    def get(self):
        value = getattr(self, new)
        return words.get(value, value) if words else value

    setattr(cls, old, property(get))


def _old_reason(cls, words):
    # An exception's `reason` in wasi_python's word.
    if getattr(cls, "_wasi_python_reasons", False):
        return
    made = cls.__init__

    def __init__(self, *args, **kwargs):
        made(self, *args, **kwargs)
        self.reason = words.get(self.reason, self.reason)

    cls.__init__ = __init__
    cls._wasi_python_reasons = True


def _old_truncated():
    # wasi_python named a display cut or refused in `truncated`, as "displays"; wasiverse says
    # it in `displays_truncated`. Each result is built in one place, so the old word is added
    # there.
    import dataclasses

    from wasiverse import _run

    made = _run.completed
    if getattr(made, "_wasi_python_truncated", False):
        return

    def completed(out, dispatch):
        done = made(out, dispatch)
        if done.displays_truncated and "displays" not in done.truncated:
            done = dataclasses.replace(done, truncated=(*done.truncated, "displays"))
        return done

    completed._wasi_python_truncated = True
    _run.completed = completed


def _install_old_names():
    import wasiverse.tools as _tools

    _old_truncated()
    _old_name(_wasiverse.Completed, "trapped", "stopped", _OLD_STOP_WORDS)
    _old_name(_wasiverse.Completed, "image_sha256", "snapshot_memory_sha256")
    for old, new in (
        ("prelude", "code"),
        ("prelude_sha256", "code_sha256"),
        ("prelude_fuel", "code_fuel_used"),
        ("image_bytes", "memory_bytes"),
        ("image_sha256", "memory_sha256"),
        ("guest_paths", "sandbox_paths"),
        ("snapshot_sha256", "wasm_sha256"),
        ("stdlib_zip_sha256", "library_sha256"),
        ("wasi_python", "wasiverse_version"),
        ("parent_sha256", "parent_memory_sha256"),
    ):
        _old_name(_wasiverse.SnapshotOrigin, old, new)
    _old_name(_wasiverse.SnapshotOrigin, "kind", "made_from", _OLD_ORIGIN_KINDS)
    _old_name(_wasiverse.Session, "ended", "ended_reason", _OLD_STOP_WORDS)
    _old_name(_wasiverse.OutputChunk, "cut", "truncated")
    _old_name(_wasiverse.Program, "installed", "downloaded")
    _old_name(_wasiverse.Program, "licence", "license")
    _old_name(_wasiverse.Mount, "provider", "source")
    _old_name(_tools.ToolRecord, "frames", "requests")
    _old_reason(_wasiverse.SnapshotFailed, _OLD_SNAPSHOT_REASONS)
    _old_reason(_wasiverse.SessionEnded, _OLD_STOP_WORDS)
    if not hasattr(_tools, "PROTOCOL"):
        _tools.PROTOCOL = _tools.PROTOCOL_VERSION


_install_old_names()

# The process's counters, in wasi_python's names.
_OLD_STATS = {
    "loaded_from_cache": "loaded",
    "written_to_cache": "written",
    "snapshot_starts": "snapshots_restored",
}


def stats():
    return {_OLD_STATS.get(k, k): v for k, v in _wasiverse.stats().items()}


def _refused_at_the_front_door(bound):
    # Start the call and end it before its first step: the front door refuses a bad call when
    # it starts, before any work, and a call it takes runs nothing here.
    from wasiverse import _run

    params = _run.call_params(bound)
    call = _run.front_call(_run.check_run(params, asynchronous=False), params)
    try:
        _run.start(call).close()
    finally:
        call.answers.close()


def _legacy(fn, args, kwargs):
    # wasi_python's calls name the Python set's files, its plain binary and a cache folder.
    # wasiverse runs the one Python set its store holds, from its snapshot: a set named by its
    # files must be that set, and the plain binary is no longer a choice.
    from wasiverse import _run
    from wasiverse._wasiverse import _bound

    kwargs = _renamed(kwargs)
    legacy = {k: kwargs.pop(k) for k in ("snapshot", "artifacts", "cache_dir") if k in kwargs}
    given = legacy.get("artifacts")
    if given is not None:
        try:
            other = given.snapshot.resolve() != artifacts().snapshot.resolve()
        except Exception:
            # wasi_python refused a bad call before it looked at the set. The set is this
            # shim's to look at, so a set that cannot be read waits for the front door's
            # own refusal of the call, which comes first when there is one.
            if fn is _wasiverse.run:
                _refused_at_the_front_door(_bound(fn, ("python", *args), dict(kwargs)))
            raise
        if other:
            raise NotImplementedError("wasiverse runs the Python set of its store alone")
    if legacy.get("snapshot") is False:
        raise NotImplementedError("wasiverse runs Python from its snapshot alone")
    snapshot = legacy.get("snapshot")
    if snapshot is not None and snapshot is not True:
        kwargs["snapshot"] = snapshot
    place = _run.Place(cache_dir=legacy.get("cache_dir"))
    return _run.call_params(_bound(fn, ("python", *args), kwargs), place)


def _own_module(argv, found, kwargs):
    # A module of the check's own, named as a Python set's plain binary, runs as `run_wasm`
    # runs a module of the caller's: the folders a Python run is given (its library, and an
    # empty HOME unless the root is private) are granted by hand, and removed after.
    import os
    import shutil
    import tempfile
    from pathlib import Path

    made = [Path(tempfile.mkdtemp(prefix="wv-lib-"))]
    try:
        os.link(found.stdlib_zip, made[0] / found.stdlib_zip.name)
    except OSError:
        shutil.copyfile(found.stdlib_zip, made[0] / found.stdlib_zip.name)
    grants = [_wasiverse.Grant(str(made[0]), "/usr/local/lib"), *kwargs.pop("grants", ())]
    if kwargs.get("root") is not True:
        made.append(Path(tempfile.mkdtemp(prefix="wv-home-")))
        grants.append(_wasiverse.Grant(str(made[1]), f"/tmp/.home-{made[1].name}", writable=True))
    try:
        return _wasiverse.run_wasm(
            str(found.plain), ["/usr/local/bin/python.wasm", *argv], entrypoint="reactor",
            allow_host_call=True, grants=grants, **kwargs,
        )
    finally:
        for d in made:
            shutil.rmtree(d, ignore_errors=True)


def run(argv, **kwargs):
    from wasiverse import _runner

    found = kwargs.get("artifacts")
    if found is not None and kwargs.get("snapshot") is False:
        if found.plain.resolve() != artifacts().plain.resolve():
            kwargs = _renamed(kwargs)
            for k in ("artifacts", "snapshot", "cache_dir"):
                kwargs.pop(k, None)
            return _own_module(list(argv), found, kwargs)
    return _runner._run_sync_impl(_legacy(_wasiverse.run, (argv,), kwargs))


async def run_async(argv, **kwargs):
    from wasiverse import _runner

    params = _legacy(_wasiverse.run_async, (argv,), kwargs)
    executor = params.pop("executor")
    return await _runner._run_async_impl(params, executor)


def packages(artifacts=None):
    return _wasiverse.packages("python")


def make_snapshot(code, **kwargs):
    return _wasiverse.make_snapshot("python", code, **_renamed(kwargs))


def make_package_snapshot(packages=None, **kwargs):
    wanted = True if packages is None else packages
    return _wasiverse.make_snapshot("python", packages=wanted, **_renamed(kwargs))


class Session(_wasiverse.Session):
    def __init__(self, **kwargs):
        self._init_from_params(_legacy(_wasiverse.open_session, (), kwargs))

    def run(self, code, **kwargs):
        return super().run(code, **_renamed(kwargs))

    async def run_async(self, code, **kwargs):
        return await super().run_async(code, **_renamed(kwargs))

    def checkpoint(self):
        return self.snapshot()
"""

# The words wasi_python says for a stop where wasiverse's differ, for the guest driver below.
_OLD_STOP_WORDS = {"timeout": "deadline"}


def install_wasi_python_shim() -> None:
    """Bind `wasi_python` and submodules in `sys.modules` directly onto `wasiverse`."""
    import wasiverse
    import wasiverse._process as wv_process
    import wasiverse.cli as wv_cli
    import wasiverse.tools as wv_tools

    shim = types.ModuleType("wasi_python")
    shim.__doc__ = "Compatibility shim routing legacy `wasi_python` calls onto `wasiverse`."
    shim.__path__ = []
    # A package as the import system knows one: a traceback for a missing submodule asks the
    # parent's spec for its resources, and a module with no spec fails that question.
    shim.__spec__ = importlib.machinery.ModuleSpec("wasi_python", None, is_package=True)
    shim.__all__ = list(wasiverse.__all__)
    for name in wasiverse.__all__:
        setattr(shim, name, getattr(wasiverse, name))
    # Compiled without this file's future imports: with them the shim's dataclass would look
    # its string annotations up in a module that is not in sys.modules yet.
    source = compile(_LEGACY_RUN_SOURCE, "<wasi_python shim>", "exec", dont_inherit=True)
    exec(source, shim.__dict__)
    shim.tools = wv_tools  # type: ignore[attr-defined]
    shim.cli = wv_cli  # type: ignore[attr-defined]
    shim.runner = shim  # type: ignore[attr-defined]
    shim._process = wv_process  # type: ignore[attr-defined]
    sys.modules["wasi_python"] = shim
    sys.modules["wasi_python.tools"] = wv_tools
    sys.modules["wasi_python.cli"] = wv_cli
    sys.modules["wasi_python.runner"] = shim
    sys.modules["wasi_python._process"] = wv_process


def _write_subprocess_shim_package(parent: Path) -> Path:
    """Materialize a temporary `wasi_python` shim package delegating to `wasiverse`."""
    pkg = parent / "wasi_python"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        "from wasiverse import *  # noqa: F403\n"
        "from wasiverse import __all__ as __all__\n"
        "from wasiverse import _process as _process\n"
        "from wasiverse import cli as cli\n"
        "from wasiverse import tools as tools\n"
        "import sys as _sys\n"
        "runner = _sys.modules[__name__]\n" + _LEGACY_RUN_SOURCE,
        encoding="utf-8",
    )
    (pkg / "tools.py").write_text(
        "from wasiverse.tools import *  # noqa: F403\n"
        "from wasiverse.tools import PROTOCOL_VERSION as PROTOCOL\n"
        "from wasiverse.tools import __all__ as __all__\n",
        encoding="utf-8",
    )
    (pkg / "cli.py").write_text(
        "from wasiverse.cli import *  # noqa: F403\nfrom wasiverse.cli import main as main\n",
        encoding="utf-8",
    )
    (pkg / "runner.py").write_text(
        "from wasiverse import *  # noqa: F403\nfrom wasiverse import __all__ as __all__\n"
        + _LEGACY_RUN_SOURCE,
        encoding="utf-8",
    )
    (pkg / "_process.py").write_text(
        "from wasiverse._process import *  # noqa: F403\n",
        encoding="utf-8",
    )
    (pkg / "__main__.py").write_text(
        "from wasiverse.cli import main\nraise SystemExit(main())\n",
        encoding="utf-8",
    )
    return parent


def install_guest_driver_shim() -> None:
    """Route `harness.guest.run` through wasiverse's front door: the Python set's snapshot as
    `wasiverse.run` runs it, and any other module, the plain binary among them, as `run_wasm`
    runs a module of the caller's own."""
    if str(TESTS_DIR) not in sys.path:
        sys.path.insert(0, str(TESTS_DIR))

    import wasiverse
    from wasiverse import _drive, _run, _wasm_run
    from wasiverse._wasiverse import _bound

    from harness import guest as legacy_guest
    from harness import litter

    def _drive_to_end(call: Any) -> dict[str, Any]:
        # The front door's own output, whose peak memory the public `Completed` does not carry.
        run = _run.start(call)
        try:
            return _drive.drive_sync(run, call.answers, cancel=None)
        finally:
            call.answers.close()
            run.close()

    def _runs_the_snapshot(
        wasm_path: Path,
        stdlib: Path | None,
        root_writable: bool,
        preopens: list[tuple[str, Path, bool]] | None,
    ) -> bool:
        if not root_writable or stdlib is None:
            return False
        for guest_path, _, _ in preopens or ():
            if guest_path == "/usr/local/lib" or guest_path.startswith("/usr/local/lib/"):
                return False
        try:
            found = sys.modules["wasi_python"].artifacts()
        except wasiverse.NotDownloaded:
            return False
        return (
            stdlib.resolve() == found.stdlib_zip.resolve() and wasm_path == found.snapshot.resolve()
        )

    def _watched(
        root: Path,
        root_writable: bool,
        preopens: list[tuple[str, Path, bool]] | None,
        preopens_first: bool,
    ) -> list[tuple[str, str, bool]]:
        # The folders a run is given, as (host folder, guest path, writable): a file a desktop
        # process drops into one changes what the guest lists and its fuel, so the run is
        # refused and named instead of measured.
        top = (str(root), "/", root_writable)
        extra = [(str(host_dir), guest_path, w) for guest_path, host_dir, w in preopens or ()]
        return [*extra, top] if preopens_first else [top, *extra]

    def _stdlib_grants(
        base: Path,
        root: Path,
        workdir: Path,
        stdlib: Path | None,
        python_version: str | None,
        mpl_data: bool,
    ) -> list[tuple[str, str, bool]]:
        if stdlib is None:
            return []
        if python_version is None:
            raise ValueError("a stdlib needs the python version that names it")
        (root / "usr" / "local" / "lib").mkdir(parents=True, exist_ok=True)
        lib_dir = base / "lib"
        lib_dir.mkdir(parents=True, exist_ok=True)
        dest_name = legacy_guest.stdlib_name(python_version, stdlib)
        # The stdlib is placed as the checks' own driver places it, with an inode of its own:
        # a hard link would share the set's file, and the program would see its link count.
        legacy_guest._place(stdlib, lib_dir / dest_name)
        out = [(str(lib_dir), "/usr/local/lib", False)]
        if mpl_data and stdlib.is_file():
            mpl_dir = legacy_guest.mpl_data_dir(stdlib, workdir)
            out.append((str(mpl_dir), f"/usr/local/lib/{dest_name}/matplotlib/mpl-data", False))
        return out

    def _read_only_tops(
        root: Path, granted: list[tuple[str, str, bool]]
    ) -> list[tuple[str, str, bool]]:
        # The folders at the top of a root, each as a read-only grant, but one a grant of the
        # run's own already serves. A file at the top has no folder to grant, so it is refused
        # by name instead of left out.
        taken = {guest_path for _, guest_path, _ in granted}
        out = []
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                raise NotImplementedError(
                    f"a read-only root's own file {entry.name!r} is served by no grant"
                )
            if f"/{entry.name}" not in taken:
                out.append((str(entry), f"/{entry.name}", False))
        return out

    def _wasiverse_guest_run(
        wasm: Path,
        argv: list[str],
        *,
        workdir: Path,
        python_version: str | None = None,
        stdlib: Path | None = None,
        files: Mapping[str, bytes | str] | None = None,
        env: Mapping[str, str] | None = None,
        host: Callable[[bytes], bytes] | None = None,
        fuel: int = legacy_guest.DEFAULT_FUEL,
        preopens: list[tuple[str, Path, bool]] | None = None,
        preopens_first: bool = False,
        mpl_data: bool = False,
        own: Any = None,
        measured: bool = True,
        host_roots: Sequence[Path] = (),
        clock_step_ns: int = legacy_guest.CLOCK_STEP_NS,
        root_writable: bool = True,
        image: bytes | None = None,
        memory_limit: int | None = None,
    ) -> Any:
        del own, measured, host_roots
        if image is not None:
            raise NotImplementedError("the front door starts no module from raw memory bytes")
        base = workdir / f"wv-run-{next(_RUN_IDS)}"
        root = base / "root"
        root.mkdir(parents=True, exist_ok=True)
        for guest_path, content in (files or {}).items():
            dest = root / guest_path.lstrip("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content.encode() if isinstance(content, str) else content)

        det = wasiverse.Determinism(
            seed=b"\x00" * 32,
            realtime_start_ns=legacy_guest.REALTIME_START_NS,
            monotonic_start_ns=0,
            tick_per_call_ns=clock_step_ns,
            sort_readdir=True,
            # The checks' own driver let a file's times, device and link count show: a time the
            # program sets with utime reads back, and a second hard link counts. One fixed time
            # and one link for every file would hide both.
            normalize_filestat=False,
        )
        wasm_path = Path(wasm).resolve()
        caller_grants = [
            wasiverse.Grant(str(host_dir), guest_path, writable=writable)
            for guest_path, host_dir, writable in (preopens or ())
        ]
        common: dict[str, Any] = {
            "env": dict(sorted((env or {}).items())),
            "on_host_call": host,
            "max_fuel": fuel,
            "timeout_s": None,
            # The checks' own driver caps memory only when asked, and the suites' expected
            # outcomes were measured with wasm32's own bound: no limit is passed as none.
            "max_memory_bytes": memory_limit,
            "max_output_bytes": None,
            "max_file_calls": None,
            "max_host_call_bytes": 16 * 1024 * 1024,
            "max_open_files": 4096,
            "determinism": det,
        }
        caller_tops = [(str(h), g, w) for g, h, w in (preopens or ())]
        # A writable root is given a tmp folder, which the checks' own driver never made: one
        # the run leaves empty is removed after it.
        had_tmp = (root / "tmp").exists()
        snapshot = _runs_the_snapshot(wasm_path, stdlib, root_writable, preopens)
        if snapshot:
            runtime: list[tuple[str, str, bool]] = []
            p = _run.call_params(
                _bound(
                    wasiverse.run,
                    ("python", argv),
                    {"root": str(root), "grants": caller_grants, **common},
                )
            )
            call = _run.front_call(_run.check_run(p, asynchronous=False), p)
        else:
            runtime = _stdlib_grants(base, root, workdir, stdlib, python_version, mpl_data)
            # A root is writable or absent, so a read-only root is no root and a read-only
            # grant of each folder it holds.
            tops = [] if root_writable else _read_only_tops(root, runtime + caller_tops)
            p = _bound(
                wasiverse.run_wasm,
                (str(wasm_path), [legacy_guest.ARGV0, *argv]),
                {
                    "entrypoint": "reactor",
                    "root": str(root) if root_writable else False,
                    "grants": [wasiverse.Grant(h, g, writable=w) for h, g, w in tops + runtime]
                    + caller_grants,
                    "allow_host_call": True,
                    **common,
                },
            )
            call = _wasm_run.wasm_call(_wasm_run._check_wasm_call(p, asynchronous=False), p)
        watch = litter.Watch([*runtime, *_watched(root, root_writable, preopens, preopens_first)])
        out = _drive_to_end(call)
        if not had_tmp and (root / "tmp").is_dir():
            try:
                (root / "tmp").rmdir()
            except OSError:
                pass
        trapped = _OLD_STOP_WORDS.get(out.get("stopped"), out.get("stopped"))
        exit_code = None if trapped == "out of fuel" else out.get("exit_code")
        result = legacy_guest.Result(
            exit_code=exit_code,
            stdout=bytes(out.get("stdout", b"")),
            stderr=bytes(out.get("stderr", b"")),
            trapped=trapped,
            fuel=int(out.get("fuel_used") or 0),
            root=root,
            trap_cause=trapped,
            memory_size=int(out.get("peak_memory_bytes") or 0),
        )
        watch.after()
        return result

    legacy_guest.run = _wasiverse_guest_run  # type: ignore[assignment]


UPSTREAM_RELEASE_FILES: tuple[str, ...] = (
    "tests/checks/test_v1_3_upstream_suites.py",
    "tests/checks/test_v1_3_data_stack.py",
    "tests/checks/test_v1_3_default_profile.py",
    "tests/checks/test_v1_3_drawing.py",
    "tests/checks/test_v1_3_lxml.py",
    "tests/checks/test_v1_3_matplotlib.py",
    "tests/checks/test_v1_3_regex.py",
    "tests/checks/test_v1_3_rust.py",
    "tests/checks/test_v1_3_scipy.py",
    "tests/checks/test_v1_3_the_zips_directory.py",
)

UPSTREAM_META_NODES: tuple[str, ...] = (
    "tests/checks/test_v1_3_upstream_suites.py::test_every_compiled_family_has_its_smoke_cover",
    "tests/checks/test_v1_3_upstream_suites.py::test_upstream_files_are_well_formed",
)

LEGACY_V12_V14_SHARD_FILES: dict[str, tuple[str, ...]] = {
    "legacy-v14-core": (
        "tests/checks/test_v1_2_portable_and_sealed.py",
        "tests/checks/test_v1_4_results.py",
        "tests/checks/test_v1_4_checkpoint.py",
        "tests/checks/test_v1_4_starting_image.py",
        "tests/checks/test_v1_4_sessions.py",
    ),
    "legacy-v14-teardown": ("tests/checks/test_v1_4_the_end_of_a_call.py",),
    "legacy-v14-embedding": ("tests/checks/test_v1_4_embedding.py",),
    "legacy-v12-hostile": ("tests/checks/test_v1_2_hostile_guest.py",),
}


def legacy_excluded_matchers() -> tuple[frozenset[str], tuple[str, ...]]:
    """Return exact node IDs and prefixes marked legacy_runner_internal in parity_map.toml."""
    import tomllib

    doc = tomllib.loads((Path(__file__).resolve().parent / "parity_map.toml").read_text("utf-8"))
    nodes: set[str] = set()
    prefixes: list[str] = []
    for entry in doc["mappings"]:
        if entry["category"] != "legacy_runner_internal":
            continue
        if "node" in entry:
            nodes.add(str(entry["node"]))
        elif "prefix" in entry:
            prefixes.append(str(entry["prefix"]))
    return frozenset(nodes), tuple(prefixes)


def legacy_shard_nodes(shard_name: str) -> list[str]:
    """Return all runnable unmodified legacy node IDs for a `legacy-*` Stage-2 shard."""
    import json

    files = LEGACY_V12_V14_SHARD_FILES[shard_name]
    accepted_path = REPO_ROOT.joinpath("context", "progress", "accepted.json")
    accepted = sorted(json.loads(accepted_path.read_text(encoding="utf-8"))["checks"])
    ex_nodes, ex_prefixes = legacy_excluded_matchers()
    out: list[str] = []
    for key in accepted:
        if not any(key.startswith(f"{f}::") for f in files):
            continue
        if key in ex_nodes or any(key.startswith(p) for p in ex_prefixes):
            continue
        out.append(key)
    return out


def excused_rows(files: Sequence[str]) -> tuple[frozenset[str], tuple[str, ...]]:
    """The parity map's excused rows that name a check of `files`: node ids, and prefixes."""
    nodes, prefixes = legacy_excluded_matchers()
    mine = tuple(f"{f}::" for f in files)
    return (
        frozenset(n for n in nodes if n.startswith(mine)),
        tuple(p for p in prefixes if p.startswith(mine)),
    )


def legacy_shard_excused(shard_name: str) -> tuple[list[str], list[str]]:
    """What the parity map excuses from a `legacy-*` shard: the accepted checks it leaves out,
    and the rows that name no accepted check, which are stale."""
    import json

    files = LEGACY_V12_V14_SHARD_FILES[shard_name]
    accepted_path = REPO_ROOT.joinpath("context", "progress", "accepted.json")
    accepted = sorted(json.loads(accepted_path.read_text(encoding="utf-8"))["checks"])
    nodes, prefixes = excused_rows(files)
    excused = [k for k in accepted if k in nodes or any(k.startswith(p) for p in prefixes)]
    stale = sorted(nodes - set(accepted))
    stale += [p for p in prefixes if not any(k.startswith(p) for k in accepted)]
    return excused, stale


def _say_excused(excused: Sequence[str], stale: Sequence[str], say: Callable[[str], None]) -> None:
    # An excused check is named, never left out in silence, and so is a row that names none.
    say(f"excused by the parity map: {len(excused)}")
    for node in excused:
        say(f"EXCUSED {node}")
    for row in stale:
        say(f"EXCUSED-MISSING {row}: the parity map excuses a check that does not exist")


def _collected(pytest_args: Sequence[str]) -> set[str]:
    """The checks a collection of `pytest_args` lists, read from a run of this file in a child
    process that collects and runs nothing."""
    import subprocess

    done = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--collect-only", "-q", *pytest_args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        line.strip()
        for line in done.stdout.splitlines()
        if line.startswith("tests/") and "::" in line
    }


def whole_file_excused(
    files: Sequence[str], selection: Sequence[str]
) -> tuple[list[str], list[str], list[str]]:
    """For a run of whole files narrowed by `selection`: pytest's own options that deselect
    every check of `files` the parity map excuses, the excused checks that are in this run's
    selection, and the stale rows. A row is stale when no check of that name is collected; a
    row by prefix is stale here, since only a row by check can be looked up by name. The judge
    refuses a plugin that is not its own, so the deselection is pytest's `--deselect`, which
    the judge counts as not selected."""
    nodes, prefixes = excused_rows(files)
    if not nodes and not prefixes:
        return [], [], []
    # One name that is not found ends a collection by name with nothing listed, so when the
    # names do not all come back each is looked up alone, and the stale ones are named.
    stale = sorted(nodes - _collected(sorted(nodes))) if nodes else []
    if stale:
        stale = [node for node in sorted(nodes) if node not in _collected([node])]
    stale += [f"{p} (a row by prefix; files run whole take a row for each check)" for p in prefixes]
    here = sorted(nodes & _collected([*selection, *files])) if nodes else []
    return [f"--deselect={node}" for node in sorted(nodes)], here, stale


def list_upstream_shards() -> list[str]:
    """Return every Stage-2 shard: upstream-meta, legacy v1.2/v1.4, upstream groups, and v1.3."""
    import tomllib

    shards_path = TESTS_DIR / "release_shards.toml"
    doc = tomllib.loads(shards_path.read_text(encoding="utf-8"))
    shards: dict[str, dict[str, Any]] = doc["shard"]
    selected: list[str] = ["upstream-meta", *LEGACY_V12_V14_SHARD_FILES]
    for name, cfg in shards.items():
        systems = set(cfg.get("systems") or ())
        if "groups" in cfg and (systems & {"linux", "release"}):
            selected.append(name)
        elif "linux" in systems and any("test_v1_3_" in f for f in (cfg.get("files") or ())):
            selected.append(name)
    return selected


_ALLOWED_CI_SKIPS: frozenset[tuple[str, str, str]] = frozenset(
    {
        (
            "tests.checks.test_v1_3_data_stack",
            "test_goldens_reproduce_under_the_pinned_oracle",
            "needs: oracle",
        ),
    }
)


def _check_junit_xml_fail_closed(xml_path: Path) -> int | None:
    """Parse JUnit XML counts and return exit code 1 if any disallowed skip/fail or 0 pass ran."""
    import xml.etree.ElementTree as ET

    if not xml_path.is_file():
        print(f"FAIL-CLOSED: missing JUnit XML report at {xml_path}", file=sys.stderr)
        return 1
    root = ET.fromstring(xml_path.read_text(encoding="utf-8"))
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    total = sum(int(s.attrib.get("tests", "0")) for s in suites)
    failures = sum(int(s.attrib.get("failures", "0")) for s in suites)
    errors = sum(int(s.attrib.get("errors", "0")) for s in suites)
    xfailed = 0
    allowed_skips = 0
    disallowed_skips: list[tuple[str, str, str]] = []
    for tc in root.iter("testcase"):
        sk = tc.find("skipped")
        if sk is None:
            continue
        skip_type = sk.attrib.get("type", "")
        msg = (sk.attrib.get("message") or (sk.text or "")).strip()
        if skip_type == "pytest.xfail":
            # Verified against tests/known_gaps.toml by the legacy judge plugin; an unapproved
            # xfail or wrong failure reason already turns into a failure in pytest.
            xfailed += 1
            continue
        cls = tc.attrib.get("classname", "")
        name = tc.attrib.get("name", "")
        if (cls, name, msg) in _ALLOWED_CI_SKIPS:
            allowed_skips += 1
            continue
        disallowed_skips.append((cls, name, msg))
    passed = total - failures - errors - xfailed - allowed_skips - len(disallowed_skips)
    if disallowed_skips or failures > 0 or errors > 0 or passed <= 0:
        for cls, name, msg in disallowed_skips[:10]:
            print(f"FAIL-CLOSED SKIPPED: {cls}::{name}: {msg}", file=sys.stderr)
        print(
            f"FAIL-CLOSED: total={total} passed={passed} xfailed={xfailed} "
            f"allowed_skips={allowed_skips} disallowed_skips={len(disallowed_skips)} "
            f"failures={failures} errors={errors}",
            file=sys.stderr,
        )
        return 1
    return None


def run_pytest_on_wasiverse(pytest_args: list[str], *, fail_on_skip: bool = False) -> int:
    """Install in-process and subprocess shims and execute pytest on the requested legacy nodes."""
    import tempfile

    import pytest
    from wasiverse._process import process

    os.environ.setdefault("WASIVERSE_STORE", str(REPO_ROOT / "build" / "artifacts"))
    os.environ.setdefault("WASI_PYTHON_ARTIFACTS", os.environ["WASIVERSE_STORE"])
    if "WASIVERSE_CACHE" not in os.environ:
        default_cache = process().load_native().native_default_cache_dir()
        if default_cache:
            os.environ["WASIVERSE_CACHE"] = default_cache
    install_wasi_python_shim()
    install_guest_driver_shim()

    prev_pythonpath = os.environ.get("PYTHONPATH")
    with tempfile.TemporaryDirectory(prefix="wasiverse-shim-") as shim_td:
        shim_root = _write_subprocess_shim_package(Path(shim_td))
        os.environ["PYTHONPATH"] = (
            f"{shim_root}{os.pathsep}{prev_pythonpath}" if prev_pythonpath else str(shim_root)
        )
        try:
            check_xml = fail_on_skip and "--collect-only" not in pytest_args
            if not check_xml:
                full_args = ["-o", "addopts=", "-p", "no:faulthandler", "--no-header", *pytest_args]
                return int(pytest.main(full_args))
            junit_path = Path(shim_td) / "results.xml"
            full_args = [
                "-o",
                "addopts=",
                "-p",
                "no:faulthandler",
                "--no-header",
                f"--junitxml={junit_path}",
                *pytest_args,
            ]
            rc = int(pytest.main(full_args))
            gate_rc = _check_junit_xml_fail_closed(junit_path)
            if gate_rc is not None:
                return gate_rc if rc == 0 else rc
            return rc
        finally:
            if prev_pythonpath is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = prev_pythonpath


def main(argv: list[str] | None = None) -> int:
    import json

    raw = list(sys.argv[1:] if argv is None else argv)
    if any(tok in ("-h", "--help") for tok in raw):
        print(
            "Usage: run_legacy_parity.py [--fast | --upstream | --upstream-shard NAME | "
            "--list-upstream-shards] [--fail-on-skip] [pytest_args...]"
        )
        return 0
    if "--list-upstream-shards" in raw:
        print(json.dumps(list_upstream_shards()))
        return 0
    fast = False
    upstream = False
    upstream_shard: str | None = None
    fail_on_skip = False
    rest: list[str] = []
    idx = 0
    while idx < len(raw):
        tok = raw[idx]
        if tok == "--fast":
            fast = True
        elif tok == "--upstream":
            upstream = True
        elif tok == "--fail-on-skip":
            fail_on_skip = True
        elif tok == "--upstream-shard":
            idx += 1
            if idx >= len(raw):
                print("error: --upstream-shard requires a shard name", file=sys.stderr)
                return 2
            upstream_shard = raw[idx]
        elif tok.startswith("--upstream-shard="):
            upstream_shard = tok.split("=", 1)[1]
        else:
            rest.append(tok)
        idx += 1
    modes = int(fast) + int(upstream) + int(upstream_shard is not None)
    if modes > 1:
        print(
            "error: pass only one of --fast, --upstream, or --upstream-shard",
            file=sys.stderr,
        )
        return 2
    targets: list[str] = []
    stale: list[str] = []
    if fast:
        targets.extend(FAST_LEGACY_NODES)
    elif upstream_shard == "upstream-meta":
        fail_on_skip = True
        targets.extend(UPSTREAM_META_NODES)
    elif upstream_shard in LEGACY_V12_V14_SHARD_FILES:
        # These shards run checks by name, so the excused ones are left out here and named.
        fail_on_skip = True
        targets.extend(legacy_shard_nodes(upstream_shard))
        left_out, stale = legacy_shard_excused(upstream_shard)
        _say_excused(left_out, stale, print)
    elif upstream_shard is not None or upstream:
        # These runs take whole files, so the excused checks are deselected by name and named.
        fail_on_skip = True
        if upstream_shard is not None:
            targets.append(f"--shard={upstream_shard}")
        elif "--tier" not in rest:
            targets.extend(["--tier", "release"])
        deselect, left_out, stale = whole_file_excused(UPSTREAM_RELEASE_FILES, targets)
        targets.extend(UPSTREAM_RELEASE_FILES)
        targets.extend(deselect)
        _say_excused(left_out, stale, print)
    targets.extend(rest)
    if not targets:
        print(
            "error: pass --fast, --upstream, --upstream-shard NAME, or explicit pytest targets",
            file=sys.stderr,
        )
        return 2
    rc = run_pytest_on_wasiverse(targets, fail_on_skip=fail_on_skip)
    return 1 if rc == 0 and stale else rc


if __name__ == "__main__":
    raise SystemExit(main())
