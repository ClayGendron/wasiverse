# wasiverse-0.1.0: structural review against the rubric, 2026-12-19

- **Date:** 2026-12-19
- **Reviewer:** an agent (Claude Fable 5.2), a fresh sub-agent of the release session; not the author
- **Reviewed:** `wasiverse-build` at `5a4d92ded22e04ad94e91d3052df45e9e5b1a52c` (`git rev-parse HEAD`, EXECUTED), the commit before the bump. Its `crates/`, `python/wasiverse` and the Node package's JavaScript are what ships. The tree also held an uncommitted rename of two workflow files (specification 247). It touches no file under `crates/` or `python/`, and it is another reviewer's. It was not read here.
- **Compared with:** `wasiverse-0.1.0-structural-review-2026-12-14.md`, which read `426bbd6`. Between the two stands a review that is not a release review, `../research/2026-12-18-a-structural-review-of-wasiverse-before-0-1-0.md`, which read `417f4882` and found six Highs. Each is checked below.
- **Run:** none read. This review made no `gh` call and dispatched no run.
- **Box:** 45 minutes. It began at 10:39 Eastern by the machine's clock. Reading and probes ended at about 10:50, and the writing followed, inside the box. What was not read is listed at the end.

Labels: **EXECUTED** is a command run on this tree at the commit above. **READ** is code or a document read. **INFERRED** is concluded from the two without a run.

The change since `426bbd6` is large. `git diff 426bbd6..HEAD --shortstat -- crates python` gives 292 files, 42,318 lines added and 15,829 removed, over 328 commits (EXECUTED). The crates were re-layered around a front door, the `wasiverse` crate. So this review measured everything, checked the letter of the rule for `crates/` whole, and read the new state-holding code. It did not read every changed line.

## Measurements (EXECUTED)

| what | then (`426bbd6`) | now (`5a4d92de`) | command |
|---|---|---|---|
| Python module sizes (R7) | 17 files, 9,499 lines. Largest `_tool_host.py` 1,379, `_runner.py` 1,284 | 20 files, 7,157 lines, with `_native.pyi` 132. Largest `_mounts.py` 1,169, `_tool_schema.py` 787, `tools.py` 779, `_session.py` 653. `_tool_host.py` is gone. `_runner.py` is 128 | `wc -l python/wasiverse/*.py python/wasiverse/*.pyi \| sort -n` |
| Python functions over 80 lines (R7) | 0, longest 79 | 0, longest 77 (`cli.py:191` `_run_main`), then 73 (`_mounts.py:978` `_invoke_op`) | the `ast` one-liner of `README.md`, over `python/wasiverse` |
| Rust module sizes (R7) | 52 files, 23,768 lines. One past 1,500: `wasiverse-wasi-p1/src/syscalls/fd.rs` 1,685 | 90 files, 38,281 lines. `fd.rs` is split into four files, the largest 550. One past 1,500: `wasiverse-core/src/session.rs` **1,826** (1,341 then). Next `mem_fs.rs` 1,183, `syscalls/path.rs` 1,155, `step.rs` 1,110, `tools/json.rs` 1,062, front door `session.rs` 1,056 | `find crates -path '*/src/*' -name '*.rs' \| xargs wc -l \| sort -n` |
| Rust lines per crate (R7) | core 7,740; wasi-p1 9,941; py 1,968; node 1,936; cli 1,658; manifest 525 | core 8,700; wasi-p1 9,987; `wasiverse` (front door and command) 12,347; catalog 990; manifest 652; py 2,179; node 2,142; tools 1,284 | `find crates/<crate>/src -name '*.rs' \| xargs cat \| wc -l` |
| Rust functions over 80 lines, tests left out (R7) | 27, four over 150 | 27, four over 150: `session.rs:1469` `prepare_snapshot` 252, `step.rs:709` `start` 235, `session.rs:660` `start_turn_step` 199, `zip_fs.rs:113` `from_bytes_with_budget` 159 | a brace-matching scan written for this review, comments and strings stripped |
| JavaScript sizes and long functions (R7) | `index.cjs` 1,116; two functions over 80 | `index.cjs` 887, `lib/mounts.cjs` 452, `lib/errors.cjs` 181, `lib/tools.cjs` 153, `lib/platform.cjs` 147. Two over 80, both in `lib/mounts.cjs`: `dispatchAsync` 91 (`:320`), `dispatchSync` 87 (`:232`) | `wc -l`, and a brace-matching scan |
| `unsafe` in `crates/` (R2, R3) | 40 items in three files | 40 items in the same three files: `wasiverse-core/src/cache.rs` 1, `platform/posix.rs` 16, `platform/windows.rs` 23. None elsewhere. `#[allow(unsafe_code)]` appears in those three files only (1, 8, 11). 90 files carry `#![forbid(unsafe_code)]`, 14 carry `#![deny(unsafe_code)]` | `grep -rnE '\bunsafe\b' crates --include='*.rs'`, comment lines and the lint attributes left out; `grep -rn 'allow(unsafe_code)'` |
| Forbidden crates (R3) | none | `tokio` and `wasmtime-wasi` are not in `Cargo.lock` at all (0 and 0). `cargo tree` of `wasiverse-core` and `wasiverse-wasi-p1`, every feature on, names no `tokio`, `wasmtime-wasi`, `pyo3`, `napi`, `clap` or `ureq`. `pyo3` is in `wasiverse-py` alone, `napi` in `wasiverse-node` alone. One `wasmtime`, 51.0.2 | `grep -c 'name = "tokio"' Cargo.lock`; `cargo tree --offline -p <crate> --edges no-dev --all-features` |
| Who depends on what (R3) | the Python binding named five crates | `wasiverse-py` depends on `pyo3` and `wasiverse`. `wasiverse-node` depends on `napi`, `serde` and `wasiverse`. The command still names lower crates in seven listed places | `crates/*/Cargo.toml` READ; `uv run --no-sync pytest tests_wasiverse/test_crate_layers.py -q` gives **6 passed** |
| Rust statics (R4) | 3, all in process modules | 6 non-test statics. `wasiverse-core/src/process.rs:264` `PROCESS`. `wasiverse-node/src/process.rs:31,32,206,210` (`NODE_STATE`, `NODE_CV`, `CACHE_WARNING`, `CACHE_WARNING_SINK`). `wasiverse/src/tools/json.rs:116` `NULL`, a constant value that nothing writes. No `thread_local!`, `lazy_static` or `LazyLock` | `grep -rnE '\bstatic\b\|thread_local!\|lazy_static\|LazyLock\|once_cell' crates --include='*.rs'` |
| Python module-level mutables and locks (R4) | 1 singleton, 0 locks outside `_process.py` | 1 singleton, `_process.py:238` `_STATE`. No module-level `threading` object anywhere. Five module-level tables (`tools.py:633`, `_tool_schema.py:424`, `_mounts.py:39,40`, `cli.py:26`), each filled at import and read after | the `grep` of `README.md`, over `python/wasiverse` |
| JavaScript module-level `let` (R4) | 2 | 4 in `index.cjs`: `cachedNative` `:26`, `nativeDir` `:27`, `testCatalogPath` `:30`, `defaultWasiverse` `:843` | `grep -nE '^(let\|var) '` |
| Platform branches (R5) | Python 0; Rust in `platform/`, the manifest and `os_fs.rs` | Python 0 by the rule's three names. Rust: `platform/mod.rs` 42 lines, `platform/posix.rs` 9, `wasiverse-manifest/src/lib.rs` 8, `wasiverse-wasi-p1/src/os_fs.rs` 24. None in the front door, the catalog or either binding. JavaScript: `lib/platform.cjs:80-81` and `bin/wasiverse.cjs:17` | the `grep` of `README.md`; `grep -rnE 'cfg\([^)]*(unix\|windows\|target_os\|target_family)' crates` |
| Private names the checks patch (R6) | 3 names of `_artifacts`, 7 calls | 3 names of the package, 6 calls: `_artifacts._catalog` 4, `_door_tools._Call` 1, `_wasm_run._start_wasm` 1. One more patches a conformance script | `grep -rhoE 'monkeypatch\.setattr\(\s*"?[\w.]+"?,\s*"_\w+"' tests_wasiverse` |
| Sleeps in tests (R6) | 0 and 0; 4 `setTimeout` | `time.sleep(` 0 in `tests_wasiverse/test_*.py`. `thread::sleep` 1 in `crates/*/tests`, the delay of a stand-in server (`wasiverse/tests/command.rs:196`). `setTimeout` 8 in `node_bun.test.mjs` | `grep -rn` |
| `Any` and `type: ignore` (R7) | 366 and 4 | **404** and 4 | `grep -ro '\bAny\b'`; `grep -rn 'type: ignore'` |
| Type checker, lint, format (R7) | green | `mypy --strict python/wasiverse`: no issues in 21 files. `ruff check` passes. `ruff format --check`: 21 files formatted. `cargo +1.100.0 fmt --all --check` prints nothing | each run directly |
| Python import graph (R3) | 0 top-level cycles, 2 deferred | 0 top-level cycles. 3 through function-local imports: `_process` and `_types`, `_artifacts` and `_run`, `_run` and `_snapshot`. `_process.py:62,214` is the only importer of `wasiverse._native` | an `ast` walk written for this review |
| Citations of the archive (R7) | 0 | 0 in `python/wasiverse`. `cargo test -p wasiverse-core --test repo_hygiene` gives **2 passed** | `grep`, and the test |
| Public surface snapshot (R1) | `public_api.txt` 106 lines | 113 lines; its last line is `commands: wasiverse` | `wc -l`, READ |

One check could not run. `tests_wasiverse/test_parity_map.py` holds the Python ceilings, the platform rule, the lock rule and the surface snapshot (`:244-293`, READ). It imports `wasiverse`, whose native module is not built in this tree's environment, and this review may not build it. The first three rules were measured by hand above and hold. The snapshot comparison is INFERRED from CI, not seen.

## Probes (EXECUTED)

- `cargo test --offline -p wasiverse-core --test expiry --test repo_hygiene`: 11 passed, 2 passed.
- `cargo test --offline -p wasiverse --lib session::`: 1 passed, the table of the front door's turn slot (`crates/wasiverse/src/session.rs:1006`).
- `cargo test --offline -p wasiverse --test process_cap`: 1 passed.
- `cargo test --offline -p wasiverse --lib -- options:: front_door:: snapshot_too_large`: 6 passed, the snapshot's ten minutes and the rule for compiled programs among them.
- `uv run --no-sync pytest tests_wasiverse/test_crate_layers.py -q`: 6 passed.

## The letter of the rule for `crates/`

Each line of AGENTS.md's rule holds at `5a4d92de`.

- **`unsafe` stays in the audited seam.** 40 items in `cache.rs`, `platform/posix.rs` and `platform/windows.rs`, as at the last review (EXECUTED). The one cache load is still `Module::deserialize_open_file`. The check of a downloaded compiled program against its pin moved into the engine (`cache.rs` `install_pinned_precompiled`), and the front door alone decides whether a download may install one (`crates/wasiverse/src/front_door.rs:330-336`, READ, with its unit test passing).
- **No `tokio` or `wasmtime-wasi`** in `wasiverse-core` or `wasiverse-wasi-p1`, and none in the lock file (EXECUTED).
- **No `pyo3` or `napi` in `wasiverse-core`** or in any crate below a binding (EXECUTED).
- **No global mutable state outside a process state module.** The engine has one static, in `process.rs`. The Node binding has four, in its `process.rs`. The sessions' timer added a queue, a thread and two flags. They are behind one field of `ProcessState` (`process.rs:190`), not statics (READ). The count of tool calls left running is a field of `AtomicStats` in the same module (`process.rs:68`), as specification 242's Kind line required (READ).
- **Specification 244 was reviewed as structural before it was built.** Its Kind line carries the word, and `244-a-sessions-life-is-the-front-doors-spec-2026-12-18.md` holds the eight rows (READ). Specifications 240 to 243 and 245 to 248 say why they are not structural (their Kind lines, READ). The measurements above find nothing in the code that says otherwise (EXECUTED).

## The six Highs of 2026-12-18, checked in the code

| finding | state | evidence |
|---|---|---|
| H1 a snapshot's default deadline decided twice | closed | `crates/wasiverse/src/options.rs:478,495-497` is the one 600 (READ). Python has no constant of its own (`grep` of `_snapshot.py`, EXECUTED). Node asks the binding (`wasiverse-node/src/options.rs:419`). The unit test passed (EXECUTED) |
| H2 determinism written five times | closed | one default and one preset, `options.rs:109-144`. Python asks the binding for the preset (`_types.py:387-395`). Node starts from `Determinism::default()` (`wasiverse-node/src/options.rs:236-258`). The command starts from the preset (`cli/run.rs:363-376`) (READ) |
| H3 the Rust surface hands out lower crates' types | closed | `crates/wasiverse/src/lib.rs:34-60` READ. `Catalog`, `Snapshot`, `SnapshotOrigin`, `StoreError` and `DownloadedFile` are the crate's own. The file request types are public by the owner's ruling of 2026-12-18, and `FsError`, `FsRequest`, `FsReply` and `FileRecord` are `#[non_exhaustive]` (`wasiverse-wasi-p1/src/fs.rs:83,195,347`, `types.rs:425`) |
| H4 the snapshot file carries the other product's name | closed | `wasiverse-core/src/snapshot.rs:19` is `wasiverse snapshot`. A file of the other product is refused in words (`:22,289-291`). The origin's fields are `memory_sha256`, `wasm_sha256`, `sandbox_paths` (READ) |
| H5 Python decides for itself | closed in the main | Python is 7,157 lines against the `wasiverse` crate's 12,347. It sends only the limits a caller named (`_UNSET`, `_session.py:121-123`). `_session.py` holds no lock, no phase and no timer (EXECUTED `grep`). What is left is Medium M2 below |
| H6 bindings and the command reach past the front door | closed for both bindings | their `Cargo.toml` files name `wasiverse` alone, and `test_crate_layers.py:127` holds it with a list that may only shrink (EXECUTED, 6 passed). The command's seven uses are in that list. Both bindings reach lower types through the hidden `wasiverse::internal`, which the check does not count (Medium M2) |

## The eight rows

| row | then (`426bbd6`) | now (`5a4d92de`) | reason |
|---|---|---|---|
| R1 Contract | Adequate | **Adequate** | Every error has one stable code from the front door (`Error::code()`), and both bindings map on it (`wasiverse-py/src/front.rs:41-93`, `wasiverse-node/src/convert.rs:20-22`, READ). The Python surface is snapshotted. The Rust crate's surface and `index.d.ts` have no snapshot (L6). Details still cross a boundary inside a message in four places (M4). |
| R2 Safety | Strong | **Strong** | `unsafe` is where it was. Defaults are decided once, in the front door, and the unit tests that hold them pass (EXECUTED). The front door alone decides whether a compiled program is installed. No default was loosened in the code read. |
| R3 Layering | Adequate | **Adequate**, moved toward Strong | The crates point one way and a check holds the bindings to the front door (EXECUTED). Against that, mount staging is still written three times (M3), and `wasiverse::internal` is a second door the check does not see (M2). |
| R4 Process state | Strong | **Strong** | One owner per host, the lock order written at the top of `wasiverse-core/src/process.rs:5-23`, and the timer's state on the process object. Python lost its second session state machine. The session now has two enums, `SessionPhase` in the engine and `Work` in the front door, and the second has a table test that passed. Python's own lock-order note is stale (L1). |
| R5 Portability | Strong | **Strong** | No platform branch entered the front door, the catalog or a binding (EXECUTED). Two launchers branch outside a platform module (L5). No Windows or Linux leg was seen by this review. |
| R6 Testability | Adequate | **Adequate** | Seams that are constructor parameters: `Expiry::manual()`, `EpochTicker::manual()`, the clock on Python's process object. Against that, every package ships code that only a check runs (M2), and no check holds private seams. |
| R7 Evolvability | Adequate | **Adequate** | Python shrank by a quarter and has no module near its ceiling. `fd.rs` was split. Against that, `wasiverse-core/src/session.rs` grew to 1,826 lines with two functions over 190, and nothing gates Rust or JavaScript size (M1). `Any` rose to 404 (L9). |
| R8 Operability | Strong | **Strong** | `Stats` gained the count of tool calls left running, kept through a test's reset (`process.rs:68,86-114`, READ). The timer's two warnings are given with no lock held (`expiry.rs:247-257`, `crates/wasiverse/src/session.rs:109-116`, READ). |

## Findings, most severe first

There is **no High finding**. No structural rule of AGENTS.md is bypassed, and no finding below is a wrong answer or an unsafe default.

1. **Medium M1. The engine's session module is past the ceiling and nothing holds Rust or JavaScript size** (`crates/wasiverse-core/src/session.rs:1-1826`, `:660`, `:1469`; `crates/wasiverse-node/lib/mounts.cjs:232,320`; `tests_wasiverse/test_parity_map.py:257`; row R7). The file was 1,341 lines at the last review and is 1,826 now. It holds the session machine, a turn's steps, the machine shared with the timer, the work of a close and of a snapshot, and `prepare_snapshot`, a function of 252 lines. The only size check reads `python/wasiverse` (READ). It is not ranked High. No written rule sets a ceiling for `crates/`. The file was under 1,500 when specification 244 was reviewed before its build. The rubric's words for Medium fit it: a measurement that moved the wrong way with no specification named to move it back. The roadmap's line 15 reserves the split of `fd.rs`, which is done, and the gate, which is not. It does not name this file.
   Next change it would shape: the next fault in a session's life is fixed by adding to this file, and the next long function passes unseen.
   Evidence that would close it: `session.rs` split along the five parts named above, and a check that fails a Rust or JavaScript file over 1,500 lines or a function over 80, with today's 27 and 2 as an allowance that may only shrink.

2. **Medium M2. Every package ships code that only a check runs, and no check holds private seams** (row R6, with R1 and R3; the last review's M1 and M5, in a new shape).
   - `python/wasiverse/cli.py:1-333` is a second command. Its entry point was removed on 2026-12-17, and `tests_wasiverse/public_api.txt:113` lists one command, `wasiverse`. Only checks reach it (`tests_wasiverse/run_legacy_parity.py:384`, `test_sessions_snapshots_wasm_cli.py:256`, `test_download_and_manifest.py:21`). Its first lines still name a `wasiverse-py` command that no install has.
   - `python/wasiverse/_artifacts.py:79-96`, `catalog_override()`, returns a catalog only when a check has replaced the private `_artifacts._catalog` (four places, `tests_wasiverse/_fixtures.py:182` among them). Every run and every download calls it (`_run.py:152`, `_download.py:91`). In a caller's process it parses the built-in catalog and returns `None`.
   - The public `download(..., allow_unattested_test_manifest=False)` stays (`_download.py:66`), with the binding's `native_reset_stats_for_test` (`crates/wasiverse-py/src/lib.rs:222`) and `native_settled_limits` (`front_session.rs:102`).
   - Node reads a catalog path from `Symbol.for("wasiverse.testCatalog")` on the module and on any options object (`crates/wasiverse-node/index.cjs:24,30,714,881-887`). The registry of such symbols is the whole process's. It grants nothing a caller's own code lacks: the path goes through the public catalog option, and a catalog that is not the built-in one installs no compiled program (`front_door.rs:330-336`).
   - The Rust crate's `pub mod internal` (`crates/wasiverse/src/lib.rs:22-23`) is hidden from the pages but open to any crate. It holds `reset_stats_for_test`, `wait_ended` and `allow_unattested_test_manifest` (`internal.rs:90,152,179`) and re-exports the engine, the store and two engine settings (`:17-22`). The Python binding uses it in 19 places. `test_crate_layers.py` counts a lower crate's name, not a use of `internal`.
   None of these weakens a default. Each is a name 0.1.0 publishes and a later release must keep or break.
   Next change it would shape: the next check that needs a hook adds one to a public surface, and the next lower type a binding wants comes through `internal` with no check to see it.
   Evidence that would close it: `cli.py` moved under `tests_wasiverse/`, the catalog a check supplies set on Python's process object, a count of `internal::` uses in `test_crate_layers.py` that may only shrink, and a check that fails a new private name patched by a test.

3. **Medium M3 (carried; the last review's M2; reserved in the roadmap's line 15). Mount staging is written three times, and two parts of the engine's version are unused** (`python/wasiverse/_mounts.py:1-1169`, `crates/wasiverse-node/lib/mounts.cjs:1-452`, `crates/wasiverse-wasi-p1/src/fs.rs:605`, `crates/wasiverse-wasi-p1/src/state.rs:276,441`; rows R3, R7). `PathFsAdapter` is named by one test and no binding. `WasiState::staged_budget` has no caller outside its file (EXECUTED `grep`). The number each library holds its mounts to does come from the front door (`_run.py:164`, READ).
   Next change it would shape: a fix to how a mount opens, lists or writes back is made three times.

4. **Medium M4 (carried and narrower; the last review's M6; reserved in the roadmap's line 15). Four details still cross a boundary inside a message** (rows R1, R3). The code itself is now structured. What is left: Node carries the code and a failed snapshot's details as a prefix of the message and parses them back (`crates/wasiverse-node/src/convert.rs:20-41`, `lib/errors.cjs:32,59-76`); Node takes a session's reason from the words after `the session has ended: ` (`lib/errors.cjs:49-56`); Python keeps a fallback that reads `snapshot failed (` from a message (`python/wasiverse/_process.py:199-207`); and `internal::invalid_grant_detail` strips the engine's leading words (`crates/wasiverse/src/internal.rs:80-86`).
   Next change it would shape: rewording one Rust message changes `err.reason` in Node with no type to stop it.

5. **Low L1.** Python's lock-order note names only `live_dirs -> cache -> ticker` (`python/wasiverse/_process.py:4-6`). The engine's order now begins with the turn slot, the session's machine and the timer's queue (`crates/wasiverse-core/src/process.rs:5-15`). Fix: point the note at the engine's list and stop naming its locks.
6. **Low L2.** `index.cjs` holds four module-level `let` (`:26,27,30,843`), two more than at the last review. Fix: one module state object, as the last review's L1 asked.
7. **Low L3.** The engine's `process`, `expiry` and `session` modules import one another (`process.rs:27`, `expiry.rs:21-22`, `session.rs:36,39`). The Python package has three function-local import cycles, one more than before. Fix: let the queue hold a trait object, so `expiry` does not name `session`.
8. **Low L4.** A session's idle time and lifetime are judged in two functions that must agree (`crates/wasiverse-core/src/session.rs:378-394` and `:398-423`). They do agree. Two lines in `mark_ended` do nothing (`:641-642`). Fix: have `check_bounds` call `expire_if_due`, and delete the two lines.
9. **Low L5.** Two launchers branch on the system outside a platform module: `python/wasiverse/__main__.py:43` by the file's suffix, which the rule's check cannot see, and `crates/wasiverse-node/bin/wasiverse.cjs:17` by `process.platform`. Fix: take the name from `lib/platform.cjs` in Node, and say in the Python file why the suffix is the test.
10. **Low L6.** The Rust crate's public surface has no snapshot, and `index.d.ts` is not compared with what the module exports. `crates/wasiverse/tests/reader_surface.rs` holds only the names it uses. Fix: a listing of the crate's public items compared with a file, as `public_api.txt` is for Python.
11. **Low L7 (carried, the last review's L2).** `51.0` and `wt51` are written in three source files apart from `Cargo.toml`'s `51.0.2` (`crates/wasiverse-core/src/cache.rs:60,226`, `lib.rs:169`, `crates/wasiverse-manifest/src/lib.rs:481,512`).
12. **Low L8 (carried, the last review's L4).** `crates/wasiverse-wasi-p1/src/os_fs.rs` is 995 lines with 24 platform lines.
13. **Low L9.** `Any` rose from 366 to 404 while the package shrank by 2,342 lines.
14. **Low L10.** `native_download_programs` is 126 lines (`crates/wasiverse-py/src/lib.rs:93`). It shapes whether a download may install compiled programs (`:143-157`), as the command does (`crates/wasiverse/src/cli/args.rs:79-81`), before the front door decides. It turns every failure to make the engine into `ValueError` (`:160`), a failure of the host's files among them. Fix: one front-door function that takes the store, the cache and the switch, called by both.
15. **Low L11, a write-in for `context/roadmap.md` line 15, which this review may not edit.** The line names `_runner.py` at 1,456 lines, `_tool_host.py`, `resetStatsForTest` and the split of `fd.rs`. All four are done or gone. Fix text: "Reserved for wasiverse after 0.1.0, from `reviews/wasiverse-0.1.0-structural-review-2026-12-19.md` (M1 to M4): split `crates/wasiverse-core/src/session.rs` below 1,500 lines and add a size and function-length check for Rust and JavaScript (M1); move `python/wasiverse/cli.py` out of the wheel, put a check's catalog on Python's process object, take `allow_unattested_test_manifest` and Node's test-catalog key off the published surfaces, and count uses of `wasiverse::internal` in a list that may only shrink (M2); write mount staging once and remove `PathFsAdapter` and `WasiState::staged_budget` if no binding uses them (M3); carry a failed snapshot's details and a session's reason across PyO3 and N-API as values, not inside a message (M4)."

## What was not read

- Whole files, beyond the lines cited: `crates/wasiverse/src/{drive,lower,program,results,listing}.rs` and `tools/{host,schema,json}.rs`; `crates/wasiverse-catalog`; `crates/wasiverse-manifest`; `crates/wasiverse-tools`; `crates/wasiverse-node/src/{lib,worker,events,snapshots}.rs`; `crates/wasiverse-py/src/{front_tools,convert,snapshot}.rs`.
- `crates/wasiverse-wasi-p1` was measured, not read. Its diff since `426bbd6` is 1,755 lines added and 1,709 removed, nearly all the split of `fd.rs`.
- Python: `_mounts.py`, `_door_tools.py`, `_drive.py`, `_tool_schema.py`, `tools.py`, `_validate.py` and `_wasm_run.py` were measured, not read. JavaScript: `lib/mounts.cjs`, `lib/tools.cjs` and `index.d.ts` were measured, not read.
- The lock discipline of the front door's `Session` (`crates/wasiverse/src/session.rs:140-995`) was read at its head and by its table test. Its three pull request reviews of 2026-12-19 were not re-derived.
- `cargo clippy` was not run. No whole suite was run. No CI run was read, so nothing here speaks for Linux or Windows.
- The uncommitted change of specification 247, and everything under `.github/` and `release/`.

## Verdict

The structure holds once Mediums M1 and M2 have their roadmap line (L11 gives the text, and M3 and M4 are reserved already), and the release of wasiverse 0.1.0 may go ahead on structure, since no High finding stands at `5a4d92de`.
