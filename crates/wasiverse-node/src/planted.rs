#![deny(unsafe_code)]
//! A panic or a wait a check plants, to see that neither ends the process. Without the
//! `test-panic` feature nothing is planted and [`planted`] does nothing.

/// Panic here, or wait, when a check planted that at `at`, once.
pub fn planted(at: &str) {
    #[cfg(feature = "test-panic")]
    {
        let mut slot = PLANTED
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if let Some((_, wait)) = slot.take_if(|(place, _)| place == at) {
            drop(slot);
            match wait {
                Some(wait) => std::thread::sleep(wait),
                None => panic!("a panic planted at {at}"),
            }
        }
    }
    #[cfg(not(feature = "test-panic"))]
    let _ = at;
}

#[cfg(feature = "test-panic")]
static PLANTED: std::sync::Mutex<Option<(String, Option<std::time::Duration>)>> =
    std::sync::Mutex::new(None);

/// Make the next call that reaches `at` panic: `start`, `step` for a run's or a turn's step, or
/// `answer` for a turn's answer.
/// Only JavaScript calls it, so a Rust test build has no use for it.
#[cfg(all(feature = "test-panic", not(test)))]
#[napi_derive::napi(catch_unwind)]
pub fn plant_panic(at: String) {
    *PLANTED
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = Some((at, None));
}

/// Make the next call that reaches `at` wait there for `ms`, as a long compile would.
#[cfg(all(feature = "test-panic", not(test)))]
#[napi_derive::napi(catch_unwind)]
pub fn plant_wait(at: String, ms: u32) {
    let wait = std::time::Duration::from_millis(ms.into());
    *PLANTED
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = Some((at, Some(wait)));
}
