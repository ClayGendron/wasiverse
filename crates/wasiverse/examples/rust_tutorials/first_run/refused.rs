use wasiverse::{Grant, RunOptions, Wasiverse};

const CODE: &str = r#"
try:
    open("/data/sales.csv", "a").write("north,90\n")
except OSError as error:
    print("refused:", type(error).__name__)
print(open("/data/sales.csv").read(), end="")
"#;

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    // the same folder as before, still read-only
    let opts = RunOptions {
        grants: vec![Grant::read_only("data", "/data")],
        ..RunOptions::default()
    };
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
