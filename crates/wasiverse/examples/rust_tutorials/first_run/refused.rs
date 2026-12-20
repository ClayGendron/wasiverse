use wasiverse::{Grant, RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    // a write to a read-only folder, and a file no grant holds
    for line in ["open('/data/sales.csv', 'w')", "open('/etc/passwd')"] {
        let opts = RunOptions {
            grants: vec![Grant::read_only("data", "/data")],
            ..RunOptions::default()
        };
        let done = wv.run("python", &["-c", line], opts)?;
        let stderr = String::from_utf8_lossy(&done.stderr);
        println!("{}", stderr.trim().lines().last().unwrap_or_default());
    }
    Ok(())
}
