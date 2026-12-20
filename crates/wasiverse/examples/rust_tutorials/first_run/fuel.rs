use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    // a loop that never ends, stopped after a billion instructions
    let mut opts = RunOptions::default();
    opts.max_fuel = Some(1_000_000_000);
    let done = wv.run("python", &["-c", "while True: pass"], opts)?;
    println!("stopped: {:?}", done.stopped);
    println!("exit code: {:?}", done.exit_code);
    Ok(())
}
