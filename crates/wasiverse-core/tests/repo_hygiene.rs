#![forbid(unsafe_code)]
//! Repository hygiene checks for the Rust workspace (`crates/`, `manifests/`, `examples/`), the
//! build that makes the programs (`guests/`, `recipes/`, `scripts/`), the release (`release/`,
//! `.github/`), and the tests (`tests/`, `conformance/`):
//! enforces embedder neutrality (the names in `crates/embedders.list`) and keeps internal
//! archive citations out of production code and comments, the program manuals and their
//! example files. A comment gives its reason in words: it names no specification, decision,
//! question, review finding, audit, round, phase, or milestone of the work that made it.

use std::fs;
use std::path::{Path, PathBuf};

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .parent()
        .unwrap()
        .to_path_buf()
}

fn load_forbidden_embedders(root: &Path) -> Vec<String> {
    let path = root.join("crates").join("embedders.list");
    let text = fs::read_to_string(&path).expect("crates/embedders.list must exist");
    text.lines()
        .map(str::trim)
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
        .map(str::to_lowercase)
        .collect()
}

/// The folder of files the manuals' examples read: every file under it is scanned, whatever its
/// extension, because the files ship in the published crate beside the manuals.
const MANUAL_EXAMPLES: &str = "crates/wasiverse-catalog/manuals/examples";

fn collect_source_files(root: &Path, dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        if name_str == "target" || name_str == "node_modules" || name_str.starts_with('.') {
            continue;
        }
        let in_examples = path
            .strip_prefix(root)
            .is_ok_and(|rel| rel.starts_with(MANUAL_EXAMPLES));
        if path.is_dir() {
            collect_source_files(root, &path, out);
        } else if in_examples
            || path.extension().is_none()
            || matches!(
                path.extension()
                    .and_then(|e| e.to_str())
                    .map(str::to_ascii_lowercase)
                    .as_deref(),
                Some(
                    "rs" | "toml"
                        | "py"
                        | "pyi"
                        | "ts"
                        | "js"
                        | "mjs"
                        | "cjs"
                        | "c"
                        | "h"
                        | "sh"
                        | "patch"
                        | "txt"
                        | "cross"
                        | "in"
                        | "yml"
                        | "yaml"
                        | "wat"
                        | "ps1"
                        | "pm"
                        | "rb"
                        | "conf"
                        | "md"
                        | "ini"
                        | "sql"
                        | "sed"
                        | "jq"
                        | "awk"
                        | "list"
                        | "entitlements"
                )
            )
        {
            out.push(path);
        }
    }
}

fn has_word_part_case_insensitive(haystack: &str, needle: &str) -> bool {
    haystack.to_lowercase().contains(needle)
}

/// Whether `at` in `text` starts a word: no letter, digit, underscore, or hyphen just before
/// it. A package named "jsonschema-specifications 2025.9.1" cites nothing.
fn starts_word(text: &str, at: usize) -> bool {
    text[..at]
        .chars()
        .next_back()
        .is_none_or(|c| !(c.is_alphanumeric() || c == '_' || c == '-'))
}

/// A word of `words` at a word's start, in its singular or plural, then a number after a space,
/// a `#`, or a `-`: "Decision 6", "decisions 3 and 4", "round 2", "Decision #6", "spec-044".
/// A number written as a word counts too: "round two".
fn names_a_numbered(lower: &str, words: &[&str]) -> bool {
    const SPELLED: [&str; 10] = [
        "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    ];
    words.iter().any(|word| {
        lower.match_indices(word).any(|(at, _)| {
            let rest = &lower[at + word.len()..];
            let rest = rest.strip_prefix('s').unwrap_or(rest);
            let number = rest.trim_start_matches([' ', '\t', '#', '-']);
            let spelled = SPELLED.iter().any(|n| {
                number.strip_prefix(n).is_some_and(|after| {
                    !after.starts_with(|c: char| c.is_alphanumeric() || c == '_')
                })
            });
            starts_word(lower, at)
                && number.len() < rest.len()
                && (number.starts_with(|c: char| c.is_ascii_digit())
                    || (spelled && rest.starts_with([' ', '\t'])))
        })
    })
}

/// A review's finding number standing alone: "F3", "F-12". Lint codes ("F401"), a PDF's font
/// names ("/F1"), and hex digits in a path or a hash are not one.
fn names_a_finding_number(line: &str) -> bool {
    let bytes = line.as_bytes();
    line.match_indices('F').any(|(at, _)| {
        let before = at.checked_sub(1).map(|i| bytes[i]);
        if before.is_some_and(|b| b.is_ascii_alphanumeric() || b"_/+.#-".contains(&b)) {
            return false;
        }
        let rest = &line[at + 1..];
        let rest = rest.strip_prefix('-').unwrap_or(rest);
        let digits = rest.bytes().take_while(u8::is_ascii_digit).count();
        let after = rest.as_bytes().get(digits);
        (1..=2).contains(&digits) && !after.is_some_and(|b| b.is_ascii_alphanumeric() || *b == b'_')
    })
}

/// An audit cited by its number or its finding: "audit 7", "audit #2", "audit F3", "audit
/// finding". The verb, and Python's audit hooks, are not one.
fn names_an_audit(lower: &str) -> bool {
    lower.match_indices("audit").any(|(at, _)| {
        let rest = &lower[at + "audit".len()..];
        let next = rest.trim_start_matches([' ', '\t']);
        starts_word(lower, at)
            && next.len() < rest.len()
            && (next.starts_with(|c: char| c.is_ascii_digit() || c == '#')
                || next.starts_with("finding")
                || next.starts_with("round")
                || (next.starts_with('f') && names_a_finding_number(&next.to_uppercase())))
    })
}

/// A line's words without the marks that start a comment in any of the scanned languages: `#`,
/// `//`, `/*`, ` * `, `;`, `--`, `%`, `<!--`, and a patch's `+`.
fn comment_body(line: &str) -> &str {
    line.trim_start_matches([' ', '\t', '#', '*', '/', ';', '-', '%', '!', '<', '+'])
}

/// A citation that a line break cuts in two, in any comment style: the end of one line and the
/// start of the next read as one cite what neither line cites alone.
fn split_citation(before: &str, line: &str) -> Option<&'static str> {
    if before.trim().is_empty() {
        return None;
    }
    let joined = format!("{} {}", comment_body(before).trim_end(), comment_body(line));
    contains_archive_citation(&joined).filter(|_| contains_archive_citation(before).is_none())
}

/// A word of `words` standing alone: not part of a longer word ("memory", "memoize").
fn names_a_word(lower: &str, words: &[&str]) -> bool {
    words.iter().any(|word| {
        lower.match_indices(word).any(|(at, _)| {
            let after = lower[at + word.len()..].chars().next();
            starts_word(lower, at) && !after.is_some_and(|c| c.is_alphanumeric() || c == '_')
        })
    })
}

fn contains_archive_citation(line: &str) -> Option<&'static str> {
    let lower = line.to_lowercase();
    if lower.contains("context/") {
        return Some("context/ path");
    }
    if names_a_numbered(&lower, &["decision", "question", "round", "phase"]) {
        return Some("numbered decision, question, round, or phase citation");
    }
    if lower.contains("milestone") {
        return Some("milestone citation");
    }
    // A working note cited as a source: "the memo's section 8", "spike s12", "the spike's step 7".
    // A load spike is not one.
    if names_a_word(&lower, &["memo", "memo's", "memos"])
        || names_a_word(&lower, &["spike's"])
        || lower.match_indices("spike s").any(|(at, _)| {
            starts_word(&lower, at)
                && lower[at + "spike s".len()..].starts_with(|c: char| c.is_ascii_digit())
        })
    {
        return Some("working note citation");
    }
    if names_a_finding_number(line) || names_an_audit(&lower) {
        return Some("review finding or audit citation");
    }
    if lower.contains("constitution") {
        return Some("constitution reference");
    }
    if names_a_numbered(&lower, &["spec", "specification", "finding", "review"]) {
        return Some("numbered specification/review citation");
    }
    None
}

fn sanitize_line_for_embedder_scan(rel: &Path, line: &str) -> String {
    let rel_str = rel.to_string_lossy().replace('\\', "/");
    let mut cleaned = line.to_string();
    if rel_str.starts_with("guests/sqlite3/") || rel_str.starts_with("guests/js/") {
        // Upstream SQLite's compile-time Unix file-backend macro and struct names contain a
        // coincidental substring collision; strip only those exact C identifiers so all other
        // tokens on the same line remain strictly checked.
        for token in [
            "SQLITE_DEFAULT_UNIX_VFS",
            "sqlite3_vfs_find",
            "sqlite3_vfs_register",
            "sqlite3_vfs",
        ] {
            cleaned = cleaned.replace(token, "");
        }
    } else if rel_str == "guests/perl/recipes/config.sh" {
        // Upstream Perl Configure keys for POSIX <sys/statvfs.h> and <sys/vfs.h>.
        for token in ["d_fstatvfs", "d_statvfs", "i_sysstatvfs", "i_sysvfs"] {
            cleaned = cleaned.replace(token, "");
        }
    }
    cleaned
}

// The build's recipes and scripts are read too: the in-sandbox package and the programs' start
// code come from them, and their comments follow the same rule. So are the release's scripts and
// workflows.
const SCANNED_DIRS: [&str; 12] = [
    "crates",
    "manifests",
    "examples",
    "fuzz",
    "python",
    "tests",
    "conformance",
    "guests",
    "recipes",
    "scripts",
    "release",
    ".github",
];

/// The list of names the scan looks for holds each of them, so the scan does not read it.
const NOT_SCANNED: [&str; 1] = ["crates/embedders.list"];

fn collect_scanned_files(root: &Path) -> Vec<PathBuf> {
    let mut files = Vec::new();
    for subdir in SCANNED_DIRS {
        collect_source_files(root, &root.join(subdir), &mut files);
    }
    files.retain(|f| {
        !NOT_SCANNED
            .iter()
            .any(|n| f.strip_prefix(root).is_ok_and(|r| r == Path::new(n)))
    });
    files.sort();
    files
}

fn scan_violations(root: &Path, files: &[PathBuf], forbidden: &[String]) -> Vec<String> {
    let self_path = Path::new(file!());
    let mut violations = Vec::new();
    for path in files {
        if path.ends_with(self_path.file_name().unwrap()) {
            continue;
        }
        let rel = path.strip_prefix(root).unwrap_or(path);
        let is_patch = rel.extension().and_then(|e| e.to_str()) == Some("patch");
        // A violation names its file with forward slashes on every system, so the report reads
        // the same wherever the scan runs.
        let shown = rel.to_string_lossy().replace('\\', "/");
        let bytes = match fs::read(path) {
            Ok(bytes) => bytes,
            Err(err) => {
                violations.push(format!("{shown}: could not read file: {err}"));
                continue;
            }
        };
        // Decode lossily so a non-UTF-8 byte sequence cannot hide a citation or embedder name.
        let content = String::from_utf8_lossy(&bytes);
        let mut prev = "";
        for (idx, line) in content.lines().enumerate() {
            let before = std::mem::replace(&mut prev, line);
            if is_patch && !(line.starts_with('+') && !line.starts_with("+++")) {
                continue;
            }
            let line_no = idx + 1;
            let sanitized = sanitize_line_for_embedder_scan(rel, line);
            for name in forbidden {
                if has_word_part_case_insensitive(&sanitized, name) {
                    violations.push(format!(
                        "{shown}:{line_no}: forbidden embedder token '{name}'"
                    ));
                }
            }
            let in_patch = |l: &str| !is_patch || (l.starts_with('+') && !l.starts_with("+++"));
            if let Some(reason) = contains_archive_citation(line) {
                violations.push(format!("{shown}:{line_no}: {reason}"));
            } else if let Some(reason) = split_citation(before, line).filter(|_| in_patch(before)) {
                violations.push(format!("{shown}:{line_no}: {reason}, across two lines"));
            }
        }
    }
    violations
}

#[test]
fn rust_workspace_is_embedder_neutral_and_citation_free() {
    let root = repo_root();
    let forbidden = load_forbidden_embedders(&root);
    assert!(
        !forbidden.is_empty(),
        "expected at least one entry in embedders list"
    );
    let files = collect_scanned_files(&root);
    assert!(!files.is_empty());
    assert!(
        files
            .iter()
            .any(|f| f.ends_with("crates/wasiverse-catalog/manuals/jq.txt")),
        "the scan must read the manuals"
    );
    let violations = scan_violations(&root, &files, &forbidden);
    assert!(
        violations.is_empty(),
        "workspace hygiene violations:\n{}",
        violations.join("\n")
    );
}

#[test]
fn a_citation_in_any_of_its_forms_fails_the_scan_in_every_scanned_folder() {
    let tree = tempfile::tempdir().expect("temporary tree");
    let planted = [
        ("guests/demo/build.sh", "# The flags (Decision 6)."),
        (
            "recipes/wasi-demo.cross",
            "# Static archives (spec 037, step 57).",
        ),
        ("recipes/demo.pc.in", "# As step 37 builds it (decision 8)."),
        (
            "scripts/steps/demo.sh",
            "# Its second milestone: the sdist.",
        ),
        ("release/demo.py", "# Kept, as question 4 asked."),
        ("tests/test_demo.py", "# Fixed in round 3."),
        ("recipes/a.h", "/* Both of them (specs 044 and 170). */"),
        ("recipes/b.h", "/* The short one, spec 37. */"),
        ("recipes/c.h", "/* As Decision #6 has it. */"),
        ("recipes/d.h", "/* See spec-044. */"),
        ("recipes/e.h", "/* It answers finding #4. */"),
        ("recipes/f.h", "/* Changed in round two. */"),
        ("recipes/NOTES.TXT", "Kept by decision 9."),
        ("conformance/demo.wat", ";; Held since phase 2."),
        (
            ".github/workflows/demo.yml",
            "# The gate the review named F3.",
        ),
        (".github/actions/demo/action.yml", "# Its reason (F-12)."),
        (
            "scripts/demo.py",
            "# Kept since the audit's finding: audit 7.",
        ),
        (
            "recipes/demo.h",
            "/* Through recipes/demo.txt (spec\n * 037): its init name. */",
        ),
    ];
    for (rel, line) in planted {
        let path = tree.path().join(rel);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, format!("{line}\n")).unwrap();
    }
    // Words that look like a citation and are not one.
    let clean = [
        "from sklearn.tree import DecisionTreeClassifier",
        "import orjson  # noqa: F401",
        "content = b\"BT /F1 14 Tf\"",
        "an audit hook sees teardown, and the license check audits every crate",
        "The interpreter starts in two phases; its core phase comes first.",
        "dtype=[(\"a\", \"<i4\"), (\"b\", \"<f8\")]",
        "the decision job reads the plan",
        "a round-trip of two files, and the first phase of two",
        "the WASI specification's preview 1, and a spec's own words",
        "jsonschema-specifications 2025.9.1 has no settings of its own",
    ];
    fs::write(
        tree.path().join("scripts/clean.py"),
        clean.join("\n") + "\n",
    )
    .unwrap();
    let files = collect_scanned_files(tree.path());
    assert_eq!(files.len(), planted.len() + 1, "{files:?}");
    let violations = scan_violations(tree.path(), &files, &[]);
    for (rel, text) in planted {
        let line = text.lines().count();
        assert!(
            violations
                .iter()
                .any(|v| v.starts_with(&format!("{rel}:{line}:"))),
            "{rel} not found in {violations:?}"
        );
    }
    assert_eq!(violations.len(), planted.len(), "{violations:?}");
}

#[test]
fn a_name_planted_in_a_manual_or_an_example_file_fails_the_scan() {
    let root = repo_root();
    let forbidden = load_forbidden_embedders(&root);
    let planted = &forbidden[0];
    let tree = tempfile::tempdir().expect("temporary tree");
    let manuals = tree.path().join("crates/wasiverse-catalog/manuals");
    fs::create_dir_all(manuals.join("examples/data")).unwrap();
    fs::write(
        manuals.join("demo.txt"),
        format!("NAME\n    demo - uses {planted}\n"),
    )
    .unwrap();
    fs::write(
        manuals.join("examples/data/rows.csv"),
        format!("a,{planted}\n"),
    )
    .unwrap();
    fs::write(manuals.join("clean.txt"), "NAME\n    clean\n").unwrap();
    let files = collect_scanned_files(tree.path());
    assert_eq!(files.len(), 3, "{files:?}");
    let violations = scan_violations(tree.path(), &files, &forbidden);
    assert_eq!(violations.len(), 2, "{violations:?}");
    assert!(violations.iter().any(|v| v.contains("manuals/demo.txt:2")));
    assert!(
        violations
            .iter()
            .any(|v| v.contains("examples/data/rows.csv:1"))
    );
}

#[test]
fn a_citation_split_across_lines_or_in_any_file_kind_fails_the_scan() {
    let tree = tempfile::tempdir().expect("temporary tree");
    let planted = [
        ("scripts/wasi-demo", "#!/bin/sh\n# Its wrapper (spike s12)."),
        (
            "scripts/demo_bench.py",
            "\"\"\"Timings for the spike's step 7.\"\"\"",
        ),
        (
            "recipes/patches/README.md",
            "A patch is carried as the rules allow (specification 020).",
        ),
        (
            "recipes/demo_main.c",
            "/* Finalized as CPython's own (the memo's section 8). */",
        ),
        (
            "guests/demo/build.sh",
            "# The flags, as Decision\n# 6 says.",
        ),
        (
            "crates/demo/src/lib.rs",
            "// Kept as the spec\n// 031 says.",
        ),
        (
            "tests/suites/plans/demo.ini",
            "; A plan kept since round\n; 2.",
        ),
        (
            "scripts/demo_doc.py",
            "\"\"\"Kept since phase\n3 of the work.\"\"\"",
        ),
        ("guests/demo/q.sql", "-- As the review finding\n-- 4 says."),
        ("guests/demo/notes.md", "<!-- as question\n4 asked -->"),
        (
            "recipes/demo_rename.h",
            "/* Renamed, as\n * the memo's section 8 says. */",
        ),
    ];
    for (rel, text) in planted {
        let path = tree.path().join(rel);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, format!("{text}\n")).unwrap();
    }
    // Words that look like a citation, alone or across a line break, and are not one.
    let clean = [
        "memory = memoize(f)",
        "# a load spike in the run",
        "# the decision",
        "# job reads the plan",
        "# a round",
        "# trip of 3 bytes",
    ];
    fs::write(
        tree.path().join("scripts/clean_more.py"),
        clean.join("\n") + "\n",
    )
    .unwrap();
    let files = collect_scanned_files(tree.path());
    assert_eq!(files.len(), planted.len() + 1, "{files:?}");
    let violations = scan_violations(tree.path(), &files, &[]);
    for (rel, text) in planted {
        let line = text.lines().count();
        assert!(
            violations
                .iter()
                .any(|v| v.starts_with(&format!("{rel}:{line}:"))),
            "{rel} not found in {violations:?}"
        );
    }
    assert_eq!(violations.len(), planted.len(), "{violations:?}");
}

#[test]
fn a_non_utf8_file_is_scanned_and_not_skipped() {
    let root = repo_root();
    let forbidden = load_forbidden_embedders(&root);
    let planted = &forbidden[0];
    let tree = tempfile::tempdir().expect("temporary tree");

    let citation_path = tree.path().join("scripts/non_utf8_citation.py");
    fs::create_dir_all(citation_path.parent().unwrap()).unwrap();
    fs::write(&citation_path, b"\xff\xfe\n# Fixed in round 3.\n").unwrap();

    let embedder_path = tree.path().join("crates/demo/src/non_utf8_embedder.rs");
    fs::create_dir_all(embedder_path.parent().unwrap()).unwrap();
    let mut embedder_bytes = b"\xff\xfe\n// ".to_vec();
    embedder_bytes.extend_from_slice(planted.as_bytes());
    embedder_bytes.push(b'\n');
    fs::write(&embedder_path, embedder_bytes).unwrap();

    let clean_path = tree.path().join("scripts/non_utf8_clean.py");
    fs::write(&clean_path, b"\xff\xfe\n# clean bytes\n").unwrap();

    let files = collect_scanned_files(tree.path());
    assert_eq!(files.len(), 3, "{files:?}");
    let violations = scan_violations(tree.path(), &files, &forbidden);
    assert_eq!(violations.len(), 2, "{violations:?}");
    assert!(
        violations
            .iter()
            .any(|v| v.starts_with("scripts/non_utf8_citation.py:2:"))
    );
    assert!(
        violations
            .iter()
            .any(|v| v.starts_with("crates/demo/src/non_utf8_embedder.rs:2:"))
    );
}
