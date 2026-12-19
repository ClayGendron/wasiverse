# Upstream PR draft: ripgrep single-threaded clamp and subprocess refusal on `target_os = "wasi"`

- **Target upstream:** `BurntSushi/ripgrep` (`16.0.0`)
- **Patch file:** `guests/rg/patches/0001-wasi-single-thread-and-subprocess-refusal.patch`
- **Status:** drafted for upstream submission

## Summary

On `wasm32-wasip1` (`target_os = "wasi"`), spawning OS threads and external subprocesses is unsupported by WASI preview1. This patch clamps `threads` to `1` under `#[cfg(target_os = "wasi")]` so `-j N` never panics trying to spawn threads, and returns a clear non-panicking error when `--pre` or `-z`/`--search-zip` is requested.
