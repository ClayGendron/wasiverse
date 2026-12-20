use serde_json::json;
use wasiverse::tools::Value;
use wasiverse::{Error, Gate, RunOptions, Tool, ToolCall, Wasiverse};

const CODE: &str = r#"
from host import ToolDenied, tools

for amount in [300, 1200]:
    try:
        print(tools.send_reminder("ap@acme.example", amount))
    except ToolDenied as error:
        print("held", amount, "-", error)
"#;

const HELD: &str = "reminders over 1,000 need a person to approve them";

fn main() -> Result<(), wasiverse::Error> {
    let schema = json!({
        "type": "object",
        "properties": {"email": {"type": "string"}, "amount": {"type": "integer"}},
        "required": ["email", "amount"],
    });
    let about = "Send a payment reminder.";
    let send = Tool::new("send_reminder", about, schema, |_args: Value| {
        Ok(Value::from(json!("sent")))
    })?;
    // a person approves any reminder over 1,000
    let gate = Gate::new(|call: &ToolCall| {
        if call.arguments["amount"].as_i64().unwrap_or(0) > 1000 {
            let message = HELD.to_string();
            return Err(Error::ToolDenied { message });
        }
        Ok(true)
    });
    let wv = Wasiverse::with_options(page_options())?;
    let mut opts = RunOptions::default();
    opts.tools = vec![send];
    opts.gate = Some(gate);
    let done = wv.run("python", &["-c", CODE], opts)?;
    print!("{}", String::from_utf8_lossy(&done.stdout));
    Ok(())
}
