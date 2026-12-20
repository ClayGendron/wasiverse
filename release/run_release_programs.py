"""Run the release's programs with each way a row installs wasiverse, as a user would.

    python3 -I release/run_release_programs.py --work <new folder>
        (--from <folder> | --catalog-release [--mirror <url>])
        [--command <wasiverse>] [--python <python>] [--node-project <folder> [--node <node>]]

Each way wasiverse is installed here downloads `python` and `awk`, then runs each once: the
command (`--command`), the Python package in the environment whose Python is `--python`, and the
npm package installed in the project folder `--node-project`, under Node. Each way has a store and
a compile cache of its own under `<work>/<way>/`, and the store stays there when the check ends.
The files come from the folder `--from` names, which holds the release's own files by their
names, or with `--catalog-release` from the release the built-in catalog names. `--mirror` names a
host that serves that release's files in its place, as a user names one: the command is given it
as `--base-url`, with no `WASIVERSE_BASE_URL` set, and each library reads it from
`WASIVERSE_BASE_URL`. Either way the built-in catalog pins every file, so the download takes a
user's path and needs no switch of a test's.

The Python package downloads with its module-level `wasiverse.download`, which finds the store
and the compile cache in `WASIVERSE_STORE` and `WASIVERSE_CACHE`, as a user's script would. Its
runs then name the same store and cache to a `Wasiverse`, so a download that put the files
anywhere else leaves a run with nothing to run, or nothing precompiled to load.

The download and each run are processes of their own. Python writes a file under a root folder
and prints its SHA-256; awk prints 42. The output and the file are checked exactly, and
`release/signing/judge_run.py` judges each run: the process compiled nothing and loaded the
precompiled module once. A catalog with no precompiled module for this platform therefore fails
here; nothing is compiled in its place.

Prints one line per judged run. Exits 1 on the first failure, naming the way and the program,
and 2 when the arguments name no way to check. Standard library only, and Python 3.9 or later,
as a runner's own Python and a container's run it.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

HERE = Path(__file__).resolve().parent
PROGRAMS = ("python", "awk")
# Where Python's program writes, under its root, and exactly what it writes there.
PY_FILE = "release-check/answer.json"
PY_WRITES = '{"sum": 45, "zip": [["a", "c"], ["b", "d"]]}'
PY_CODE = (
    "import hashlib, json, pathlib; "
    f"p = pathlib.Path('/{PY_FILE}'); "
    "p.parent.mkdir(); "
    "p.write_text(json.dumps({'zip': [list(z) for z in zip('ab', 'cd')], "
    "'sum': sum(range(10))}, sort_keys=True)); "
    "print(hashlib.sha256(p.read_bytes()).hexdigest())"
)
PY_PRINTS = hashlib.sha256(PY_WRITES.encode("utf-8")).hexdigest()
AWK_ARGS = ["BEGIN { print 6 * 7 }"]
# Each program's arguments, the line it prints, and whether it runs with a root folder.
RUNS: tuple[tuple[str, list[str], str, bool], ...] = (
    ("python", ["-c", PY_CODE], PY_PRINTS, True),
    ("awk", AWK_ARGS, "42", False),
)
# A library's call reaches its child process here, so no command line has to carry it.
CALL = "WASIVERSE_RELEASE_CHECK_CALL"
MIRROR = "WASIVERSE_BASE_URL"


class Failed(Exception):
    """A way of installing wasiverse could not download or run a program as it must."""


def _judge() -> ModuleType:
    spec = importlib.util.spec_from_file_location("judge_run", HERE / "signing" / "judge_run.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _spawn(
    argv: list[str],
    what: str,
    *,
    call: dict[str, Any] | None = None,
    cwd: Path | None = None,
    env_set: dict[str, str | None] | None = None,
) -> str:
    """Run `argv` with no standard input; its standard output, or Failed naming `what`.
    `env_set` sets each variable it names in the child's environment, or takes it out where
    the value is `None`."""
    env = dict(os.environ)
    if call is not None:
        env[CALL] = json.dumps(call)
    for name, value in (env_set or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, cwd=cwd, env=env, check=False
        )
    except OSError as error:
        raise Failed(f"{what} did not start: {error}") from error
    if done.returncode != 0:
        said = (_text(done.stderr) or _text(done.stdout)).strip()
        raise Failed(f"{what} exited {done.returncode}: {said[-2000:]}")
    return _text(done.stdout)


class Way:
    """One way a user installs wasiverse."""

    label = ""
    folder = ""

    def download(self, store: Path, cache: Path, from_dir: Path | None, mirror: str | None) -> None:
        raise NotImplementedError

    def run(
        self, store: Path, cache: Path, program: str, args: list[str], root: Path | None
    ) -> str:
        """The run's JSON, as the command's `--json` prints it."""
        raise NotImplementedError


class Command(Way):
    label = "command"
    folder = "command"

    def __init__(self, path: Path) -> None:
        self.path = str(Path(path).resolve())

    def download(self, store: Path, cache: Path, from_dir: Path | None, mirror: str | None) -> None:
        argv = [self.path, "download", *PROGRAMS, "--store", str(store), "--cache-dir", str(cache)]
        if from_dir is not None:
            argv += ["--from", str(from_dir)]
        if mirror is None:
            _spawn(argv, "the download")
            return
        # The option alone names the mirror, so a command that ignored it would not find it.
        _spawn([*argv, "--base-url", mirror], "the download", env_set={MIRROR: None})

    def run(
        self, store: Path, cache: Path, program: str, args: list[str], root: Path | None
    ) -> str:
        argv = [self.path, "run", "--no-download", "--store", str(store), "--cache-dir", str(cache)]
        argv.append("--json")
        if root is not None:
            argv += ["--root", str(root)]
        # A run whose program exits other than 0 still prints its JSON; the judge reads it.
        done = subprocess.run(
            [*argv, program, *args], stdin=subprocess.DEVNULL, capture_output=True, check=False
        )
        return _text(done.stdout) or _text(done.stderr)


class PythonPackage(Way):
    label = "python package"
    folder = "python-package"

    def __init__(self, python: Path) -> None:
        self.python = str(Path(python).absolute())

    def _call(
        self, what: str, call: dict[str, Any], env_set: dict[str, str | None] | None = None
    ) -> str:
        return _spawn(
            [self.python, "-I", str(Path(__file__).resolve()), "--library-call"],
            what,
            call=call,
            env_set=env_set,
        )

    def download(self, store: Path, cache: Path, from_dir: Path | None, mirror: str | None) -> None:
        source = None if from_dir is None else str(from_dir)
        call = {"do": "download", "from": source}
        env_set: dict[str, str | None] = {
            "WASIVERSE_STORE": str(store),
            "WASIVERSE_CACHE": str(cache),
        }
        if mirror is not None:
            env_set[MIRROR] = mirror
        self._call("the download", call, env_set)

    def run(
        self, store: Path, cache: Path, program: str, args: list[str], root: Path | None
    ) -> str:
        call = {
            "do": "run",
            "store": str(store),
            "cache": str(cache),
            "program": program,
            "args": args,
            "root": None if root is None else str(root),
        }
        return self._call(f"the run of {program}", call)


def library_call(call: dict[str, Any]) -> str:
    """The Python package's side of a call, run by the Python whose environment holds it."""
    import wasiverse

    if call["do"] == "download":
        # The module-level download, with the store and the cache the environment names.
        options = {} if call["from"] is None else {"from_dir": call["from"]}
        wasiverse.download(list(PROGRAMS), **options)
        return ""
    w = wasiverse.Wasiverse(store=call["store"], cache_dir=call["cache"])
    before = wasiverse.stats()
    options = {} if call["root"] is None else {"root": call["root"]}
    done = w.run(call["program"], call["args"], **options)
    after = wasiverse.stats()
    return json.dumps(
        {
            "exit_code": done.exit_code,
            "stdout": _text(done.stdout),
            "stderr": _text(done.stderr),
            "stats": {k: after[k] for k in ("compiled", "loaded_from_cache")},
            "stats_before": {k: before[k] for k in ("compiled", "loaded_from_cache")},
        }
    )


# The npm package's side of a call, a file Node runs. It finds the package as code in the project
# folder would, and no command line has to carry the code.
NODE_CALL = f"""
const path = require("path");
const call = JSON.parse(process.env.{CALL});
const wasiverse = require("module").createRequire(path.join(call.project, "x.js"))("wasiverse");
const counts = (s) => ({{ compiled: s.compiled, loaded_from_cache: s.loadedFromCache }});
(async () => {{
  const w = new wasiverse.Wasiverse({{ store: call.store, cacheDir: call.cache }});
  if (call.do === "download") {{
    await w.download(call.programs, call.from === null ? {{}} : {{ fromDir: call.from }});
    return;
  }}
  const before = counts(wasiverse.stats());
  const done = w.run(call.program, call.args, call.root === null ? {{}} : {{ root: call.root }});
  const after = counts(wasiverse.stats());
  process.stdout.write(JSON.stringify({{
    exit_code: done.exitCode,
    stdout: done.stdout.toString("utf8"),
    stderr: done.stderr.toString("utf8"),
    stats: after,
    stats_before: before,
  }}));
}})().catch((error) => {{
  process.stderr.write(String((error && error.stack) || error) + "\\n");
  process.exitCode = 1;
}});
"""


class NodePackage(Way):
    label = "npm package under Node"
    folder = "npm-package"

    def __init__(self, project: Path, node: str) -> None:
        self.project = Path(project).resolve()
        found = shutil.which(node)
        self.node = found if found is not None else node

    def _call(
        self, what: str, call: dict[str, Any], env_set: dict[str, str | None] | None = None
    ) -> str:
        # The call's file sits beside the store, in the folder this way's check made.
        script = Path(call["store"]).parent / "call.cjs"
        if not script.is_file():
            script.write_text(NODE_CALL, encoding="utf-8")
        call = {**call, "project": str(self.project)}
        return _spawn([self.node, str(script)], what, call=call, cwd=self.project, env_set=env_set)

    def download(self, store: Path, cache: Path, from_dir: Path | None, mirror: str | None) -> None:
        source = None if from_dir is None else str(from_dir)
        call = {
            "do": "download",
            "store": str(store),
            "cache": str(cache),
            "programs": list(PROGRAMS),
            "from": source,
        }
        self._call("the download", call, None if mirror is None else {MIRROR: mirror})

    def run(
        self, store: Path, cache: Path, program: str, args: list[str], root: Path | None
    ) -> str:
        call = {
            "do": "run",
            "store": str(store),
            "cache": str(cache),
            "program": program,
            "args": args,
            "root": None if root is None else str(root),
        }
        return self._call(f"the run of {program}", call)


def _private_folder(path: Path) -> Path:
    path.mkdir(mode=0o700)
    # The mode asked for is cut by the umask; a compile cache must be the owner's alone.
    path.chmod(0o700)
    return path


def check(way: Way, work: Path, from_dir: Path | None, mirror: str | None = None) -> list[str]:
    """Download both programs with `way`, from `mirror` when one is named, and run each once;
    the judged lines, or Failed."""
    judge = _judge()
    base = Path(work).resolve() / way.folder
    source = None if from_dir is None else Path(from_dir).resolve()
    try:
        base.mkdir(parents=True)
    except FileExistsError as error:
        raise Failed(
            f"{way.label}: {base} is already there; each check needs a new folder"
        ) from error
    store = _private_folder(base / "store")
    cache = _private_folder(base / "cache")
    try:
        way.download(store, cache, source, mirror)
    except Failed as error:
        raise Failed(f"{way.label}: {error}") from error
    lines = []
    for program, args, prints, rooted in RUNS:
        root = _private_folder(base / "root") if rooted else None
        try:
            text = way.run(store, cache, program, args, root)
            judged = judge.judge(text, 0, 1, prints=prints)
        except Failed as error:
            raise Failed(f"{way.label}: {error}") from error
        except judge.Refused as error:
            raise Failed(f"{way.label}: {program}: {error}") from error
        if root is not None:
            written = root / PY_FILE
            got = written.read_bytes() if written.is_file() else None
            if got != PY_WRITES.encode("utf-8"):
                raise Failed(
                    f"{way.label}: {program}: {PY_FILE} under the root holds {got!r}, "
                    f"not {PY_WRITES!r}"
                )
        lines.append(f"{way.label}: {program}: {judged}")
    return lines


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ["--library-call"]:
        sys.stdout.write(library_call(json.loads(os.environ[CALL])))
        return 0
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--work", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--from", dest="from_dir", type=Path)
    source.add_argument("--catalog-release", action="store_true")
    parser.add_argument("--mirror")
    parser.add_argument("--command", type=Path)
    parser.add_argument("--python", type=Path)
    parser.add_argument("--node-project", type=Path)
    parser.add_argument("--node", default="node")
    ns = parser.parse_args(args)
    ways: list[Way] = []
    if ns.command is not None:
        ways.append(Command(ns.command))
    if ns.python is not None:
        ways.append(PythonPackage(ns.python))
    if ns.node_project is not None:
        ways.append(NodePackage(ns.node_project, ns.node))
    if not ways:
        parser.error("name at least one of --command, --python, and --node-project")
    if ns.from_dir is not None and not ns.from_dir.is_dir():
        parser.error(f"--from {ns.from_dir} is not a folder")
    if ns.from_dir is not None and ns.mirror is not None:
        parser.error("--mirror serves the catalog's release; a download --from reads a folder")
    for way in ways:
        try:
            for line in check(way, ns.work, ns.from_dir, ns.mirror):
                print(line, flush=True)
        except Failed as error:
            print(f"FAIL: {error}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
