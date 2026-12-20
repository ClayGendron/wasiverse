#![deny(unsafe_code)]
//! A panic a check plants, to see that a panic in the addon never ends the process. Without the
//! `test-panic` feature nothing is planted and [`planted`] does nothing.

/// Panic here when a check planted a panic at `at`, once.
pub fn planted(at: &str) {
    #[cfg(feature = "test-panic")]
    {
        let mut slot = PLANTED
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if slot.as_deref() == Some(at) {
            *slot = None;
            drop(slot);
            panic!("a panic planted at {at}");
        }
    }
    #[cfg(not(feature = "test-panic"))]
    let _ = at;
}

#[cfg(feature = "test-panic")]
static PLANTED: std::sync::Mutex<Option<String>> = std::sync::Mutex::new(None);

/// Make the next call that reaches `at` panic: `start`, `step` for a run's or a turn's step, or
/// `answer` for a turn's answer.
/// Only JavaScript calls it, so a Rust test build has no use for it.
#[cfg(all(feature = "test-panic", not(test)))]
#[napi_derive::napi(catch_unwind)]
pub fn plant_panic(at: String) {
    *PLANTED
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(at);
}
