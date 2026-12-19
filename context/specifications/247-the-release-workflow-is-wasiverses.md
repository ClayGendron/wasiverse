# 247: The release workflow is wasiverse's

- **Status:** drafted 2026-12-19 from the owner's request of that day; reviewed before the build the same day, "Do not build yet" until four Mediums were in the text (`../reviews/247-the-release-workflow-is-wasiverses-spec-2026-12-19.md`); its eleven findings are in the text below. Built the same day (landing notes below).
- **Owner:** Clay Gendron
- **Kind:** the release recipe (constitution §5.6): two workflow files are renamed, and what names them follows. No job, step, permission or environment changes. No change to `crates/`, `python/`, `src/` or any guest. Not structural.
- **Depends on:** 231, 233 and 248 (the wasiverse release); 185 (wasi-python's read-back from PyPI).
- **Research it stands on:** the tree at `5570589a` (READ); PyPI's provenance for wasi-python 0.1.8, read 2026-12-19, which names `ClayGendron/wasi-python`, `release.yml`, environment `pypi`.

## Intent

The owner, 2026-12-19: "can we change the wasiverse release yml to just release and update wasi-python to be wasi-python release yml?" The repository becomes wasiverse's, so its plain names are wasiverse's. It is done before wasiverse's first release, because PyPI and every attestation record the file's name for good.

## Decisions

1. **The files.** `.github/workflows/release.yml` becomes `wasi-python-release.yml`, and `.github/workflows/wasiverse-release.yml` becomes `release.yml`, each by `git mv`.
2. **The names shown.** wasi-python's workflow is named `wasi-python release`, and wasiverse's `release`. `accept-release.yml` starts on a workflow's name, so it names `wasi-python release`; left as it is, it would never start for wasi-python, and the release's acceptance would not reach `dev`.
3. **wasiverse's references** say `release.yml`: the three `--signer-workflow` checks, the npm and PyPI read-backs, the loopback registries and the checks that read the file. A download's `User-Agent` is not a file's name and stays.
4. **wasi-python's references** say `wasi-python-release.yml`: its own `--signer-workflow`, the plan's query for green runs to re-use, the set key's and the precheck's path, its judge, its README's badge, the note `release/version.py` writes and the release-process page. `test_front_pages.py` swaps the name and does not add one beside it. `verify_note` is for the version being released; its docstring says that 0.1.8 and earlier are signed by `release.yml`. `.claude/settings.json` pre-approves `gh workflow run wasi-python-release.yml` in place of `release.yml`; wasiverse's release is not pre-approved. It is a permission, so the owner approves the line; asked 2026-12-19, the owner said "not a priority right now", so the line stays `release.yml` and is open.
5. **What is already published keeps its name.** A wasi-python release up to 0.1.8 is signed by `release.yml` for good. The read-back's rehearsal, which reads 0.1.1 from PyPI, keeps `release.yml`. The page "Verify a download" gives both names and says which versions each is for. The CHANGELOG, `context/progress/`, earlier specifications, reviews and memos are records and do not change. Two lines are instructions, not records, and change: 233's step 5 says `release.yml`, and the roadmap's line on wasi-python's publisher says `wasi-python-release.yml`. The badge on PyPI's pages up to 0.1.8 reads `release.yml` and will show wasiverse's runs; it cannot be changed.
6. **wasi-python's signer stays pinned to the tag.** Both products' releases now carry an attestation signed by a `release.yml` of this repository, wasi-python's old ones and wasiverse's. The tag tells them apart: `v<version>` for one; `wasiverse-v<version>`, `sec-runner-*` and `sec-guest-*` for the other. Each wasiverse check names its tag by `--source-ref`. PyPI's provenance names no tag, so there the project and the file tell them apart. wasi-python's documented command already names the tag.

## Design

The second rename takes the name the first one frees, so both land in one commit. References are changed by hand from a list, not by a search and replace, because `release.yml` means three things in the tree: wasi-python's file, wasiverse's, and the signer of wheels already published.

Git does not see two renames, since `release.yml` exists before and after: review it with `git diff -B -M`. A later change to `dev`'s `release.yml` is carried by hand into `wasi-python-release.yml`. `release/set_key.py` names the file in a comment; correcting it moves the set's key, so one build from the pins follows, and it goes in the same push as the rest.

## Scope

In: Decisions 1 to 6. Out: moving wasi-python to a folder of its own; renaming the repository; the names of `wasiverse-ci.yml`, `set-cache.yml` and `docs.yml`; and a dispatch on a tag's ref, which signs and publishes as the tag's push does: a later specification makes those jobs require a push.

## Acceptance criteria

Each new check is seen failing first.

1. The two files stand under their new names and no workflow is named `wasiverse-release.yml`. Beside the names of Decisions 2 to 4, the two files' text is what it was.
2. `accept-release.yml` starts on `wasi-python release` alone, and no two workflows share a name.
3. A check holds that (a) no file outside `context/` and `CHANGELOG.md` names `wasiverse-release.yml`; (b) every `--signer-workflow` in a workflow names that workflow's own file; (c) `npm_release.WORKFLOW_PATH`, the loopback's `path` and `file`, and `pypi_readback`'s wasiverse name are `release.yml`; (d) `ci_plan.WORKFLOWS[0]` exists and its top-level env holds every name of `set_key.ENV`. The landing notes list each `release.yml` left, with which of the three it means.
4. The read-back wants `wasi-python-release.yml` for a new wasi-python wheel, refuses `release.yml` for it, and its rehearsal still wants `release.yml` for 0.1.1. The wasiverse read-back wants `release.yml`.
5. The plan asks for `wasi-python-release.yml`'s runs.
6. `uv run pytest -m "not slow"`, `tests_wasiverse`'s release checks, `actionlint` and the lint tier give what they gave before, beside the checks changed here by name. `test_every_tracked_path_maps_to_an_output_or_to_docs_only` and `test_main_is_linear` fail on this branch before and after.

## What the owner does

1. **PyPI, `wasiverse`:** the pending publisher names the workflow `release.yml`. If it was already made with `wasiverse-release.yml`, replace it.
2. **PyPI, `wasi-python`, before the first wasiverse tag:** remove the publisher that names `release.yml`, which would otherwise trust wasiverse's workflow until the repository is renamed. Before wasi-python's next release, add one naming the repository it is then released from, `wasi-python-release.yml` and environment `pypi`, the only one (the ruling of 2026-11-05). No publisher of `wasi-python` ever names `release.yml` again.
3. **`.claude/settings.json`:** approve the line of Decision 4, before publishing is turned on. Until then an agent may start wasiverse's release workflow without asking.

## Landing notes

Built 2026-12-19 on `wasiverse-build` above `5a4d92de`, by the session that wrote the specification. The owner asked the same day for the first release to go out that day, so this lands before the first run of the release workflow.

- **What landed.** Decisions 1 to 6. The two files moved by `git mv`; `git diff -B -M` shows two renames, with only the named lines changed. Each file's `name:`, `accept-release.yml`'s `workflows:`, and one comment each in `set-cache.yml` and `wasiverse-ci.yml`. wasi-python's references: `release/ci_plan.py` (`WORKFLOWS` and the query for runs), `release/precheck.py`, `release/set_key.py`, `release/version.py`, `release/pypi_readback.py` (`WORKFLOW`), its judge (`tests/checks/test_rules.py`, `tests/checks/test_v1_5_rebuild_from_pins.py`, `tests/harness/scan.py`, six files under `tests/unit/`), `tests_wasiverse/test_ci_python_set.py`, `tests_wasiverse/test_front_pages.py`, `docs/contributing/release-process.md` and `wasi-python/README.md`. wasiverse's references: `release/loopback_registries.py`, `release/npm_release.py`, `release/pypi_readback.py` (`WASIVERSE_WORKFLOW`) and five files under `tests_wasiverse/`.
- **The read-back.** `release/pypi_readback.py` wants `wasi-python-release.yml` for a new wasi-python wheel. A new `REHEARSAL_WORKFLOW = "release.yml"` is what the rehearsal on 0.1.1 wants; `judge_once` and `check` take the workflow as a parameter and `rehearse` passes the rehearsal's.
- **New checks, each seen failing first.** `tests_wasiverse/test_release_workflow.py::test_each_product_is_released_by_the_file_that_names_it` (criterion 3 a to c, and criterion 2): seen failing with `npm_release.WORKFLOW_PATH` put back, naming the file. `::test_the_plan_reads_wasi_pythons_own_workflow` (criterion 3 d and 5): seen failing before the plan was changed. `tests/unit/test_pypi_readback.py`, the case "the workflow that signed the old releases" (criterion 4): seen failing with `WORKFLOW` put back, with four more of that file's tests.
- **Each `release.yml` left**, outside `context/` and `CHANGELOG.md`, as the tree stands.
  - wasiverse's file: `.github/workflows/release.yml:591`, `:869`, `:2281` (its own signer); `release/loopback_registries.py:61-62`; `release/npm_release.py:31`, `:64`; `release/pypi_readback.py:273`, `:279`; `tests_wasiverse/test_check_glibc_floor.py:442`, `test_download_and_manifest.py:418`, `test_files_beside_a_program.py:753`, `test_program_rust_pin.py:27`, `test_release_workflow.py:37`, `:985`.
  - The signer of wheels already published: `release/pypi_readback.py:49`, `:54`; `release/version.py:483`; `tests/unit/test_pypi_readback.py:107` (the refused case), `:208` (the rehearsal's publisher); `tests_wasiverse/test_release_workflow.py:1018`; `docs/how-to/verify-a-download.md:17`.
  - wasi-python's file, under its old name: `.claude/settings.json:15` alone, open (below).
- **Gates, on this machine.**
  - The eight wasi-python files of the review before the build: 2 failed, 1166 passed, 64 skipped. The two are criterion 6's. The reviewer's trial gave 1165 passed; the one more is the new refused case.
  - Nine files of `tests_wasiverse` (the release's workflow, publishing, archives and signing checks, the CI's classifier and Python set, the front pages, the glibc floor, the Rust pin), with the release linters required: 296 passed, 6 skipped. The six want PowerShell, `llvm-readelf`, a glibc or a Linux shell.
  - `test_download_and_manifest.py` and `test_files_beside_a_program.py`: the one test of each that reads the workflow passes. The rest of the two files run programs that are not built on this machine, and are not evidence here.
  - `uv run pytest tests/lint`: 14 passed. `ruff check` and `ruff format --check` on `release`, `tests` and `tests_wasiverse`: clean.
  - `actionlint` on the five workflows touched: the same eight shellcheck notes before and after, six in wasi-python's file and two in `accept-release.yml`. None is in wasiverse's file.
  - The fast tier, `uv run pytest -m "not slow"`, in a clean clone at `5a4d92de` and again with this change applied: 5 failed and 4004 passed before, 5 failed and 4005 passed after, the same five by name. They are criterion 6's two, `tests/unit/test_landing_lane.py::test_this_repository_is_linear` (the same merge commits), and two more, `tests/checks/test_v1_4_public_api.py::test_every_public_name_is_documented` and `tests/unit/test_package_list.py::test_a_folder_with_no_metadata_raises`, which fail the same way without this change (why was not read). The one more pass is the new refused case.
- **The set's key moved**, as Design says: the next run of wasi-python's workflow builds the set from the pins.
- **Open, the owner's.** `.claude/settings.json:15` still pre-approves `gh workflow run release.yml`, which now starts wasiverse's release; to be settled before publishing is turned on (Decision 4). The owner's steps 1 to 3 above. The owner said on 2026-12-19 that the pending publisher for `wasiverse` was made, told to name `release.yml`; PyPI's page is theirs to read, and it was not read back here.
- **The settings line, settled later the same day.** After the security review before 0.1.0 named it (its Medium 1), the owner was asked again and said "yes, remove the settings line". `.claude/settings.json` no longer pre-approves `gh workflow run` for any workflow; Decision 4's replacement line for `wasi-python-release.yml` was not asked for and is not added. The two notes above that call the line open are of the build's hour.
- **No news file yet.** This branch carries none for its specifications. 247's is written at the branch's pull request into `dev`, with its judge claim: `tests/checks/test_rules.py`, `tests/checks/test_v1_5_rebuild_from_pins.py` and `tests/harness/scan.py` change by name only.
- **Review.** Before the build: `../reviews/247-the-release-workflow-is-wasiverses-spec-2026-12-19.md`, its eleven findings answered in its Disposition. Of the build: `../reviews/247-the-release-workflow-is-wasiverses-build-2026-12-19.md`.
