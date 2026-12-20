use std::fs;

use wasiverse::{Grant, RunOptions, Wasiverse};

const CODE: &str = r#"
import urllib.request

def attempt(label, action):
    try:
        action()
        print(label, "-> allowed")
    except OSError as error:
        print(label, "->", type(error).__name__)

attempt("read /data", lambda: open("/data/sales.csv").read())
attempt("write /data", lambda: open("/data/sales.csv", "w"))
attempt("write /out", lambda: open("/out/report.txt", "w").write("done"))
attempt("read /etc/passwd", lambda: open("/etc/passwd").read())
attempt("open a URL", lambda: urllib.request.urlopen("https://example.com"))
"#;

fn main() -> Result<(), wasiverse::Error> {
    // make one folder to read from and one to write to
    fs::create_dir_all("data")?;
    fs::write("data/sales.csv", "region,amount\neast,120\n")?;
    fs::create_dir_all("out")?;

    // data is read-only, out is writable
    let grants = vec![
        Grant::read_only("data", "/data"),
        Grant::writable("out", "/out"),
    ];
    let wv = Wasiverse::with_options(page_options())?;
    let mut opts = RunOptions::default();
    opts.grants = grants;
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
