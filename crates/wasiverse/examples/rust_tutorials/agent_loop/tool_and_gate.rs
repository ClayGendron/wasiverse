use serde_json::json;
use wasiverse::tools::Value;
use wasiverse::{Error, Gate, Tool, ToolCall};

// the data the model works on
const INVOICES: &str = "customer,amount,days_late\nAcme,1200,45\nBirch,800,0\nCedar,300,12\n";

fn send_reminder() -> Result<Tool, Error> {
    let schema = json!({
        "type": "object",
        "properties": {
            "customer": {"type": "string", "description": "The customer's name."},
            "amount": {"type": "integer", "description": "The amount owed."},
        },
        "required": ["customer", "amount"],
    });
    let about = "Send a payment reminder.";
    Tool::new("send_reminder", about, schema, |args: Value| {
        let customer = args["customer"].as_str().unwrap_or_default();
        Ok(Value::from(format!("reminder sent to {customer}").as_str()))
    })
}

// a person approves any reminder over 1,000
fn gate() -> Gate {
    Gate::new(|call: &ToolCall| {
        if call.arguments["amount"].as_i64().unwrap_or(0) > 1000 {
            let message = "reminders over 1,000 need a person to approve them".to_string();
            return Err(Error::ToolDenied { message });
        }
        Ok(true)
    })
}
