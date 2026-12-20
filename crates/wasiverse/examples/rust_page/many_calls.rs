use std::sync::Mutex;
use std::thread;

use wasiverse::{RunOptions, Wasiverse};

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    // twenty requests, and at most four programs run at once
    let requests = Mutex::new(0..20);
    let answers = Mutex::new(vec![String::new(); 20]);
    let worker = || -> Result<(), wasiverse::Error> {
        loop {
            let next = requests.lock().unwrap().next();
            let Some(n) = next else { return Ok(()) };
            let code = format!("print({n} * {n})");
            let opts = RunOptions {
                max_memory_bytes: Some(256 << 20),
                ..RunOptions::default()
            };
            let done = wv.run("python", &["-c", &code], opts)?;
            answers.lock().unwrap()[n] = String::from_utf8_lossy(&done.stdout).trim().to_string();
        }
    };
    thread::scope(|s| {
        let workers: Vec<_> = (0..4).map(|_| s.spawn(worker)).collect();
        workers.into_iter().try_for_each(|w| w.join().unwrap())
    })?;
    let answers = answers.into_inner().unwrap();
    println!("{} answers, the last {}", answers.len(), answers[19]);
    Ok(())
}
