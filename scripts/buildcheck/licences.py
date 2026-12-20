"""The licences the project approves for anything it ships.

Every check that judges a licence reads this one list. `guests/check_licenses.py` holds each
Rust crate a program links to it, and `release/third_party_notices.py` each crate a host binary
links, taking its choice of licence from it. Three entries name no crate today. Onetrueawk ships
under Lucent's terms. Perl and the CPAN distributions it bundles ship under the Artistic licence.
Perl links Compress::Raw::Bzip2, which carries bzip2's code under bzip2's terms. They stay, so the
list states every licence the project ships.

Standard library only, like every check under `scripts/buildcheck`.
"""

from __future__ import annotations

APPROVED = frozenset(
    {
        "0BSD",
        "Apache-2.0",
        "Apache-2.0 WITH LLVM-exception",
        "Artistic-1.0-Perl",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "BSL-1.0",
        "CC0-1.0",
        "CDLA-Permissive-2.0",
        "ISC",
        "Lucent",
        "MIT",
        "MIT-0",
        "Unicode-3.0",
        "Unlicense",
        "Zlib",
        "bzip2-1.0.6",
    }
)
