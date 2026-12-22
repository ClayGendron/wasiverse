# JavaScript

The `js` program, also run as `node`, `bun`, and `qjs`. It is QuickJS-ng, with OXC to strip
TypeScript and Node and Bun modules of its own. `build.sh` builds it from pinned sources, and
[its manual](../../crates/wasiverse-catalog/manuals/js.txt) says how it behaves.

Each night it runs test262, the official suite of the language, and the scripts QuickJS-ng tests
itself with. [The list](../../tests/suites/expected/programs/js.txt) of what does not pass gives
each reason. A new QuickJS-ng names a new commit of test262, and `../SHA256SUMS` pins both.
