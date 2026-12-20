"""The key of the built Python set and the check that a set is this commit's: what the key hashes,
what moves it, and each way a set folder can differ from this checkout's inputs."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
STEPS = SCRIPTS / "steps"

ENV = {
    "SOURCE_DATE_EPOCH": "1767225600",
    "UV_VERSION": "0.9.22",
    "UV_LOCKED": "1",
    "UV_PYTHON": "3.14.2",
    "UV_BUILD_CONSTRAINT": "release/build-constraints.txt",
}


def _load_set_key() -> ModuleType:
    spec = importlib.util.spec_from_file_location("set_key", REPO_ROOT / "release" / "set_key.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sk = _load_set_key()

# A repository with the shape the key reads: a step, a recipe, the pins, the build's checks, and
# a tests folder with a package of the same checks, which the build never reads.
FAKE = {
    "scripts/build.sh": "echo build\n",
    "scripts/assemble_artifacts.py": (
        "import hashlib\nRESEARCH_PINS = {'research.zip'}\n"
        "def sha256(p):\n    return hashlib.sha256(p.read_bytes()).hexdigest()\n"
    ),
    "scripts/bench_x.py": "print(1)\n",
    "scripts/buildcheck/__init__.py": "",
    "scripts/buildcheck/constructors.py": "from buildcheck import wasm\n",
    "scripts/buildcheck/wasm.py": "import json\n",
    "recipes/a.patch": "--- a\n",
    "downloads/SHA256SUMS": f"{'1' * 64}  zlib.tar.gz\n{'2' * 64}  research.zip\n",
    "release/set_key.py": "# stand-in\n",
    "release/build-constraints.txt": "hatchling==1\n",
    "tests/harness/__init__.py": "",
    "tests/harness/constructors.py": "from harness import wasm\n",
    "tests/harness/wasm.py": "import json\n",
    "tests/checks/test_x.py": "def test_x(): pass\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for rel, text in FAKE.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    return tmp_path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _set(repo: Path, folder: Path) -> Path:
    """A whole set of this repository's inputs: two files, MANIFEST as assemble makes it, sums."""
    folder.mkdir()
    (folder / "python.wasm").write_bytes(b"\0asm")
    (folder / "LICENSES").mkdir()
    (folder / "LICENSES" / "a.txt").write_text("licence\n")
    pins, recipes = sk.manifest_lines(repo)
    (folder / "MANIFEST").write_text("\n".join(["python 3.15.0", *pins, *recipes]) + "\n")
    files = sorted(p for p in folder.rglob("*") if p.is_file())
    (folder / "SHA256SUMS").write_text(
        "".join(f"{_sha(p.read_bytes())}  {p.relative_to(folder).as_posix()}\n" for p in files)
    )
    return folder


# The key


def test_the_closure_is_the_trees_the_pins_and_the_key_alone(repo: Path) -> None:
    got = sk.closure(repo)
    assert "scripts/buildcheck/__init__.py" in got and "scripts/buildcheck/wasm.py" in got
    assert "scripts/buildcheck/constructors.py" in got
    assert "downloads/SHA256SUMS" in got and "scripts/bench_x.py" in got
    assert "release/set_key.py" in got and "release/build-constraints.txt" in got
    assert not [rel for rel in got if rel.startswith("tests/")]


def test_the_key_moves_with_an_input_and_not_with_anything_else(repo: Path) -> None:
    first = sk.key(repo, ENV)
    assert first.startswith(sk.PREFIX) and first == sk.key(repo, ENV)
    (repo / "tests" / "checks" / "test_x.py").write_text("def test_y(): pass\n")
    (repo / "tests" / "harness" / "wasm.py").write_text("x = 1\n")
    assert sk.key(repo, ENV) == first
    for rel in ("recipes/a.patch", "scripts/buildcheck/wasm.py", "downloads/SHA256SUMS"):
        before = (repo / rel).read_text()
        (repo / rel).write_text(before + "\n")
        assert sk.key(repo, ENV) != first, rel
        (repo / rel).write_text(before)
    assert sk.key(repo, ENV) == first
    assert sk.key(repo, {**ENV, "UV_VERSION": "0.9.23"}) != first


def test_the_key_refuses_a_missing_variable(repo: Path) -> None:
    with pytest.raises(SystemExit, match="UV_PYTHON"):
        sk.key(repo, {k: v for k, v in ENV.items() if k != "UV_PYTHON"})


# The build's own checks are in the key because they are under scripts/. That holds only while
# every module they run is found there: the steps put scripts/ alone on PYTHONPATH, and the checks
# import nothing but the standard library and each other.

RUN_A_MODULE = re.compile(r'PYTHONPATH="?\$HERE/([\w./-]+)[^\n]*?\s-m\s+([\w.]+)')


def _files_of(module: str, repo: Path) -> list[str]:
    """The files under scripts/ an import of `module` runs: each package's `__init__.py` on the
    way, then the module itself, as far as they are found."""
    parts, files = module.split("."), []
    for k in range(1, len(parts) + 1):
        stem = Path("scripts", *parts[:k])
        hit = next(
            (p for p in (stem / "__init__.py", stem.with_suffix(".py")) if (repo / p).is_file()),
            None,
        )
        if hit is None:
            break
        files.append(hit.as_posix())
    return files


def import_problems(todo: list[tuple[str, str]], repo: Path, closure: set[str]) -> list[str]:
    """Each (importer, module) followed through every local import: a module found neither under
    scripts/ nor in the standard library is named, and so is a file it runs that the key lacks."""
    problems, seen = [], set()
    while todo:
        by, module = todo.pop()
        if module in seen:
            continue
        seen.add(module)
        if module.split(".")[0] in sys.stdlib_module_names:
            continue
        files = _files_of(module, repo)
        if len(files) != len(module.split(".")):
            problems.append(f"{by} needs {module}, which is neither under scripts/ nor the stdlib")
        for rel in files:
            if rel not in closure:
                problems.append(f"{rel} is run by the build and not in the key")
            for n in ast.walk(ast.parse((repo / rel).read_text(encoding="utf-8"))):
                if isinstance(n, ast.Import):
                    todo += [(rel, a.name) for a in n.names]
                elif isinstance(n, ast.ImportFrom) and n.level:
                    problems.append(f"{rel} imports relatively, which this walk does not follow")
                elif isinstance(n, ast.ImportFrom) and n.module:
                    todo.append((rel, n.module))
                    # A name imported from a package is followed when it is one of its modules.
                    for a in n.names:
                        sub = f"{n.module}.{a.name}"
                        if len(_files_of(sub, repo)) == len(sub.split(".")):
                            todo.append((rel, sub))
    return sorted(set(problems))


def module_problems(steps: dict[str, str], repo: Path, closure: set[str]) -> list[str]:
    """Each module a step runs with `-m` from another folder than scripts/, and each import
    problem of the modules it runs from there."""
    problems, todo = [], []
    for rel, text in steps.items():
        for m in RUN_A_MODULE.finditer(text):
            if m[1] != "scripts":
                problems.append(f"{rel} runs -m {m[2]} with PYTHONPATH {m[1]}, not scripts")
            else:
                todo.append((rel, m[2]))
    return problems + import_problems(todo, repo, closure)


def _step_texts() -> dict[str, str]:
    return {
        p.relative_to(REPO_ROOT).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(STEPS.glob("*.sh"))
    }


def test_every_module_a_step_runs_is_in_the_key() -> None:
    steps = _step_texts()
    assert any("-m buildcheck.constructors" in t for t in steps.values())
    assert any("-m buildcheck.import_list" in t for t in steps.values())
    closure = set(sk.closure(REPO_ROOT))
    assert module_problems(steps, REPO_ROOT, closure) == []


def test_every_file_the_rust_gates_import_is_in_the_key() -> None:
    """Steps 52 and 60 run scripts/rust_objects.py by its path, and it imports the wasm reader."""
    closure = set(sk.closure(REPO_ROOT))
    assert "scripts/rust_objects.py" in closure
    assert import_problems([("step 52", "rust_objects")], REPO_ROOT, closure) == []


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        (
            'PYTHONPATH="$HERE/tests" "$HOSTPY" -m harness.constructors "$1"\n',
            "runs -m harness.constructors with PYTHONPATH tests, not scripts",
        ),
        (
            'PYTHONPATH="$HERE/scripts" "$HOSTPY" -m buildcheck.gate2 "$1"\n',
            "needs buildcheck.gate2, which is neither under scripts/ nor the stdlib",
        ),
    ],
    ids=["another root", "a module that is not there"],
)
def test_a_step_that_runs_a_module_the_key_does_not_hold_is_named(line: str, problem: str) -> None:
    steps = {"scripts/steps/x.sh": line}
    problems = module_problems(steps, REPO_ROOT, set(sk.closure(REPO_ROOT)))
    assert any(problem in p for p in problems), problems


def test_a_check_that_imports_a_file_the_key_does_not_hold_is_named(repo: Path) -> None:
    (repo / "scripts" / "buildcheck" / "wasm.py").write_text("import helper_outside\n")
    (repo / "scripts" / "helper_outside.py").write_text("")  # present, and not tracked
    steps = {"scripts/steps/x.sh": 'PYTHONPATH="$HERE/scripts" -m buildcheck.constructors\n'}
    problems = module_problems(steps, repo, set(sk.closure(repo)))
    assert problems == ["scripts/helper_outside.py is run by the build and not in the key"]


def test_nothing_under_scripts_is_imported_ahead_of_the_stdlib() -> None:
    """The steps put scripts/ first on PYTHONPATH, so a file there named as a standard module, or
    sitecustomize, would be what the build's checks import in its place."""
    names = {p.name.removesuffix(".py") for p in SCRIPTS.iterdir()}
    bad = set(sys.stdlib_module_names) | {"sitecustomize", "usercustomize"}
    assert sorted(names & bad) == []


# The set is this commit's


def _verify(repo: Path, folder: Path, **kw) -> list[str]:
    return sk.verify(folder, repo, environ=ENV, **kw)


CASES = {
    "a changed byte": (lambda r, s: (s / "python.wasm").write_bytes(b"\0asn"), "not the bytes"),
    "an extra file": (lambda r, s: (s / "extra").write_text("x"), "does not list"),
    "a missing file": (lambda r, s: (s / "LICENSES" / "a.txt").unlink(), "absent"),
    "a recipe changed after the build": (
        lambda r, s: (r / "recipes" / "a.patch").write_text("--- b\n"),
        "recipe lines",
    ),
    "a pin changed after the build": (
        lambda r, s: (r / "downloads" / "SHA256SUMS").write_text(f"{'3' * 64}  zlib.tar.gz\n"),
        "pin lines",
    ),
    "no MANIFEST": (lambda r, s: None, None),
}


@pytest.mark.parametrize("case", CASES)
def test_the_set_check_refuses_other_bytes(case: str, repo: Path, tmp_path: Path) -> None:
    folder = _set(repo, tmp_path / "set")
    assert _verify(repo, folder) == []
    assert _verify(repo, folder, want_key=sk.key(repo, ENV)) == []
    change, want = CASES[case]
    if want is None:  # MANIFEST removed and SHA256SUMS rewritten to match: still refused
        (folder / "MANIFEST").unlink()
        files = sorted(p for p in folder.rglob("*") if p.is_file() and p.name != "SHA256SUMS")
        (folder / "SHA256SUMS").write_text(
            "".join(f"{_sha(p.read_bytes())}  {p.relative_to(folder).as_posix()}\n" for p in files)
        )
        want = "MANIFEST: absent"
    else:
        change(repo, folder)
    assert any(want in e for e in _verify(repo, folder)), _verify(repo, folder)


def test_the_set_check_refuses_another_key(repo: Path, tmp_path: Path) -> None:
    folder = _set(repo, tmp_path / "set")
    errors = _verify(repo, folder, want_key=sk.PREFIX + "0" * 64)
    assert len(errors) == 1 and errors[0].startswith("key: this checkout gives"), errors
