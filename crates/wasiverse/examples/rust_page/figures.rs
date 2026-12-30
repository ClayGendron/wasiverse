use wasiverse::results::{DisplayData, Results};
use wasiverse::{RunOptions, Wasiverse};

const CODE: &str = r#"
import matplotlib.pyplot as plt

plt.bar(["east", "west"], [165, 80])
plt.title("Sales by region")
plt.show()
"#;

fn main() -> Result<(), wasiverse::Error> {
    let wv = Wasiverse::with_options(page_options())?;
    let mut opts = RunOptions::default();
    opts.results = Results::Figures;
    let done = wv.run("python", &["-c", CODE], opts)?;
    for display in &done.displays {
        if let Some(DisplayData::Bytes(png)) = display.get("image/png") {
            std::fs::write("sales.png", png)?;
            println!("saved sales.png, {} figure in all", done.displays.len());
        }
    }
    Ok(())
}
