"""Helpers for the checks of how wasiverse installs and first runs: a loopback server that serves
the guests this tree built under the release's paths and counts every request, and the command
built from this tree."""

from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import sys
import threading
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests._fixtures import GUESTS_DIR, REPO_ROOT

MANIFEST = REPO_ROOT / "crates" / "wasiverse-catalog" / "artifacts.toml"
EXE = ".exe" if sys.platform == "win32" else ""

# Variables a run of the command or the library reads: each check starts without them, so the
# machine's own store or mirror never leaks in. The compiled-module cache stays: it is the tests'
# warmed one.
AMBIENT = (
    "WASIVERSE_STORE",
    "WASIVERSE_BASE_URL",
    "WASIVERSE_NO_DOWNLOAD",
)


def release_paths() -> set[str]:
    """Where the catalog looks for each program's files: under the release that program names."""
    catalog = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))
    return {
        f"/{prog.get('release_tag') or catalog['release_tag']}/{f['asset_name']}"
        for prog in catalog["programs"]
        for f in prog["files"]
    }


def program_files(name: str) -> list[dict[str, object]]:
    """The pinned files of one catalog program."""
    for prog in tomllib.loads(MANIFEST.read_text(encoding="utf-8"))["programs"]:
        if prog["name"] == name:
            return list(prog["files"])
    raise KeyError(name)


class GuestServer:
    """Serves `<tag>/<asset>` from a folder (the built guests, unless another is given) and counts
    every request. With no tag given, each file is where the catalog looks for it."""

    def __init__(self, folder: Path = GUESTS_DIR, tag: str | None = None) -> None:
        self.folder = folder
        self.hits = 0
        self.paths: list[str] = []
        lock = threading.Lock()
        outer = self
        paths = set() if tag else release_paths()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
                with lock:
                    outer.hits += 1
                    outer.paths.append(self.path)
                release, _, name = self.path.rpartition("/")
                known = release == f"/{tag}" if tag else self.path in paths
                path = outer.folder / name
                if not known or not name or not path.is_file():
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> GuestServer:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def dead_url() -> str:
    """A loopback address nothing listens on."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in AMBIENT}
    env.update(extra)
    return env


@functools.cache
def _cargo_target_dir(target_dir_env: str | None, build_target_dir_env: str | None) -> Path:
    """Query `cargo metadata` once per target-dir setting so builds placed outside `<repo>/target`
    by `CARGO_TARGET_DIR` or a cargo config are found where cargo wrote them."""
    del target_dir_env, build_target_dir_env
    done = subprocess.run(
        ["cargo", "metadata", "--format-version", "1", "--no-deps"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(str(json.loads(done.stdout)["target_directory"]))


def cargo_target_dir() -> Path:
    """Cargo's target folder for this workspace, cached from `cargo metadata`."""
    return _cargo_target_dir(
        os.environ.get("CARGO_TARGET_DIR"), os.environ.get("CARGO_BUILD_TARGET_DIR")
    )


def built_command() -> Path:
    """Build the command from this tree (a no-op when it is fresh) and return its path."""
    subprocess.run(
        ["cargo", "build", "-q", "-p", "wasiverse"],
        cwd=REPO_ROOT,
        check=True,
        env={**os.environ, "CARGO_BUILD_JOBS": "2"},
    )
    return cargo_target_dir() / "debug" / f"wasiverse{EXE}"


def built_example(name: str) -> Path:
    """Build one of the crate's examples from this tree (a no-op when it is fresh) and return its
    path."""
    subprocess.run(
        ["cargo", "build", "-q", "-p", "wasiverse", "--example", name],
        cwd=REPO_ROOT,
        check=True,
        env={**os.environ, "CARGO_BUILD_JOBS": "2"},
    )
    return cargo_target_dir() / "debug" / "examples" / f"{name}{EXE}"


def format_bytes(n: int) -> str:
    """The size as the command prints it."""
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MiB"
    if n >= 1 << 10:
        return f"{n / (1 << 10):.1f} KiB"
    return f"{n} B"


def wire_bytes(name: str) -> int:
    """The bytes a first download of one program reads off the wire."""
    return sum(
        int(f.get("compressed_size_bytes", f["size_bytes"]))  # type: ignore[call-overload]
        for f in program_files(name)
        if f["role"] != "cwasm"
    )


def tool(name: str) -> str | None:
    return shutil.which(name)


@contextmanager
def serving(folder: Path = GUESTS_DIR, tag: str | None = None) -> Iterator[GuestServer]:
    with GuestServer(folder, tag) as server:
        yield server


# A guest that writes its arguments, space-separated and ended by a newline when there are any,
# then copies standard input to standard output until it ends.
ECHO_WAT = """
(module
  (import "wasi_snapshot_preview1" "args_sizes_get"
    (func $args_sizes_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "args_get" (func $args_get (param i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_read" (func $fd_read (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (import "wasi_snapshot_preview1" "proc_exit" (func $proc_exit (param i32)))
  (memory (export "memory") 3)
  (func $write (param $ptr i32) (param $len i32)
    (block $done
      (loop $again
        (br_if $done (i32.eqz (local.get $len)))
        (i32.store (i32.const 16) (local.get $ptr))
        (i32.store (i32.const 20) (local.get $len))
        (br_if $done (call $fd_write (i32.const 1) (i32.const 16) (i32.const 1) (i32.const 24)))
        (br_if $done (i32.eqz (i32.load (i32.const 24))))
        (local.set $ptr (i32.add (local.get $ptr) (i32.load (i32.const 24))))
        (local.set $len (i32.sub (local.get $len) (i32.load (i32.const 24))))
        (br $again))))
  (func $strlen (param $ptr i32) (result i32) (local $n i32)
    (block $done
      (loop $again
        (br_if $done (i32.eqz (i32.load8_u (i32.add (local.get $ptr) (local.get $n)))))
        (local.set $n (i32.add (local.get $n) (i32.const 1)))
        (br $again)))
    (local.get $n))
  (func (export "_start") (local $i i32) (local $arg i32) (local $n i32)
    (drop (call $args_sizes_get (i32.const 0) (i32.const 4)))
    (drop (call $args_get (i32.const 64) (i32.const 1024)))
    (local.set $i (i32.const 1))
    (block $args_done
      (loop $next_arg
        (br_if $args_done (i32.ge_u (local.get $i) (i32.load (i32.const 0))))
        (local.set $arg (i32.load (i32.add (i32.const 64) (i32.shl (local.get $i) (i32.const 2)))))
        (call $write (local.get $arg) (call $strlen (local.get $arg)))
        (local.set $i (i32.add (local.get $i) (i32.const 1)))
        (i32.store8 (i32.const 60)
          (select (i32.const 10) (i32.const 32) (i32.ge_u (local.get $i) (i32.load (i32.const 0)))))
        (call $write (i32.const 60) (i32.const 1))
        (br $next_arg)))
    (block $input_done
      (loop $next_read
        (i32.store (i32.const 32) (i32.const 131072))
        (i32.store (i32.const 36) (i32.const 65536))
        (br_if $input_done
          (call $fd_read (i32.const 0) (i32.const 32) (i32.const 1) (i32.const 40)))
        (local.set $n (i32.load (i32.const 40)))
        (br_if $input_done (i32.eqz (local.get $n)))
        (call $write (i32.const 131072) (local.get $n))
        (br $next_read)))
    (call $proc_exit (i32.const 0))))
"""

DEMO_TAG = "v0.0.0-install-test"


class DemoCatalog:
    """A catalog of one program, `demo` (the echo guest above), in a manifest made for the
    check: its release files sit in `assets`, and its `base_url` is a loopback address nothing
    listens on, so a build that ignores a mirror or a folder fails here and reaches no host."""

    def __init__(self, folder: Path) -> None:
        import hashlib

        import wasmtime

        wasm = wasmtime.wat2wasm(ECHO_WAT)
        self.assets = folder / "assets"
        self.assets.mkdir(parents=True)
        (self.assets / "demo.wasm").write_bytes(wasm)
        self.manifest = folder / "manifest.toml"
        self.base_url = dead_url()
        self.manifest.write_text(
            f'''schema_version = 1
release_tag = "{DEMO_TAG}"
wasmtime_version = "51.0"
base_url = "{self.base_url}"

[[programs]]
name = "demo"
aliases = []
tier = 1
version = "1.0.0"
license = "MIT"
exec_model = "command"
description = "A guest that echoes its arguments and its input"

[[programs.files]]
role = "plain"
local_path = "demo/demo.wasm"
asset_name = "demo.wasm"
sha256 = "{hashlib.sha256(wasm).hexdigest()}"
size_bytes = {len(wasm)}
'''
        )

    def stock(self, cmd: Path, store: Path) -> Path:
        """`store` with demo installed from the asset folder, through the command `cmd`."""
        done = subprocess.run(
            [str(cmd), "download", "--catalog", str(self.manifest), "--store", str(store)]
            + ["--from", str(self.assets), "demo"],
            env=clean_env(),
            capture_output=True,
            stdin=subprocess.DEVNULL,
        )
        assert done.returncode == 0, done.stderr
        return store

    def run_options(self) -> list[str]:
        """What `run` takes before the program's name to find demo."""
        return ["--catalog", str(self.manifest)]


STALE_INSTALL = (
    "the installed wasiverse package is older than this tree: its download() takes no from_dir, "
    "and it would ignore a mirror and fetch from the release's host. Rebuild and reinstall the "
    "wheel from this tree (maturin build, then release/pack_wheel.py and "
    "uv pip install --force-reinstall --no-deps build/wheels/wasiverse-*.whl) and run again"
)


def stale_install_reason(download: object = None) -> str | None:
    """Why the installed `wasiverse` cannot be trusted to keep a check's downloads on this
    machine, or None when it is this tree's."""
    import inspect

    if download is None:
        import wasiverse

        download = wasiverse.download
    assert callable(download)
    if "from_dir" in inspect.signature(download).parameters:
        return None
    return STALE_INSTALL


@pytest.fixture(scope="session")
def current_install() -> None:
    """Fail every check that downloads through the library when the installed package is older
    than the tree, before it can reach a real host."""
    reason = stale_install_reason()
    if reason is not None:
        pytest.fail(reason, pytrace=False)


def require_linux(what: str) -> None:
    """Skip, naming why, off Linux: the check reads /proc or runs `sh`."""
    if sys.platform != "linux":
        pytest.skip(f"{what} reads /proc and runs sh, which this check needs Linux for")


def version_line(cmd: Path) -> bytes:
    """What the built binary itself prints for `--version`."""
    return subprocess.run(
        [str(cmd), "--version"], capture_output=True, check=True, stdin=subprocess.DEVNULL
    ).stdout


def _descendants(pid: int) -> list[int]:
    """Every process below `pid`, read from /proc's children lists."""
    found: list[int] = []
    queue = [pid]
    while queue:
        parent = queue.pop()
        for task in Path(f"/proc/{parent}/task").glob("*"):
            try:
                text = (task / "children").read_text()
            except OSError:
                continue
            for child in text.split():
                found.append(int(child))
                queue.append(int(child))
    return found


def _command_process(pid: int) -> int | None:
    """The process running the native command: `pid` itself, or one below it."""
    for candidate in [pid, *_descendants(pid)]:
        try:
            exe = os.readlink(f"/proc/{candidate}/exe")
        except OSError:
            continue
        if Path(exe).name in ("wasiverse", "wasiverse.exe"):
            return candidate
    return None


def check_the_commands(
    prefix: list[str],
    env: dict[str, str],
    expected_version: bytes,
    demo: DemoCatalog,
    cwd: Path | None = None,
    signal: bool = True,
) -> None:
    """The commands every install route must pass, run through `prefix` (the binary, a shim, or
    `python -m wasiverse`) against a store that already holds demo. `signal` adds the SIGTERM
    check on the same prefix; a launcher that stands between the caller and the shim (npx) leaves
    it out, and the shim is checked by `check_the_signal` alone."""
    require_linux("the install check")
    run_demo = ["run", *demo.run_options(), "demo"]

    def run(*args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [*prefix, *args],
            env=env,
            cwd=cwd,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
        )

    done = run("--version")
    assert (done.returncode, done.stdout, done.stderr) == (0, expected_version, b"")
    # Every word after the program's name is the program's, options included.
    done = run(*run_demo, "-n", "[1,2]|add")
    assert (done.returncode, done.stdout, done.stderr) == (0, b"-n [1,2]|add\n", b"")
    done = run(*run_demo, stdin=b'{"a":1}')
    assert (done.returncode, done.stdout, done.stderr) == (0, b'{"a":1}', b"")
    done = run(*run_demo, stdin=b"x")
    assert (done.returncode, done.stdout, done.stderr) == (0, b"x", b"")

    # Input is closed unless piped: with nothing on standard input, or with it closed, the guest
    # sees an empty input and ends.
    done = run(*run_demo)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    closed = subprocess.run(
        ["sh", "-c", 'exec "$@" <&-', "sh", *prefix, *run_demo],
        env=env,
        cwd=cwd,
        capture_output=True,
    )
    assert (closed.returncode, closed.stdout, closed.stderr) == (0, b"", b"")

    _check_a_slow_pipe(prefix, env, cwd, run_demo)
    if signal:
        check_the_signal(prefix, env, demo, cwd)


def _check_a_slow_pipe(
    prefix: list[str], env: dict[str, str], cwd: Path | None, run_demo: list[str]
) -> None:
    """1 MiB written in small pieces and read back in small pieces arrives whole."""
    payload = bytes((i * 7 + 3) % 26 + ord("a") for i in range(1 << 20))
    proc = subprocess.Popen(
        [*prefix, *run_demo],
        env=env,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin and proc.stdout and proc.stderr

    def feed() -> None:
        assert proc.stdin
        for start in range(0, len(payload), 1 << 14):
            proc.stdin.write(payload[start : start + (1 << 14)])
            proc.stdin.flush()
            threading.Event().wait(0.001)
        proc.stdin.close()

    writer = threading.Thread(target=feed)
    writer.start()
    got = bytearray()
    while chunk := proc.stdout.read(4096):
        got += chunk
    writer.join()
    err = proc.stderr.read()
    assert (proc.wait(), err) == (0, b"")
    assert bytes(got) == payload


def check_the_signal(
    prefix: list[str], env: dict[str, str], demo: DemoCatalog, cwd: Path | None = None
) -> None:
    """The command killed by SIGTERM ends whatever started it by SIGTERM."""
    import signal

    require_linux("the signal check")
    proc = subprocess.Popen(
        [*prefix, "run", *demo.run_options(), "demo"],
        env=env,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    target = None
    for _ in range(2000):
        target = _command_process(proc.pid)
        if target is not None:
            break
        threading.Event().wait(0.005)
    assert target is not None, "the native command never started"
    os.kill(target, signal.SIGTERM)
    assert proc.wait() == -signal.SIGTERM
    assert proc.stdin
    proc.stdin.close()


SUBCOMMANDS = ("run", "download", "catalog", "manual", "packages", "compile", "verify")


def check_the_help(
    prefix: list[str], reference: list[str], env: dict[str, str], cwd: Path | None = None
) -> None:
    """`--help` and each subcommand's `--help` through `prefix` give the bytes the binary
    `reference` gives, on standard output with status 0; bare `wasiverse` exits 2 with its help on
    standard error."""

    def run(argv: list[str]) -> tuple[int, bytes, bytes]:
        done = subprocess.run(argv, env=env, cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout, done.stderr

    for args in (["--help"], *([sub, "--help"] for sub in SUBCOMMANDS)):
        want = run([*reference, *args])
        assert want[0] == 0 and want[1] and not want[2], args
        assert run([*prefix, *args]) == want, args
    bare = run(prefix)
    assert bare[0] == 2 and bare[1] == b""
    assert bare[2] == run([*reference, "--help"])[1]
