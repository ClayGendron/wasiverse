use serde_json::json;
use wasiverse::tools::Value;
use wasiverse::{RunOptions, Tool, Wasiverse};

const CODE: &str = r#"
from host import tools

overdue = [row for row in tools.list_invoices("EMEA") if row["overdue"]]
print(len(overdue), "overdue,", sum(row["amount"] for row in overdue), "owed")
"#;

fn main() -> Result<(), wasiverse::Error> {
    let invoices = json!([
        {"region": "EMEA", "amount": 1200, "overdue": true},
        {"region": "EMEA", "amount": 800, "overdue": false},
        {"region": "APAC", "amount": 450, "overdue": true},
        {"region": "EMEA", "amount": 300, "overdue": true},
    ]);
    let region = r#"The region's name, such as "EMEA"."#;
    let schema = json!({
        "type": "object",
        "properties": {
            "region": {"type": "string", "description": region},
        },
        "required": ["region"],
    });
    // the program sees this tool's name, description, and schema
    let about = "List the invoices of a region.";
    let list_invoices = Tool::new("list_invoices", about, schema, move |args: Value| {
        let region = args["region"].as_str().unwrap_or_default();
        let rows = invoices.as_array().into_iter().flatten();
        let found: Vec<_> = rows.filter(|row| row["region"] == region).collect();
        Ok(Value::from(json!(found)))
    })?;

    // the program can call only the tools passed here
    let wv = Wasiverse::with_options(page_options())?;
    let mut opts = RunOptions::default();
    opts.tools = vec![list_invoices];
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
