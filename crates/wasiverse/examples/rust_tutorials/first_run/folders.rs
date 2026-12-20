use wasiverse::{Grant, RunOptions, Wasiverse};

const CODE: &str = r#"
import csv
rows = list(csv.DictReader(open("/data/sales.csv")))
total = sum(int(row["amount"]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print("total", total)
"#;

fn main() -> Result<(), wasiverse::Error> {
    // a file to read, and a folder to write in
    std::fs::create_dir_all("data")?;
    std::fs::write("data/sales.csv", "region,amount\neast,165\nwest,80\n")?;
    std::fs::create_dir_all("out")?;

    let wv = Wasiverse::with_options(page_options())?;
    let opts = RunOptions {
        grants: vec![
            Grant::read_only("data", "/data"),
            Grant::writable("out", "/out"),
        ],
        ..RunOptions::default()
    };
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    println!(
        "out/total.txt holds {}",
        std::fs::read_to_string("out/total.txt")?
    );
    Ok(())
}
