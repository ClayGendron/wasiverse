function reply(done) {
  const lines = [];
  if (done.stopped !== null) lines.push(`stopped by a limit: ${done.stopped}`);
  else lines.push(`exit status ${done.exitCode}`);
  for (const name of ["stdout", "stderr"]) {
    const text = done[name].toString().trimEnd();
    if (text) lines.push(`${name}:\n${text}`);
    if (done.truncated.includes(name)) lines.push(`${name} was cut at 20,000 bytes`);
  }
  for (const call of done.tools.outcomes) {
    if (call.outcome !== "denied") continue;
    lines.push(`${call.tool} was denied: ${call.message}`);
  }
  return lines.join("\n");
}

const messages = [
  { role: "system", content: system },
  { role: "user", content: "Remind every customer who is late." },
];

async function takeTurn() {
  const code = askModel(messages);
  messages.push({ role: "assistant", content: code });
  const done = await session.runAsync(code);
  messages.push({ role: "user", content: reply(done) });
  return done;
}
