use wasiverse::results::{DisplayData, Results};
use wasiverse::{RunOptions, Wasiverse};

const CODE: &str = r#"
import pandas as pd

sales = pd.Series({"east": 165, "west": 80})
sales.sum()
"#;

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    // keep the value of the last expression
    let mut opts = RunOptions::default();
    opts.results = Results::Values;
    let done = wv.run("python", &["-c", CODE], opts)?;
    if let Some(value) = &done.value
        && let Some(DisplayData::Text(text)) = value.get("text/plain")
    {
        println!("{text}");
    }
    Ok(())
}
