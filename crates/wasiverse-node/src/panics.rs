#![deny(unsafe_code)]
//! What a panic in the addon says, and where. A panic a barrier turns into an error is told by
//! that error alone, so a server's log holds no second copy of it. Any other panic is printed
//! as Rust prints it.

use crate::convert::coded_error;
use napi::Result;
use std::any::Any;
use std::cell::{Cell, RefCell};
use std::panic::{AssertUnwindSafe, PanicHookInfo, catch_unwind};
use std::sync::Once;

thread_local! {
    /// Whether every panic on this thread becomes an error, as on a JavaScript thread and on a
    /// worker.
    static CAUGHT: Cell<bool> = const { Cell::new(false) };
    /// The last panic not printed here, for the report of an end no barrier can stop.
    static UNSAID: RefCell<Option<String>> = const { RefCell::new(None) };
}

/// Keep each panic on this thread, now and later, for the error it becomes. The first call sets
/// the hook, which is this addon's alone.
pub fn keep_for_errors() {
    static HOOK: Once = Once::new();
    HOOK.call_once(|| {
        let print = std::panic::take_hook();
        std::panic::set_hook(Box::new(move |info| {
            if !CAUGHT.get() {
                return print(info);
            }
            let text = panic_text(info.payload());
            if !ends_the_process(&text) {
                UNSAID.set(Some(said_where(&text, info)));
                return;
            }
            if let Some(first) = UNSAID.take() {
                eprintln!("wasiverse: {first}");
            }
            print(info);
        }));
    });
    CAUGHT.set(true);
}

fn said_where(text: &str, info: &PanicHookInfo<'_>) -> String {
    match info.location() {
        Some(at) => format!("a panic at {at}: {text}"),
        None => format!("a panic: {text}"),
    }
}

/// Whether a panic that says `text` ends the process whatever would catch it: one that leaves a
/// destructor as another panic unwinds or a function that cannot unwind, or a broken rule of
/// unsafe code. The runtime says so in these words alone.
fn ends_the_process(text: &str) -> bool {
    text.starts_with("panic in a ") || text.starts_with("unsafe precondition(s) violated")
}

/// What a panic said, from its payload.
pub fn panic_text(payload: &(dyn Any + Send)) -> String {
    match (
        payload.downcast_ref::<String>(),
        payload.downcast_ref::<&str>(),
    ) {
        (Some(text), _) => text.clone(),
        (_, Some(text)) => (*text).to_string(),
        _ => "a panic".to_string(),
    }
}

/// Run `f`, a panic in it an error with the library's code for any other failure. A task off
/// JavaScript's thread has no barrier of Node-API's own, and a panic there would end the process.
pub fn barrier<R>(f: impl FnOnce() -> Result<R>) -> Result<R> {
    let kept = CAUGHT.get();
    keep_for_errors();
    let out = catch_unwind(AssertUnwindSafe(f)).unwrap_or_else(|payload| {
        Err(coded_error(
            "ERR_WASIVERSE_RUNTIME",
            format!("an internal error: {}", panic_text(&*payload)),
        ))
    });
    // The thread is another library's, which may run other work of this addon's on it.
    CAUGHT.set(kept);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_barrier_keeps_its_panic_for_its_error_and_leaves_the_thread_as_it_was() {
        assert!(!CAUGHT.get());
        let err = barrier::<()>(|| panic!("a check's own")).unwrap_err();
        assert!(
            err.reason.ends_with("an internal error: a check's own"),
            "{}",
            err.reason
        );
        assert!(!CAUGHT.get());
        let kept = UNSAID.take().unwrap();
        assert!(
            kept.contains("panics.rs") && kept.ends_with("a check's own"),
            "{kept}"
        );
    }

    /// The words are the runtime's, held here to those of the toolchain that builds the addon.
    #[test]
    fn an_end_no_barrier_stops_is_told_from_a_panic_one_does() {
        assert!(ends_the_process("panic in a destructor during cleanup"));
        assert!(ends_the_process("panic in a function that cannot unwind"));
        assert!(!ends_the_process("a panic planted at step"));
    }
}
