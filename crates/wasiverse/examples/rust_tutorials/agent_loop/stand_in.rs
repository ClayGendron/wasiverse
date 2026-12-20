// code a model might write, one piece per turn
const SCRIPT: [&str; 4] = [
    "import pandas as pd\ninvoices = pd.read_csv('/data/invoices.csv')\nprint(invoices)",
    "late = invoices[invoices.overdue]\nprint(late)",
    "day = 0\nwhile invoices.days_late.max() > 0:\n    day += 1",
    "import pandas as pd
from host import ToolDenied, tools

invoices = pd.read_csv('/data/invoices.csv')
for row in invoices[invoices.days_late > 0].itertuples():
    try:
        print(tools.send_reminder(customer=row.customer, amount=row.amount))
    except ToolDenied:
        pass
",
];

struct Message {
    role: &'static str,
    content: String,
}

// replace this with a call to your model
fn ask_model(messages: &[Message]) -> String {
    let sent = messages.iter().filter(|m| m.role == "assistant").count();
    SCRIPT[sent].to_string()
}
