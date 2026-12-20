use std::time::Duration;

use wasiverse::{Grant, Session, SessionOptions};

fn new_session(wv: &Wasiverse) -> Result<Session, Error> {
    let mut opts = SessionOptions::default();
    opts.grants = vec![Grant::read_only("data", "/data")];
    opts.tools = vec![send_reminder()?];
    opts.gate = Some(gate());
    opts.timeout = Some(Some(Duration::from_secs(30)));
    opts.max_fuel = Some(8_000_000_000);
    opts.max_memory_bytes = Some(512 << 20);
    opts.max_output_bytes = Some(20_000);
    wv.open_session("python", opts)
}
