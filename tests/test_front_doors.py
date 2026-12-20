"""The first program is the same in every library: a program downloaded by the command, Python,
Node or Rust is found by the other three with no request; a library's run of a program not
downloaded fails naming `wasiverse download` and makes no request; and the Node package's types
check the README's example where TypeScript is installed. Every request is counted on a loopback
server."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import NoReturn

import pytest

from tests._fixtures import (
    REPO_ROOT,
    TEST_CACHE_DIR,
    absent,
    require_built_guest,
    require_javascript,
)
from tests._install import (
    built_command,
    built_example,
    clean_env,
    current_install,  # noqa: F401 - a fixture, requested by name
    release_tag,
    serving,
)

JQ_FILES = ("jq.wasm.zst", "jq-notices.zip")
NODE_PKG = REPO_ROOT / "crates" / "wasiverse-node"
SURFACES = ("command", "python", "node", "rust")
JQ_ARGS = ["-n", "[1,2]|add"]

Run = Callable[[list[str], dict[str, str], Path], subprocess.CompletedProcess[bytes]]


def _env(store: Path, base_url: str) -> dict[str, str]:
    return clean_env(
        WASIVERSE_BASE_URL=base_url,
        WASIVERSE_STORE=str(store),
        WASIVERSE_CACHE=str(TEST_CACHE_DIR),
    )


def _run(argv: list[str], env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, env=env, cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL)


def _node() -> str:
    return require_javascript("node")


def _node_script(tmp_path: Path, body: str) -> Path:
    script = tmp_path / f"script-{len(list(tmp_path.glob('script-*')))}.mjs"
    entry = json.dumps(str(NODE_PKG / "index.mjs"))
    script.write_text(f"import * as api from {entry};\n{body}\n", encoding="utf-8")
    return script


def _download(surface: str, env: dict[str, str], tmp_path: Path) -> None:
    """Download jq through one surface."""
    if surface == "command":
        done = _run([str(built_command()), "download", "jq"], env, tmp_path)
    elif surface == "python":
        code = "import wasiverse; wasiverse.download('jq')"
        done = _run([sys.executable, "-c", code], env, tmp_path)
    elif surface == "node":
        script = _node_script(tmp_path, 'await api.download(["jq"]);')
        done = _run([_node(), str(script)], env, tmp_path)
    else:
        # The Rust page's first example downloads jq and runs it; the crate's first program
        # downloads Python, which the folder of built guests does not serve.
        done = _run([str(built_example("rust_page")), "download_then_run"], env, tmp_path)
    assert done.returncode == 0, (surface, done.stderr.decode())


def _run_jq(
    surface: str, env: dict[str, str], tmp_path: Path
) -> subprocess.CompletedProcess[bytes]:
    """Run `jq -n '[1,2]|add'` through one surface, which may not download."""
    if surface == "command":
        return _run([str(built_command()), "run", "jq", *JQ_ARGS], env, tmp_path)
    if surface == "python":
        code = (
            "import sys, wasiverse\n"
            f"done = wasiverse.run('jq', {JQ_ARGS!r})\n"
            "sys.stdout.buffer.write(done.stdout)\n"
            "sys.stderr.buffer.write(done.stderr)\n"
            "raise SystemExit(done.exit_code)\n"
        )
        return _run([sys.executable, "-c", code], env, tmp_path)
    if surface == "node":
        body = (
            f"const done = api.run('jq', {json.dumps(JQ_ARGS)});\n"
            "process.stdout.write(done.stdout);\nprocess.exitCode = done.exitCode;"
        )
        return _run([_node(), str(_node_script(tmp_path, body))], env, tmp_path)
    return _run([str(built_example("run_program")), "jq", *JQ_ARGS], env, tmp_path)


@pytest.mark.usefixtures("current_install")
@pytest.mark.parametrize("downloader", SURFACES)
def test_a_program_one_surface_downloads_is_found_by_the_others_with_no_request(
    downloader: str, tmp_path: Path
) -> None:
    require_built_guest("jq", JQ_FILES)
    store = tmp_path / "store"
    with serving() as server:
        env = _env(store, server.url)
        _download(downloader, env, tmp_path)
        assert server.hits == 2
        assert (store / release_tag() / "jq" / "jq.wasm").is_file()
        for runner in SURFACES:
            done = _run_jq(runner, env, tmp_path)
            assert (runner, done.returncode, done.stdout) == (runner, 0, b"3\n"), done.stderr
        assert server.hits == 2


def test_a_rust_run_of_a_program_not_downloaded_fails_naming_the_download(
    tmp_path: Path,
) -> None:
    exe = built_example("run_program")
    with serving() as server:
        env = _env(tmp_path / "store", server.url)
        done = _run([str(exe), "jq", *JQ_ARGS], env, tmp_path)
        assert done.returncode == 3, done.stderr.decode()
        assert b"wasiverse download jq" in done.stderr
        assert done.stdout == b""
        assert server.hits == 0
    assert not (tmp_path / "store").exists()


def test_a_node_run_of_a_program_not_downloaded_throws_not_installed(tmp_path: Path) -> None:
    body = (
        "for (const call of [() => api.run('jq', ['-n', '1']), () => api.runAsync('jq', [])]) {\n"
        "  try { await call(); console.log('ran'); }\n"
        "  catch (e) { console.log(JSON.stringify([e.code, e.message])); }\n"
        "}"
    )
    script = _node_script(tmp_path, body)
    with serving() as server:
        done = _run([_node(), str(script)], _env(tmp_path / "store", server.url), tmp_path)
        assert done.returncode == 0, done.stderr.decode()
        for line in done.stdout.decode().splitlines():
            code, message = json.loads(line)
            assert code == "ERR_WASIVERSE_NOT_DOWNLOADED"
            assert "wasiverse download jq" in message
        assert len(done.stdout.decode().splitlines()) == 2
        assert server.hits == 0


# The TypeScript the type check runs, pinned: CI unpacks exactly these from the registry's
# tarballs, each held to a SHA-256 in the workflow.
TYPESCRIPT = "6.0.2"
TYPES_NODE = "26.1.2"
# Set to "1" where the pinned TypeScript is installed, as in CI: there a skip of the type check is
# a failure.
REQUIRE_TYPESCRIPT = "WASIVERSE_REQUIRE_TYPESCRIPT"
CI = REPO_ROOT / ".github" / "workflows" / "wasiverse-ci.yml"


def _skip_or_fail_typescript(reason: str) -> NoReturn:
    absent(reason, REQUIRE_TYPESCRIPT)


def _typescript() -> tuple[str, Path]:
    """The pinned TypeScript's `tsc` and the folder holding Node's types: `$WASIVERSE_TSC` when it
    is set, and nothing from the path then; else `tsc` on the path."""
    given = os.environ.get("WASIVERSE_TSC")
    tsc = given or shutil.which("tsc")
    if tsc is None or not Path(tsc).is_file():
        _skip_or_fail_typescript(
            f"TypeScript {TYPESCRIPT} is not installed: the type check needs it and @types/node "
            f"{TYPES_NODE} ($WASIVERSE_TSC, or tsc on PATH); {tsc or 'no tsc'} is not a file"
        )
    version = subprocess.run([tsc, "--version"], capture_output=True, text=True).stdout.split()
    if version[-1:] != [TYPESCRIPT]:
        _skip_or_fail_typescript(f"{tsc} is TypeScript {' '.join(version)}, not {TYPESCRIPT}")
    types = Path(tsc).resolve().parents[2] / "@types"
    package = types / "node" / "package.json"
    if not package.is_file():
        _skip_or_fail_typescript(
            f"@types/node is not installed beside TypeScript ({package} absent)"
        )
    found = json.loads(package.read_text(encoding="utf-8")).get("version")
    if found != TYPES_NODE:
        _skip_or_fail_typescript(f"@types/node beside {tsc} is {found}, not {TYPES_NODE}")
    return tsc, types


def test_the_workflow_installs_the_typescript_the_check_pins() -> None:
    text = CI.read_text(encoding="utf-8")
    assert f"/typescript/-/typescript-{TYPESCRIPT}.tgz" in text
    assert f"/@types/node/-/node-{TYPES_NODE}.tgz" in text


def test_the_node_readmes_example_type_checks_against_the_packages_types(tmp_path: Path) -> None:
    readme = (NODE_PKG / "README.md").read_text(encoding="utf-8")
    _type_checks(tmp_path, readme.split("```js\n", 1)[1].split("```", 1)[0])


# Providers as a developer writes them, each given to `Mount` as the pages show. Every correct
# one type-checks: sync, async, a block body, a subclass, a read-only one, and one served by
# handle. A writable mount over a provider whose write returns the Map `map.set` gives is
# refused, and its expect-error comment is then used, which `tsc` holds to.
MOUNTED_PROVIDERS = """
import { Errno, MemorySource, Mount } from "wasiverse";
import type { FileRequest, PathListEntry, Stat } from "wasiverse";

class Reads {
  stat(p: string): Stat | Errno {
    return p === "/" ? { kind: "dir" } : Errno.ENOENT;
  }
  list(_p: string): PathListEntry[] {
    return [];
  }
  read(_p: string): Buffer {
    return Buffer.alloc(0);
  }
}

class Store extends Reads {
  files = new Map<string, Buffer>();
  write(p: string, d: Buffer) {
    this.files.set(p, d);
  }
  mkdir(p: string) {
    return this.files.has(p) ? Errno.EEXIST : undefined;
  }
  remove(p: string) {
    this.files.delete(p);
  }
  rmdir(_p: string) {}
  rename(_a: string, _b: string) {}
}

class Later extends Reads {
  async write(_p: string, _d: Buffer) {}
  async mkdir(_p: string) {}
  async remove(_p: string) {}
  async rmdir(_p: string) {}
  async rename(_a: string, _b: string) {}
}

class Sets extends Store {
  write(p: string, d: Buffer) {
    return this.files.set(p, d);
  }
}

const handles = { handle: (_request: FileRequest) => undefined };
const flag = process.argv.length > 2;
export const mounts = [
  new Mount(new Store(), "/m", { writable: true }),
  new Mount(new Later(), "/m", { writable: true }),
  new Mount(handles, "/h", { writable: true }),
  new Mount(new MemorySource({ a: "a" }), "/m", { writable: true }),
  new Mount(new Store(), "/m", { writable: flag }),
  new Mount(new Reads(), "/m"),
  new Mount(new Reads(), "/m", { writable: false }),
  new Mount({ stat: () => ({ kind: "dir" as const }), list: () => [], read: () => "" }, "/m"),
  // @ts-expect-error A write that returns the Map `map.set` gives is refused on a writable mount.
  new Mount(new Sets(), "/m", { writable: true }),
];
"""


def test_a_writable_mount_type_checks_its_providers_changes(tmp_path: Path) -> None:
    """`new Mount(provider, path, { writable: true })` takes a path provider as a
    `WritableFileProvider`, so `tsc` refuses a write that returns a value where the mount is
    made, and takes every correct provider."""
    _type_checks(tmp_path, MOUNTED_PROVIDERS)


def _type_checks(tmp_path: Path, code: str) -> None:
    """`code`, a module that imports the package, passes the pinned `tsc` in strict mode."""
    tsc, types = _typescript()
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "wasiverse").symlink_to(NODE_PKG, target_is_directory=True)
    (tmp_path / "example.mts").write_text(code, encoding="utf-8")
    config = {
        "compilerOptions": {
            "module": "nodenext",
            "moduleResolution": "nodenext",
            "target": "es2022",
            "strict": True,
            "noEmit": True,
            "typeRoots": [str(types)],
            "types": ["node"],
        },
        "files": ["example.mts"],
    }
    (tmp_path / "tsconfig.json").write_text(json.dumps(config), encoding="utf-8")
    done = _run(
        [tsc, "--noEmit", "-p", str(tmp_path / "tsconfig.json")], os.environ.copy(), tmp_path
    )
    assert done.returncode == 0, done.stdout.decode() + done.stderr.decode()
