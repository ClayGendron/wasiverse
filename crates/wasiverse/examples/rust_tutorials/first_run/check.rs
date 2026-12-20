use wasiverse::{Completed, RunOptions, Wasiverse};

// a run went well when no limit stopped it, it exited 0, and none of its output was cut
fn went_well(done: &Completed) -> bool {
    done.stopped.is_none() && done.exit_code == Some(0) && done.truncated.is_empty()
}

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    let fine = wv.run("python", &["-c", "print('done')"], RunOptions::default())?;
    let raised = wv.run("python", &["-c", "1 / 0"], RunOptions::default())?;
    let small = RunOptions {
        max_output_bytes: Some(100),
        ..RunOptions::default()
    };
    let cut = wv.run("python", &["-c", "print('x' * 1000)"], small)?;
    for (name, done) in [("fine", &fine), ("raised", &raised), ("cut", &cut)] {
        let (stopped, code, truncated) = (&done.stopped, done.exit_code, &done.truncated);
        println!(
            "{name}: {} {stopped:?} {code:?} {truncated:?}",
            went_well(done)
        );
    }
    Ok(())
}
