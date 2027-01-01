# Perl

The `perl` program, built with a few CPAN modules by `build.sh`. `recipes/` holds what the build
compiles in for the sandbox, and `tests/` the one-liners `../_verify_upstream.py` runs. [Its
manual](../../crates/wasiverse-catalog/manuals/perl.txt) says how it behaves.

Each night it runs Perl's core tests and those of the modules that come with Perl. [The
list](../../tests/suites/expected/programs/perl.txt) of what does not pass gives each reason. The
CPAN modules are not in Perl's source, so their own tests are not run. JSON::PP and Time::Local are
held to the tests in Perl's source, which are those of the older copies.
