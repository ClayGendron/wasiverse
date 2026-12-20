use wasiverse::{Determinism, RunOptions, Wasiverse};

const CODE: &str = "import random, time\nprint(random.random(), time.time())";

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    // two runs with one seed draw the same numbers and read the same clock
    let seed = [7u8; 32];
    let mut printed = Vec::new();
    for _ in 0..2 {
        let opts = RunOptions {
            determinism: Determinism::deterministic(seed),
            ..RunOptions::default()
        };
        printed.push(wv.run("python", &["-c", CODE], opts)?.stdout);
    }
    println!("{}", printed[0] == printed[1]);
    Ok(())
}
