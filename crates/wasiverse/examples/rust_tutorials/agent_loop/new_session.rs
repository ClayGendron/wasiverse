use std::time::Duration;

use wasiverse::{Grant, Session, SessionOptions};

fn new_session(wv: &Wasiverse) -> Result<Session, Error> {
    let opts = SessionOptions {
        grants: vec![Grant::read_only("data", "/data")],
        tools: vec![send_reminder()?],
        gate: Some(gate()),
        timeout: Some(Some(Duration::from_secs(30))),
        max_fuel: Some(8_000_000_000),
        max_memory_bytes: Some(512 << 20),
        max_output_bytes: Some(20_000),
        ..SessionOptions::default()
    };
    wv.open_session("python", opts)
}
