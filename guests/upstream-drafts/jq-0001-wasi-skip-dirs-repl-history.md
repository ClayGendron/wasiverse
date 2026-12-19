# Upstream pull request draft: omit `dirs` dependency on `wasm32-wasip1`

- **Upstream repository:** `01mf02/jaq`
- **Pinned baseline:** `v3.2.0` (`downloads/jaq-v3.2.0.tar.gz`)
- **Carried patch:** `guests/jq/patches/0001-wasi-skip-dirs-repl-history.patch`
- **Removal condition:** Delete this patch once an upstream `jaq` release gates `dirs` out of `target_os = "wasi"` builds or makes interactive REPL history optional.

## Motivation

`jaq` uses the `dirs` crate in a single call site (`jaq/src/funs.rs`) to find a cache directory for interactive REPL history. On `wasm32-wasip1`, `dirs::cache_dir()` has no platform cache directory and always returns `None`, yet listing `dirs` as an unconditional dependency compiles `dirs`, `dirs-sys`, and `option-ext` (which is licensed `MPL-2.0`) into every WASI binary.

## Proposed change

Move `dirs = { version = "7.0" }` under `[target.'cfg(not(target_os = "wasi"))'.dependencies]` in `jaq/Cargo.toml` and guard the `dirs::cache_dir()` call in `jaq/src/funs.rs` with `#[cfg(not(target_os = "wasi"))]`, falling back to `None` on WASI. Non-WASI targets keep identical behaviour and `Cargo.lock` remains unchanged.
