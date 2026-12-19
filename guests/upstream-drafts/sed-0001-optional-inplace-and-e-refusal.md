# Upstream PR draft: FreeBSD `sed` optional-argument `-i` compatibility and explicit diagnostic for unsupported `e`

- **Target upstream:** `freebsd/freebsd-src` (`usr.bin/sed`, base commit `c8918d6c7412fce87922e9bd7e4f5c7d7ca96eb7`, `release/14.2.0`)
- **Patch file:** `guests/sed/patches/0001-optional-inplace-and-e-refusal.patch`
- **Status:** drafted for upstream submission

## Proposed Pull Request Title

`sed: preserve BSD -i '' while allowing optional-argument -i and diagnose unsupported GNU e`

## Summary

This change improves portability of scripts run under FreeBSD `sed` (including sandboxed `wasm32-wasip1` environments) without breaking existing FreeBSD `sed -i ''` or `sed -i .bak` invocations:

1. In `main.c`, switch `getopt` from `"i:"` to `"i::"` (already handled by `getopt(3)` on FreeBSD and `wasi-libc`), keeping `optarg` when attached (`-i.bak`), consuming a following empty argument (`argv[optind][0] == '\0'`) so traditional BSD `sed -i '' 's/a/b/' file` continues to work unchanged, and defaulting to `inplace = ""` when no suffix is supplied so GNU-style `sed -i 's/a/b/' file` edits in place instead of silently using the expression as a backup extension.
2. In `compile.c`, emit an explicit diagnostic when a script uses the GNU shell-execution `e` command or substitute `e` flag (`command 'e' is not available in the sandbox` / `substitute flag 'e' is not available in the sandbox`) rather than a generic invalid-command error, so callers in sandboxed WASI environments immediately understand why shell execution is refused.

## Testing

Verified cleanly against FreeBSD 14.2.0 `usr.bin/sed` regression inputs (`regress.in`, `hanoi.sed`, `math.sed`), BSD `-i ''`, GNU `-i`, attached `-i.bak`, and trap-free refusal of `e` and `s///e`.
