//! Each set of words that tells a caller how a run, a session, or a write ended has one home on
//! the pages: a table whose first column lists each word. The table holds every word the
//! library's enum gives, and no other. A row whose first cell is not one word in backticks, such
//! as "A trap's text", stands for a case that carries text.

use std::collections::BTreeSet;
use std::path::Path;
use wasiverse::{
    Cache, RefusedAt, RefusedCause, RunOptions, SessionEnd, ShutdownOutcome, StopReason,
    UnknownWord, Wasiverse, WasiverseOptions,
};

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

/// A trap is made by the library, as the program stops, and a caller only reads it: the arm that
/// names it ends with `..`, so its fields can grow.
#[test]
fn a_case_that_carries_text_is_not_a_word() {
    let store = tempfile::TempDir::new().unwrap();
    let wv = Wasiverse::with_options({
        let mut o = WasiverseOptions::default();
        o.store = Some(store.path().to_path_buf());
        o.cache = Cache::Off;
        o
    })
    .unwrap();
    let wasm = wat::parse_file(
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../conformance/fixtures/trap_unreachable.wat"),
    )
    .unwrap();
    let done = wv
        .run_wasm(&wasm, &["trap"], RunOptions::default())
        .unwrap();
    let stop = done.stopped.expect("the trap stopped the program");
    let message = match &stop {
        StopReason::Trap { message, .. } => message.clone(),
        other => panic!("not a trap: {other:?}"),
    };
    assert_eq!(message, "wasm `unreachable` instruction executed");
    assert_eq!(stop.as_str(), message);
    assert_eq!(stop.to_string(), message);
    assert!(!StopReason::ALL.contains(&stop));
    let carried = SessionEnd::Stopped(stop);
    assert_eq!(carried.as_str(), message);
    assert_eq!(carried.to_string(), message);
    assert!(!SessionEnd::ALL.contains(&carried));
}

/// Each word parses back to the case that gave it, and to that case alone.
fn round_trips<T>(all: &[T], word: impl Fn(&T) -> &str)
where
    T: std::str::FromStr<Err = UnknownWord> + PartialEq + std::fmt::Debug,
{
    for case in all {
        assert_eq!(word(case).parse::<T>().as_ref(), Ok(case), "{case:?}");
    }
}

/// `text` is no word of `set`, and the refusal names both.
fn refused<T>(set: &str, text: &str)
where
    T: std::str::FromStr<Err = UnknownWord> + std::fmt::Debug,
{
    let err = text.parse::<T>().unwrap_err();
    assert_eq!((err.set, err.word.as_str()), (set, text));
    assert_eq!(err.to_string(), format!("{text:?} is not a word of {set}"));
}

#[test]
fn each_word_parses_back_to_its_case() {
    round_trips(StopReason::ALL, StopReason::as_str);
    round_trips(SessionEnd::ALL, SessionEnd::as_str);
    round_trips(ShutdownOutcome::ALL, ShutdownOutcome::as_str);
    round_trips(RefusedAt::ALL, RefusedAt::as_str);
    round_trips(RefusedCause::ALL, RefusedCause::as_str);
    // A session stopped with a turn gives the stop's word, and that word parses back to it.
    let stopped: Vec<SessionEnd> = StopReason::ALL
        .iter()
        .cloned()
        .map(SessionEnd::Stopped)
        .collect();
    round_trips(&stopped, SessionEnd::as_str);
}

#[test]
fn any_other_text_is_refused_by_name() {
    for text in ["", "bogus", "Timeout", " timeout", "exited"] {
        refused::<StopReason>("StopReason", text);
        refused::<SessionEnd>("SessionEnd", text);
        refused::<ShutdownOutcome>("ShutdownOutcome", text);
        refused::<RefusedAt>("RefusedAt", text);
        refused::<RefusedCause>("RefusedCause", text);
    }
    // The text a trap or a working directory carries can be anything, so it is not parsed.
    refused::<StopReason>("StopReason", "stack overflow");
    refused::<SessionEnd>("SessionEnd", "stack overflow");
    let line = "wasiverse: cannot enter working directory /work/nowhere: No such file or directory";
    refused::<SessionEnd>("SessionEnd", line);
    // A set's word is none of another's.
    refused::<StopReason>("StopReason", "closed");
    refused::<ShutdownOutcome>("ShutdownOutcome", "timeout");
}
