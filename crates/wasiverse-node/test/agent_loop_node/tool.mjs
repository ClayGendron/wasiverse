import { mkdirSync, writeFileSync } from "node:fs";
import { ToolDenied, tool } from "wasiverse";

// the data the model works on
mkdirSync("data", { recursive: true });
writeFileSync(
  "data/invoices.csv",
  "customer,amount,days_late\nAcme,1200,45\nBirch,800,0\nCedar,300,12\n"
);

const sendReminder = tool({
  name: "send_reminder",
  description: "Send a payment reminder.",
  inputSchema: {
    type: "object",
    properties: {
      customer: { type: "string", description: "The customer's name." },
      amount: { type: "integer", description: "The amount owed." },
    },
    required: ["customer", "amount"],
  },
  fn: ({ customer }) => `reminder sent to ${customer}`,
});

// a person approves any reminder over 1,000
function gate(call) {
  if (call.arguments.amount > 1000) {
    throw new ToolDenied("reminders over 1,000 need a person to approve them");
  }
  return true;
}
