#![forbid(unsafe_code)]
//! Repository hygiene checks for the Rust workspace (`crates/`, `manifests/`, `examples/`) and the
//! build that makes the programs (`guests/`, `recipes/`, `scripts/`):
//! enforces embedder neutrality (the names in `crates/embedders.list`) and keeps internal
//! archive citations out of production code and comments, the program manuals and their
//! example files.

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
            || matches!(
                path.extension().and_then(|e| e.to_str()),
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

fn contains_archive_citation(line: &str) -> Option<&'static str> {
    let lower = line.to_lowercase();
    if lower.contains("context/") {
        return Some("context/ path");
    }
    if lower.contains("constitution") {
        return Some("constitution reference");
    }
    for prefix in ["spec ", "specification ", "finding ", "review "] {
        let mut rest = lower.as_str();
        while let Some(idx) = rest.find(prefix) {
            let after = &rest[idx + prefix.len()..];
            let min_digits = if prefix == "finding " || prefix == "review " {
                1
            } else {
                3
            };
            if after.len() >= min_digits
                && after.as_bytes()[..min_digits]
                    .iter()
                    .all(u8::is_ascii_digit)
            {
                return Some("numbered specification/review citation");
            }
            rest = after;
        }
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
// code come from them, and their comments follow the same rule.
const SCANNED_DIRS: [&str; 10] = [
    "crates",
    "manifests",
    "examples",
    "fuzz",
    "python",
    "tests_wasiverse",
    "conformance",
    "guests",
    "recipes",
    "scripts",
];

fn collect_scanned_files(root: &Path) -> Vec<PathBuf> {
    let mut files = Vec::new();
    for subdir in SCANNED_DIRS {
        collect_source_files(root, &root.join(subdir), &mut files);
    }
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
        let Ok(content) = fs::read_to_string(path) else {
            continue;
        };
        let rel = path.strip_prefix(root).unwrap_or(path);
        let is_patch = rel.extension().and_then(|e| e.to_str()) == Some("patch");
        // A violation names its file with forward slashes on every system, so the report reads
        // the same wherever the scan runs.
        let shown = rel.to_string_lossy().replace('\\', "/");
        for (idx, line) in content.lines().enumerate() {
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
            if let Some(reason) = contains_archive_citation(line) {
                violations.push(format!("{shown}:{line_no}: {reason}"));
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
