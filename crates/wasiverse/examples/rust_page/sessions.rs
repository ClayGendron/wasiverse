use std::path::Path;
use std::time::Duration;

use wasiverse::{SessionOptions, Snapshot, TurnOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    // load once, keep the snapshot in a file, then start each session from it
    let base = wv.open_session("python", SessionOptions::default())?;
    let setup = "import pandas as pd\nsales = pd.Series({'east': 165, 'west': 80})";
    base.run(setup, TurnOptions::default())?;
    base.snapshot()?.save(Path::new("sales.snapshot"))?;
    base.close();

    let snapshot = Snapshot::load(Path::new("sales.snapshot"))?;
    let mut fork = SessionOptions::default();
    fork.snapshot = Some(snapshot);
    let session = wv.open_session("python", fork)?;
    // this turn's own time limit
    let turn = TurnOptions::default().timeout(Duration::from_secs(5));
    let done = session.run("sales.sum()", turn)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
