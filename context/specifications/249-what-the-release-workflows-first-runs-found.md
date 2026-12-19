# 249: What the release workflow's first runs found

- **Status:** drafted and built 2026-12-19, the day the owner asked for the first release ("we need to release this today"). It grows by one decision for each fault a dry run finds, until the first tag.
- **Owner:** Clay Gendron
- **Kind:** the release recipe (constitution §5.6): `guests/python/build_layered.sh` and the guest job of `.github/workflows/release.yml`. No change to `crates/`, `python/`, `src/`, any guest's source or the artifact set. Not structural.
- **Depends on:** 231 (the release), 247 (the workflow's name).
- **Research it stands on:** run 50507138382, the first dispatch of `release.yml`, on `wasiverse-build` at `4d02ebe0` (READ, the two failed jobs' logs).

## Intent

The release workflow had never run from start to finish. Its first dispatch stopped five minutes in. Each fault a run finds is fixed here, with a check that holds the fix, so the tag's run meets none of them.

## Decisions

1. **The layered Python build hands each step to `sh`.** Both guest jobs stopped at `scripts/steps/37_plot_libs.sh: Permission denied`, exit 126. Eight step scripts are not executable in the tree (`37_plot_libs.sh`, `38_openblas.sh`, `39_cairo_libs.sh`, `55_matplotlib.sh`, `56_cairocffi.sh`, `57_scipy.sh`, `58_sklearn.sh`, and `apply_patches.sh`, which `common.sh` already hands to `sh`). The product's own build never needed them to be: `scripts/build.sh` runs `sh "$script"`. `build_layered.sh` ran a step by its path alone. It now runs `sh "$REPO_ROOT/$backing"`. Every step script begins `#!/bin/sh`, so a step that was executable runs under the same shell as before. The scripts' modes are left alone: they are wasi-python's files, and its build does not read the mode.
2. **A failed guest job keeps the Python layers it made.** The job builds Python first, then seven more programs, then runs their checks, all in one step. The layer cache was saved only if that whole step passed, so a fault late in the step would cost the next run the whole Python build again. The save now runs unless the job is cancelled. A cache's name is taken once and cannot be written again, so the name gains a short name of the layers held: sixteen hex digits of the SHA-256 of the sorted list of the cache folder's files. The restore asks for the bare name, which no cache has, and so takes the newest cache of the same inputs by prefix. A job that ends holding the layers it began with saves nothing, and so does a job that failed before it read the cache.
3. **A layer is whole or absent.** `build_layered.sh` writes a layer to a temporary name and renames it (READ, `archive_layer`), so a job that fails mid-step saves no half layer. A leftover temporary file would change the set's name and nothing else.

## Design

The guest job gains two small steps that name the layers held, one after the restore and one after the build, and the save reads both. The names are a listing's hash, not the files' bytes: a layer's own name already carries the key of its inputs, which `build_layered.sh` computes. Nothing here reaches an artifact's bytes. The newest cache of the same inputs is the one restored, which is the fullest unless two runs overlap; a run that restores the smaller one builds the difference, and saves it only if no cache has that set's name yet.

## Scope

In: Decisions 1 to 3. Out: making the step scripts executable; splitting the guest job's one step; what a tag's run can restore (a tag's run reads caches of its own ref and of the default branch, so the first run of a tag builds from the pins: READ, GitHub's rule on cache scope, not tried).

## Acceptance criteria

Each new check is seen failing first.

1. `build_layered.sh` starts a step with `sh`, and no line starts one by its path alone. `scripts/build.sh` still starts a step with `sh`.
2. In the guest job, the layers are named after the restore and again after the build; the save follows the second naming, runs unless cancelled, is skipped when the two names agree, and saves under the restore's name with the second name after it. The restore's fallback names are that name with a dash, then the architecture's prefix. The save is also skipped when the first naming did not run.
3. `actionlint` is clean on `release.yml`; the release's workflow checks pass with the linters required; `uv run pytest tests/lint` passes.
4. The next dispatch passes step `37a` on both architectures.

## Landing notes

Built 2026-12-19 on `wasiverse-build` above `b53634c3`.

- **Checks, each seen failing first.** `tests_wasiverse/test_release_workflow.py::test_the_python_build_starts_each_step_as_the_products_own_build_does` and `::test_a_failed_guest_build_keeps_the_python_layers_it_made`.
- **Gates.** Five release check files with the linters required (`test_release_workflow.py`, `test_release_publish.py`, `test_release_signing.py`, `test_release_archives.py`, `test_ci_classifier.py`): 195 passed, 4 skipped. `actionlint` on `release.yml`: clean. `bash -n guests/python/build_layered.sh`: clean. `uv run pytest tests/lint`: 14 passed, after four wrapped paragraphs of the structural review of 2026-12-19 were joined (a write-in, no word changed).
- **Known and left.** A job that reaches its 180-minute limit is cancelled and saves nothing. Layers are saved before `set_key.py verify` judges the set, which is safe because a layer's name is its inputs' key and the set is judged again by every run that uses it.
- **Not run here.** The layered build itself: it takes the pinned sources and hours. Criterion 4 is read from the next dispatch.
- **Review.** One review, of the specification and the build together, since the fault and its fix were found the same hour: `../reviews/249-what-the-release-workflows-first-runs-found-build-2026-12-19.md`.
