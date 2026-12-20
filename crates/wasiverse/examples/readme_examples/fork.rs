use wasiverse::{SessionOptions, TurnOptions, Wasiverse};

const SETUP: &str = "
import numpy as np
import pandas as pd

sales = pd.Series({'east': 165, 'west': 80, 'north': 45})
";

fn main() -> Result<(), wasiverse::Error> {
    // load once, then keep the snapshot
    let wv = Wasiverse::with_options(page_options())?;
    let base = wv.open_session("python", SessionOptions::default())?;
    let loaded = base.run(SETUP, TurnOptions::default())?;
    let snapshot = base.snapshot()?;
    base.close();

    let millions = |fuel: Option<u64>| fuel.unwrap_or_default() as f64 / 1e6;
    println!(
        "load {:>7.1} million instructions",
        millions(loaded.fuel_used)
    );

    // each fork sets one region to zero and prints the new total
    for region in ["east", "west"] {
        let mut opts = SessionOptions::default();
        opts.snapshot = Some(snapshot.clone());
        let fork = wv.open_session("python", opts)?;
        let code = format!("sales['{region}'] = 0\nprint(sales.sum())");
        let done = fork.run(&code, TurnOptions::default())?;
        fork.close();
        let used = format!("{:>7.1} million instructions", millions(done.fuel_used));
        println!(
            "fork {used} {}",
            String::from_utf8_lossy(&done.stdout).trim()
        );
    }
    Ok(())
}
