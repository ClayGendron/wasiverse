use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    // fetch Python once and check each file against its pin
    wv.download(&["python"])?;
    let done = wv.run("python", &["-c", "print(6 * 7)"], RunOptions::default())?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
