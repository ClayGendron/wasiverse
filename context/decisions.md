# The owner's decisions

The owner's answers and decisions, newest first. Until 2026-10-22 questions were asked in `questions-for-the-owner.md`, which is in git history (deleted by spec 122); a decision only the owner can make is now asked through the owner's channel and recorded here once answered. Each entry keeps its question number where it had one, the date, the owner's answer, and what follows from it. A decision that changes the constitution is also recorded there (`constitution.md`, its Status line); this file is the record for the rest.

The owner went through every open question on 2026-10-17. Decisions that change the constitution are recorded there (§3, §4.1, §4.4, §4.12, §4.15).

### Wasiverse re-review rulings: legacy parity scope, deferred dry run, and PR metadata (2026-12-14)

Asked after the independent re-review of `wasiverse-build` at commit `55f28be` (`reviews/wasiverse-build-independent-re-review-2026-12-14.md`, commit `89483b6`) raised release dry-run (A5), 666 mapped-only parity checks (B1/B8), and PR news-file (D1) choices. **Answered 2026-12-14:** (1) Do not run a live `wasiverse-release.yml` dry run right now; fixing N1–N5 in the workflow and tests is sufficient while work remains on `wasiverse-build`. (2) Execute the unmodified legacy `tests/checks/test_v1_2_*.py` and `tests/checks/test_v1_4_*.py` suites directly on `wasiverse` through `tests_wasiverse/run_legacy_parity.py` (fixing every real parity gap uncovered), and map only genuinely legacy-private internal checks individually in `tests_wasiverse/parity_map.toml`. (3) Defer the `context/changes/` news file and `release/precheck.py` PR metadata until preparing the pull request into `dev`.

### Wasiverse release architecture, parity bar, and governance rulings (2026-12-14)

Asked after the independent review of `wasiverse-build` at commit `3893bb5` (`reviews/wasiverse-build-independent-review-2026-12-14.md`) raised release, parity, security, and governance findings (A1–D5). **Answered 2026-12-14:** approved every recommended resolution in full. What follows: (1) One unified release tag (`wasiverse-v0.1.0`) executes two sequential stages inside `.github/workflows/wasiverse-release.yml` — Stage 1 builds the real Python guest via `guests/python/build_layered.sh --verify-parity` + `release/set_key.py verify` alongside all eight non-Python guests, verifies x86-64/aarch64 same-bytes reproducibility, cross-compiles portable `.cwasm` modules for all six desktop platforms, generates the exact pinned `manifests/artifacts.toml` via `release/generate_wasiverse_manifest.py`, attests and publishes Stage 1 to the GitHub Release (`--verify-tag`, never `|| true`); Stage 2 embeds that exact generated manifest, builds eight host targets (six desktop: `linux-x86_64`, `linux-aarch64`, `macos-x86_64`, `macos-aarch64`, `windows-x86_64`, `windows-aarch64`, plus two static Linux musl CLI targets: `linux-x86_64-musl`, `linux-aarch64-musl`; Android remains experimental and un-published), runs the W3 live-download gate (`compiled == 0 && loaded == 1`) and full 1,399 upstream Python suites on `wasiverse`, attests and publishes Stage 2 (including `.crate` tarballs) to GitHub Release before publishing to PyPI, npm (seven packages), and crates.io (four crates), and runs `post-publish-confirm` on all lanes including `full`. (2) `wasiverse` ships a built-in Python downloader (`wasiverse.download()` and `wasiverse-py download`) backed by `wasiverse_core::artifacts::ArtifactStore`. (3) `Wasiverse CI` stages the pinned `v0.1.8` Python artifact set so zero Python tests skip, runs unmodified legacy `tests/checks/` tests on `wasiverse` via `tests_wasiverse/run_legacy_parity.py`, expands the 4-host conformance suite, adds a 46-syscall WASI preview1 testsuite plus fuzz targets, verifies whole-tree patch equality via `guests/verify_patches.py --tree`, and runs upstream guest test suites (`onetrueawk`, FreeBSD `sed`, `jaq`, `quickjs-ng`, `perl`). (4) `Apache-2.0 WITH LLVM-exception` is explicitly approved in `constitution.md` §4.12; `AGENTS.md` drops "where supported" and mandates read-back verification for PyPI PEP 740, npm SLSA, and crates.io exact checksums; `constitution.md` §4.3 keeps its guest-vs-host clarification; user docs live under `docs/wasiverse/`; and final sign-off requires two separate fresh independent pre-release review files (security and structural) committed after the final code commit and citing green 3-OS CI.

### The process changes of the 2026-10-30 memo are built (2026-10-30)

Asked by the orchestrating agent after the memo `research/2026-10-30-where-the-time-goes-since-0-1-1.md` measured where the time went in the 0.1.2 cycle. **Answered 2026-10-30:** "Okay, can you implement all the recommendations?", then, on the landing shape, "Three to four PRs by kind", and on the rule changes, "Yes to all three, and I will run the command". What follows: specifications 159 (the runs' shape), 155 (the tag's run publishes what the release pull request judged), 160 (the rules) and 161 (growth reconciled at the release). Three rules of the constitution change with 155 and 160, each recorded in its Status line: §5.5, the tag's run no longer judges both tiers again; §5.7, fix-forward replaces the freeze on merges while `dev` is red; §4.14, `dev` no longer requires an up-to-date head before a merge, and the ruleset for `dev` is changed by the owner with the command 160 writes. The organization move and GitHub's merge queue are the owner's next step when the queue is busy; nothing built here would need undoing then.

### Spec 126 is dropped (2026-10-25)

Asked by the orchestrating agent after 127's research measured the module drop at 22 ms under wasmtime 50 with native unwind information left on. What 126 would still buy is about 10 MB off every cached `.cwasm` and a drop of 2 to 12 ms instead of 22. **Answered 2026-10-25:** drop it. 127 gives the win that mattered; the leftover stays a benchmark fact in `research/2026-10-24-native-unwind-information-and-the-module-drop.md`. 126's file is marked superseded and its roadmap line retired.

### The accept job's identity is a deploy key the agent generates (2026-10-25)

Asked by the orchestrating agent for spec 138's accept job, which pushes one acceptance commit to `dev` past its ruleset. **Answered 2026-10-25:** generate and install it. The agent makes an ed25519 key pair, adds the public half as a write deploy key on the repository, stores the private half as a secret in the `accept` environment, names the deploy key as the bypass actor of `dev`'s ruleset, and records the key's fingerprint in 138's landing notes. The private key never enters the repository. A GitHub App remains a later choice for the owner.

### The one-review rule is held by `ci-status`, not by a GitHub approval (2026-10-25)

Asked by the orchestrating agent from 138's pre-build review (High 2): GitHub never lets a pull request's author approve it, and every agent acts through the owner's one account, so a ruleset cannot require an approving review here. **Answered 2026-10-25:** `ci-status` checks for a review file. `dev`'s ruleset requires `ci-status` alone and no approvals; the decision job fails a pull request that touches more than documentation unless its branch carries `reviews/NNN-<slug>-pr-YYYY-MM-DD.md` whose Reviewer line is not the author's and whose verdict says it lands. This is a process guard, not an identity guard, and the specification says so; a second identity (a reviewer GitHub App) is a later choice for the owner.

### The constitution's amendments for the new process cover §4.13, §4.14, §5.4, §5.5 and §7 as well (2026-10-25)

Asked by the orchestrating agent from 138's pre-build review (Medium 8 and Medium 11): the recorded agreement of 2026-10-25 named §5.6 and §5.7, while the lane and the waves are also written into §4.13 (pytest green before any landing), §4.14 (branches and worktrees), §5.4 (landings one at a time or in waves), §5.5 (the release acceptance by the lane) and §7 (the never-do list's branch bullet). **Answered 2026-10-25:** yes, all of them, with the exact texts in spec 138's Decision 10. The constitution's Status line records this decision when the texts are written in.

### The development process moves to pull requests into `dev` (2026-10-25)

The owner asked for a review of the testing harness and the CI/CD workflows "as a principal engineer, allowed to question everything": the suite is too slow to run on every commit; the owner wants to branch from `dev`, implement one to three specifications per branch, pull-request into `dev`, release from `dev` to `main`, and run the full workflow only before publishing to PyPI. The memo `research/2026-10-25-a-development-process-that-runs-what-it-needs.md` recommended exactly that shape and put three choices to the owner: amend §5.6 and §5.7 so pull requests into `dev` behind one required check and one fresh review replace the landing lane, waves and the integration review; let a job accept from CI's record (the "not yet, after three G5-clean waves" of 2026-10-22, whose condition is met); run the release tier weekly on `dev` against the rule that slow tests run only to publish. The owner: "I agree with the recommendation." Recorded as **yes to all three**. What follows: `specifications/138-pull-requests-into-dev-and-the-judge-runs-where-it-is-needed.md`, drafted the same day, carries the exact constitution and AGENTS.md amendments and supersedes the reserved 117 to 121; it waits on its pre-build review and is built as a sequence of pull requests, the first made under the process it describes.

### Question 112: another user's home is not a supported configuration (2026-10-25)

Asked by the 0.1.0 security audit (`reviews/0.1.0-security-audit-2026-10-25.md`, finding F4, needs validation; `specifications/135-the-module-cache-is-read-through-the-descriptor-it-was-checked-by.md`, Decision 1), with the recommendation "not supported": is running wasi_python as root or as another user with a different user's `$HOME`, `$XDG_CACHE_HOME` or `$WASI_PYTHON_CACHE` (sudo keeping `HOME`, a container or CI step with a mapped home, a home on a shared folder) a configuration the project supports? The owner: "I'll go with your recommendation if it doesn't break any real use cases a dev may want." Recorded as **not supported**, on that condition. It holds: spec 135 never refuses a call; a cache whose path passes through a folder another user can write is not used, the module is compiled in memory, and one warning says to set `$WASI_PYTHON_CACHE`, so a developer under `sudo -E` loses that process's cache, never the run. What follows: spec 135 is defence in depth, after 0.1.0, in a free slot; the security model's cache bullet says the runner trusts every folder on the way to its cache to be this user's.

### The documentation before the 0.1.0 tag, within a day (2026-10-22)

With 0.1.0's third dry run green, the owner asked for the README to be "cut down to a clear explanation of what it is, a quick 5 min setup and run guide, and other important details a dev would want to see", everything else on a documentation site on GitHub, unneeded files removed ("like the questions to owner and such"), and other repositories studied for what they do well and for systems such as Diátaxis. Five agents researched; a sixth wrote the plan (`research/2026-10-22-a-plan-for-the-documentation.md`). The owner then decided:

- **Everything before the tag**: the README, the cleanup and the site, "but … we can't spend days on this. We need to get this done within a day". Git history is not rewritten: "we don't need to clean up git history, just the repo before we do the 0.1.0 release."
- **`context/` stays mostly as it is**; only files no longer needed are deleted (git history keeps them).
- **The advisory draft** (`upstream/advisories/GHSA-draft-0.1.0a3.md`): the owner files it in GitHub's advisory form, yanks 0.1.0a3 on PyPI and publishes; then the draft file is deleted.
- **The site** is served at the GitHub Pages default address; the owner sets Settings → Pages → Source to "GitHub Actions".

The lane's defaults for the plan's other questions: MkDocs 1.6.1 with Material 9.7.7 in the subset Zensical reads; the known gaps' `README.md` closers move to the site's limitations page; the private consumer's name stays in dated records, and a scan keeps it off every public page. To fit a day: two specifications built side by side with disjoint files (122, the README, the cleanup and the judge's changes; 123, the site's pages), no pre-build review (neither touches `src/` or the build recipe), one wave, one release acceptance, one dry run, then the tag. The owner, the same afternoon: "Because these are docs changes, we don't need to constantly be running the judge. We'll make all the changes need and then run the judge once at the end of our work." So for this work no builder dispatches a branch run or loops on the fast tier, and reviewers read the diff without re-running the judge; the judge runs once, as the lane's release acceptance on the wave's tip, followed by the dry run on main that rule 6b asks before a tag. Tested snippets as guest jobs, help strings for the CLI's options (runner code), versioned docs, the roadmap's trim and the specifications' archive wait for 0.1.1.

### The process advice, instituted (2026-10-22, night)

The owner felt the work "significantly limited by code running to test our code" and asked for research and an advisor's view. A research agent compared seven projects (`research/2026-10-22-how-other-projects-test-and-release.md`); a separate advisor ranked the changes (`research/2026-10-22-process-advice.md`). Going to sleep, the owner said: "work on instituting the changes and do what you can to get 0.1.0 ready for when I wake up by 6:00AM". The lane took the advisor's section 1 for tonight and reserved its section 2 for after 0.1.0:

- **The release acceptance runs at `-n 6`** while `build/lane.lock` is held and nothing else runs on the machine, else `-n 3` (AGENTS.md rule 6b; the progress README). Fuel is an instruction count and spec 052 showed the parallel verdict is the serial one. Memory is the risk: the lane watches the workers for ten minutes and restarts at `-n 4` past 24 GiB. A wave's acceptance may also run at `-n 6` when the machine is otherwise idle.
- **The last wave's acceptance may be the release acceptance**, when the wave's tip carries the version bump: a normal-tier run without `--accept` first, green, then one `--tier release --accept` run with every entry's reasons, which judges both tiers. The integration review reads during that run; the lane commits the acceptance only once it says the wave lands. This is the lane's reading of §5.5's "on main's tip" (the acceptance commit's first parent is the tip main fast-forwards to); if the owner reads it otherwise, the cost is a repeat, not a weaker release.
- **Dispatch first, write second.** The dry run on main is dispatched the moment the acceptance is on main; notes, delta reads and the CHANGELOG follow while it runs (rule 6b already allows context-only commits after it). No other dispatch starts until its jobs have.
- **Reserved after 0.1.0**: 117 to 121 and the later options, in the roadmap.

Unchanged: 067's own branch run, the fresh build and integration reviews, the release tier whole, the dry run on main's exact commit before the tag, and the owner's tag.

### The path to 0.1.0 is compressed (2026-10-21, night)

The owner asked whether the rest could be "finish up the specs, review them, and then do the full CI checks before creating a release", and chose the compressed plan the lane offered. For wave 12 (095 and 067) and the release only:

- Each specification still dispatches its one branch run, and its build reviewer starts on the diff while that run goes, reading the run back before its verdict (rule 8's order, relaxed).
- Wave 12 has no dry run of its own on `wave/12`. The lane rebuilds, judges and accepts the wave's tip as usual, its fresh integration review included, and fast-forwards main. The one CI check after that is the pre-tag dry run on main's exact commit (rule 6b), which runs every job the wave's dry run would and the release tier as well.
- The release reviewers' delta reads run beside the lane's release acceptance. Their files touch only `context/`, which may follow the dry run (rule 6b).

Unchanged: the fresh build and integration reviews, the lane's release acceptance (the release run's gather compares against it, G7), the dry run on main before the tag, and the owner's tag.

### Upstream hosts are not probed (2026-10-21, evening)

GNU Savannah, freetype's pinned host, was down from about 20:10 to 20:25 UTC, and the lane polled it every seven minutes to learn when it was back. The owner: "let's not probe the URL and pause work related to it for now. Don't want to be a part of something that overloads their servers." Then: let the run in progress finish, and hold new dispatches for an hour or two.

What follows: no agent polls or probes an upstream project's server in a loop. On a download outage, the lane holds runs that fetch from that host, tells the owner, and retries once, later, by hand. A second mirror URL with the same SHA-256 is a recipe change of its own, made only if the owner asks.

### Fast tests and slow tests (2026-10-21, morning)

Asked again, with spec 095's measured price, whether a 15 T fuel threshold should decide which of the packages' own tests run on every landing. The owner, in their words: "My thoughts on this have not changed, we need to have fast tests and slow tests. We only run slow tests when we are trying to publish to pypi, as it is critical we check that our package is working on the libraries we import before we release to catch any errors, otherwise we should only run the tests needed to confirm our new edits are working. I do not understand why this questions keeps coming up."

- **The rule, standing:** a package's own test suite runs in the release tier, whole; the normal tier holds the judge's own checks and, per package, a small smoke group that proves it imports and its core paths work. Nothing leaves the full suite. No branch run runs release groups.
- **Never re-asked:** the lane decides tier placement by this rule and writes each choice in its specification. It came back because the 2026-10-21 default was framed as "normal tier unless over 15 T", the rule inverted.
- **Applied to** spec 095 (its rule (8) struck) and spec 067.
- **The one branch-run exception** (2026-10-21, asked on spec 102's build review, M2): a branch run may run the release tier only when a specification changes the release-tier CI job itself (the `judge-release` job, the release pseudo-system's rules in `tests/harness/shards.py`, the gather's release half); adding or re-packing release shards for a package's groups is not such a change. The owner: "Allow it for that case only." The workflow keeps its `release-tier` input for that one use; the specification says so in its Kind line. Spec 102's run 6 stands as its proof of `judge-release`.

### Questions 108 to 111 (2026-10-21, early morning)

Asked one by one, each with the lane's recommendation.

- **108 (a structural review is a stage):** "Yes, amend as written." §5.6 now says a structural specification is reviewed before it is built against the rubric in `reviews/README.md`, and a fresh structural review of `src/` precedes each release beside the security review; the release waits on its High findings. The constitution's Status line records it. 0.1.0 needs `reviews/0.1.0-structural-review-<date>.md` (spec 108's check).
- **109 (Docker Desktop stopped):** the lane may start it. Standing rule: when Docker Desktop's engine has stopped (`docker` does not answer), the lane restarts it itself without asking. The lane restarted it that morning (its backend, running since 2026-09-04, would not stop; it was ended and the app started; engine 29.7.2).
- **110 (spec 095's four choices):** keep all four defaults: spec 088 widens to scipy's seven test-only C modules; the upstream opt-in modes (scikit-learn's seed sweep, `--check-spmatrix`, `SKLEARN_WARNINGS_AS_ERRORS`; scipy's `SCIPY_ARRAY_API`; statsmodels' formulaic engine; the doctests) stay unrun and are named in the README for 0.1.0, each mode's skips counted; a 15 T fuel threshold, above which scikit-learn's `test_common.py`, then its float32 cases, move to the release tier (still in the full suite); statsmodels' 13 left-out datasets are a README class, and a file that fails at import is a named gap.
- **111 (strings a user reads):** "Before 0.1.0." The string literals outside `src/` that cite a project document are reworded before the version bump, by their own specification (the lane's number, taken from the roadmap's reserved closer for spec 109's leftovers); the judge's allowance files' comments and the guest's own sources stay in that reserved line, after 0.1.0.

### Waves, judging on CI, and the dry run as the serial check (2026-10-19)

The owner asked for "5 spec implementors, 5 spec reviewers, merge them all together and build, fix any build issues, run CI, merge to main", and answered in the session that night (about 01:20 UTC on 2026-10-20), choosing among the options set out. The evidence is a design memo written in the lane's scratchpad, `pace/2026-10-19-the-wave-pipeline.md`, not committed. Its numbers that matter (READ from the lane log, `git log` and `gh run view`, or INFERRED as marked there): the first batch of two landed in 47 minutes end to end, 22 of them the lane's; one release workflow run judges a branch in shards on three systems in about 26 minutes, and three ran at once; the machine was saturated at 01:03 UTC, and the lane's `-n 3` acceptance took 17 minutes loaded against about 10 quiet. A landing costs the lane 50 to 120 minutes alone, and a wave of five about 75 minutes in all; local full judges fall from three per landing to one per wave. Likely 0.1.0 ready: Wed 2026-10-21, about 18:00 UTC (INFERRED), range Wed 10:00 UTC to Thu 2026-10-22 16:00 UTC, against Thu 2026-10-22 04:00 UTC estimated earlier that day.

- **Waves, adopted ("Adopt waves (Recommended)").** Up to five reviewed specifications land as one wave: at most one package or one stacked chain of packages, at most two other build-class specifications, the rest parallel-safe. The toolchain (086) lands alone, with judge-only specifications at most. One integration branch, `wave/NN`, made from main's tip by the lane, pushed for the wave's dry run and deleted at the fast-forward. Each builder rebases onto the wave's tip in the lane's order and names its conflicts; the fast tier runs after each entry; one rebuild in the main tree, compared with the release workflow's build of the same tip; one `-n 3` acceptance with each specification's reasons; one fresh reviewer of the integration. A red entry or an unexplained difference ejects the entry, never the wave; after two failed assemblies the wave is split by kind. Constitution §4.14, §5.4 and §5.7; AGENTS.md rule 2; `progress/README.md` steps 2 to 3a.
- **Judging on CI, adopted ("Yes, judge on CI (Recommended)").** Every full judge but the lane's moves to GitHub Actions: builders and reviewers dispatch `release.yml` on their branch and read the record back; locally they run the fast tier and single node ids only. §5.6's "re-runs the counted tests" is met by the reviewer's own run, whose id the review cites (its **Run** line). Constitution §5.6; AGENTS.md rules 3a and 8; `reviews/README.md`.
- **The dry run as the serial check, adopted ("Dry run = serial check").** The wave's dry run (serial shards, gather's G5 at 1e-4, three systems) replaces the local serial acceptance every fifth landing as spec 052's Decision 11 confirmation. Until spec 092 (the judge reads a release record) lands, one reviewer per wave keeps a local `-n 3` record, at a time the lane grants, for the sameness line. AGENTS.md rule 6a; `progress/README.md` steps 3, 3a and 7.
- **Reviewers write Low fixes in `context/`, adopted ("Reviewer writes Low fixes").** A reviewer may commit the exact text of a Low finding that touches only `context/`, once the builder hands the branch over. Code fixes stay with the builder. Constitution §5.6; AGENTS.md rule 8.
- **The local budget, lane procedure.** While `build/lane.lock` exists, no other tier of the judge runs (the fast tier included) and no container build starts; otherwise at most one native build, one container build and one fast tier at once, and never two full judges. AGENTS.md rule 3a.
- **CI's ceiling.** The plan is GitHub Pro: at most three release workflow runs live at once; a fourth waits.
- **A red dry run on main is fixed forward.** Nothing is reverted after a fast-forward; the next wave carries the fix first. A tag still needs a green run on main's exact commit (AGENTS.md rule 6b, unchanged).
- **Not adopted.** Spec B, the lane accepting from a CI record: "Not yet", revisit after three waves whose dry runs are G5-clean. A `judge_only` input to the release workflow (it saves runner slots, not wall clock, and is build-class). A cache of the artifact set keyed by the pins (after 0.1.0, unless CI minutes become the bottleneck).

### numpy's linear algebra on OpenBLAS before 0.1.0 (question 106, 2026-10-20)

numpy in the guest runs its bundled `lapack_lite`, not the OpenBLAS that has been in the set since spec 037. Spec 099's pre-build review inverted 300 exactly rank-deficient matrices in the guest and natively (numpy on OpenBLAS). After 099, the guest raises `LinAlgError` like native on 150, still returns finite numbers on 12 where native raises, and raises on 8 where native returns finite numbers. Matrices of `nan`s also fail with `ValueError: On entry to DLASCL` in the guest where native raises `LinAlgError` (099's drafting probe). The lane asked (AskUserQuestion), recommending 099 now and the OpenBLAS link right after 0.1.0. The owner's choice: "Both before 0.1.0". So:

- Spec 099 lands as drafted, its "as natively" qualified for `lapack_lite`.
- Spec 100 (reserved) links numpy's linear algebra to the set's OpenBLAS, so its results and errors match native numpy on OpenBLAS. It is build-class, stacked on 099, and lands before 0.1.0.

**Correction and question 107 (2026-10-20, later the same day).** The "native" numpy in 099's review and drafting probes was the oracle's `macosx_14_0_arm64` wheel, which uses Apple's Accelerate, not OpenBLAS; the 150/130/12/8 table above compares against Accelerate. Spec 100's author measured against numpy's `macosx_11_0_arm64` wheel (OpenBLAS 0.3.34, the set's release): of 300 exactly singular matrices, the guest agrees with native OpenBLAS on 249 with `lapack_lite` and 099, and on 254 with the set's OpenBLAS. The other 46 are rounding-edge cases (a pivot of 1e-16 or less) that wasm does not reproduce, likely for want of fused multiply-add (INFERRED). Native Accelerate and native OpenBLAS agree on 243. The lane had told the owner the link would close the differences; it told the owner this was wrong and asked again (AskUserQuestion), recommending yes: spec 100 still gives native errors for `nan` matrices, numpy and scipy agreeing, LAPACK 3.12 in place of 3.2.2, 30 to 56% less fuel on larger linear algebra and about 1.8 MB less `python.wasm`. The owner's choice: "Yes, before 0.1.0". Exact singular-matrix parity is not a goal in wasm; the README says so.

### Spec 102's four questions (2026-10-20, night)

Asked when spec 102 (the release tier) was drafted (`spec/102-the-release-tier`, 2bee892):

- **The constitution is amended at 102's landing:** the lane's landing judge is the normal tier; the release tier runs as the release rules say. Its release-rule line is added with it.
- **The lane runs the release tier locally only before a tag**, not at a landing that changes a release-tier row (the owner chose the stricter reading; the lane had recommended both). A release-tier regression therefore surfaces at the release acceptance and is traced back to its wave then.
- **contourpy's `random_big` cases (about 2.8 T) move to the release tier.** The owner, in their words: "Move to slow teir. We can decide what is slow tier but do not exclude anything from the full suite." So the tier is the project's choice, not only upstream's markers; the rule against leaving tests out stands: every test runs in one tier or the other.
- **CPython's resource-gated tests (`-u cpu`, `largefile`) join 102's release tier.**

### statsmodels' suite, its six components, sympy's slow test, and two tiers of tests (2026-10-20, evening)

Four answers, asked as 045 and 067 were prepared (045's builder; 067's pre-build review):

- **statsmodels' own suite goes to spec 095** (before 0.1.0, beside scipy's and scikit-learn's), on 066's machinery; formulaic, interface-meta and wrapt, pure-Python, go to 067. 045 builds the package. Natively the suite collects 21,412 tests (20,911 pass, 1 fail, 356 skip, 146 xfail); about 3 T of guest fuel, inferred.
- **Six statsmodels components whose terms question 83 did not name are approved**, each with a notice in `LICENSES/statsmodels.txt`: `tools/parallel.py` (from mne-python, Simplified BSD; MNE's licence pinned), `tools/docstring.py` (numpydoc, already pinned), libqsturng's `_phi` (Acklam's algorithm; its own file says its licence is not stated), `tsa/stl/_stl.pyx` (NCSA/BSD-3, from netlib's STL), `graphics/boxplots.py` (after Coelho and Ikonen), `regression/quantile_regression.py` (translated from Mohammadi's Matlab with permission). 045's confirming review corrected one fact after the question went out: libqsturng is a fallback for scipy before 1.7, dead code in this build.
- **sympy's one slow test (about 2.6 T alone) runs on CI in a shard of its own**, allowed past the 360 s shard bound.
- **Two tiers of tests.** The owner, in their words: "I think we should have two concepts of tests. We do not need to run the slow tests unless we're are creating a new release that we publish to pypi. Otherwise, for normal checks, we don't run the slow tests." The lane's reading: upstream's opt-in slow tests (sympy's slow and tooslow, networkx's and narwhals' `--runslow`, numpy's and pandas' `slow`, contourpy's `--runslow` cases that 066 runs today) form a release tier, run on the publishing (tag) run and on the dry run on main before a tag (rule 6b: a tag follows a dry run that passed every job), and skipped on branch runs, wave dry runs and the lane's accepts. Spec 102 builds the tier; until it lands, 066's contourpy slow cases stay in its normal groups.

### statsmodels and the pure-Python packages' own tests in 0.1.0 (2026-10-20)

The lane asked, as wave 08 neared, whether 045 (statsmodels, with formulaic, interface-meta and wrapt; the last of the scipy and scikit-learn chain) and 067 (the pure-Python packages' own tests in the release, 066's companion under "Every test of every package we build") belong in 0.1.0. The owner: both. 0.1.0 waits for wave 09 (100, numpy on OpenBLAS; 101, the faster release run), 045 and 067.

### Fewer CI runs per specification, and a faster run (2026-10-20)

The owner asked whether the CI strategy was working, since work seemed stalled. The lane's answer: release runs took 21 to 27 minutes through wave 05 and take 46 to 64 now (105 when queued behind the three-run limit); wave 07's dry run spent 34 minutes on the native build on macOS and about 25 on the macOS shards, own-guest (21 min) and own-embedding (17 min), which started 3 to 8 minutes late waiting for a runner. Each specification ran CI three to five times (wave 07, two specifications, about eight runs): the builder's, the reviewer's own on the same commit (spec 100's two runs, 39439703872 and 39448839291, gave the same growth lines value for value), and another after each rebase onto a wave the dry run then checks again. Waves landed about five and a half hours apart. The owner chose all three of the lane's proposals:

- **The reviewer reads the builder's run** when that run is on the exact commit reviewed, and names it as its own; it dispatches its own only when the commit differs. Constitution §5.6 is amended.
- **No branch run after a rebase.** A builder that only rebased onto a wave's tip, with every conflict named and the fast tier green, dispatches no new run; the wave's dry run on three systems is the check. A rebase that changes code beyond its named conflict hunks is not "only rebased" and runs again.
- **Spec 101, a faster run, before 0.1.0** (build-class, the release workflow): reuse the native build when the hash of its pins and recipes is unchanged, and split the macOS own-guest and own-embedding shards. The lane's estimate, not measured: about 60 minutes to about 30.

**Spec 101's build shard moves to Linux on every run (2026-10-20, later the same day).** The draft found a cache hit cannot skip a source build: the build shard's checks read the build tree (about 27 GB), not the finished set. It moves them to a new arm64 Linux job that builds from source on every run. Its pre-build review (M1) found that on a tag, seven of those checks (the compile records and `clang -###`, the host Python, the try-table and ducc0 clang checks, the link map's one qhull, `pyconfig.h`) would then read a Linux tree that builds the same bytes, not the published macOS tree: equal bytes stay proven (same-bytes, G2), but CI no longer reads how the published build was made. The review's corrected estimates: about 25 minutes on a reuse run (up to about 35), 35 to 50 on a source run; reuse fits about a third of runs. The lane recommended keeping the build shard on macOS for source runs (2 to 3.5 minutes slower). The owner chose to move it to Linux always, tags included. The lane's darwin run at every landing still runs the seven checks on a macOS tree; the spec writes M1's corrected wording into its Decision 5 and Intent.

### Every test of every package we build (2026-10-20)

Spec 066's re-survey on wave 06's set (branch tip `ad3c065`) found the budget rule's price was misstated in the answer below. contourpy measured 4,155 G, of which its `test_*_random_big` cases are about 2,833 G. By the rule, 066's caps are about 12.6 T, not about 7 T. Counting the 2.89 T of upstream groups the judge already runs, a full judge runs about 11.2 T of upstream fuel with every test, or about 8.4 T without the random_big cases. The confirming reviewer's delta review found that contourpy's two big files cannot stay single groups: each would need a shard to itself, past criterion 12. The lane explained this to the owner without a recommendation and asked Fable to weigh in. Fable recommended leaving the big cases out as upstream's own slow-host selection (contourpy's `test.yml` runs `-k "not big"` on its emulated legs, which the lane confirmed in the pinned 1.4.0 source).

The owner chose otherwise, in their words: "I think I want to include all tests from the packages that we are building into wasi_python, so if we can achieve that, I'd love to keep that in and adjust our caps so we can handle them." So:

- Every upstream test of a package we build runs in the release, random_big included. The rule against leaving tests out for convenience stands, unamended.
- Caps follow the same rule (1.5 times measured fuel, each family's budget the sum of its caps), now about 12.6 T for 066. A group too big for one shard is split into groups by construction (spec 066's option (b): an ordered list of `-k` expressions, each group excluding the earlier ones and the last taking the rest), never left out.
- The price, accepted: about 11.2 T of upstream fuel per full judge (3.9 times today), about twelve Linux shards for 066, and longer lane accepts. Fable's note stands as the speed lever: spec 092 (the judge reads CI's record) shortens the lane's own judge.

### Three answers for 0.1.0 (2026-10-20)

The owner answered three questions the lane asked on 2026-10-20 (AskUserQuestion):

- **scikit-learn's two unnamed components: approved.** Spec 044 bundles HDBSCAN's code (Leland McInnes, BSD-3-Clause, `cluster/_hdbscan/`) and one function in `model_selection/_split.py` based on a Kaggle kernel (Apache-2.0), with pytest's MIT text for a few derived lines; question 83's approval did not name them (044's builder note B1, confirmed by its pre-build reviewer). The owner's choice: "Approve both". The notices ship in `LICENSES/scikit-learn.txt`.
- **Spec 066's fuel budget: the larger budget, set by rule.** matplotlib's own tests alone measured 3.35 T against the 3 T budget for every compiled package. The owner's choice: "Larger budget by rule": each group's cap is 1.5 times its fuel in the re-survey on 043's set with 096, each family's budget the sum of its caps (about 7 T), across six Linux shards. The price, stated in the question: every full judge runs about 7 T of upstream fuel instead of 2.84 T, roughly 1.5 to 2 times longer accepts. Not chosen: running part of matplotlib on Linux CI only, or leaving test files out (which would need the rule against leaving tests out for convenience amended).
- **numpy's silent singular inverse: fix before 0.1.0.** With no floating-point exception flags in wasm, `numpy.linalg.inv` of a singular matrix returns `nan`s and raises no `LinAlgError` (spec 066's survey, a guest probe). The owner's choice: "Fix before 0.1.0": a specification (099, reserved in the roadmap) that makes singular matrices raise `LinAlgError` as natively.

### No more alphas (2026-10-19)

The owner said in the session that night (about 01:03 UTC on 2026-10-20): "No more alphas". The next release is 0.1.0, not 0.1.0a8 (the last tag is v0.1.0a7). Every specification's CHANGELOG lines go under the one unreleased section. It reads "0.1.0a8 — unreleased" until a small change runs `release/version.py` to make the version 0.1.0 in `__init__.py` and the CHANGELOG together (the rules check holds the two equal; AGENTS.md rule 2; the builder's self-check). The tag stays the owner's alone: the lane prepares the release and asks, after a green dry run on main's exact commit (AGENTS.md rule 6b) and the whole-surface security review's points closed.

### The 0.1.0 security review's owner points (2026-10-19)

The whole-surface review (`reviews/0.1.0-whole-surface-security-review-2026-10-19.md`, on main `302df18`) found the sandbox holding on every row of the threat model; 0.1.0 waits on S1 and S2. The owner answered in the session:

- **S1, S4, S7 (repository settings): "You apply via gh."** Applied by the lane with `gh api` and read back the same day: the `pypi` and `release` environments deploy only from tags matching `v*` (custom policy, type tag); immutable releases on; secret scanning and push protection on; Dependabot alerts requested. Only the workflow's two publish jobs name those environments, and they run on a tag push, so dry runs on branches are unaffected. S1 is closed.
- **S2:** closed by spec 084 when it lands (built and reviewed).
- **S5 (the guest's string hash is 32-bit FNV with a public key):** "sneak it in 086 and review it with the rest of the work". Spec 086 adds `--with-hash-algorithm=siphash13` at its rebase onto 083, and its delta review covers it; the README states the hash meanwhile.
- **S3 (an installed wheel can load a neighbouring `build/artifacts/` unverified):** "add to existing spec". Spec 087 (the a7 review's guest follow-ups, being built) takes it: no repository-relative set from an installed wheel, and a set's hashes checked before use.
- **S6:** closed by spec 085 when it lands.

### Speeding the work toward 0.1.0, and 078's Linux price (2026-10-19)

The owner asked for a measure of the pace and for proposals to speed it, and chose in the session among the options set out. The evidence is two memos written in the lane's scratchpad on 2026-10-19: the pace (0.87 landings an hour; the landing queue is the bottleneck; likely ready Fri 2026-10-23) and the proposals (P1 to P12, ranked; likely ready Thu 2026-10-22 if adopted).

- **Stacked builds (P1), approved.** A dependent specification may be built on its dependency's reviewed tip, not only main's; it lands after its base, rebased, with a delta review. Constitution §4.14 amended; AGENTS.md rule 2.
- **The lane accepts on three cores (P4), approved.** `uv run pytest -n 3 --accept`, serial every fifth counted landing as the periodic confirmation; spec 052's Decision 11 bar restated, since every recorded comparison differed only by checks blocked in a worktree. `context/progress/README.md` steps 3 and 3a; AGENTS.md rules 3a and 6a.
- **A permission allowlist (P6), approved as a draft for the owner to review.** A tracked `.claude/settings.json` allowing routine commands (worktrees, the judge, the build, reading and dispatching the release workflow), never one that pushes, tags or publishes. The agent drafts it; the owner reviews it before it is committed, since it changes what agents may run unasked.
- **numpy-core's layout-dependent fuel as a fact (P3), approved.** A small judge-only specification (091) takes `test_string_comparisons`' fuel, which moves with the bool DType object's address at every build-class landing (047, 071, 073, 043, 086), out of the ratchet as a recorded fact, by a reviewed judge change; the group's passes stay ratcheted.
- **Batch landings, approved.** Up to three reviewed parallel-safe specifications land as one batch, judged and accepted once; a red batch or an unexplained difference splits it. Build-class specifications land alone. Constitution §5.4 and §5.7.
- **Review follows risk, approved.** The pre-build review is required where §5.6 requires it and for the runner's code, optional for judge-only or context-only specifications; a Low finding or a note needs no further review round when answered in writing or in `context/` only. Constitution §5.6; AGENTS.md rule 8.
- **Six build slots, later the same day:** "lets make 6 build slots". Up to six build-class specifications may be built at once (four before); each still lands alone. Constitution §5.7; AGENTS.md rule 2.
- **Not adopted:** dropping the lane's local rebuild in favour of CI's, and a 1e-3 fuel band for CI against local (085's Decision 9 stays "not now").
- **The lane's own changes, the owner told:** 086 lands right after 083, then 039 and 043, with 073, 085, 084, 078 and 087 in the gaps (P2); a build-class, growth or Windows-touching specification is built only once its branch's dry run has run, and the lane's main dry run runs every second landing or before a tag (P5); `build/lane.lock` keeps other full judges off the machine while the lane accepts (P8); the whole-surface security review starts now on main, with an addendum per package (P7).
- **078's hand-off price on Linux:** "Accept (Recommended)". About 3× per provider or door call in a Docker VM (30 to 90–100 µs), against the quarter more on darwin accepted earlier; native Linux unmeasured; a cheaper hand-off and a native measurement are a follow-up.

### 105, and the open points of 078, 084 and 085, answered (2026-10-19)

The owner answered in the session, choosing among the options each set out (question 105's text is in this file's history, `questions-for-the-owner.md` before this commit; the specifications' points are in their "For the owner" sections on their branches).

- **105 (scipy's same-bytes exception against gather's G7):** "(b) Toolchain move first." Spec 086 (wasi-sdk 34, whose LLVM carries the fix for the `try_table` order) is drafted and built now, and lands before 037; 037's exception is withdrawn at its rebase onto 086, and no canonical digest is built. G7 stays an exact `python.wasm` hash and spec 085's set hash an exact `SHA256SUMS`. 086 takes 037's build slot while 037 waits; scipy, and 038, 044 and 045 behind it, arrive after 086. This replaces the previous entry's "after the packages" for 086, and question 104's exception is never landed.
- **078 (the runner runs each guest on a stack of its own):** all three of the specification's positions accepted: a wider C-stack window is a follow-up after 086, not part of 078; the thread hand-off for the embedder's code (about 7 to 8 µs a door or provider step on darwin, no fuel) is accepted, keeping the README's promise of where host functions run; CPython 3.14.0 on musl is refused with a `RuntimeError` naming 3.14.1.
- **084 (a private root never outlives its call):** both accepted: a folder left is reported as a `RuntimeWarning`, not a `stats()` key (the public API stays frozen); a failed removal is retried by at most three sweeps per process.
- **085 (gather checks what it trusts), Decision 9:** "Not now." Gather does not bound fuel across the three systems; a fuel band may be a later specification.

### 100 to 103, and the toolchain move's place, answered (2026-10-19)

The owner answered the four open questions and one new one in the session, choosing among the options each question set out (their text is in this file's history, `questions-for-the-owner.md` before this commit).

- **100 (where the cap on open files protects):** "Leave limits alone." The cap stays 1,024; the library never changes the process's limits; the README tells embedders to raise their soft `RLIMIT_NOFILE` or set `max_open_files` below it; `wasi-python run` raises its own, since it owns its process. Spec 072 (a bound on path depth) still closes the deep-path descriptors.
- **101 (CPython's C test modules):** "Yes, same judge binary." The later judge-only build of question 89, never published, is also built with CPython's test modules (`--enable-test-modules`), and the tests that need them run there. Spec 065's class, deselection and three left-out modules close with that specification (reserved in the roadmap as 088) instead of this question.
- **102 (what closes the deep-recursion traps):** "(a) Runner-owned 8 MiB stack." The runner runs each guest on a thread of its own with an 8 MiB stack, and the README asks other embedders for the same. Spec 078 (the runner's own threads have room for the wasm stack) is folded in and widened to this; its costs (host functions on the runner's thread, the caller's contextvars copied in, Ctrl-C stopped from another thread, `threading.stack_size` under a lock or a pool of its own, `run_async` with the caller's executor) are its design's to answer. Before 0.1.0. Spec 065's trap entries name 078 as their closer once it is drafted.
- **103 (finalizing what a program hangs on the frozen heap):** "Yes, unfreeze before finalizing." `run` on the snapshot undoes the freeze before it finalizes, as a session's close does (spec 055), so the snapshot finalizes exactly as CPython does, at about +28 M instructions a call. Spec 073 is amended to do this as well as give every program a fresh `__main__` (which still fixes a script and `-m` on both binaries); spec 069's check (b), the snapshot's start at least 8 times cheaper than the plain start, is restated by 073 with this decision as its reason (about 3.8 times), and check D's gap closes.
- **The toolchain move (spec 086, wasi-sdk 34):** "After the packages." scipy lands with its same-bytes exception (question 104); 086 takes a build slot once the package chains are built, or when no package is ready, and removes the exception.

### 104, answered: scipy lands with a narrow same-bytes exception for ducc0, fixed in parallel (2026-10-19)

- **Asked:** 2026-10-19 (question 104, from spec 037's build: its research memo `research/2026-10-19-ducc0-is-not-reproducible-with-the-pinned-clang.md`). The pinned clang (wasi-sdk 33, LLVM `4434dabb`) compiles one scipy file, ducc0's FFT (`pyduccfft.cxx`), to different bytes on every run; the optimized IR is the same, and the objects differ only in the nesting order of `try_table` blocks in eight functions (the WebAssembly backend). Every other compile is reproducible, and every set built passed the judge. `-O1`, `-O2` and backend switches did not help; `-Os` was reproducible but crashed at import. Spec 037's criterion 3 (the same `SHA256SUMS` from every host) allowed no exception, and 038, 044 and 045 wait on 037. The agent offered: a narrow, recorded exception now with the fix researched in parallel; waiting for a fixed clang; or building ducc0 another way.
- **The owner, 2026-10-19:** "Exception now, fix in parallel."
- **What follows:** spec 037 is amended at build. The same-bytes gate lets exactly that one object's difference through, and a check proves the difference is only the `try_table` order in the named functions: nothing else may differ, on any host. The exception is recorded (spec 037, the CHANGELOG, the README's reproducibility claim) and its design is reviewed before it is built. A research task runs at the same time: reduce the case, read the backend at `4434dabb`, check newer wasi-sdk and LLVM releases, and draft the upstream issue for the owner to send. The exception is removed by the specification that moves the toolchain pin to a fixed clang.

### The packages come first, with four build slots (2026-10-19)

- **Asked:** 2026-10-19, in the session. The owner, that morning: "Can we bring scipy and other packages up in the priority list? I want them done soon." The agent offered three shapes for 039 (tier A), the next package with every dependency landed, while the three build slots held 037, 043 and 065: a fourth slot now; 039 when 065 lands; or 065 paused for 039.
- **The owner, 2026-10-19:** a fourth slot now.
- **What follows:** constitution §5.7 and AGENTS.md rule 2 are amended: up to four build-class specifications are built at once while the packages come first; each still lands alone. A free build slot goes to the next package whose dependencies have landed (037, 038, 044, 045; 039, 041; 043, 042); 073, 072 and 078 build only when no package is ready. The lane lands a built package before any other built specification, except 065, which gates 0.1.0 (question 99) and was already close to landing. 039 starts at once.

### 99, answered: CPython's own test suite gates 0.1.0 (2026-10-18)

- **Asked:** 2026-10-18 (question 99: should CPython's own test suite gate a release? Source: spec 063, Decision 15 and Scope). Spec 063 makes every component of the artifact name its own suite and runs numpy's and pandas' in every release; CPython's suite (`python -m test`) knows WASI but is large, and was not measured.
- **The owner, 2026-10-18:** "Gate 0.1.0 regardless".
- **What follows:** CPython's own suite becomes release shards through its own specification, 065 (reserved in the roadmap), before 0.1.0. Until it lands, `python` is `later` in `tests/upstream/packages.toml` with 065 as its closer (spec 063, Decision 15). A research memo measuring a fast selection in the guest comes first (§5.1).

### 98, answered: spec 063's builder dry-runs the release on its branch; changes move to pull requests (2026-10-18)

- **Asked:** 2026-10-18 (question 98: may spec 063's builder push its branch and dispatch `release.yml` on it before landing? Source: spec 063, Decision 18). Spec 063 runs the whole judge on Linux and Windows for the first time; without a branch run, the first measurement would be the lane's dry run on main, and a failure there would block the next tag.
- **The owner, 2026-10-18:** "Yes, and we should also change the way we push to github: push changes as a branch, create a PR to main that runs the tests."
- **What follows:** at build time, spec 063's builder pushes its branch, dispatches the release workflow on it as a dry run (never signs or publishes), fixes what Linux and Windows find, and deletes the branch from GitHub after landing (spec 063, Decision 18, acceptance 10). The second half, branches with a pull request to main that runs the tests, is spec 064's; spec 063 keeps its judge jobs and gather reusable as pull-request checks (its Scope). AGENTS.md's push rule changes with 064, not before.
### 34, answered: the snapshot pre-imports no package (2026-10-18)

- **Asked:** 2026-10-17 (pre-import matplotlib?); reframed by the owner 2026-10-18: "make it true for all packages whatever the decision is … if we can leave them all as not pre imported then that makes the most sense … but if we must pre import some, we should import all."
- **Measured** (`research/2026-10-18-one-pre-import-rule-for-every-package.md`, a Fable agent; the frozen set's snapshot reproduced byte for byte by the method): with the stdlib only, a bare snapshot run costs 15.6 M fuel instead of 83.4 M, a live instance 9.6 MiB instead of 41.3, the wheel about 41 MB instead of 52; a pandas script costs 4.63 G instead of 110 M (42 times), numpy 9 times, a plot 16% more. Pre-importing every package breaks PyPI's limit within about three specifications (the wheel 123 to 207 MB at the roadmap's end).
- **The owner, 2026-10-18:** "None pre-imported": the default snapshot pre-imports the stdlib bootstrap only, for every package now and later.
- **What follows:** a build-class specification (069) changes `PREIMPORT` in `recipes/reactor_main.c`, its checks, the README's start-cost facts and every fuel number that moves (`--accept-growth` for the pandas and numpy jobs, with this decision as the reason). Mitigations, each its own later choice: bounded sessions (spec 055) pay an import once per session; a `run` that skips Python's teardown at exit (94 to 99% of a bare run's fuel is teardown); a `full` profile, its own artifact set, if an embedder asks.

### The owner's answers of 2026-10-18, evening (questions 64, 90, 92 to 97, and pull requests)

Asked one by one, with the agent's recommendation in each question.

- **64 (the wheel and PyPI's limit):** "wait on a decision until we cross the 100MB threshold". The wheel is about 54.3 MB with lxml (spec 046). Each landing records its size; the agent brings the question back when a landing would cross 100 MB.
- **90 (`batch` in the tool protocol):** after 0.1.0, as recommended.
- **92 (bounded sessions, spec 055):** keep its three choices where they follow precedent, "especially that of Jupyter". `sys.exit()` keeps the session and the last expression is echoed, as in Jupyter, so both stand. Closing did not follow Jupyter, which lets Python exit normally; the owner chose to follow Jupyter: at close and at expiry the session runs Python's shutdown (`atexit`, flushes) inside a small fuel and time budget, and is stopped if the budget runs out. Spec 055's Decision 8 changes before it is built. **The descriptor cap comes before 0.1.0**: a per-sandbox limit on files open at once, set by the embedder like the other limits, default 1,024, `EMFILE` past it, for `run` and sessions alike. The owner's principle, kept: "if an embedder provides it access to an OS and file system, it should be able to use that file system until time, fuel, memory, etc of that individual session run out"; the cap guards the host process, not what the guest may use. A specification of its own.
- **93 (a read-only mount on the import path):** no. "Agents will not be importing code, and wasi python should not design for this use case. The dev building an app with wasi python would define all of the imports and code and libraries upfront." Mounts stay refused there.
- **94 (rulesets):** yes, the agent sets them. Done 2026-10-18 with the owner's `gh`: ruleset 25363090 on the default branch (no deletion, no force push, updates only by the admin role) and 25363091 on `refs/tags/v*` (creation, deletion, moves and updates only by the admin role). The agent's pushes pass as the admin's ("Bypassed rule violations" is printed on each push).
- **95 (docs commits after a dry run):** allowed, written into AGENTS.md rule 6b.
- **96 (a Rust core):** "I want to move over to a rust core after 0.1.0, but I do not think that mean we replace wasmtime-py, but this can be decided later. The main thing is a rust code that can be shared by python and js, at least partially, so there is less to maintain." After 0.1.0; the research and the spike are on record.
- **97 (the release environments):** "nothing for now, later we can state the main is the only branch that can do the release and enforce a human review step."
- **Pull requests (asked with question 98):** "We should push changes as a branch, create a PR to main that runs the tests, and once completed and approved, merge the changes." Asked who approves (a pull request's author cannot approve it, and the agent works as the owner's account), the owner chose "My account, checks only": pull requests must pass their checks; no approval is required. Spec 064 specifies it, after spec 063, whose shards become the checks.

### 91, answered: up to three build changes built at once (2026-10-18)

- **Asked:** 2026-10-18 (question 91: build the next build-class specification stacked on the one in review?). The owner asked that day what limited parallel work; the agent named constitution §5.7's own rule ("a change to the build recipe overlaps no other change to the build recipe", the owner, 2026-10-17) and offered two shapes: build in parallel and land one at a time, or ship several as one landing.
- **The owner, 2026-10-18:** option A, "up to 3, land one by one".
- **What follows:** constitution §5.7 and AGENTS.md rule 2 are amended. Up to three build-class specifications are built and reviewed at once, each in its own worktree. Each lands alone: the lane rebases it, rebuilds the set from the pins in the main tree, compares it with the builder's set rebuilt on the same base, judges and re-measures it; a delta review follows when the rebase altered its recipe hunks or its numbers moved beyond what its review saw. Shipping several as one landing was declined: one landing stays one specification (§5.4). Chains stay in order (scipy before scikit-learn and statsmodels; 041 before 039).

### The x86_64 rebuild without emulation (2026-10-18)

The owner, 2026-10-18: "I don't see the value in the hour long build under emulation", then, on `research/2026-10-18-byte-identical-wasm-builds-prior-art.md` (the flag `-ffp-contract=off` makes the pinned x86_64 and aarch64 clangs emit the same numpy object; no project studied emulates a compiler or normalizes compiler output): "I agree, please make these changes."

- `-ffp-contract=off` goes on **every** compile in the recipe (one rule, not numpy only), as a recipe item under constitution §4.1's first kind.
- The x86_64 rebuild runs natively. The emulated compiler (spec 040's `clang-emulated` and its pins) stays in the tree, switched off, for one release as the same-day fallback, then is deleted.
- "The same bytes" keeps one meaning: `SHA256SUMS` equal, byte for byte. No per-function exception list.
- Specification 059 carries it, build-class, after spec 023 and before spec 057. It changes specs 012 and 040's decisions; its evidence is a dry run with emulation off.

### Work on while the owner is away; the agent may publish alphas (2026-10-18)

The owner, before stepping away on 2026-10-18: "please continue working and do not pause to wait for me. If you run into issues like git worktree, find a resolution for them that is safe. If you have questions, please document them in questions for owner. Do not stop working unless 0.1.0 is fully implemented and ready to publish. You may publish alpha releases but not the 0.1.0 release."

- This is the owner's explicit instruction under constitution §7 for these actions: pushing `main` and alpha tags (`v0.1.0aN`), dispatching the release workflow's dry runs, and publishing alpha releases to GitHub and PyPI. Every other §7 rule stands: no 0.1.0 tag, no final release, nothing else outward-facing.
- Each alpha still waits on its pre-release security review (§5.6).
- Two working changes the owner asked for the same day: builders and reviewers loop on the judge's fast tier and run the full judge once per stage (`AGENTS.md`, rule 3a); and the judge on several cores, researched and specified first (spec 052).

### 49–89. The overnight questions (answered 2026-10-18)

The owner went through every question written overnight on 2026-10-18, in rounds, with the agent's recommendation beside each. The full questions, with their facts, are in git history (`questions-for-the-owner.md` before this change) and in the specifications they cite.

- **49, answered:** nothing is cut from 0.1.0. The owner: "we need to have the tool protocol, a byo file system for embedders, async host functions, sessions, so basically cancel nothing for 0.1.0". So 0.1.0 carries the cancel fix (030), the tool protocol (031, 036), the filesystem provider (032) and writable mounts (034), and also async host functions, read-only code on the import path and bounded sessions (state across agent turns). The three new ones need specifications; sessions need their research first (`research/2026-10-17-state-across-agent-turns.md`).
- **50–53, answered:** keep the tool protocol's defaults as built.
- **54, answered:** a provider may also raise `OSError`; its errno is then the guest's answer (any other exception stays a fault, `EIO`). A follow-up change to spec 032's provider.
- **55, 56 and 72, answered:** keep as built (staging bounded by `memory_bytes`, the `max_file_calls` names, one buffer per open).
- **57–63, answered:** keep all as decided: 033 landed first; the `-V` banner keeps "no ctypes"; spec 035's reader replaces `zipfile.Path` for the zip's packages, and its three run-time replacements are a recipe under §4.1, not a carried patch; scipy is not pre-imported until measured (with question 34's numbers); OpenBLAS's backport is carried in git until 0.3.35; x86_64 compiles with the emulated aarch64 clang.
- **64:** still open (wait, then assess from the measured wheel).
- **70, answered:** yes, unpushed only. If a bad acceptance commit reaches `main` unpushed, the lane may `git reset --soft` that one commit (constitution §4.14); a pushed one stops the lane and comes to the owner.
- **71, answered:** the POSIX rule: unclosed files are handed to the provider at every ending that returns a result, a cancel and a deadline included. Spec 034 lands as built.
- **73, answered:** (a) reportlab's fonts stay out for good; (b) the agent drafts a facts sheet on the `zipimporter._files` bug for the owner to send; (c) the four-clause BSD of Tyler C. Sarna's barcode modules is approved with its advertising clause (§4.12): a later change ships `reportlab/graphics/barcode/`, adds a QR code and a Code 128 barcode to the PDF golden, and puts "This product includes software developed by Tyler C. Sarna." in the README's barcode line, the CHANGELOG, and any later material that mentions barcodes.
- **80, answered:** for projects that restrict AI-written contributions, the upstream draft is a facts sheet (spec 020's six header lines) from which the owner writes and files in their own words.
- **81, answered:** contourpy (BSD-3-Clause) approved, with `LICENSE_YORICK` covering its GIST-derived code (§4.12). Spec 043 is unblocked.
- **82, answered:** (a) lxml (046) and regex (047) may take a free build-class slot before scipy (037, 038); (b) `lxml.isoschematron` stays out for 0.1.0; (c) lxml's ElementTree and difflib-derived files are read as inside the approved CPython family; (d) the agent drafts a wasi-libc and musl facts sheet on GB18030.
- **83, answered:** all as decided in specs 044 and 045: scikit-learn's and statsmodels' bundled code approved; CC BY 4.0 approved for scikit-learn's digits, breast cancer and wine data (§4.12), all six datasets ship with an attribution part; the two sample photographs and statsmodels' fourteen datasets without public-domain terms stay out. Specs 044 and 045 are unblocked.
- **84:** settled by events: spec 048's mitigation landed before any release.
- **85, answered:** the exact 49.0.3 rule (as landed); symlinks are not refused.
- **86, answered:** facts sheet 12 stays the standing ask; the shadow is removed with the pin that moves past wasmtime 49.0.3.
- **87, answered:** both, after 0.1.0a4 (with the fix) is on PyPI: the owner yanks 0.1.0a3 and publishes a GitHub security advisory for wasi-python; the agent drafts the advisory text.
- **88, answered:** the stricter promise: a deprecated thing survives at least **two** final minor releases (as CPython's PEP 387), the rest as spec 049 writes it. Spec 049 is revised to say so before it is built.
- **89, answered:** (a), a judge-only binary linked with numpy's test modules, never shipped: a later build-class specification.

### The owner's direction for the product (2026-10-17; moved here 2026-10-22)

Kept in `questions-for-the-owner.md` until that file was deleted (spec 122). The owner, in paraphrase, without the private path the original named: "I am thinking of this more as a safe runtime for agent code. The use case is much more powerful web agents that can access code and interact with their data and tools (either through a file system, tools in the host program, api calls, mcp, etc.)"; its main use case is to work with a filesystem layer that manages the permissions and governance.

The code stays embedder-neutral (§4.5). The capabilities that agent use needs are built as general features; `research/2026-10-17-the-runtime-for-agent-code.md` studies which. State across turns is researched before any specification (`research/2026-10-17-state-across-agent-turns.md`).

### 43–48. What else the default profile carries

- **Source:** `research/2026-10-17-what-else-the-default-profile-carries.md` (tiers A to D).
- **43, answered 2026-10-17:** tiers A and B approved, with their licences (constitution §4.12), tqdm's MPL-2.0 and regex's CNRI-Python included.
- **44, answered 2026-10-17:** cut the zip's per-member cost first: a research memo, then a specification ("the zip's directory is read once"), before tier A grows the zip.
- **45, answered 2026-10-17:** sympy (with mpmath) joins the default profile after that fix.
- **46, answered 2026-10-17:** nothing writable stays the default; the README documents that openpyxl needs a writable folder and that xlsxwriter (or pandas' `engine="xlsxwriter"`) writes in memory.
- **47, answered 2026-10-17:** pytz is left out; `zoneinfo` is the supported path.
- **48, answered 2026-10-17:** all of tier B is in 0.1.0: scikit-learn, statsmodels, lxml (with python-docx and python-pptx) and regex, after scipy.

### The roadmap, and 0.1.0's contents

- **Decided 2026-10-17:** "Matplotlib and scipy are v0.1.0 for sure, and we should probably consider what other libraries we should include for our v0.1.0 default profile." And: "Vfs shouldn't be a part of our 0.1.0 considerations, that is the main consumer of this package but not a part of its roadmap, and can we update the constitution to remove roadmap details from it? That will change over time."
- Done: the constitution's §2 is now the bar every release meets; the order of work and each release's contents live in `roadmap.md`. The candidates for the default profile are being researched.

### 41–42. The filesystem provider

- **Source:** `research/2026-10-17-a-filesystem-provider-for-the-runner.md`.
- **41, answered 2026-10-17:** a provider may be mounted at `/`, making the embedder the guest's whole filesystem; a `/` mount and `root=` are mutually exclusive; the zip stays at `/usr/local/lib`.
- **42, answered 2026-10-17:** provider calls have a default limit of 10,000 per run; at the limit the run stops, as at its fuel or deadline, and the result names it.

### 37. The tool protocol's gate, and 13. vfs on this runner

- **Studied:** vfs's authority model (read-only, 2026-10-17): every vfs verb takes an `Authority`; programs get an `Fs` curried with the caller's authority (vfs ADR 082); every call re-enters the router's gates; a denial is a `Result`, never an exception; "No `ask` inside vfs" (ADR 084); vfs needs to count calls (`VERB_CALL_BUDGET`) and record refused writes even on exit 0 (its specs 169 and 172); vfs planned its own host (spec 169b) and treated wasi_python as artifacts only.
- **37, answered 2026-10-17:** an optional `gate=`. Tools are capabilities, their authority bound by the embedder; wasi_python validates, routes, counts (`max_tool_calls`, with a default) and records each call's outcome in the result; `gate=` may refuse a validated call before the tool runs, and is absent by default.
- **13, answered 2026-10-17:** "converge on our runner, but do not edit vfs". vfs is to run its guests through `wasi_python.run`. That needs a filesystem provider in the runner (the guest's file calls served by embedder code, as vfs's 169b shim does), researched first. This project never edits vfs; vfs's own specifications are vfs's to change.

### Parallel work: build in parallel, land in series

- **Decided 2026-10-17:** adopted `research/2026-10-17-parallel-work-without-lowering-the-bar.md` (decisions A to D applied to constitution §4.14, §5.4, §5.7, §7 and `AGENTS.md`; F: commits on `spec/` branches are commits, so §4.14 applies as written). Decision E, the four judge rules (an acceptance sits on the commit it judged; main is linear; `--accept` refuses in a linked worktree; a worktree inside the repository is not judge input), is built as its own specification before parallel builders run.
- Disk: the old scratch clones of landed specifications were deleted (owner's approval).

### 38–40. The tool protocol (37 stays open)

- **38, answered 2026-10-17:** the guest's namespace is `host`: `from host import tools`.
- **39, answered 2026-10-17:** schemas are validated first. Errors follow `subprocess.run`'s precedent: `run()` never raises for what the guest or a tool does (it returns `exit_code`, `stdout`, `stderr`); it raises only for programming mistakes, before anything runs; inside the guest a failed tool call raises `ToolError`, as normal Python. No `run_safe`.
- **40, answered 2026-10-17:** no adapters ship (LangChain, MCP); the README may show recipes.

### Install as `pip install wasi-python`, without the `run` extra

- **Decided 2026-10-17**, after 0.1.0a3 shipped: "Could we change it to just pip install wasi-python and not with the run for the next release? That would be a better dev experience."
- wasmtime-py (`wasmtime>=49,<50`, about 8 to 10 MB per platform, with a wheel for every major platform) becomes a required dependency; `wasi-python[run]` stays as an empty alias so older instructions work. Built as spec 028 for 0.1.0a4 (§4.13 asks the specification for the reason).

### 12 and 14. A tool protocol over the door

- **Asked:** 2026-10-17 (12: `research/2026-10-17-market-research-use-cases.md`, proposal A; 14: `research/2026-10-17-the-runtime-for-agent-code.md` §6).
- **Answered 2026-10-17:** yes. "wasm-python should be able to call tools/api/MCPs of the host program through a gated protocol that we design." And: "we should build our own convention. study langchain tools and monty for how it develops tools and how it passes to an embedded programs so we have a clean and familiar api." §4.4 amended: the raw door stays opaque; one optional tool protocol rides on it, used only when the embedder passes tools, gated per call.
- **Next:** a research memo on LangChain's tool API and Monty's embedding API, then a specification.

### 15. Async host functions

- **Answered 2026-10-17:** yes, as a later specification, with the tool protocol: an async host function awaited by the guest's door call, under the call's deadline.

### 16. Read-only code on the guest's import path

- **Answered 2026-10-17:** yes, as an explicit read-only typed grant the embedder asks for; never writable, never by default.

### 17. Per-access governance

- **Answered 2026-10-17:** left to embedders. The runner offers the hooks (grants, the gated tool protocol, a filesystem provider); policy and audit live outside.

### 18–22. State across agent turns

- **Source:** `research/2026-10-17-state-across-agent-turns.md`.
- **18, answered 2026-10-17:** yes, a second guest export that runs a turn without finalizing, after a pre-build review.
- **19, answered 2026-10-17:** a bounded session is in scope (§3 amended): one guest across several calls, not a shell.
- **20, answered 2026-10-17:** default bounds 15 minutes idle and 1 hour lifetime, both overridable.
- **21, answered 2026-10-17:** a trap ends the session in its first version; pause, resume and rollback come later.
- **22, answered 2026-10-17:** yes, the README shows the files-in-a-granted-folder pattern for state that outlives a process.

### 23. Publish the wheel on PyPI?

- **Answered 2026-10-17:** yes, from 0.1.0a3, under `wasi-python`. The owner created the project on pypi.org and configured this repository as its trusted publisher: "try publishing to it". The agent sets the Actions variable `PYPI_PUBLISH=true` (GitHub makes the `pypi` environment on first use) and tags v0.1.0a3 once its release work is clear: spec 024 (the security review's S1), its confirmation, and question 24's strict default.

### 24. A stricter default

- **Answered 2026-10-17:** "our wasi-python shouldn't be able to interact with a filesystem unless explicitly provided by the embedder." A call given no root and no grants has nothing writable: no folder, no `/tmp`, no `HOME` (§4.15 amended). `root=None` (a private scratch root) stays available when asked for. It ships in 0.1.0a3, before the first PyPI release, as its own specification with a README migration note.

### 25 and 28–31. scipy

- **Source:** `research/2026-10-17-what-scipy-needs.md`, `research/2026-10-17-openblas-one-return-convention.md`.
- **25, answered 2026-10-17:** all of scipy's licences approved (§4.12 amended).
- **26:** covered by question 32's scope ("any project, with a drafted pull request").
- **28, answered 2026-10-17:** `scipy.odr` may be absent, documented, with a clear `ImportError`.
- **29, answered 2026-10-17:** wasm SIMD is accepted as a host requirement, in the default build too (it follows from 30). The judge pins the feature list with `+simd128`.
- **30, answered 2026-10-17:** "in the default build for now, we can assess later how to divy things up once we get to profiles."
- **31, answered 2026-10-17:** without pythran at first.

### 33. §4.1's spent clause

- **Answered 2026-10-17:** reword it, without naming the owner. It now reads "(question 32; built by spec 020)".

### 35. Licences for matplotlib

- **Answered 2026-10-17:** the whole list approved (§4.12 amended). Spec 023 can be built.

### 36. Upstream for matplotlib's patches

- **Answered 2026-10-17:** yes. Patch 1's draft says it is merged upstream; patch 2's pull request (`_qhull` without a writable `/dev/null`) is drafted for the owner to send, with M2.

### 32. Carry our own fixes to other projects, or wait for upstream?

- **Asked:** 2026-10-17. **Source:** `research/2026-10-17-what-scipy-needs.md` (OpenBLAS's C LAPACK traps under wasm until a type fix lands upstream), and question 27.
- **The question:** keep §4.1's zero patches (wait, or carry a generated shim layer), or carry patch files that mirror drafted upstream pull requests; and for which projects.
- **Answered 2026-10-17:** Carried patches, for any pinned project, each with an upstream PR drafted in the repository: "I do not want to wait for upstream. I want to build fixes ourselves but document the upstream fixes (PRs) we should submit to other projects." §4.1 is amended; a specification builds the mechanism (patch layout, apply step, `MANIFEST` lines, the release check) before any patch is applied. This also answers question 27 (no waiting) and reopens numpy's `.npy` fix (question 8) as a carried patch.

### 1. Constitution: "only the grants the embedder gives, which may be none"

- **Asked:** 2026-10-16. **Source:** `research/2026-10-16-a-principal-engineers-direction.md` (direction 4, "Constitution changes proposed"), `research/2026-10-16-where-package-data-lives.md` ("The owner's direction").
- **The change:** §2.2 and §2.4 say the guest sees "the one directory the embedder preopens". They would say: only the grants the embedder gives (read-only or writable folders), which may be none. The embedder contract becomes "bind one function, call one export; preopen what you grant".
- **What waits:** matplotlib's data (a second, read-only folder), several folders per run (typed grants), and a run with no folder at all.
- **Meanwhile:** the agent builds what the current text allows (spec 005, the hostile-guest checks, safe defaults with one folder).
- **Answered 2026-10-17:** Yes: typed grants, read-only or writable, which may be none. The constitution's §2.2 and §2.4 are amended.

### 2. matplotlib's data: a read-only folder (C2) or packed inside the binary (C3, wasi-vfs)

- **Asked:** 2026-10-16. **Source:** `research/2026-10-16-where-package-data-lives.md`, `research/2026-10-16-wasi-vfs-for-package-data.md`.
- **The agent's recommendation:** C2, a read-only folder mounted at the path matplotlib already looks in. wasi-vfs works on the real build and allows zero folders, but its packed output is not byte-reproducible (uninitialised padding), it adds about one instruction of start-up per packed byte for a reason not found, it brings Rust runtime code whose licences would ship, and it has one maintainer who has said he has little time. C3 is worth it only if a run with no folder at all, and the stdlib zip inside the binary, become goals.
- **What waits:** the matplotlib specification.
- **Answered 2026-10-17:** C2: a read-only folder where matplotlib already looks, built on typed grants. The constitution's §2 records it.

### 3. A new hard constraint, "safe by default"

- **Asked:** 2026-10-16. **Source:** the principal engineer's memo.
- **The change:** a new §4 rule: every limit has a default; no channel to the host opens without an explicit argument; the runtime's files are never in a writable grant.
- **Meanwhile:** the agent gives `run()` safe defaults anyway (your direction: "no way (unless explicitly provided) to access the host file system or network"); the rule would make them binding on every later change.
- **Answered 2026-10-17:** Yes, binding: §4.15 "Safe by default". A change that loosens a default needs the owner's decision.

### 4. Order of post-v1 work: sqlite3, bz2, lzma before matplotlib?

- **Asked:** 2026-10-16. **Source:** the principal engineer's memo, direction 8.
- **The question:** your order is matplotlib, then sqlite3/bz2/lzma, then scipy. matplotlib now waits on questions 1 and 2; sqlite3, bz2 and lzma need no C++ and no data folder. The agent works on them while matplotlib waits, and keeps your order for anything not blocked.
- **Answered 2026-10-17:** sqlite3, bz2 and lzma first (spec 007), then typed grants and matplotlib. The constitution's §2 records it.

### 5. Security rules for releases

- **Asked:** 2026-10-16. **Source:** the principal engineer's memo, direction 7.
- **The change:** §5.5 gains "a security fix in a pinned component is a reason to release"; §5.6 gains "a security review against the written threat model before each release".
- **Meanwhile:** the agent adds `SECURITY.md` and build-provenance attestations to the release workflow, which change no rule.
- **Answered 2026-10-17:** Both: §5.5 (a security fix in a pinned component is a reason to release; the agent prepares one and asks) and §5.6 (a security review against the threat model before each release).

### 6. May the agent publish 0.1.0a2?

- **Asked:** 2026-10-16.
- **The question:** you authorised 0.1.0a1. Spec 005 names the 3.15 line's release `0.1.0a2`. The agent will prepare it (version bump, changelog, a green dry run of the release workflow) but will not push the tag until you say so (constitution §7).
- **Status, 2026-10-17:** ready. `__version__` is `0.1.0a2`, and the CHANGELOG's unreleased section covers specs 005 to 014. The dry run of `1f21dd0` passed every job, including the arm64 Linux rebuild with byte-identical `SHA256SUMS`. Before tagging, the agent will run one security review of the release against the threat model, by a fresh agent. Releasing is one command (`release/version.py release`) once you say yes.
- **Answered 2026-10-17:** Yes, after a security review of the release against the threat model by a fresh agent; then the agent tags v0.1.0a2.

### 7. A `wasi-python run` command line?

- **Asked:** 2026-10-16. **Source:** the principal engineer's memo.
- **The question:** §3 says the project "ships no shell". Is a thin command that runs a program and prints a JSON result part of the runner (allowed) or a shell (not)? The agent reads it as the runner but does not build it until you answer.
- **Answered 2026-10-17:** Yes, as part of the runner: `wasi-python run` prints one program's result as JSON. The constitution's §3 records it.

### 8. numpy's `.npy` files

- **Asked:** 2026-10-16. **Source:** `research/2026-10-16-what-data-folders-the-packages-need.md`.
- **The fact:** `np.save` and `np.load` of `.npy` files fail in 0.1.0a1 because numpy calls `os.dup`, which WASI preview1 does not have. Zero patches rules out a local fix.
- **The question:** may the agent file an upstream numpy issue (an outward-facing action)? The agent writes the issue text into the repository and records the failure as a known gap.
- **Answered 2026-10-17:** File it, after the owner reads and approves the text (drafted as an artifact).

### 9. Licences for sqlite3, bz2 and lzma

- **Asked:** 2026-10-17. **Source:** `research/2026-10-17-sqlite-bz2-and-lzma.md`.
- **The question:** constitution §4.12: "Nothing with a licence the owner has not approved is linked in." Building these three modules in links: SQLite 3.54.1 (public domain: its header's blessing, no licence file), bzip2 1.0.8 (its own BSD-style licence), and liblzma from xz 5.8.4 (0BSD). Do you approve them?
- **What waits:** spec 007 (sqlite3, bz2 and lzma) is written and reviewed, but not built, until you answer. The experiment shows all three build with no patch; bz2 and lzma match native byte for byte; sqlite3 works with one limit (one connection writes at a time, through a lock directory beside the database).
- **Answered 2026-10-17:** Approved: SQLite (public domain), bzip2 (BSD-style), liblzma from xz (0BSD). The constitution's §4.12 records it; spec 007 is unblocked.

### 10. Turn on private vulnerability reporting?

- **Asked:** 2026-10-17. **Source:** spec 009 (`specifications/009-release-security.md`).
- **The question:** `SECURITY.md` asks reporters to use GitHub's "Report a vulnerability" button, which works only when private vulnerability reporting is on in the repository's settings (Settings → Code security). May the agent turn it on (`gh api -X PUT repos/ClayGendron/wasi_python/private-vulnerability-reporting`), or will you?
- **Meanwhile:** `SECURITY.md` is not written yet; it waits on this answer (spec 010, the other thing it waited on, landed 2026-10-17), so that its reporting route works.
- **Answered 2026-10-17:** Yes, the agent turns it on (`gh api`), then writes `SECURITY.md`.

### 11. File a wasmtime-py issue about its shared callback tables?

- **Asked:** 2026-10-17. **Source:** spec 010's build review, finding 1, and spec 011 (`specifications/011-concurrent-calls-share-nothing.md`).
- **The fact:** wasmtime-py keeps the Python callbacks of `define_func` and of custom WASI output in two process-wide tables with no lock. Threads that define or free them at once corrupt the tables (EXECUTED: after a few hundred concurrent calls every later call raised). Spec 011 works around it in the runner, without patching wasmtime-py.
- **The question:** may the agent file the issue (an outward-facing action)? The agent writes its text into spec 011's landing notes either way.
- **Answered 2026-10-17:** File it, after the owner reads and approves the text (drafted as an artifact).

---

## Memories stay in the repository, and the 0.1.1 release is pushed by the owner's agent

- **Asked:** 2026-10-26. **Source:** the orchestrating session's out-of-repo memory folder, and the release of 0.1.1.
- **The owner's decision (memories):** "please delete all memories from outside of this repo. Either update the agents.md file with ones that are important to remember when developing in this repo or let them be deleted. Update the agents.md to say never save memories outside of this repo, those details should stay in as commited details to reference later by all agents." Applied the same day: the memory files were deleted; the rules that mattered are in `../AGENTS.md` (asking the owner with the tool, permission grants run by the owner, no probing of third-party hosts, truthful trailers, worktrees and disk, docs without fluff, the badge row).
- **The owner's decision (0.1.1):** "please continue to work until 0.1.1 release is ready, and then get it to main and released to pypi", then "I am going to go to sleep, so please go ahead with the tag and push." A one-time delegation of constitution §5.5's owner-only push of `main` and the tag, for 0.1.1, to the orchestrating agent of the session that did the work; recorded again in spec 138's landing notes when the push is made. Later releases ask again.

## The scope of 0.1.2, and its release is pushed by the owner's agent

- **Asked:** 2026-10-27. **Source:** the orchestrating session's scope proposal, drawn from `research/2026-10-27-a-snapshot-the-embedder-chooses.md`, `research/2026-10-27-the-module-cache-refused-where-another-uid-owns-the-root.md`, `research/2026-10-27-a-code-review-of-the-runner-for-production-use.md`, the 0.1.1 security and structural reviews and the 0.1.1 landing notes' follow-ups.
- **The owner's decision (scope):** "approve, and pull in the deferred items if we can. also, there should be work on this branch that makes it in to 0.1.2", naming the branch `spec/144-a-session-is-always-ended` (specifications 144, 145 and 146 and the production-use review). The scope is `roadmap.md`, "0.1.2: the embedder's release": the embedder-chosen starting image (150) after a research spike, the module cache on a host where another uid owns `/` (147), the carried 141 to 143, 115 and 116, the three production-use specifications, two bundles of Lows (148, 149), the hygiene specification (151), and the stretch items 153 to 156 only if the release is not waiting on them.
- **The owner's decision (the snapshot's shape):** "for the snapshot api, I want to have a nice method or function that allows a dev to create an import_all_snapshot so they don't need to write import these packages to import all packages, there is a nice helper for them. and snapshots can be arbitrary, any code can be run and saved as a snapshot, not just library imports", and "make sure all work is of high quality and provides a great developer experience." Specification 150 carries both. Asked the same day whether a snapshot is saved to disk and loaded in another process or lives in its process alone: "Lets do both as options supported"; and whether a checkpoint of a guest's own run is in scope: the embedder's code only, a guest cannot make or alter a snapshot, and checkpointing a guest's run is a later feature.
- **The owner's decision (version):** 0.1.2, not 0.2.0, although the starting image adds a public argument.
- **The owner's decision (release notes):** "for the notes that go with the release, those need to be better. they should be like release notes that explain the value to the reader, right now ours are just a blob of text." Specification 152.
- **The owner's decision (the push):** "You may tag and push 0.1.2." A one-time delegation of constitution §5.5's owner-only push of `main` and the tag, for 0.1.2, to the orchestrating agent of the session that does the work, as for 0.1.1; later releases ask again.

## The decisions of 2026-10-28 morning on the 0.1.2 work

- **Asked:** 2026-10-28, about 07:10 UTC, by the orchestrating session after the night's builds and reviews. **Source:** the overnight notes (`build/0.1.2/owner-questions.md` in the orchestrator's tree, not committed), the two memos' specifications and the 0.1.1 reviews' follow-ups.
- **The download host.** Since about 04:30 UTC on 2026-10-28, `foss.heptapod.net` answers the project's two pinned test-source archives (`openpyxl-3.1.5-tag.tar.gz`, `et_xmlfile-2.0.0-tag.tar.gz`) with an anti-bot challenge page in place of the archive, so `tests/upstream/fetch.py` refuses the bytes and every run that needs the pure-Python upstream kit is red on `judge (ubuntu-24.04, upstream-pure-smoke-a)`, dev's post-merge runs included. The owner: "I'll go with your recommendation" (specification 158, a mirror the project controls: the two archives, byte-identical to their pins, as assets of a tagged release in this repository, the fetchers reading the mirror first with the same SHA-256 check), "but explain the problem in more detail to me please". The upload of the assets is the owner's action. Asked at 07:30 UTC whether to drop openpyxl's and et_xmlfile's own test suites instead ("could we just drop the openpyxl and et_xmlfile tests? If we can't fetch them during CI/CD, then I do not think it is worth it maintaining them"): the owner chose to keep them and land the mirror, on the recommendation that openpyxl's suite is the one proof the Excel package works in the sandbox at each release.
- **How a call from a snapshot ends** (specifications 157 and 150): "Keep cheap ending I would think. The goal is to be able to re-use the snapshot for many calls." A snapshot call runs `atexit`, drops the program's own names and collects, and skips the interpreter's module teardown; a plain `run` keeps its full teardown.
- **PyPI provenance** (specification 148): accepted. The upload moves to `uv publish --trusted-publishing always` with the pinned uv; PyPI shows no PEP 740 provenance for the wheel from 0.1.2, and the GitHub attestation over the same bytes stays the documented proof of origin.
- **Two overnight calls stand:** pull requests whose own runs were green on three systems kept merging while dev's post-merge runs were red on the blocked download leg alone (145, 146, 144, 143, then 147), their acceptances to catch up on the first green post-merge run; and 143's look before a `path_open` follows links as the open does, since a guest could otherwise make its own link to a FIFO.

## The decisions of 2026-10-28 afternoon on the 0.1.2 work

- **Asked:** 2026-10-28, after 158's mirror was uploaded, by the orchestrating session. **Source:** its notes (`build/0.1.2/owner-questions.md` in the orchestrator's tree, not committed), the pre-build reviews of 141 and 156, and the merge queue.
- **The test-sources mirror** (specification 158): the owner created the release that holds the two test-source archives, id 426571483, tag `test-sources-2026-10-28` on `main` `898bc091`, from the main tree; v0.1.1 (id 425500357) stayed the latest release. The fetchers read it first, as 158 records.
- **141's Decisions 3 and 1:** accepted by the owner, each on the condition that the pre-build review confirm its claim, which it did. On Linux the way to the cache reads no access list, since a POSIX ACL's mask shows in the group bits that `_way` already judges. On macOS the strict set stays: an allow entry that grants `add_file`, `add_subdirectory`, `delete_child`, `delete`, `writesecurity` or `chown` to anyone but the user or root refuses, every group counts, `everyone` included, and a deny entry never refuses. Recorded in 141's specification, on its branch.
- **141's follow-up:** a snapshot file's way keeps today's owner-and-mode judgment in 0.1.2; the access lists on it are reserved for after 0.1.2, judged as the module cache's are. Recorded in 141's landing notes and on the roadmap.
- **154's ruling:** the owner chose to record Linux-first fuel, labelled with its platform and never compared, over a Linux-to-Linux ratchet; darwin's measurement replaces it when a Mac runs the release tier, and the choice is revisited once a listing-order check (156) exists. The macOS release-tier upstream run stays out of 0.1.2. Recorded in 154's specification.
- **156 is deferred out of 0.1.2:** the owner deferred it after its pre-build review found its cost: one shard cannot hold the check, which needs up to about 64 T of fuel or 5.5 hours of Linux job time and 34 percent more on the release tier, and the 142 cases it depends on cannot run on a pull request into `dev`. Its branch and review are kept unmerged; 154 still removes 127's ledger block. Recorded on the roadmap's stretch line.
- **The merge queue is regrouped:** the owner decided that the nine open pull requests land as three grouped ones of three specifications each (A: 149, 157 and 150; B: 142, 116 and 154; C: 151, 148 and 152, with 152 last so it converts every merged news file), in series, since `dev`'s strict up-to-date rule lands single merges about an hour apart and the owner was away from the computer, so no ruleset change was made. The single pull requests are closed as superseded and their branches kept. Recorded in each grouped pull request's description.

## The scope of 0.1.3: the features beside the process work

- **Asked:** 2026-10-30, by the orchestrating session, with the AskUserQuestion tool, after 0.1.2 was released (tagged and on PyPI 2026-10-29) and after the owner had adopted the process memo for 0.1.3 the same day. **Source:** `research/2026-10-30-what-0-1-3-could-carry.md`, a proposal drawn from the web (the platform, the sandbox market and the package ecosystem, as of 2026-10-30), the 2026-10-22 memos' "behind" lists, what specifications 150 and 157 left out, spec 046's Decision 12, and the owner's notebook app `test_app/` read as an example of what an embedder builds by hand today.
- **The owner's decision (the headline):** a session's state is a snapshot: checkpoint, restore and fork of a live `Session` (the memo's item A), structural, reviewed before it is built. It joins the process work (159, 155, 160, 161) under one release; the roadmap's section carries both.
- **The owner's decision (the scope beside it):** python-docx and python-pptx (item B, owed since decision 48); typed results and streaming (items C and D: `Completed.value` and `displays`, figure capture on request, output while the guest runs, stdin for a session turn, keep-the-tail truncation); the pure-Python additions pdfplumber with pdfminer.six, plotly 6 and xarray, with libzstd linked in (items E and F). The MCP server command (item I) and the run's record (item J) are not in 0.1.3.
- **The owner's decision (the pins):** all of them, pandas 3.1.0 included: CPython 3.15.2, SQLite 3.54.1, the build's wasmtime command line from 49.0.3 to 50.0.1 to match the runner's wasmtime-py (on 50 since 127), numpy 2.5.4, pandas 3.1.0, and whatever bug-fix releases exist at build time (item H).
- **The owner's decision (spikes):** two time-boxed research spikes whose product is a memo each: Pillow with JPEG through libjpeg-turbo over wasm `setjmp`/`longjmp` (item G), and orjson as the PyO3-on-wasip1 pathfinder toward pydantic and fastparquet (the memo's §3).
- **Not in 0.1.3:** a Rust or JavaScript core, pyarrow, polars, pydantic, threads, wasip3, build-time profiles, by the memo's §3. The push of `main` and the tag are asked again at release time (constitution §5.5).

## The decisions of 2026-10-31 morning on the 0.1.3 work

- **Asked:** 2026-10-31, by the orchestrating session, with the AskUserQuestion tool, after a night's autonomous work: 159, 160, 161, 155, 162, 164 and 168 merged and accepted (`d64f8146`); 166's first pull request (#67) green and reviewed; 165 (#70) and pandas 3.1.0 (#71) built as drafts. **Sources:** the pull requests' reviews, `research/2026-10-31-pillow-with-jpeg.md`, specifications 163 and 167 and their pre-build reviews.
- **The wheel's size:** the owner asks PyPI for a file limit of 256 MB (a "File Limit Request" on github.com/pypi/support). Until it is granted, a merge keeps the wheel under PyPI's present limit, 104,857,600 bytes (100 MiB), in place of decision 64's 100,000,000; plotly (167) waits for the raised limit. With 165 and pandas 3.1.0 the wheel is about 100.3 MB.
- **CPython 3.15.2's licence file:** approved (mimalloc 2.5's copyright years); #67 merges with CPython 3.15.2, and zlib 1.3.2 (copyright years only, held by #67) moves in 166's second pull request.
- **pandas 3.1.0:** taken. Its added notices are approved; the 41 release-tier tests that lose passes (27 of scikit-learn's openml dataset tests, which fail as pandas now infers numeric categories; 14 of statsmodels', on pandas' new `inplace=` deprecation warning) fail the same way on native pandas 3.1.0, so they are recorded as known upstream failures, each with its reason and a closer (the next scikit-learn and statsmodels releases), and the falls are claimed under `fewer`.
- **pandas 3.1.0's 42nd test:** asked 2026-10-31 with the AskUserQuestion tool, after xarray (167) reached `dev`: `xarray/tests/test_indexes.py::TestPandasMultiIndex::test_sel` in `xarray-r-rest` fails on pandas 3.1.0, natively too (`KeyError: 'Key length (3) exceeds index depth (2)'`). The owner chose A: it is recorded as the 41 are, a class with its reason, its gap and a closer (xarray's next release), its fall claimed under `fewer`.
- **Constitution §4.4:** amended in the words of specification 163's pre-build review: the tool protocol also carries a guest's displays when the embedder asks for results; every tool call stays gated by the embedder, and a display calls nothing of the host's. 163 is built on 164.
- **Licences (§4.12):** approved: specification 167's packages with the notices its pre-build review listed; libzstd 1.5.7 (167's Decision 10, built under its own number, 169); libjpeg-turbo 3.2.0, for Pillow with JPEG in 0.1.3 (a specification, 170, reviewed before it is built, from the spike's memo).
- **The ruleset:** the owner ran `gh api -X PUT repos/ClayGendron/wasi-python/rulesets/25925120 --input build/rulesets/dev-review-required.json` on 2026-10-31; read back: required checks `ci-status`, `build the site strictly` and `review`, strict off, the deploy key's bypass kept (specification 160's landing notes).

## The packages a set carries

- **Asked:** 2026-10-31, by the orchestrating session, with the AskUserQuestion tool. **Source:** the owner's request the same day, in their words: "can we also add a small new function in 0.1.3? A function that returns a list of the packages and version installed in wasi-python? This is intended for devs that want to see them and let the agent know in a system prompt that this is what is available in the python interpreter". Specification 171.
- **The owner's decision (what is listed):** Python packages only: every distribution the guest can import, with its version, as the guest's `importlib.metadata` sees it. Not the C libraries and not the interpreter's components in `MANIFEST`.
- **The owner's decision (import names):** each entry carries the names a program imports (`sklearn` for scikit-learn, `bs4` for beautifulsoup4, `yaml` for pyyaml). The build records each package's top-level names in the zip, so the artifact set changes and the specification is reviewed before it is built (constitution §5.6).
- **The owner's decision (the command):** a `wasi-python packages` subcommand, plain text by default and one JSON line with `--json`.

## sympy's test_uniform_P becomes a trap

- **Asked:** 2026-10-31, by the orchestrating session, with the AskUserQuestion tool, after the weekly-shape run 41201012715 (on `dev` at `30566232`, CPython 3.15.2) cancelled `upstream-release-033` at the release judge job's 30 minutes. That shard held one group, `sympy-r-stats-4-continuous-rv-2`, which is one test, `test_uniform_P`, so it cannot be split; measured locally at 3,542,150,840,058 fuel, +23.6% over its accepted 2,865,065,511,960.
- **The owner's decision:** make `test_uniform_P` a `[[trap]]`, as its seven sympy siblings past the bound for one test are: run alone to the 50 G trap cap, a gap closed by `docs/reference/limitations.md`. The group and its shard are retired; the job's 30-minute timeout stays. Built under specification 159's news file; the landing notes say how.

## drawsvg, and SVG to PNG through cairo

- **Asked:** 2026-10-31, by the orchestrating session, with the AskUserQuestion tool. **Source:** the owner's request the same day, "can we Add drawsvg to 0.1.3?", and `research/2026-10-31-drawsvg-and-svg-to-png.md`, a spike that ran drawsvg's core and the whole cairo chain in a relinked `python.wasm`. Specifications 173 and 174.
- **The owner's words on scope:** "I have requested 256MiB, so do not worry about the 100MB for 0.1.3. If it makes sense to add all the dependancies in, then I want to do it, it it provides minimal value, then don't. I want to be able to create high quality images, animations, interactive html, and svgs". So the wheel's size is not a reason to drop the PNG route; the PyPI limit in force still gates a merge (167's `PYPI_FILE_LIMIT`).
- **The owner's decision (drawsvg):** drawsvg's core in 0.1.3, its MIT licence approved (§4.12). Pure Python, no build change: specification 173.
- **The owner's decision (PNG):** "Approve, PNG in 0.1.3", after reading the memo's findings. Two specifications: drawsvg's core now (173), and SVG to PNG through cairo (174), reviewed before it is built (constitution §5.6).
- **Licences (§4.12), approved for the PNG route:** cairo under its MPL-1.1 option (not LGPL-2.1), pixman (MIT), libpng (the PNG Reference Library License), cffi (MIT; its text is MIT No Attribution, which asks less than MIT, and its `malloc_closure.h` is CPython's, under the PSF licence CPython's notice already ships), cairocffi (BSD-3-Clause), tinycss2 and cssselect2 (BSD-3-Clause), and CairoSVG (LGPL-3.0-or-later; it ships as Python source in the stdlib zip). Each ships with its text. How CairoSVG can be replaced is a fact 174 records; whether that meets LGPL-3.0 is not claimed here. imageio (BSD-2-Clause), which drawsvg's GIFs need, was approved later the same day with the AskUserQuestion tool, so drawsvg writes animated GIFs in 0.1.3; MP4 stays impossible (imageio's ffmpeg plugin runs a process). §4.12 is amended with all ten.
- **plotly (167's last part):** waits on a memo about the start cost of the zip's directory, which every plain start reads, in the owner's words: "lets research how to cut the cost first".

## The zip's directory is read by folder

- **Asked:** 2026-10-31, by the orchestrating session, with the AskUserQuestion tool, twice. **Source:** spec 167's plotly numbers (a plain start +14.7%, a snapshot start +7.0%), then `research/2026-10-31-the-start-cost-of-the-zips-directory.md`. Specification 175.
- **The owner's decision (plotly's start cost):** "lets research how to cut the cost first". plotly, the last part of 167, built on a local branch, waits on 175.
- **The owner's decision (the memo's recommendation):** "Packages and stdlib". Every folder of the stdlib zip, the stdlib's own included, reads its members on first use on a plain start, from a folder table step 70 writes into the zip's comment (the memo's options (c) and (e)). With it, the memo's option (a): the reactor keeps the stdlib zip's dict alive past teardown. The snapshot keeps today's full read.
- **Researched apart:** a lighter exit. Teardown is 57.5 M of a snapshot start's 58.5 M (the memo, §1, EXECUTED): ending the call by `os._exit` in place of finalizing saves that much. Finalizing is spec 073's choice; whether a call may end without it is a separate memo, not 175.

## The end of a call frees nothing

- **Asked:** 2026-10-31, by the orchestrating session, with the AskUserQuestion tool. **Source:** `research/2026-10-31-a-lighter-exit.md`. Specification 176.
- **The owner's answer on "teardown frees nothing" (the memo's E):** "I'd say build it, but just making sure that this 'memory frees do nothing' is ready for production use cases".
- **The owner's answer on an opt-in ending that skips teardown:** "I think offer as opt-in, why is teardown needed?"
- **Why teardown is needed, as the session answered:** teardown is Python finishing the program's business. Buffered file bytes reach the host, `atexit` runs, finalizers and weakref callbacks run, temporary files are removed, an uncommitted sqlite transaction rolls back, and warnings appear. Freeing memory is the only part with no effect, since the instance is discarded. A program that closes everything itself does not need the rest.
- **The owner's final instruction:** "do what is best for the project and what makes this production ready".
- **The decision (E):** build it, gated on production readiness. Four proofs are hard criteria, each measured before the build lands: no instance runs after its teardown; teardown's memory with frees off is bounded in the worst cases: every allocation is counted through a wrap of the C library's allocators, and before teardown's allocations pass a 1 MiB budget, or on any failed allocation, every skipped block is freed and freeing resumes, so teardown never holds more than the budget above today's, for any allocator, and never traps (amended after the pre-build review and its re-review, which found the first design's probe and reserve unsound and the second's count blind to allocators outside Python's); the hook stops frees only after the program's last line and `atexit` have run; threads are moot. Specification 176, reviewed before it is built (§5.6).
- **The decision (an opt-in ending): dropped.** The project runs code agents write, and agents forget `close()`, so a fast ending turns that into silent data loss. One ending that matches native is the safer production promise. The memo's measurements keep it a quick specification to revisit if an embedder asks for speed on code they control. The owner left this to the project, and the orchestrating session dropped the opt-in.

## A class for tests the collector moves

- **Asked:** 2026-10-31, by the orchestrating session, with the AskUserQuestion tool, after tqdm-smoke's class checks went red on #67, #71 and #81 as two tests swapped causes with the set's allocations. Specification 172.
- **The owner's decision:** "For just those tests, one expected-failure class whose pattern matches any of the known teardown causes (no threads, no event-loop socket, unraisable-warning at teardown). They must still fail, and only for those reasons; they just stop being pinned to which one. Every other test keeps exact class membership. A judge change, recorded with your approval." Built as a node-limited class, `collector-timing`; jinja2-r's flips, which include passes, are not covered.

## The wheel's check allows 256 MiB

- **Asked:** 2026-11-01, by the orchestrating session, with the AskUserQuestion tool, after #88 (174) measured the wheel at 104,677,500 bytes, 180,100 under PyPI's default limit, with #80 (170) and #81 (169) still to merge. **Source:** the 2026-10-31 morning's "The wheel's size", above.
- **The owner's decision:** "Please keep working and assume pypi granted it so increase the test, we'll wait to publish to pypi until I have the approval". The wheel's check (`tests/harness/artifacts.py`'s `PYPI_FILE_LIMIT`) moves from 104,857,600 bytes (100 MiB, PyPI's default) to 268,435,456 (256 MiB, the limit asked of PyPI). It replaces the 2026-10-31 rule that a merge keeps the wheel under PyPI's present limit, and plotly (167) no longer waits on PyPI to merge.
- **What still waits:** the upload to PyPI. No release is tagged for PyPI with a wheel past 104,857,600 bytes until PyPI's answer is recorded here; the owner tags. If PyPI grants less than 256 MiB, the constant moves to what it grants.
- **The specifications that state the old line:** 169's and 170's criterion 9 ("the wheel under 104,857,600 bytes") and 167's plotly gate are read against `PYPI_FILE_LIMIT` in force at their merge, 268,435,456 from this decision. 167's text is amended here; 169's and 170's are left to their own pull requests' landing notes, so as not to edit files those open branches change.

## plotly's licence sweep

- **Asked:** 2026-11-01, by the orchestrating session, with the AskUserQuestion tool, after #92's review (Low 1) found that specification 167's own rule ("the owner is asked with the swept list") had not been met. **Source:** `reviews/167-pdfplumber-plotly-xarray-and-zstd-pr-2026-11-01.md`.
- **The swept additions:** plotly.min.js bundles native-promise-only, buffer, safe-buffer, the assert module's comparisons, object-assign (MIT) and ieee754 (BSD-3-Clause), none named by the pre-build list or §4.12's line of 2026-10-31; and seven of plotly's bundled datasets state no source. Every notice ships in `LICENSES/plotly.txt`.
- **The owner's decision:** "Approve all": the six libraries, and the seven datasets under plotly's MIT licence. Constitution §4.12 is amended with them.

## 0.1.3 goes to GitHub first, and cairo's source offer

- **Asked:** 2026-11-01, by the orchestrating session, with the AskUserQuestion tool, from the 0.1.3 security review's R6 and L5 (`reviews/0.1.3-security-review-2026-11-01.md`). The wheel is 112,145,034 bytes, past PyPI's default 104,857,600, and no grant from PyPI is recorded.
- **The owner's decision (where 0.1.3 goes):** "GitHub now, PyPI later". The owner tags 0.1.3 with `PYPI_PUBLISH` off, so the release is GitHub's: the wheel, the set and their attestation. The notes' summary says so. When PyPI raises the project's limit, the owner sets `PYPI_FILE_LIMIT_GRANTED` and uploads (`docs/contributing/release-process.md`).
- **The owner's decision (cairo's MPL-1.1 source offer):** "Upstream address suffices". The pinned upstream tarball, `cairo-1.18.6.tar.xz` by its URL and SHA-256 in `downloads/SHA256SUMS`, is the source offer; the release attaches no copy.

## The 0.1.3 release pull request's three flips

- **Asked:** 2026-11-01, by the orchestrating session, with the AskUserQuestion tool, after the 0.1.3 release pull request's run 41346031022 (#96, on `84c39c62`) was red on three checks that moved with no change to the code or the set. Specification 181.
- **The plain reactor's fuel** (`test_v1_4_results.py::test_both_binaries_return_the_same_records[False]`, macOS fuel 266,861,498 to 267,018,014): "Record it as a fact". Its fuel is reported, not ratcheted, as the numpy rows' already is, because the plain reactor's hash seed is random. Its records assertion stays, and the snapshot row `[True]` keeps its exact fuel metric.
- **jinja2-r's two asyncio classes** (back in the state 0.1.0 to 0.1.2 held): "Restore + follow-up spec". The two lists and their gaps return to their content before 166's second pull request; passes stay 552. 182 is reserved for a stable class for jinja2-r's collector flip, like 172's but allowing a test to move between passing and failing, which 172's Decision 5 left uncovered.
- **fonttools-r-rest's `counted-clock`** (`TimerTest::test_split` now passes): "Take the new pass". The test leaves the class and the gap is re-pinned, because a GC pass reads the counted clock during its second timed interval; passes go from 2,634 to 2,635.

## A pass count that rises is listed, not red

- **Asked:** 2026-11-01, by the orchestrating session, with the AskUserQuestion tool, after the 0.1.3 release pull request's run 41359482215 (#96, on `50d2b5cb`) had every shard green and a red gather on four upstream pass counts that rose (cpython-release-archives 4 to 6, fonttools-r-rest 2,634 to 2,635, pypdf-r 1,474 to 1,703, soupsieve-r 322 to 400). Each was claimed under `passes` with its reason in `growth` or a judge reason, but the gather read a `passes` claim's `fewer` alone. Specification 183.
- **The owner's decision:** "Fix the gather". A judge change, its own specification and reviewed pull request: a rise is listed under `GROWTH` with its claim's reason when one exists, never red; a fall still needs its `fewer` or is red; a lost accepted pass stays red. The workaround, a ledger file copying each rise's reason into `fewer`, was not chosen.

## 0.1.3 goes to PyPI

- **Asked:** 2026-11-02, by the session preparing the 0.1.3 tag, with the AskUserQuestion tool, after the owner said PyPI had given the project more room and asked for 0.1.3 on PyPI. The release pull request's run 41372782687 (#96, on `0b6ce99c`) was green but for its acceptance, which refused fifteen retirements its merges had already made. Specification 184.
- **The owner's decision (the release):** "Fix it, then prepare the tag". The acceptance's fix is specification 184, built and reviewed into `dev`; the same pull request rewrites the 0.1.3 summary's last sentence to say the release is on GitHub and on PyPI. The owner then moves `main` and tags.
- **The owner's decision (PyPI's grant):** PyPI has raised the project's file limit to 268,435,456 bytes (256 MiB), the judge's `PYPI_FILE_LIMIT`. The wheel measured 112,145,034 bytes at the security review. Before tagging, the owner sets `PYPI_FILE_LIMIT_GRANTED` to 268435456 and `PYPI_PUBLISH` to `true` (`docs/contributing/release-process.md`). This replaces "GitHub now, PyPI later" in "0.1.3 goes to GitHub first, and cairo's source offer".

## PyPI provenance comes back

- **Asked:** 2026-11-05, by the session of https://claude.ai/code/session_01BD1pVKGvFZGibxo2UPYXaD, with the AskUserQuestion tool, after the owner reported PyPI's warning that provenance was lost from 0.1.1 to 0.1.3: "This is a very bad look, and must be resolved and ensured that we do not do this again." PyPI's Integrity API holds provenance for 0.1.0 and 0.1.1 and none for 0.1.2 and 0.1.3. Specification 148's swap from `pypa/gh-action-pypi-publish` to `uv publish` dropped it: uv uploads attestations but makes none. Specification 185.
- **What the decision of 2026-10-28 did not show.** "PyPI provenance (specification 148): accepted" was put to the owner as a loss no reader would see. PyPI's page shows it. That decision is reversed.
- **The owner's decision (the signer):** first "what you recommend, but verify that this is the industry best practice approach with uv. Have the sub agent research"; from that research (Astral's own `astral-sh/attest-action`, pinned by commit, is uv's documented way), "Astral action, own job"; then, asking "have a sub agent research how others do this with UV", from a survey of ten real release workflows that all sign in the upload job and none of which reads PyPI back, "Common pattern". The action, pinned by commit, signs as a step of `pypi` just before `uv publish`, which uploads the wheel with its attestation; uv in that job is 0.13.5 by checksum, since the workflow's 0.9.22 refuses the action's lock. `pypi-verify` reads PyPI's digest and provenance back, and the tag's run is red without them. `pypi-rehearsal` runs the path, short of signing and uploading, on every release-shaped run.
- **The owner's decision (0.1.2 and 0.1.3):** "Leave them". Files on PyPI cannot change. 0.1.4 carries the provenance; the notes say why 0.1.2 and 0.1.3 lack it and that their GitHub attestations still verify.
- **The owner's decision (the tag):** "Delegate 0.1.4 tag". A one-time delegation of constitution §5.5's owner-only push of `main` and the tag, for 0.1.4, to the orchestrating agent of this session, once the release pull request is green; later releases ask again.
- **The owner's answer (PyPI's publishers, 185's Decision 9; the 0.1.4 security review's M1):** asked 2026-11-05 before the tag, "Only the one, pruned": PyPI's Publishing page for wasi-python lists one trusted publisher, ClayGendron/wasi-python, workflow `release.yml`, environment `pypi`. The owner also confirmed `PYPI_PUBLISH=true` and `PYPI_FILE_LIMIT_GRANTED=268435456` are set.
- **The owner's decision (0.1.4's red read-back):** asked 2026-11-05 after the tag's run 42110186903, whose `pypi` job uploaded the wheel with its attestation and whose `pypi-verify` passed its digest and provenance check but failed its signature check on a Simple API page that still lagged ("Could not find the artifact"). PyPI listed the file and held its provenance minutes later. The agent's token cannot re-run a job; the owner chose "Leave it red": 0.1.4 stands as published, PyPI's provenance read by hand goes in 185's landing notes, and the signature check's wait is fixed for 0.1.5.
- **The rule that follows:** a release keeps every proof of origin the last one carried (`../AGENTS.md`, "Rules that bind all work"). A change that would drop or weaken one is asked with what the reader will see, read from the page itself.

## 0.1.5's scope

- **Asked:** 2026-11-14, by the session of https://claude.ai/code/session_01BD1pVHiZoxnwRv6JCqJKeC, in the project chat (the owner's other device; no AskUserQuestion there), from a scope proposal and the two spikes of that day: pydantic-core built for wasm32-wasip1 and its suite run, and Rust panics unwound inside a C++-exceptions `python.wasm`.
- **The owner's words:** "I want to be a bit more ambitious. I want to land pydantic-core so we start developing a rust pipeline, and more packages so it becomes even more helpful"; on pydantic's size, "Add it to every python wasm"; on the nine defaults put to the owner, "Agree with all"; on the panic strategy, after the spike, "Yes, mark it decided"; then "Start building".
- **The decisions:** orjson first, then pydantic-core; Rust's entropy calls are carried by a shim at link time, so pydantic-core stays as upstream ships it; MIT for pydantic, pydantic-core, annotated-types and typing-inspection, and MPL-2.0 for orjson's compiled code, approved, with the crates' licence sweep still to be brought for a yes; a panic that ends the run is acceptable for 0.1.5 as the fallback; Rust's dist server and crates.io are added as download hosts, every file pinned by SHA-256; pydantic-core goes into every `python.wasm`; all eight ranked packages, cut from the bottom if the release slips; wasmtime 51 moves to 0.1.6; the owner moves `main` and tags `v0.1.5`; the stale branches stay for now.
- **The panic strategy:** Rust modules unwind on the pinned stable compiler (its standard library rebuilt for unwinding), so a panic raises `PanicException`. Before it ships, a CI run links it into `python.wasm`, runs both pydantic suites in the sandbox and tests a deliberate panic. If that fails, 0.1.5 ships with `panic=abort`.
- **The work's limits:** feature branches off `dev` and draft pull requests that the owner merges; no push to `dev` or `main`, no tag, no release and no change to the repository's settings by the agent.

## Failure mail is for mistakes

- **Raised:** 2026-11-15, by the owner in the project chat, after six failure mails on 2026-11-14.
- **The owner's words:** "stop triggering so many failed jobs. I get an email every time and it's a huge pain. Can you have some sort of pre PR, push or commit check that helps with this? At least for the vast majority of cases? … Understand the problem and resolve it."
- **What was found:** all six runs failed only on `review` and `ci-status`, waiting for the review file that the process writes after the reviewer reads the run; 11 of the 13 failed pull-request runs of 2026-11-01 to 11-05 were the same.
- **What follows:** specification 195, as a draft pull request the owner merges or not. A review that only waits leaves both checks red, so nothing merges unreviewed, and the run green, so no mail; a mistake still fails the run. `release/precheck.py` runs `quick`'s steps and the plan's refusals locally, and agents run it before every push (`../AGENTS.md`).


## pytz, rich, Faker and folium: their licences and three choices

- **Asked:** 2026-11-15, by the orchestrating session of https://claude.ai/code/session_01BD1pVHiZoxnwRv6JCqJKeC, in the project chat (the owner's other device; no AskUserQuestion there), as a list with the session's pick in brackets. **Source:** specification 191 and its pre-build review, `reviews/191-pytz-rich-faker-and-folium-spec-2026-11-15.md`, which lands it at round 1.
- **The questions, as asked:** "pytz, rich, folium and their deps: approve their MIT and BSD licences with notices? [yes]"; "Faker: approve with notices for its Artistic-licence table and map data, patch the table out, or drop Faker? [approve]"; "folium's `requests` import: patch it out, or ship requests and three deps? [patch]"; "pytz: cut it if it breaks the spec's size limits? [yes]".
- **The owner's words:** "Go with your picks" (2026-11-15, 12:10 UTC).
- **The owner's decision (the licences, 191's choice 1):** approved, each shipped with its notices as 191's Decision 6 lists them: pytz (MIT); rich (MIT, with cli-spinners', wcwidth's and pyfilesystem2's MIT, and tqdm's notice for the code it bases on); markdown-it-py (MIT, with markdown-it's and punycode.js's MIT); mdurl (MIT, with Node.js's MIT); Pygments (BSD-2-Clause with its AUTHORS, its Robot Framework lexer under Apache-2.0, its Solarized style MIT); folium (MIT); branca (MIT, with ColorBrewer's Apache-2.0 and viridis's CC0); xyzservices (BSD-3-Clause, with leaflet-providers' BSD-2-Clause). Pygments and xyzservices are dependencies outside the eight ranked packages. Constitution §4.12 is amended with them.
- **The owner's decision (Faker's data, 191's choice 2):** option A, approved. Faker (MIT) ships whole with its notices: text-unidecode's table under Artistic-1.0-Perl, of its "Artistic, or GPL-2.0-or-later" offer, its text pinned as a file; GeoNames (CC BY 3.0, attributed); the OpenStreetMap extract (ODbL, attributed); randomcolor-py (MIT). A dataset the builder's sweep finds with stated terms beyond these is asked again (§4.12). No patch to Faker.
- **The owner's decision (folium's `requests`, 191's choice 3):** the carried patch. folium's module-level `import requests` moves into the one function that fetches a URL; requests and its dependencies are not shipped.
- **The owner's decision (pytz's line, 191's choice 4):** the four bounds of 191's Decision 2. pytz is cut, and decision 47 stands, if its first `timezone()` costs more than 1 G over `import pytz` on either binary, `import pandas` on the plain binary grows by more than 2%, a snapshot start grows by more than 1%, or the zip grows by more than 0.6 MB.
- **Not asked (191's choice 5, a release-tier dispatch per pull request):** not answered. The session's GitHub integration cannot dispatch workflows (it answers 403), so the gap of 191's Decision 8 holds: the nine release groups are first judged at 0.1.5's release pull request, or by the weekly run on `dev` after the merge, where a red release group stops the tag before anything is signed.
- **Asked again (the sweep's three, 2026-11-15, 23:00 UTC):** by the coordinating session in the project chat, after the build's sweep found three items beyond 191's Decision 6, each with the pick "approve": Pygments' `formatters/terminal256.py`, adapted from xterm256-conv, which states no terms, under Pygments' own BSD-2 notice; Pygments' `lexers/configs.py`, adapted from CPython's tomllib, under the PSF licence; Faker's randomColor (CC0), `person/hu_HU` (public domain) and `date_time/th_TH` (public domain or CC0), each named in Faker's notice.
- **The owner's words:** "Approve all three" (2026-11-15, 23:00 UTC).
- **The owner's decision (the sweep's three):** approved. Pygments' notice carries the lines of `terminal256.py` and `configs.py` that name their sources, and says that tomllib's PSF licence text is `LICENSES/cpython.txt`; Faker's notice names its CC0 and public-domain data.

## The Rust crates' licences

- **Asked:** 2026-11-14, by the orchestrating session, in the project chat, before specification 187 is built (constitution §4.12). The post quoted the licence sweep: `cargo metadata` for `wasm32-wasip1`, normal dependencies, proc macros excluded, over orjson 3.13.0's crates, pydantic-core 2.50.4's 67 crates, and Rust's standard library with the crates it vendors. It asked: take MIT wherever a crate offers it, and approve Unicode-3.0 (pydantic-core's 15 ICU4X crates), Zlib (foldhash) and BSL-1.0 (xxhash-rust). Everything else in the sweep is MIT, or offers MIT. The same day the owner had approved MPL-2.0 for orjson's compiled code ("0.1.5's scope", recorded by pull request #105).
- **The owner's decision:** "Yes to both". MIT is the licence taken for every crate that offers it among others: PyO3 and `pyo3-ffi`, Rust's standard library (`std`, `core`, `alloc`, `panic_unwind`, `unwind`), addr2line, gimli, object, rustc-demangle, hashbrown, libc, cfg-if, adler2, miniz_oxide, wasip1, memchr, jiff-core, aho-corasick, zerocopy, associative-cache, bytecount, once_cell, simdutf8 and the rest of pydantic-core's dual-licensed crates. itoap, zmij and pydantic-core's eleven MIT-only crates are MIT. xxhash-rust is BSL-1.0, beside Boost.Math and ryu. pydantic-core's ICU4X crates (`icu_*`, litemap, tinystr, writeable, yoke, zerofrom, zerovec) are Unicode-3.0 and foldhash is Zlib; those are approved now and ship with pydantic-core's specification. orjson itself is MPL-2.0 AND MIT. Constitution §4.12 is amended with them. A crate a build's sweep finds beyond these is asked again.
- **The owner's decision (the probe, specification 187's Decision 9):** asked 2026-11-14 in the project chat whether every `python.wasm` should carry a tiny private Rust module that panics on purpose, for the panic tests, not part of the public API: "And yes, we can ship a private rust module that panics". `_rust_probe` ships in both binaries, its name private, and the packages page calls it the build's own check.

## orjson's carried patch stands

- **Asked:** 2026-11-14 in the project chat (specification 187's Decision 3; its pre-build review's finding 1), and again on 2026-11-15 in the morning's update, by the orchestrating session: "orjson patch: keep it as a standing patch?" orjson takes no pull requests and has no issue tracker, so its one carried patch (the library is also an rlib) cannot go upstream and be deleted as constitution §4.1 asks.
- **The owner's decision:** "Yes yes" (2026-11-15), the first yes answering this question and the second the update's other one. The patch stands as a carried patch until orjson declares an rlib itself. It is checked again at each orjson version, the maintainer's address in orjson's `Cargo.toml` is named in the facts sheet, and the crate type is not changed. Specification 187's two other questions, yyjson's notice with the Unicode tables in Rust's `core` (Decision 12) and the umbrella's allocator, are answered in the two entries below.

## yyjson and Rust's Unicode tables are covered

- **Asked:** 2026-11-14 in the project chat (specification 187's Decision 12; its pre-build review's finding 7), and again on 2026-11-15, by the orchestrating session, in a list of questions each with its pick: "yyjson and Rust's Unicode tables: covered by the licences you approved? [yes]". yyjson is MIT, vendored C in orjson's sdist that a `cargo metadata` sweep cannot see. The Unicode tables in Rust's `core` (`library/core/src/unicode/unicode_data.rs`) are listed under Unicode-3.0 in `COPYRIGHT-library.html`, while the recorded approval names Unicode-3.0 for pydantic-core's ICU4X crates.
- **The owner's decision:** "Go with your picks" (2026-11-15, 12:10 UTC). The MIT and Unicode-3.0 approvals of "The Rust crates' licences" cover both: yyjson's notice and `core`'s Unicode tables ship under them, as constitution §4.12's amendment of 2026-11-14 reads.

## orjson's allocator goes before pydantic-core

- **Asked:** 2026-11-15, by the orchestrating session, in the same list: "orjson's allocator: patch it out so Rust's own serves every crate, since pydantic-core needs 64-byte alignment? [yes]". orjson 3.13.0 declares a `#[global_allocator]` that calls `PyMem_Malloc(layout.size())` and never reads `layout.align()`. In the umbrella library it serves every crate, and the guest's `malloc` gives 16-aligned blocks. Specification 187's crates put no type above 16 on the heap (its pull request review, finding 10), while pydantic-core's crates ask for more (regex-automata asks for 64).
- **The owner's decision:** "Go with your picks" (2026-11-15, 12:10 UTC). A carried patch, 0003, drops orjson's `#[global_allocator]` before pydantic-core is built, so Rust's own allocator, which honours alignment, serves every crate in the umbrella. It is a decision for pydantic-core's specification, which writes the patch and its facts sheet; specification 187 changes nothing.

## pydantic's suites first

- **Asked:** 2026-11-16, by the orchestrating session, in the project chat, once specification 194 was built and before 0.1.5's cut: run pydantic's four suites in the guest first, keeping Rust panics unwinding, or throw Decision 8's switch to `panic=abort` ("pydantic-core's four questions", below).
- **The owner's decision:** "Add Pydantic suite first" (2026-11-16). Panics stay catchable (`panic=unwind`, `RUST_PANIC=unwind` in `scripts/line.conf`) and the abort switch is never thrown. 194 landed green on 2026-11-16 (#118), which meets Decision 8's gate, so 0.1.5 ships unwinding.

## pydantic-core's four questions

- **Asked:** 2026-11-15, by the orchestrating session, in the project chat, as a list of specification 190's open decisions, each with its recommended pick: how orjson reaches PyO3 0.30 (Decision 3), which allocator serves the umbrella (Decision 5), what a prepared image does with Rust's hash keys (Decision 7), and the panic strategy 0.1.5 ships with if the gate never runs (Decision 8). Each rested on the owner's yes to orjson's carried patch 0001 ("orjson's carried patch stands", above).
- **The owner's decision:** "Go with your picks" (2026-11-15). The four picks, each the specification's recommended default:
  - **PyO3 (Decision 3, A).** orjson moves to PyO3 0.30.1 through a second carried patch, `recipes/patches/orjson-3.13.0/0002-pyo3-0-30.patch`, which changes orjson's two requirements (`pyo3-ffi` and `pyo3-build-config`) from `"0.29"` to `"0.30"`, so the umbrella holds one `pyo3-ffi` and one package links `python`, as cargo requires. It rides on the terms of 0001, is checked again at each orjson version, and is deleted once orjson itself requires PyO3 0.30.
  - **The allocator (Decision 5, A).** A third carried patch, `recipes/patches/orjson-3.13.0/0003-no-global-allocator.patch`, removes orjson's `#[global_allocator]` before pydantic-core joins the umbrella, as "orjson's allocator goes before pydantic-core" (above) decided. orjson's allocator passes `PyMem_Malloc` only the size, and the guest's `malloc` (wasi-libc's dlmalloc) gives 16-byte alignment, while regex-automata asks pydantic-core's heap for 64. Rust's own `System` allocator, which honours alignment, serves every crate. The patch has no natural end, since orjson takes no pull requests: it is checked again at each orjson version.
  - **The hash keys (Decision 7, A).** Nothing reseeds Rust's hash keys; the documentation says it. ahash keeps its keys in a static drawn once, so in a prepared image whose prelude defines a pydantic model or builds a schema they are the keys of zero entropy, the same in every such image and computable by anyone with the set; in a checkpoint they are the session's own. The limitations page says so beside the snapshot's fixed string hash, which is the same class. No patch to ahash.
  - **The panic fallback (Decision 8, A).** If the gate (both pydantic suites in the sandbox on `panic=unwind`, with a deliberate panic) has not run before 0.1.5 is cut, 0.1.5 ships with `panic=abort` (`RUST_PANIC=abort` in `scripts/line.conf`), the fallback the owner accepted in "0.1.5's scope". Under abort a panic in a Rust module ends the run, and the limitations page says so.

## 0.1.6 is a security release

- **Asked:** 2026-11-22, by the orchestrating session (https://claude.ai/code/session_01ThzDEVEoH7V2U4kpFD24Yy), after the owner asked to upgrade to wasmtime 51 and release, and what the release's goals should be. The facts behind it are in `research/2026-11-22-moving-to-wasmtime-51.md`. wasmtime-py 51.0.0 is the only wasmtime-py that carries the fix for GHSA-f2pq-268w-886c (High), a Windows sandbox escape through a drive-prefixed name, which 0.1.5's runner very likely forwards to, since no wasmtime-py 50.0.2 or 50.0.3 exists. The session asked three questions: how wide 0.1.6 should be, whether to turn off the GC proposal, and whether to warn Windows users of 0.1.5.
- **The owner's decisions:**
  - **Scope:** "Security release first". 0.1.6 is specification 202 (the wasmtime 51 pin, the build's command line at 51.0.0, fuel recorded fresh, the documents), then its reviews and release, soon. 115's second half, which the roadmap wanted before 0.1.6, and the roadmap's other 0.1.6 items move to 0.1.7.
  - **The GC proposal:** first "need to understand this better". After the explanation (the proposal adds structs, arrays and casts the artifacts never use; it is wasmtime's default; both 0.1.5 binaries validate with it off and exceptions still work; it is hardening, not the fix for an open advisory), the answer was: "Yes, please just have a sub agent probe that there are no impacts to wasi-python and performance doesn't change". GC goes off in 0.1.6 if the probe (`research/2026-11-22-the-gc-proposal-off-under-wasmtime-51.md`) shows no impact. If it shows one, the question goes back to the owner, and 202 moves the pin without the switch.
  - **The advisory:** "Draft one for you". The session drafts a repository advisory for wasi-python 0.1.5 and earlier on Windows (`research/2026-11-22-moving-to-wasmtime-51/advisory-draft.md`). Publishing it is the owner's, when 0.1.6 is out or earlier.
  - **The red Windows leg:** asked by AskUserQuestion after the pre-build review's finding 8. Specification 202's escape check can be seen failing only on Windows, the building session has no Windows machine, and no in-rules way shows the leg failing without a red run. The plan put to the owner was to push the check alone under wasmtime 50, so the Windows leg goes red and mails the owner once, then move the pin. The answer: "Yes, one red push".
  - **The drive check's fourth attempt:** asked by AskUserQuestion on 2026-11-22, after specification 202's Windows check failed three times on its table of expected errnos. The escape was closed in each run, and the safety assertions passed each time. The answer was "Exact table + twin": each colon name on Windows answers wasmtime's colon refusal for its spelling, or its colon-free twin's refusal where the folder refuses first.

## 0.1.7: the url fix, the runtime's carried items and office packages

- **Asked:** 2026-12-04, by the session https://claude.ai/code/session_01ThzDESWo7u8nC7qrVzAFZb, after the owner wrote: "rust crate URL 2.5.8 has a GHSA advisory, can we fix this in a new release of wasi-python?" The advisory is GHSA-hrj5-67jp-wqp9 (Moderate, no CVE, published 2026-11-20): `Url::origin()` of a `blob:` URL parses its path and calls itself, once per nested `blob:` prefix, so a URL of about 10,000 prefixes overflows a 2 MiB stack. Affected `<= 2.5.8`, fixed in 2.5.9 (READ, the advisory on servo/rust-url's GitHub). The session read pydantic-core 2.50.4's source, the one crate here that uses `url`: it never calls `origin()` or `url::quirks` (EXECUTED, a grep of the pinned sdist), so the flaw does not reach wasi-python; and a stack overflow in the guest is a wasm trap that ends one run, not the host (INFERRED). Three questions followed, by AskUserQuestion.
- **The owner's decisions:**
  - **How to fix it:** "Patch release", with "let's find 3-5 features to ship with this release as well". 0.1.7 moves `url` to 2.5.9 and `form_urlencoded` to 1.2.3, which 2.5.9 requires (specification 203).
  - **The runtime's features:** all four offered from the roadmap's "Moved to 0.1.7": the runner names the trap an uncaught wasm exception ends a run with; the runner refuses a wasmtime-py outside its pin when it runs (the 0.1.6 security review's L1); the module cache's file name carries the engine's features; and the output feed is claimed after the checks, with a non-string `output_keep` raising `TypeError`. 115's second half (the typed argument record for `_checked`) stays in 0.1.7, as "0.1.6 is a security release" placed it, and comes before the runtime's items.
  - **The packages:** the owner asked for "the packages that will make wasi-python most useful to a web-based general AI assistant working in a cloud file system. This include create documents, images, visualizations, and interactive artifacts", and chose: jsonschema (with referencing and rpds-py, Rust) and python-calamine (Rust), from 0.1.5's cut list; altair (interactive Vega-Lite charts as HTML); fpdf2 (PDFs from text, images and simple HTML); segno with its plugin qrcode-artistic (QR codes: "This is a simple task that office people need to get done regularly"); python-barcode; icalendar; and holidays. Each licence is approved by the choice: MIT or BSD for all but fpdf2, which is **LGPL-3.0-only**, chosen with that named in the option. wordcloud and mammoth were offered and not chosen.
  - **QR codes:** "segno + qrcode-artistic". segno has no logo option; a logo is a Pillow paste over a code made with error correction H, which the documentation shows. The rival `qrcode` was offered for its built-in logo and not chosen.
- **Open, for holidays' specification:** holidays 0.110 needs `python-dateutil>=4,<5`, and the set pins 2.9.0.post0, which pandas reads. Its specification asks the owner, with the facts: an older holidays that takes dateutil 2, or a dateutil move with its effect on pandas measured.
- **Asked later the same day, by AskUserQuestion, as the specifications were drafted:**
  - **holidays** (212): "holidays 0.109". holidays 0.110 (2026-12-01) needs python-dateutil 4, and the set pins 2.9.0.post0; 0.109 (2026-11-17) needs `python-dateutil>=2.9.0.post0,<3`, so nothing else moves. dateutil 4 is for a later release, with pandas and the other readers checked on it.
  - **115's roadmap line after 204:** "Keep 115, narrowed". 115 stays reserved as the closer of spec 108's two allowances (the 18 seam names and the six long functions), with no release named; 204 closes the structural reviews' M2.
  - **An engine outside the pin** (206): first "I think we should always run with warning, if the version is absent or not there. If a dev wants to run this in their own runtime choice, we should warn them, but not stop them"; asked again to be sure it covers a known version outside the pin too: "Warn on both". So 206 warns, with a `RuntimeWarning` naming what is installed and the pin, for a wasmtime-py outside the pin and for one whose version cannot be read; it refuses nothing. A version whose private names the seam cannot find still fails, as today. The 0.1.6 security review's L1 asked for a refusal; this is the owner's answer to it.
  - **A non-string `output_keep`** (208): "Both types". The error is a private exception that is both a `TypeError` and a `ValueError`, as `io.UnsupportedOperation` is, so code that caught `ValueError` keeps working; its changelog line goes under Fixed.
  - **The packages' licences** (209 to 212; constitution §4.12): all four groups approved: altair's bundled notices (Vega-Lite's JSON schema, BSD-3-Clause; mpld3's server code; IPython's `_pngxy`); fpdf2's `sRGB2014.icc` under the ICC's terms and its RC4 code's MIT note; icalendar's CLDR Windows-to-IANA table (Unicode-3.0) and holidays' Thai calendar code under holidays' MIT notice; the JSON Schema metaschemas (BSD-3-Clause), rpds-py's crates (MIT) and calamine's three licences new to the set, encoding_rs (WHATWG BSD-3-Clause), zlib-rs (Zlib) and zopfli (Apache-2.0).
  - **Three carried patches:** "Approve all three": rpds-py's and python-calamine's `rlib` crate type, as orjson's 0001, and holidays reading its `.mo` files through `importlib.resources` inside the zip. Each is recorded under `recipes/patches/`, hashed, named in the changelog, with its upstream pull request drafted under `upstream/patches/` for the owner to send.
  - **rpds-py's PyO3** (209): "Newer if out, else patch": at build time an rpds-py on PyO3 0.30 if PyPI has one; otherwise 2026.9.1 with a second carried patch moving its PyO3 requirement to 0.30, as orjson's 0002 did, deleted once upstream releases.
  - **`run_async`'s docstring** (204, after its pre-build review's finding 1): "Keep full docstrings". Spec 049's line stands: `run_async` keeps every argument's full text for `help()` and an editor's hover, and the judge keeps holding the two texts equal. 204 ships the typed argument record alone.
- **Asked once the package specifications were reviewed, by AskUserQuestion:**
  - **The new packages' release groups** (209 to 212): "Dispatch per package PR". A pull request's run never judges the release tier; so once each package pull request that keeps a release group is green, the owner is asked to start one release-shape run on its head, and its landing notes carry the measured figures, with the claim blocks in its file under `release-claims/`.
  - **icalendar's lines from python-dateutil** (212; constitution §4.12): `icalendar/timezone/zoneinfo.py:131-135` says it is "mainly copied from rrule.replace". "Name it under dateutil": icalendar's licence entry names those lines and points to python-dateutil's notice, which the release already carries; nothing new ships.
  - **The test suites in GitHub's tag archives** (211, 212): altair's, fpdf2's and holidays' suites exist only in their tags' archives. First "Allow the archive host": the environment of this session added `codeload.github.com`, and the host still answered 403, a GitHub policy on the session that reaches only this repository. Asked again, with the owner running three commands or a release-asset mirror offered: "Later". altair, fpdf2 and holidays ship in 0.1.7 with their golden jobs and guest checks (holidays' guest check reads `LANGUAGE` through the environment, the evidence for its patch); their suites, holidays' localized tests among them, wait for 213, reserved in the roadmap. segno, qrcode-artistic, python-barcode and icalendar keep their suites, which their sdists carry.
  - **icalendar's links to Stack Overflow** (212; constitution §4.12): the builder's sweep found four links to Stack Overflow, whose posts are CC BY-SA: `timezone/zoneinfo.py:146` above a one-line `functools.partial` call, inside the lines python-dateutil's notice already quotes; a bare link at `parser_tools.py:55` above a six-line recursive encoder (a string is encoded; a dict, a list or a tuple is mapped over), a common pattern written for Python 3, not the post's text; and two "see also" links. (This description was corrected after 212's pull request review, round 1, L3: it first said three "see also" links. The answer stands.) "References only": the links cite sources and no post's code ships as written, so icalendar's notice is unchanged.
- **Asked overnight, by AskUserQuestion, 2026-12-04:**
  - **The 0.1.7 package pull requests' release groups** (209, 210, 212; asked at about 22:45 UTC, after 212's pull request review, round 1, M1): no release-shape run had been dispatched for any package pull request, they merge one at a time, and 0.1.7's deadline is 13:00 UTC on 2026-12-05, so "Dispatch per package PR" could not finish in time. "Merge; release PR measures (Recommended)": each package pull request merges on its green normal run; the release pull request's full workflow runs every release group (segno-r, icalendar-r, jsonschema-r, pydantic-r, pydantic-core-r) before the owner tags, and any growth or failure is fixed there. For 0.1.7 this replaces the per-pull-request release-shape run of "Dispatch per package PR" above.
- **Asked in 211's build, by AskUserQuestion, 2026-12-04:**
  - **fpdf2's carried patch** (211; constitution §4.1): `import fpdf` failed in the guest because `fpdf/image_parsing.py` imports `HTTPSHandler`, which `urllib.request` defines only where Python has `ssl`. "Approve patch": `recipes/patches/fpdf2-2.9.0/0001-import-the-https-handler-only-where-python-has-ssl.patch` is carried, hashed, named in the changelog, its upstream pull request drafted, and deleted once fpdf2 releases the fix.
  - **altair's lines from altair_saver** (211; constitution §4.12): `altair/utils/html.py:172-174` says it is "ported over from altair_saver", a BSD-3-Clause project of the same Vega/Altair team. "Approve notice": `LICENSES/altair.txt` names it beside the three sources approved earlier.
  - **The release-shape runs** (209, 210, 212): this session's token is refused `workflow_dispatch` (HTTP 403). "I'll run them": the owner dispatches one release-tier run on each green package pull request's head, as "Dispatch per package PR" asked.
- **Asked overnight, by AskUserQuestion, 2026-12-04, answered about 23:05 UTC:**
  - **calamine's advisory** (210): an OSV query of the Rust lock found RUSTSEC-2026-0628 against calamine 0.38.0, published 2026-11-24: crafted `.xls`, `.xlsb` or `.ods` files make its legacy readers panic or allocate without bound, a denial of service (CVSS 3.1 `AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:H`). calamine 0.39.0, released 2026-11-29 and needing Rust 1.89, fixes it; python-calamine 0.10.0, the newest on PyPI, requires `calamine = "0.38.0"`. "Patch to calamine 0.39 (Recommended)": a second carried patch moves python-calamine's calamine requirement, and its own lock, to 0.39.0, if 0.39's API fits with the version line alone; otherwise 210 waits for 0.1.8. It fits: `recipes/patches/python_calamine-0.10.0/0002-calamine-0-39-for-rustsec-2026-0628.patch` changes `Cargo.toml` and `Cargo.lock` and no code, and is deleted once a python-calamine release asks 0.39 (specification 210, Decision 3).
  - **cfb's licence** (210; constitution §4.12): calamine 0.39.0 links cfb 0.16.0, which reads compound files and is MIT alone (`LICENSE`, copyright Matthew D. Steele), beyond the four MIT-alone crates the packages' licence answer named; its two other new crates, fnv and web-time, offer MIT among others and were covered. Answered about 23:20 UTC: "Approve cfb (Recommended)". cfb ships under MIT with its `LICENSE` in `LICENSES/python-calamine.txt`, and §4.12 names it.
- **Asked overnight, by AskUserQuestion, at about 00:10 UTC on 2026-12-05:**
  - **Three lines naming borrowed code** (211; constitution §4.12; its pull request's review, round 1, M1): 191's sweep pattern has no `copied from`, `recipe from`, `pattern from` or `stackoverflow`, so the build's sweep missed three lines.
    - fpdf2's `fpdf/output.py:2463`, "Recipe from" a Stack Overflow answer (CC BY-SA) above `_sizeof_fmt`, six lines, and `fpdf/__init__.py:57`, "Pattern from sir Guido Von Rossum", a Stack Overflow link above a one-line idiom: "References only (Recommended)", as icalendar's links were. They are recorded as references to short idioms, and no separate notice ships.
    - altair's `altair/utils/_dfi_types.py`, 164 lines, "Copied from" the dataframe interchange protocol's API page at data-apis.org: "Name it, MIT text (Recommended)". `LICENSES/altair.txt` quotes the file's first lines and names the dataframe-api source and the Consortium for Python Data API Standards, with SPDX's pinned MIT text, its template copyright line naming "the Consortium for Python Data API Standards contributors", as the JSON Schema metaschemas' notice names its holder. The dataframe-api repository's own `LICENSE` was not read (INFERRED: MIT).
- **The advisory reads of 0.1.7's new packages and crates** (not a decision; recorded in the release's preparation so the 0.1.7 security review's M1 can cite them):
  - **PyPI.** The JSON API's `vulnerabilities` field was read at about 23:00 UTC on 2026-12-04 for rpds-py 2026.9.1, referencing 0.37.0, jsonschema-specifications 2025.9.1, jsonschema 4.26.0 and python-calamine 0.10.0: none listed (READ, the orchestrating session's report; no file of the read was kept). 211 and 212 recorded the same field for their packages in their own specifications.
  - **OSV.** A batch query of the combined Rust lock, all 159 registry crates, saved at 23:02 UTC on 2026-12-04 under `../wasi_python-wt/210-on-209/build/osv/` (`query.json`, `result.json`, the two advisory records, and `before/` for the 156-crate lock on calamine 0.38.0; a build folder, so not kept past that worktree). Before calamine's second patch it named RUSTSEC-2026-0628 (calamine 0.38.0) and RUSTSEC-2026-0543 (chrono 0.4.45). After it, only RUSTSEC-2026-0543, "chrono is unmaintained", an informational notice with no vulnerable code and no fix to take (EXECUTED, read from the saved results).
- **0.1.7 ships whole, late if it must** (the owner, 2026-12-05, about 01:20 UTC). If the release pull request cannot start by about 09:00 UTC, all five package groups (209 to 212, with 210's python-calamine last) still ship and the release is ready after 13:00 UTC, rather than moving 210 to 0.1.8: "Keep all, ship late (Recommended)". The four items the 0.1.7 reviews moved to 0.1.8 all stay planned there. The superseded scratch worktrees of 210 to 212, one of which holds the OSV reads cited above, are deleted once `v0.1.7` is tagged: "After the release (Recommended)".

## Remove orjson (2026-12-11)

- **orjson is removed from wasi-python** (the owner, 2026-12-11, by AskUserQuestion). On 2026-12-10, Trail of Bits and OpenAI jointly disclosed five unpatched vulnerabilities affecting orjson 3.13.0 with no upstream fix: `CVE-2026-111182` (weak-hash key-cache collision in `orjson.loads()`, allowing parsed JSON key substitution within a call or across calls in a session), `CVE-2026-111186` (heap buffer overflow in `orjson.dumps()` on mixed string/number lists), `CVE-2026-111189` (use-after-free read in `orjson.loads()` on a released `memoryview`), and `CVE-2026-120505` / `CVE-2026-120506` (CERT/CC VU#691395, heap buffer overflows in `orjson.dumps()` on deeply nested arrays and NumPy float64 arrays). No other guest package requires orjson, and wasi-python already carries Python's standard library `json` and Rust-compiled `pydantic-core 2.50.4`. Rather than ship Trail of Bits' temporary `meteorjson` fork (maintenance window ends 2027-05-31) or carry permanent security patches against an unresponsive upstream, the owner chose: **"Remove orjson from wasi-python (draft the spec to drop it from python.wasm, the stdlib zip, and the oracle; rely on stdlib json and pydantic-core)"**. Specification 215 removes orjson, its three carried patches, its eight exclusive crates, and its oracle pin, and retires reserved specification 192.
- **0.1.8 is a security release** (the owner, 2026-12-11, after merging PR #147). 0.1.8 ships immediately with 215 (removing `orjson 3.13.0`) alone—no `src/` change beyond `__version__`. The non-security items planned for 0.1.8 (`_call.py`'s split / M3, 0.1.5's entropy count and wrap check / L1, L15's harness engine config helper, 211's L8/L9, the gather news-file preference note, and the wasmtime 51 EINTR upstream issue draft) move to 0.1.9.


## The rulings on wasiverse (2026-12-13)

Asked by AskUserQuestion on 2026-12-13, after the owner's "Can you validate the design of wasiverse?" and "Ask me the questions that are open". The check is `research/2026-12-13-the-wasiverse-plan-checked.md`; the plan these rulings make is `research/2026-12-13-wasiverse-the-plan-after-the-owners-rulings.md`, which commits to nothing until the owner adopts it. The quoted words are the option chosen, or the owner's own.

- **The order**: "Build beside, rename at parity (Recommended)". The Rust core is built in this repository beside the Python runner; wasi-python keeps releasing; the rename and the freeze wait for parity.
- **The first release**: "The full catalog". Python, the JS guest, perl, jq, awk, the utilities, sqlite3, rg and sed are all in wasiverse 0.1.0.
- **Embedder-neutral**: "Keep the rule (Recommended)". Constitution §4.5 stands. A test that the core embeds in another Rust crate is generic and lives here; an embedder's own test lives in its repository.
- **Who compiles**: "Release compiles everything", after the owner asked for the question to be explained. Every program ships compiled for every platform. This replaces constitution §4.6's "nothing compiled per host is ever published", which is amended when the plan is adopted.
- **Where parity is measured**: "New API, judge ported". The core gets the new wasiverse API only, and the judge is ported to drive it.
- **The WASI layer**: "Own all 46 calls (Recommended)".
- **The JS guest**: "Node and Bun as planned".
- **Fuel**: "Always metered, one module (Recommended)". Every call counts fuel; the slowdown against today's unmetered default is measured and stated before the first module ships (`research/2026-12-13-what-counting-fuel-on-every-call-costs.md`).
- **Delivery**: "Fetched from the GitHub release (Recommended)", by pinned SHA-256.
- **Platforms**: "Everything wasmtime-py covers". Asked then about the two Android wheels wasmtime-py also ships: "Yes all ten if it can be done reliably and efficiently in CI/CD" (`research/2026-12-13-android-in-the-release.md`).
- **How much is parity**: "Everything today has (Recommended)". Sessions, images made by the user, the tool protocol and output while a call runs all work on the core before wasi-python is frozen.
- **The spike evidence**: "It's gone, re-run what gates decisions". The folders the 2026-12-11 validation report cites no longer exist. A specification that rests on one of its numbers re-runs it and commits the evidence; a number not re-run is a claim of that report.
- **Trust in a compiled module**: the owner first answered "I don't think we need to check? If a dev wants to bring their own program they should be able to. I need to understand the attack vector." After the explanation (a developer's own `.wasm` is always sandboxed and needs no check; a downloaded compiled module is native code wasmtime runs unchecked): "Check at download, guarded cache (Recommended)".
- **What the agent does next**: "Revise the plan and write the parity list (Recommended)", committed and pushed to the session's branch, with no pull request.

## Adoption of the wasiverse plan and W0 amendments (2026-12-13)

Asked by AskUserQuestion on 2026-12-13 when the owner instructed building the full implementation on `wasiverse-build`, kept separate from `dev` and `main`.

- **Plan adoption, constitution amendments and licences**: "Adopt the 2026-12-13 plan, apply the W0 constitution/AGENTS amendments, and approve the permissive guest and crate licences (MIT, Apache-2.0, BSD-2/3, ISC, Zlib, Unlicense, Public Domain, Unicode-3.0, CDLA-Permissive-2.0, Lucent/onetrueawk, Artistic-1.0-Perl)". `constitution.md` (§3, §4.3, §4.6, §4.12, §4.13) and `AGENTS.md` (Rust tooling and structural rules) are amended on `wasiverse-build`; §1, §2 and §4.5 remain unchanged until parity and rename (W6).
- **Default fuel limit**: "Keep `fuel_limit=None` (opt-in) by default while always reporting `fuel_used`, relying on the 60s deadline and 1 GiB memory defaults for safety (preserves wasi-python parity)". Every call runs on the metered module and reports `fuel_used`; an explicit fuel limit stays opt-in.
- **Branch workflow**: "Write focused specs, run fresh sub-agent reviews per milestone, commit milestone-by-milestone, and push incrementally to `origin/wasiverse-build`". Work stays off `dev` and `main`.
- **Python artifact and Android scope**: "Run the fuel benchmark and W2 Python parity against pinned v0.1.8 `python.wasm`, upgrade the 28-step Python build scripts, compile and test all other guests (`awk`, `sed`, `utils`, `sqlite3`, `rg`, `jq`, `perl`, `js`/`node`/`bun`) locally, write the multi-platform CI/precompile workflows, and test Android cross-compile if time permits".

## What a shell embedder needs in the code (2026-12-16)

Asked on 2026-12-16, in conversation and by AskUserQuestion, when the owner asked for a work record and specifications on `wasiverse-build` saying what the code must add before the first embedder builds its program host on it. The record is `research/2026-12-16-what-a-shell-embedder-needs-in-the-code.md`; specifications 222 to 226 follow from it.

- **What the work covers**: "I don't care about the release pipelines, news, guest liceneses, etc, I only care about the core items needed within the code itself." The record and the four specifications cover code only.
- **An async call for a stored module**: "Add the async twin (Recommended)". Specification 225.
- **Stored files import one another**: "can we also make sure that code modules are importable in wasiverse? Like for the files I store in vfs, I can write a python file that imports another python file, and wasiverse is designed to make that work". Specification 223 adds it as a switch that is off by default, so no default is loosened (constitution §4.15). With the switch on, a mount may serve the program's own folder, which specification 054 refused for an `import_path` entry; that rule stands for `import_path`.
- **Standard input handed over as a stream**: no ruling at first (ruled below). The owner answered "I need to understand this more and how I should make the decision. My main criteria is what is the best long term design." The record's section 6 sets out the choice. Specifications 222 to 226 leave `stdin=` as bytes; widening it later breaks no caller.
- **A review of each specification**: "Can you have 4 opus agents review these specs?" Four agents that did not write the specifications reviewed 222 to 225, one each; the reviews are `reviews/222-…` to `reviews/225-…-spec-2026-12-16.md`. Each found the specification not yet fit to build, and each specification was revised against its review.
- **Imports in every interpreter**: "imports should work for all code interprets like perk and js, not just python, does that make sense?" Specification 226. The record's section 8 found that JavaScript, Perl and jq each already reach the file beside a program by a rule of their own language, so 226 proves those rules on stored files and adds no switch for them; the choice not to add the program's folder to Perl's `@INC` or to jq's search folders was then put to the owner.
- **Perl and jq, by the language's own rules or by the switch**: asked by AskUserQuestion after the review of specification 226 found the choice unruled. The owner chose "Language's own rules (Recommended)" over "Switch covers Perl and jq too". A Perl or jq program writes the line its language asks for; `local_imports` stays the Python program's alone.
- **Standard input, asked again**: in the same dialog the owner answered "Sorry, can you state it again? Pause and I will answer". The question was stated again, with whole bytes recommended.
- **Standard input stays whole bytes**: "Keep whole bytes". `stdin=` stays bytes handed over before the program starts. Handing it over as a stream is not specified; if it is taken up later it is designed in one piece with streamed output and a rule for the deadline while a program waits.

## Linux host packages are built for glibc 2.28 (2026-12-16)

Said by the owner on 2026-12-16, in conversation, while specifications 222 to 226 were being built on `claude/gracious-thompson-oz1qg2`: "Also, out CICD needs to build for glib 2.28 not 2.38 to increase compatibility".

- **What it was taken to mean**: the Linux glibc files the wasiverse release builds (the Python wheel, the Node addon and the command line binary, on x86-64 and arm64) must run on glibc 2.28 and later, where today they take the floor of the runner that builds them. The wheel's tag becomes `manylinux_2_28`. The musl, macOS and Windows files are untouched.
- **What follows**: specification 227. The choice of how (a linker that targets an older glibc, on the runners as they are) and the check that reads the floor from the built file are the specification's, not the owner's words.

## Wasiverse's CI tests a Python set built from its own tree (2026-12-17)

Said by the owner on 2026-12-17, in conversation, after reading that the pull-request CI of `wasiverse-build` stages the published v0.1.8 Python set and that the Python-guest checks of specification 222 would skip on it: "Wasiverse shouldn't test against vfs at all". Asked which of three readings was meant, the owner chose: "Not the v0.1.8 set".

- **What it was taken to mean**: no job of `wasiverse-ci.yml` downloads a published Python set. A job that runs the Python guest runs a set built from the pull request's own tree (its `recipes/`, `scripts/` and pins).
- **What follows**: specification 228. How the set is built once and kept (the set's key and cache that the main release workflow already uses) is the specification's, not the owner's words.

## How wasiverse installs, and where (2026-12-17)

Said by the owner on 2026-12-17, in conversation: "I want to make sure that wasiverse is comparable with node bun npm crates rust and python and pip with a cli that downloads the binaries. The CICD won't run yet, but all the things to make the installation a good dev experience should be built and designed none. Additionally, we should have great cross platform support for Mac, windows, Linus, android, etc". Asked four things the draft of specification 229 left open, the owner answered each.

- **A first run of a program that is not downloaded.** Chosen: "Command downloads, then runs". The command-line tool fetches the missing program, checks it against its pin, says so and runs it. A library call from Python, Node or Rust never downloads by itself: it fails and names the download command.
- **Android.** Asked why the draft called Android experimental, and told that the arm64 build can be compiled on GitHub's runners and not run there, the owner said: "No language about not tested or experimental. I'll test it". Taken to mean: the Android command-line binaries are real builds, published as the other platforms' are, and no page, message or release note calls Android experimental or untested. The owner tests them on a device. What the project's own records say about which check ran where stays exact; that is not user-facing language.
- **More ways to install the command.** Chosen: "Scripts and package managers". An `install.sh` and an `install.ps1`, and Homebrew, winget and Scoop, are designed now, beside npm, pip, cargo and the release archives. A Homebrew tap is a repository, and making it is the owner's.
- **The names.** The owner allowed one read request to each registry. On 2026-12-17 npm, crates.io and PyPI each answered "not found" for `wasiverse`, and npm's search listed no package under the scope `@wasiverse`. That shows no package holds the name; it does not show that a registry will grant it, and claiming it is the owner's. The names of the other crates were not asked about.
- **What follows**: specifications 229 and 230, revised to these answers before they are built. The other choices the draft offered (the command carried in-process by the npm and pip packages, the `wasiverse-py` script removed, no guest inside any package, no sdist, macOS x86-64 tested) stand as the draft recommends unless the review before the build finds against one.
- **Signing (asked later the same day).** Asked whether the command-line binaries should be notarized for macOS and code-signed for Windows, with "not now" recommended, the owner chose: "Sign from the first release". The option read that signing and notarizing are required steps of the first release, and that the owner gets an Apple Developer account and a Windows code-signing certificate before the first tag and adds them as repository secrets. Taken to mean: a wasiverse release whose signing secrets are absent is red, never unsigned. Which Windows signing service holds the key is still the owner's to choose; specification 231 lays out the options.
- **The Windows signing service (asked the same day).** Offered Microsoft's cloud signing service (recommended), a certificate authority's cloud HSM, or Azure Key Vault, the owner chose: "Decide later". The signing step is built so the workflow does not change with the choice (specification 233), and the first tag waits until the owner chooses and adds that service's secrets.

## The README and the documentation are wasiverse's, and the repository's new name (2026-12-17)

Said by the owner on 2026-12-17, in conversation, while specifications 229 to 233 were being built: "Please also make sure you are updating the readme and documenation to be WASIVERSE not WASI-PYTHON. That can be its own spec". Three choices were then asked by AskUserQuestion, and a fourth after the second answer. The quoted words are the owner's.

- **wasi-python's pages.** Offered "Wasiverse leads" (recommended: wasi-python's 47 pages kept as one section), "Wasiverse only" and "README only for now", the owner answered: "WASIVERSE only. Before merging to main, I will break off wasi-python to maintain it seperatly". Taken to mean: on `wasiverse-build` the README and the documentation site present wasiverse alone; wasi-python's pages and README leave them; breaking wasi-python off into its own home is the owner's, before the merge to `main`. This replaces, for the README and the site, the order of 2026-12-13 ("rename at parity"): the pages change now, on this branch.
- **The addresses.** Offered "Keep them for now" (recommended) and "Rename before the first release", the owner answered: "I will rename the repo before publishing everything". The rename is the owner's to run.
- **The new name.** Asked what the name will be, the owner chose "ClayGendron/wasiverse (Recommended)": the repository `github.com/ClayGendron/wasiverse` and the documentation site `claygendron.github.io/wasiverse`. Every wasiverse file is written with these now. The links answer once the owner renames. wasi-python's own files keep today's address until the owner breaks it off.
- **The wordmark.** Chosen: "Same lettering, new word (Recommended)". A WASIVERSE wordmark is made to match today's three files (plain, light, dark). If the original typeface cannot be found, the nearest open-licensed one is used and named for the owner to judge.
- **What follows**: specification 234. It also moves every address that specifications 229 to 233 wrote into wasiverse's packages, scripts and workflows, and what wasi-python's own judge and package read (its README, its pages) keeps a place until the owner breaks it off.
- **How the new repository comes to be (asked later the same day, after the review of 234 before its build).** The question said what was read that day: PyPI's page for wasi-python 0.1.8 links "Repository" and, under Provenance, "Publishing repository" to `github.com/ClayGendron/wasi-python`, and its documentation link goes to `claygendron.github.io/wasi-python`; GitHub's page on renaming says everything but a project site's address redirects, and that a new repository given the old name ends those redirects. Offered a new repository for wasiverse (recommended: nothing of wasi-python's moves), a rename with a new wasi-python later, a rename with wasi-python broken off under another name, or deciding later, the owner answered: "we are renaming this repo to be wasiverse, we can figure out wasi-python later". Taken to mean: this repository is renamed to `ClayGendron/wasiverse`, by the owner; where wasi-python goes is open and the owner's. Kept for that day, from the same reading: wasi-python's documentation site stops at the rename; a new repository named `ClayGendron/wasi-python` would end the redirects that PyPI's links, the documented `gh attestation verify --repo ClayGendron/wasi-python` line and the two test sources' addresses in `scripts/00_download.sh` rest on (the last INFERRED from GitHub's page); wasi-python's PyPI trusted publisher names the repository and must match it before its next release; and no wasi-python `v*` tag is pushed from `main` between the rename and the merge of `wasiverse-build`, since `main`'s documentation workflow would publish wasi-python's site at the new address.

## The README's words, and wasiverse's Python call need not match wasi-python's (2026-12-17)

Said by the owner on 2026-12-17, in conversation, while the README for 0.1.0 was being rewritten. The quoted words are the owner's.

- **The opening.** Chosen from three two-sentence options: "wasiverse ships command-line programs such as Python, JavaScript, Perl, jq, and awk compiled to WebAssembly, and runs them in a sandbox for AI agents inside your application's process. A program has no network or file access beyond what you grant, and it stops at the memory, compute, and time limits you set." The five programs named are the owner's choice ("No SQLite"; ripgrep left out of the highlight). The names stay plain words, not code.
- **The writing.** "Plain language", "specific and precise", nothing that adds noise; the serial comma ("I like the extra comma"); "no colons or em dashes in prose. Only when each is specifically required". Recorded as a rule in `AGENTS.md`, "Explaining things".
- **The install section.** The three install commands, then the install script for Linux, macOS, and Android. The sentences on Node 22 and Rust 1.97 and the link to the install page leave the README; the install page keeps them.
- **The Python call's shape.** Asked whether `run` could take the program first, as Node, Rust and the command do, and told that it would end the same call shape as wasi-python's `run(argv)`, the owner answered: "we don't need to maintain capabability with wasi-python". Taken to mean: wasiverse's Python API may differ from wasi-python's where a difference serves wasiverse. This replaces, for the Python API's shape, the parity aim of specification 218. Putting the program first was asked for and built the same day (the next line).
- **Three more changes to the Python API, asked for the same day, built on the branch `run-program-first` with no specification.** The program comes first in `run` and `run_async` ("yes, and skip the spec, have an opus agent do it on its own work tree"). `packages` takes the program's name, in Python and on the command ("Shouldn't we be specific about packages?"). `set_defaults`, `defaults`, and `Defaults` leave the Python package, so every host passes limits on the call ("is this another area where we can align the Python API to be the same as the other ones? We do not need to be compatible with wasi python"). The option names stay different in each host, by the owner's reading that each is what that language's developers prefer.
- **Sessions for Python, JavaScript, and Perl, in 0.1.0.** Told that a session runs Python alone and that JavaScript and Perl each lack the `turn` function a session calls, the owner answered: "yes, we should support sessions for Python, JavaScript, and Perl". Asked when, the owner chose "In 0.1.0" over after it. Asked whether the work follows the rule that a change to a program's exports has a specification reviewed before it is built, the owner chose "Skip the spec": an agent builds it on a branch and a fresh agent reviews the finished diff. The other six programs get no sessions; the agent's advice was that they hold no state between calls, and that a database file in a granted folder already serves `sqlite3`. `Session` takes the program's name first, as `run` does; this is the agent's reading of the earlier rulings, said to the owner and not objected to.
- **The program builds work on macOS and Linux.** "In the future, I want to be able to develop wasiverse on both Mac and Linux." Asked when, the owner chose now, in a new worktree. The scope the agent named is Apple-silicon macOS and both Linux architectures; the release keeps building on Linux.
- **The README work is committed on `wasiverse-build` and `run-program-first` is merged into it locally, with no push** (the owner's choice, the same day).
- **A session has no lifetime limit by default; the 15-minute idle limit stays.** The owner described the use: one loaded session kept "for the lifetime of the application", forked "for any code that the agent runs", perhaps one fork per conversation, with "application logic to check the session. If it's ended, then fork a new one and start over again." Then: "I think we should remove the 1 hour default. But I think I like the 15-minute one". Forking is "the most important thing" a session does, wanted for Python and "potentially" for JavaScript and Perl.
- **Forks for JavaScript and Perl sessions, in 0.1.0.** Asked whether JavaScript and Perl sessions fork from a checkpoint in 0.1.0 as Python's do, the owner chose yes. The checkpoint records the program that made it, and one program's checkpoint given to another is refused by name.
- **Sessions in every library, with the same features.** Asked which hosts besides Python get sessions by program name with forking in 0.1.0, the owner answered: "node, bun, and rust, complete feature compatability with each." Taken to mean that what a Python session can do, a session in Node, Bun, and the Rust crate can do, each in its own naming style. The command gets no sessions; the agent's reason was that each command call is one process, and the owner did not ask for them.
- **Perl's `my` lasts one turn, and the manual says so.** Told that a top-level `my` does not survive from one turn to the next, the owner first asked for an explanation and for prior art to study, then, asked whether an agent should clone and study the Perl prompts that keep such variables, chose "No, document the behaviour".
- **No `session.fork()` method for now.** The checkpoint is the thing a developer keeps; the agent said so to the owner as its default and the owner did not object.
- **Named tools in every library and in three languages, in 0.1.0.** Told that named tools work only from the Python library and only for the Python program, that Node and Bun have a raw bytes callback, and that the Rust crate has nothing, the owner chose "Every library and three languages": Node, Bun, and the Rust crate each pass named functions as tools with checked arguments, a gate, and a call record, and code in the JavaScript and Perl programs calls named tools as Python code does.
- **The program builds pin Rust 1.100, and the macOS build work is merged locally.** Told that the program build scripts use whatever Rust is installed, that the JavaScript program needs 1.98 or later, and that CI uses 1.100, the owner chose "Pin Rust 1.100". The branch `mac-program-builds` is merged into `wasiverse-build` locally with no push, by the owner's choice the same day.
- **The README says every later example also works from Node, Bun, and Rust.** The owner wrote the sentence and, told that the package listing, sessions, and tools are not yet in those libraries, answered: "Nope, that has to be correct. LOL. I guess we're going to need to spend some time making sure that features and capabilities are mirrored for Python, Node, Bun, and Rust."
- **ripgrep's build no longer sees this repository.** Told that ripgrep's build embeds the commit of whatever git repository it is unpacked in, so `rg`'s bytes changed with every commit here, the owner chose "Fix it": the build hides the repository, `rg` builds to the same bytes from any commit, and its pin changes once at the release build.
- **Named tools sit on one shared crate.** Asked whether the tool protocol (parsing, argument checks, budgets, the call record) is written once in a Rust crate that Python, Node, and Rust use, or once per library, the owner chose "Shared crate". Each library runs the tool functions itself. Python keeps its own protocol code until a test shows the crate answers the same requests with the same bytes.
- **Merged locally the same day, with no push:** `sessions-js-perl` (sessions, forks, and the package listing in Node, Bun, and Rust) and `mac-program-builds` (the Rust pin), each by the owner's choice.

## The shape of wasiverse before 0.1.0 (2026-12-17)

Said by the owner on 2026-12-17, after asking for a review of the architecture ("We have a real chance now to design this program the right way before we release it, and I want to take that time to do it"). The assessment is `context/research/2026-12-17-the-architecture-of-wasiverse-before-0-1-0.md`, and the proposal that follows from these rulings is `context/research/2026-12-17-milestone-2-the-design-of-wasiverse.md`.

- **One Rust front door.** Told that Python, Node, and Rust each have their own code for runs, sessions, and tools on top of the engine, the owner chose "One Rust front door": that code is written once in the Rust library, and Python and Node are thin layers over it.
- **wasi-python moves to a side folder.** Asked whether wasi-python is still built from this repository after 0.1.0, the owner answered in their own words: "wasi-python should move to a side folder and be able to be released seperately".
- **One name per concept.** Asked whether each concept gets one name in every library, cased for the language, the owner chose yes. The agent proposes a glossary and each library's public surface on paper, and the owner approves it before any code changes. Option names keep each language's style, by the earlier ruling.
- **Four names, chosen from the proposal.** A session is opened with `open_session` in every library (`wasiverse.open_session("python")`, `openSession`, `wv.open_session`), and `Session` stays the type's name. A session's saved memory is a snapshot: `session.snapshot()` returns a `Snapshot`, and "checkpoint" leaves the public surface. The object that holds a store and a compile cache is `Wasiverse` in every library. A finished run or turn is `Completed` in every library.
- **Work through the night, and push `wasiverse-build`.** At 22:05 Eastern on 2026-12-17 the owner said: "Please continue working with sub agents until milestone 2 and 3 are complete. We should have documentation site with docs for python, node/bun, and rust along with general documentation that explains and teaches about wasiverse. You can commit work and push to the remote wasiverse-build branch. Please make sure to finish milestones 2 and 3 by 6AM EST tomorrow morning". Milestone 2 is building what the README promises, on the one front door. Milestone 3 is the documentation site. The leave to commit and push covers `wasiverse-build` alone.

### Defaults the agent took overnight, 2026-12-17 to 18, for the owner to confirm or reverse

The owner was away and had asked for autonomous work. Each of these is the agent's choice, not the owner's ruling.

- The option that gives a program a private writable `/` keeps the name `root` (`Root` in Rust). The builder proposed `scratch`. The owner names it.
- `wasiverse-manifest` stays its own crate beside the new `wasiverse-catalog`, which makes five published crates. Folding it in would make four.
- The names the Rust builder added beyond the design memo stand for now: `Run`, `Event`, `Answer`, `Next`, `start`, `start_wasm`, `MountSource`, `MountProvider`, `OnOutput`, `RawHost`, `CancelHandle`, `Stats`, `Feature`.
- A JavaScript session echoes a turn's last value as `console.log` prints it (a string prints without quotes), not as Node's prompt prints it.
- A Perl turn runs with `strict` and `warnings` off unless the turn turns them on, as `perl -e` does. A `package` statement lasts one turn. Nothing is echoed.
- TypeScript turns are for a session opened as `bun`. A `js` session takes JavaScript alone.
- The Python agent and the docs agent share the main tree, each committing only its own paths, because the session could not make a third worktree without the owner's word.
- The release workflow gained two things the owner has not seen (commit `3323629e`). Stage 1 now runs the session checks on the programs it builds. A lane that skips Stage 1 now refuses committed pins that the named release did not publish, and for that the `build-runners` job gained the read-only permission `attestations: read`. That step will fail on the committed manifest until a release build's pins are committed, which is its purpose. The owner confirms or removes it before the first release.
- A session whose working folder cannot be entered raises `SessionEnded` at its first turn in every library, as Python does and as specification 222 says. Rust and Node returned a result with exit 125. A one-shot run keeps returning 125 with the line.
- Results and figures (`Completed.value`, `displays`, the `results` and `figures` options) move into the Rust front door, so Node and Rust can offer them and Python keeps no copy. The design memo listed them as Python's own.
- An empty tools list means no tool protocol, in every library. The old Python library turned the protocol on for an empty list. A program that asks for tools then gets an import error, and the result carries no tool record.
- Node keeps `snapshot.check()` and `Session.runAsync`. Rust checks a snapshot with `wv.check_snapshot(&snapshot)`, because `Snapshot` is the engine's type and a check needs a store.
- Node's error code `CONCURRENT_STEP` is gone. A second step while one is in flight gives `INVALID`.
- `Completed.peak_memory_bytes` exists in Rust and is hidden from the documentation. `Completed.image_sha256` keeps its name, though "image" left the glossary. The owner names both.
- The session suite (`conformance/sessions.py`) runs in CI's `conformance` job for the Python program, and in release Stage 1 for all three with a missing program counted as a failure.
- One legacy check of the tool byte budget counted host reads inside the old Python runner. It moved out of the active set (`fd4e26a0`) and a wasiverse test holds the same budget from the caller's side (`0beacb25`). The property "a refused frame's body is never copied" is now the front door's to test.
- Rust's `make_snapshot` takes an enum (code, named packages, or all packages) where Python takes `code=` and `packages=`.
- A `--manifest` file whose content equals the built-in catalogue is treated as the built-in catalogue, so a first download inside `run` may install a compiled module.
- The custom store option is `store` in all three libraries, as the approved surface says. Node had built `storeDir` and Rust `store_dir`; both were renamed. Python gains `disable_cache` and `pooling` to match Node.
- Node streams output through one `onOutput(chunk)`, as Python and Rust do. `onStdout` and `onStderr` are gone.
- Python's `download` requires its program names, as Node and Rust do. It had defaulted to `python`.
- `make_snapshot` has a 600 second deadline by default in every library, decided in the front door. Rust and Node had used the session's 60 seconds.
- The command gains `--env KEY=VALUE` and, for `run --wasm`, `--entrypoint`.
- Rust's `Snapshot::save` and `Snapshot::load` still return the engine's error type. A wrapper was sized at 150 to 250 lines across about sixty uses and left for after the release.
- Three things are left to the owner and not built: a `success()` helper on `Completed` (it would have to exist in all three libraries), pooling being off by default in `Wasiverse::new()`, and the name `SnapshotFrom`.
- Not a default, a note: the README's Sessions example prints a trailing space on its first two lines, because `print(used, "")` puts a space before the empty string. The agent did not edit the README. One fix is `print(used, *done.stdout.decode().split())`.
- No library pools instances unless asked. Python had pooled by default (16 slots, a 17th run at once raising a bare error) while Rust and Node did not. `Wasiverse(pooling=True)` asks for it in each library.
- The bounding of a tool call (its time limit, the margin before the deadline, cancel, and the cap of four calls left running) is decided in the front door for every library. While four calls are left running past their limits, a run refuses further calls until one ends.
- The staging limit for writable mounts is one option per run and session, `max_staged_bytes`. Its default is the smaller of the memory limit and 64 MiB, decided in the front door, and `None` means that default.
- A session idle past its limit ends at its next touch, close, or drop in every library. The Python library also ends it on a timer. A timer in the front door was sized at 250 to 350 lines and is structural, so it waits for the owner and a review. Until then an idle Rust or Node session keeps its memory until it is touched.
- The path-handler mount adapter (open handles, staging, directory paging) stays written once in Python and once in Node for 0.1.0. Moving it into the front door was sized at about 500 lines of Rust and three to four hours.
- The word "frame" stays in the tool protocol's own diagnostics, as the protocol page defines it. The budget message says "tool requests".
- A tool schema keeps the order its properties were written in. The Rust crate turns on serde_json's `preserve_order`, because a schema written with `json!` was sorted by name and a program's positional arguments bound in that order.
- A turn may set its own fuel limit in a session opened with none. The Python library had refused it; the front door enforces it.
- Tool failures are not errors of the call. `ToolError` and `ToolDenied` left the Rust and Node error tables on the pages, since `run` never raises them.
- The docs say "working directory" everywhere. The README uses neither term.
- Four pages were added to the site's Learn group: A Run or a Session, Build an Agent Loop, When a Run Fails, and Running in Production.
- Found and documented, not changed, each for the owner to weigh: a program can leave a symbolic link in a writable grant that points outside it (the sandbox refuses to follow it; the caller's own code might); nothing caps the bytes a program writes under a writable grant; a snapshot file carries no signature and its loader accepts a file others can read; a Python generator object made before a snapshot repeats in every copy; `stubs` exists in Python alone; `Completed` has no peak memory in any library; `output_keep` covers both streams together; a JavaScript out-of-memory error cannot be caught by the program.
- The README, not edited, differs from the code in two places besides the Sessions spacing: its limits table names Rust's folder type `HostGrant` where the public type is `Grant`, and its Install block says `cargo install wasiverse` where the site's library line says `cargo add wasiverse`.
- After the structural review of the night (`research/2026-12-18-a-structural-review-of-wasiverse-before-0-1-0.md`) its findings were split among three builders and closed in part; the session's morning account lists each finding with its state. These defaults were taken while closing them.
- A wasiverse snapshot file begins `wasiverse snapshot` and names the engine's version `engine_version` (`engineVersion` in Node). The file had begun `wasi-python snapshot`, the line wasi-python's own files begin with, though the two headers differ and neither product reads the other's files. No wasiverse release had written one, so nothing reads the old line; a wasi-python file is refused in words. wasi-python's code is untouched.
- Determinism is decided once, in the front door: one default that changes nothing and one preset, `deterministic(seed)`, which also canonicalizes NaNs. Python's `advance_on_poll_sleep` default changed from true to false to match. Node's option takes the same field names as Python and Rust; `seedHex` and `virtualClock` are gone.
- Every error has one stable code from the front door (`Error::code()`), and the bindings map on it. A program file that is missing or does not match its pins is `NOT_INSTALLED` in every library, whichever error carries it, and the command exits 3 for it; a verified file the engine cannot load stays a runtime error. A catalogue that names no file to run exits 1 from the command. Python raises `OSError` for a plain input or output failure.
- With tools and results both on, the larger of their two limits bounds the copy of a request, a tool request over its own limit is counted and answered by the tool protocol, and a display too large to copy is answered with the room it has.
- The Rust crate hides what it does not promise: the package listing module, the two types that only switch an error's wording, the default tool limits, and the switch that allows an unattested catalogue in tests. `Catalogue` is the crate's own type with two constructors. The six option types (`RunOptions`, `SessionOptions`, `TurnOptions`, `WasiverseOptions`, `Grant`, `Mount`) stay open to struct syntax, because Rust refuses `..Default::default()` on a non-exhaustive struct from outside its crate.
- Download is written once. The front door's `download_with` takes a release, a mirror, or a folder, and a progress callback; the command and each binding call it. The default store and cache folders are front-door functions.
- The Node binding depends on the front door alone. The Python binding and the command still name lower crates in places, and `tests_wasiverse/test_crate_layers.py` lists each one in a list that may only shrink.
- Node's `WASIVERSE_NATIVE_ADDON` variable, which loaded native code from any path the environment named, is removed; nothing used it. The hidden test-catalogue key stays, because the Node page's examples run the module's own functions against whatever programs the tree built.
- Node's `onOutput(chunk)` replaced `onStdout` and `onStderr`, and an option key a call does not take is refused by name in Node.
- The command takes `--env KEY=VALUE` and `--entrypoint <name>`, and its `--json` output keeps the order its keys are written in.
- Python's module functions take `args`, as Node and Rust do, and `run_wasm` passes an empty list as given.
- Left for the owner to name, each with tests outside the crate that hold the present name: the command's JSON keys `has_host_door` (proposed `tools`) and `guest_sha256` (proposed `module_sha256`), the option `allow_host_door` (proposed `allow_host_import`), and the snapshot origin's `image_bytes`, `image_sha256`, and `guest_paths` with Node's `Snapshot.image` and `Completed.imageSha256`. The mount sources are also named differently in each library (Python `FileProvider`, `WritableFileProvider`, `HandleFileProvider`; Node `MemorySource`, `PathSource`, `HandleSource`; Rust `MountSource`, `MountProvider`).
- Left unbuilt, each sized in `research/2026-12-18-the-same-features-in-every-library.md` or the reviews: the cut of Node's JavaScript (about 200 to 250 of 1,739 lines, two to three hours), a zip mount in Node and Python, a stat, list, and read adapter over Rust's `MountProvider` (which would bring a read-only provider from about 100 lines to about 25), one stepping loop for runs and sessions (about 50 lines to save 20), the front-door idle timer, and the move of wasi-python to its own folder (the structural review lists seven couplings that need design).
- CI's runners use Rust 1.100.0 and this machine's default was 1.97.1. A push on 2026-12-18 went red on one clippy lint the older toolchain does not raise. Every agent now runs `cargo +1.100.0` for clippy and fmt. A `rust-toolchain.toml` that pins what CI uses would hold this for good; it changes which toolchain every cargo call takes, so it waits for the owner.
- The per-process cap on tool calls left running is gone with the Python tool host; each run or session allows four. A reviewer notes that many runs at once can then leave many threads. The owner may want a process-wide cap in the front door.
- The account of the night, with every review finding's state and the list of what is open, is `research/2026-12-18-the-night-of-milestones-2-and-3.md`. Read it first.

## Thin Python, its first part: limits (2026-12-18)

The owner, asked on 2026-12-18 what to build next toward the milestone, chose "Thin Python": the Python library sends what its caller set and the Rust front door decides the rest. Specification 235 is its first part, the limits. The Python library sends only the limits its caller named, and the front door fills in each default and settles a turn's limits from its session's.

Defaults the agent took while building it, for the owner to confirm or reverse:

- A session's lifetime now ends a turn's wait on a gate or a tool in every library. Python made this cut itself before; the front door makes it now, so a Rust or Node session with a lifetime stops waiting on a tool there, where it used to wait for the tool to return.
- A turn's `deadline_s` too large for a duration is refused in every Python session. A session with a lifetime used to cut it to the lifetime first and run the turn.
- `fuel=None` on `run`, `open_session` and `make_snapshot` is sent as "not named", since the front door's default is also no budget. If that default ever became a number, a way to lift it would be the owner's to add.
- The binding has one function only the checks call, `native_settled_limits`, which reads back the options the binding builds. It holds that each omitted limit becomes the front door's number at every place the binding reads one.
- Left in Python, each for a later part: the session's phases and idle timer (a front-door timer is a structural change and waits for the owner), the refusals Python makes from the catalogue it reads, its copies of the front door's argument checks, the 4 GiB ceiling on memory, and the binding's uses of the crates below the front door.

## Thin Python, its second part: the binding names the front door alone (2026-12-18)

**The owner's ruling, 2026-12-18: the types a mount provider answers with are public.** Asked whether `FileStat`, `DirPage` and the other parts of `FsReply` and `FsRequest` stay hidden in `wasiverse::internal` or become public names of the Rust crate before 0.1.0, the owner answered "make them public". A Rust caller's `MountProvider` answers with `FsReply`, and without these names it needed a second dependency on the system-call crate. Specification 236 builds it. Their fields are part of what the crate promises from 0.1.0 on.

## Thin Python, its third part: refusals and checks (2026-12-18)

The owner, asked on 2026-12-18 what to build after the first two parts, chose "Refusals and checks": Python's own refusals and its copies of the argument checks move into the Rust front door. It is built in two halves. Specification 237 is the Rust half: the front door refuses everything Python refuses, and before any work. Specification 238 is the Python half: Python's refusals are deleted.

An inventory before the build found more that a Python caller would see than the order of two refusals, so the owner was asked three questions on 2026-12-18, and answered each with the recommended choice:

- **`ValueError`.** A gate without tools, tools beside a raw host, and results beside a raw host raise `ValueError` from Python, as the front door calls each an invalid argument. They raised `TypeError`. The Python tests that hold `TypeError` for them are rewritten, with the reason in 238.
- **The front door's words.** Where Python's message and the front door's differ, the front door's stands, for Python, Node, and Rust alike. About a dozen messages change for a Python caller (for one, `idle_s must be > 0; got 0.0` becomes `idle must be positive, or None for no bound`).
- **The narrower rules.** `/usr/local/lib` is reserved for the Python program alone, so `make_snapshot` of `js` or `perl` may be granted a path under it. The argv flag `-Xhost-results` is refused for the Python program alone. Python refused both for every program.

Defaults the agent took in 237, for the owner to confirm or reverse:

- A Node or Rust caller meets refusals it did not meet before: a grant whose sandbox path is not absolute, is `/`, or has an empty, `.` or `..` part; two grants at one sandbox path; a mount at a grant's path or at `/` beside a root; an env key that is empty, holds `=` or starts `_PYTHON_`; a NUL in an argument or in env; `memory_bytes` of zero or above 4 GiB; `max_open_files`, a `deadline` or a `lifetime` of zero; snapshot code above 16 MiB. The `wasiverse` command meets them too.
- `_PYTHON_` env keys are refused for every program and for a module of the caller's own, as Python refused them: those names steer CPython's start, and a caller's module may be a CPython.
- A zero `deadline` or `lifetime` is refused where it used to trap the run at once.

## The gaps before 0.1.0 (2026-12-18)

The owner asked on 2026-12-18 for the open High of the structural review and the known faults to be closed in parallel, by agents in worktrees whose work is merged back to `wasiverse-build` locally. Four of them needed a ruling, asked the same day:

- **The Rust crate's snapshot types are its own.** `Snapshot`, `SnapshotOrigin` and `VerifiedFile` become types of `wasiverse`, and a snapshot's `load`, `save` and `check` answer with `wasiverse::Error`. The owner took the recommendation and asked for the reason, which specification 239's Intent gives: a re-exported type is the lower crate's promise, so the engine could not change its own type without breaking the crate callers use.
- **The origin's fields are renamed** to `snapshot_bytes`, `snapshot_sha256` and `sandbox_paths`, with the matching names in Node (239).
- **The idle timer is built for 0.1.0**, in the front door, as a structural change reviewed before it is built. Python's timer and session phases go in the same line of work.
- **A failed download raises `DownloadFailed`**, a new error of the front door with its own code, a `RuntimeError` in Python.

The other three need no ruling and are specifications 240 (a snapshot's named deadline), 241 (a gate's wait, and a session's close during a turn) and 242 (a cap for the process on tool calls left running). 241 also covers a fault the builder of 238 found: a gate is not bounded by its tool's timeout.

Defaults the agent took, for the owner to confirm or reverse:

- The legacy parity run is unchanged. The builder of 238 mapped four legacy checks out of it; the review called that a judge weakened, and the front door took the two wordings those checks hold instead (an import path served only by a writable root, and `the whole filesystem`).
- The process's cap on tool calls left running takes the number the Python tool host had, or 32 if the history does not give one.

Four more rulings the same day, for the idle timer's specification, 244:

- **A turn or a snapshot asked for while a turn runs.** The owner: "Whatever is best, no legacy check needs to be maintained, we are pre-release." The agent took an error of the front door's own, `SessionBusy` with the code `SESSION_BUSY`, since the refusal is about the session's state and not an argument. Python raises a class of that name, a subclass of `RuntimeError`, and Node throws `ERR_WASIVERSE_SESSION_BUSY`.
- **A snapshot before a session's first turn has returned** is refused by the front door in plain words, the same in every library. A session started from a snapshot may be snapshotted at once. The agent gave it the front door's snapshot-failed error, which Rust and Node callers get for this case today with unclear words, and not `SessionBusy`, so that `SessionBusy` means one thing.
- **A session ended by its idle time or its lifetime does not run its program's shutdown**, in any library. Python's timer ran it; the CHANGELOG says it no longer does. `close()` still runs it.
- **Reading `ended` applies the bounds**, in every library. Rust's `check()` goes.

The owner's wider word, that no legacy check needs to be maintained before the release, was given for this one choice. The agent has not taken it as leave to change the legacy parity run elsewhere; a change to that run stays a change of its own, with its reason.

## The words of wasiverse, assessed whole (2026-12-18)

The builder of 239 found that the rename the owner had ruled, the snapshot origin's `image_sha256` to `snapshot_sha256`, cannot be made: the origin already has a field of that name, which holds the SHA-256 of the program's WebAssembly file. The agent had missed it when it asked. Asked what the two fields should be called, and whether the builder's rename of a snapshot's raw bytes from `image` to `memory` stands, the owner answered in their own words:

- "can you provide a recommendation for both? What is most true honest to the wording?"
- "keep memory, but assess what words are write to use for everything, I really care about this, and then update the classes and functions in our code to match the glossary terms we agree on"

So `memory` stands for a snapshot's bytes, in Rust and in Node. The two digest names, and every other public word, wait for a glossary the owner agrees to: the agent assesses every public name and every word a user reads, in the three libraries, the command, the messages and the pages, proposes one true word for each concept, and changes the code only after the owner has agreed. The ruling of 2026-12-17, one name per concept with a glossary approved before any code changes, is the same rule; this widens it from the first fourteen words to everything.

The agent then read what each field holds in the engine and recommended names by that: `memory_sha256` for the SHA-256 of the saved memory (today `image_sha256`), since it is exactly the digest of the bytes `snapshot.memory` returns and not of the snapshot file, which has a header before the memory; `memory_bytes` for the length of those bytes (today `image_bytes`, and `snapshot_bytes` in 239's build), for the same reason; and `wasm_sha256` for the SHA-256 of the program's WebAssembly file (today `snapshot_sha256`), with `module_sha256` the other candidate until the survey of words says which of "wasm" and "module" the surface uses. The owner, the same day: "I'll go with your recommendation". So the earlier ruling for `snapshot_bytes` and `snapshot_sha256` is replaced. The three names are applied with the rest of the glossary, in one change, once the owner has agreed to it; 239 lands with the names its build has.

The agent then surveyed every public name and every word a user reads, and proposed a glossary, `research/2026-12-18-the-words-of-wasiverse.md`. Its section 3.3 put eight choices to the owner, asked the same day. The owner's answers:

1. **Spelling: American, in names and in prose, for these two words.** `Catalog`, `catalog()`, `wasiverse catalog`, and `license`. The agent had recommended British; the owner chose what Cargo, npm, and PyPI spell and what most callers type first. Pages and messages change "catalogue" to "catalog" and "licence" to "license".
2. **Every count and size limit says `max_`.** `max_memory_bytes`, `max_output_bytes`, `max_fuel`.
3. **A time limit is a timeout everywhere.** `timeout_s` for a run, a turn, and a tool; `idle_timeout_s` and `shutdown_timeout_s` for a session; the stop reason `"timeout"`.
4. **The field that says why a run was stopped is `stopped`**, where it was `trapped`.
5. **The raw function answers a host call.** The option is `on_host_call`; `allow_host_door` becomes `allow_host_call`; `max_host_request_bytes` becomes `max_host_call_bytes`; Rust's `RawHost` becomes `OnHostCall`. "Raw callback", the word of 2026-12-17, is replaced.
6. **A program in the store is downloaded.** `Program.downloaded` and the error `NotDownloaded`.
7. **A gate or a tool denies a call; wasiverse refuses a request.** Only sentences change. `ToolDenied` and the tool protocol's word stay.
8. **Names keep `dir`.** `cache_dir`, `from_dir`, and the kind `"dir"` stay, and so do Rust's `Folder` variants. Prose keeps "folder". The agent had recommended `folder` in names.

The proposal's sections 3.1 and 3.2, the renames that follow from rules already made and from one word per concept, were given to the owner with the choices and said to be applied as listed unless the owner objects. The owner answered the choices and objected to none. They are applied with the choices, in one specification, after 239 to 242 are merged.

### The renames are built in one pass (2026-12-18)

Told that the glossary's renames would take several hours as four parts built and reviewed one after another, the owner said: "Several hours is not acceptable, develop a plan to get this work done within 1 hour". So specification 245's names are built as one pass by four agents split by files (Rust, Python, Node, pages) from one rename table, with one build, one full run and one review of the whole before the push. Its review before build said "Do not build yet" on two points, and both were settled in the text before any agent's work was kept: one pass leaves no state between parts, and the rename of `tool_threads_running` was dropped because the count is of threads. Three more rows wait for changes of their own: a provider's `unlink`, the command's `--seed` and `--virtual-clock`, and the sweep of retired words in messages. Specification 244, the idle timer, is not part of the hour.


## The first release signs for macOS and ships Windows unsigned (2026-12-19)

The owner, asking for help with the release's admin work: "Mainly the apple signing. I am not going to do windows signing for now." Told that the release workflow refuses a tag whose Windows commands are not signed, by the ruling "Sign from the first release" (2026-12-17), and asked what the first release does for Windows, with shipping it unsigned recommended, leaving Windows out, or keeping the gate, the owner chose: "Ship it unsigned". The option read that Windows users keep every install route, that the install page says `wasiverse.exe` is unsigned and that SmartScreen may warn, that `SHA256SUMS` and the GitHub attestation still cover it, and that macOS signing stays mandatory. So the ruling of 2026-12-17 stands for macOS and is put off for Windows. Specification 248 is the change. The owner is enrolled in the Apple Developer Program as an individual.

## The release workflow's name is wasiverse's (2026-12-19)

The owner: "can we change the wasiverse release yml to just release and update wasi-python to be wasi-python release yml?" So `.github/workflows/wasiverse-release.yml` becomes `release.yml`, and wasi-python's `release.yml` becomes `wasi-python-release.yml`. PyPI's pending publisher for `wasiverse` names `release.yml`, and wasi-python's publisher must name the new file before its next release. Releases already published stay signed by the name they had. Specification 247 is the change.

## Wasiverse 0.1.0 is not rushed, and its suite stands on its own (2026-12-19)

The day began with "we need to release this today". By the evening the release workflow's first full run had finished red and the older product's suite, run through wasiverse by an adapter, had found seven real differences in the engine. The owner dismissed a question about three of them and asked instead for the state: "I thought that it was in a spot where the core code was ready to go, but I'm starting to feel like it's not", "Maybe we should break this down into a set of milestones that need to be done before we tag version 0.1.0. I'm okay pushing things out. I do not want to rush just to say we're done."

Given seven milestones, the owner answered: "Okay, let's do this as you recommended. One thing I want to make sure is that the test suites between wasi python and wasiverse are not dependent on each other. There should be no parity tests between wasi python and wasiverse. Each should stand on its own. So let's go through the milestones one by one. Until we're ready to publish. Please work autonomously on this. If you have questions, write them down and keep working until you can't go forward. And then I'll come back and answer any questions."

What this decides:

- **The tag waits on the milestones**, which are in `roadmap.md` under "Wasiverse 0.1.0: the milestones before the tag". The dates of 2026-12-19 are gone.
- **No parity tests.** This replaces ruling (2) of 2026-12-14, which ran the unmodified `tests/checks/` files on wasiverse through `tests_wasiverse/run_legacy_parity.py`, and returns to the ruling of 2026-12-13, "New API, judge ported". The agent's reading, for the owner to correct: wasiverse's tests may not import, run, or read wasi-python's tests, harness, or records, and wasi-python's may not read wasiverse's; what the older suite proved (each package's own tests, CPython's, and the product's behaviours) is proved for wasiverse by tests of its own, started from a copy made once and owned by wasiverse from then on. The pinned inputs under `downloads/` and the build recipe under `scripts/` build the Python set for both and are not a test suite.
- **Every named platform runs a program in the release run.** The owner's "No, keep the rows as they are" of the same day was given under the deadline; the milestone list said the agent would revisit it, and the owner took the list.
- **Questions are written down while the agent works** and asked when the owner is back. They are in `handoff.md`.

