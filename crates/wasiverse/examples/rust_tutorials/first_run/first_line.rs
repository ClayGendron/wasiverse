use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    // fetch Python once, then run one line of it
    wv.download(&["python"])?;
    let done = wv.run("python", &["-c", "print(6 * 7)"], RunOptions::default())?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    println!("exit code: {:?}", done.exit_code);
    Ok(())
}
