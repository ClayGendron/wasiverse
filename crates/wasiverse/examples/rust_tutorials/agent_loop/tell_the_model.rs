use wasiverse::Wasiverse;

const HOW_IT_WORKS: &str = "Answer by writing Python. Each message you send runs as one turn.
You read what it printed. Variables carry from turn to turn.
The invoices are in /data/invoices.csv. There is no network.
Call a tool as tools.<name>(...) after `from host import tools`.";

fn tell_the_model(wv: &Wasiverse) -> Result<String, Error> {
    let tool = serde_json::Value::from(send_reminder()?.descriptor());
    let packages: Vec<String> = wv
        .packages("python")?
        .iter()
        .map(|p| p.to_string())
        .collect();
    let system = [
        HOW_IT_WORKS.to_string(),
        format!("Tools you can call:\n{tool:#}"),
        format!("Packages you can import:\n{}", packages.join("\n")),
    ]
    .join("\n\n");
    // the first lines of what the model reads
    for line in system.lines().take(30) {
        println!("{line}");
    }
    Ok(system)
}
