use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    let code = "import sys\nfor line in sys.stdin:\n    print(line.strip().upper())";
    // give the program lines on standard input
    let mut opts = RunOptions::default();
    opts.stdin = b"east\nwest\n".to_vec();
    let done = wv.run("python", &["-c", code], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
