//! Each set of words that tells a caller how a run, a session, or a write ended has one home on
//! the pages: a table whose first column lists each word. The table holds every word the
//! library's enum gives, and no other. A row whose first cell is not one word in backticks, such
//! as "A trap's text", stands for a case that carries text.

use std::collections::BTreeSet;
use std::path::Path;
use wasiverse::{RefusedAt, RefusedCause, SessionEnd, ShutdownOutcome, StopReason};

/// The home of each set: the page, and the first cell of its table's header.
const HOMES: [(&str, &str); 5] = [
    ("results.md", "`stopped`"),
    ("results.md", "`reason`"),
    ("results.md", "`shutdown_outcome`"),
    ("sandbox.md", "`at`"),
    ("sandbox.md", "`cause`"),
];

fn words<T>(all: &[T], word: impl Fn(&T) -> &str) -> BTreeSet<String> {
    all.iter().map(|w| word(w).to_string()).collect()
}

/// The words in the first column of the one table on `page` whose header begins with `key`.
fn table_words(page: &str, key: &str) -> BTreeSet<String> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../docs")
        .join(page);
    let text = std::fs::read_to_string(&path).unwrap_or_else(|e| panic!("{path:?}: {e}"));
    let lines: Vec<&str> = text.lines().collect();
    let header = format!("| {key} |");
    let starts: Vec<usize> = (0..lines.len())
        .filter(|&i| {
            // A header is the line above a table's rule. A row of another table that names the
            // same word, such as the result's `stopped` field, is not one.
            lines[i].starts_with(&header) && lines.get(i + 1).is_some_and(|l| l.starts_with("|---"))
        })
        .collect();
    assert_eq!(starts.len(), 1, "{page} has one table headed {key}");
    lines[starts[0] + 2..]
        .iter()
        .take_while(|line| line.starts_with('|'))
        .filter_map(|line| {
            let cell = line.split('|').nth(1)?.trim();
            let word = cell.strip_prefix('`')?.strip_suffix('`')?;
            if word.contains('`') {
                return None;
            }
            let word = word
                .strip_prefix('"')
                .and_then(|w| w.strip_suffix('"'))
                .unwrap_or(word);
            Some(word.to_string())
        })
        .collect()
}

#[test]
fn each_table_of_ending_words_holds_the_words_the_library_gives() {
    let sets = [
        words(StopReason::ALL, StopReason::as_str),
        words(SessionEnd::ALL, SessionEnd::as_str),
        words(ShutdownOutcome::ALL, ShutdownOutcome::as_str),
        words(RefusedAt::ALL, RefusedAt::as_str),
        words(RefusedCause::ALL, RefusedCause::as_str),
    ];
    let mut wrong = Vec::new();
    for ((page, key), code) in HOMES.iter().zip(sets) {
        let listed = table_words(page, key);
        for word in listed.difference(&code) {
            wrong.push(format!(
                "{page} {key}: `{word}` is on the page and not in the code"
            ));
        }
        for word in code.difference(&listed) {
            wrong.push(format!(
                "{page} {key}: `{word}` is in the code and not on the page"
            ));
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

#[test]
fn a_case_that_carries_text_is_not_a_word() {
    assert!(
        StopReason::ALL
            .iter()
            .all(|w| !matches!(w, StopReason::Trap(_)))
    );
    let carried = SessionEnd::Stopped(StopReason::Trap("stack overflow".to_string()));
    assert_eq!(carried.as_str(), "stack overflow");
    assert_eq!(carried.to_string(), "stack overflow");
    assert!(!SessionEnd::ALL.contains(&carried));
}
