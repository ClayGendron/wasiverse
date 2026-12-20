# Project guidance for agents

## What this is

Wasiverse runs WebAssembly programs in a sandbox. It is a Rust workspace under `crates/`, with a Python library under `python/`, a Node library, and a command. Its programs (Python, JavaScript, Perl, and more) are built from pinned sources by the recipes under `scripts/`, `recipes/`, and `guests/`. wasi-python, the older product, lives whole under `wasi-python/` and is released separately. Work decided for a later release is listed in `ROADMAP.md`.

## Rules

- **uv and cargo only.** Python runs through `uv run`, never a bare `python` or `pip`. Rust changes pass `cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, and `cargo test`.
- **Every input is pinned by URL and SHA-256** and verified before use. Artifacts never live in git.
- **A changed behaviour gets a test that was seen failing first.** Never weaken a test or an expected result to get a pass.
- **Wasiverse's tests test wasiverse.** Nothing of wasiverse's imports or reads wasi-python's code or tests, and there are no parity tests between the two.
- **Code is reviewed by an agent or a person who did not write it** before it is pushed. Findings are fixed or answered in writing. A change gets two review rounds at most. After the second, whoever leads the work finishes it and moves on, with no third review. What is serious is fixed, and the rest is listed in `ROADMAP.md`.
- **Only the owner pushes `main`, pushes a tag, or changes a GitHub secret, variable, ruleset, or environment.** Give the owner one line to run.
- **Commit only what you mean.** Read `git diff --cached --stat` before every commit. Never `git stash`, `git checkout`, or `git restore` a file that holds uncommitted work.
- **A red run mails the owner.** Run the checks you can before a push. Never `gh run watch`, and read a run at most once every ten minutes.
- **Code speaks for itself.** Comments give the reason in words and name no document, review, or ticket. No code, test, or page names an embedder in `crates/embedders.list`.
- **Never probe a third-party host.** On a download failure, stop and say so.

## Writing

Short sentences, one idea each. Plain and precise words. A list takes the serial comma. No colon or em dash where a sentence will do.
