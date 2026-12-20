use wasiverse::{Completed, OutputStream, TurnOptions};

fn reply(done: &Completed) -> String {
    let mut lines = vec![match &done.stopped {
        Some(limit) => format!("stopped by a limit: {limit}"),
        None => format!("exit status {}", done.exit_code.unwrap_or_default()),
    }];
    let streams = [
        ("stdout", &done.stdout, OutputStream::Stdout),
        ("stderr", &done.stderr, OutputStream::Stderr),
    ];
    for (name, bytes, stream) in streams {
        let text = String::from_utf8_lossy(bytes);
        if !text.is_empty() {
            lines.push(format!("{name}:\n{}", text.trim_end()));
        }
        if done.truncated.contains(&stream) {
            lines.push(format!("{name} was cut at 20,000 bytes"));
        }
    }
    for call in done.tools.iter().flat_map(|record| &record.outcomes) {
        if call.outcome == "denied" {
            let tool = call.tool.as_deref().unwrap_or_default();
            let message = call.message.as_deref().unwrap_or_default();
            lines.push(format!("{tool} was denied: {message}"));
        }
    }
    lines.join("\n")
}

struct Conversation {
    session: Session,
    messages: Vec<Message>,
}

impl Conversation {
    fn open(wv: &Wasiverse, system: String) -> Result<Self, Error> {
        let messages = vec![
            Message {
                role: "system",
                content: system,
            },
            Message {
                role: "user",
                content: "Remind every customer who is late.".to_string(),
            },
        ];
        Ok(Self {
            session: new_session(wv)?,
            messages,
        })
    }

    // one round of the loop: the model's code runs as a turn, and the reply goes back
    fn take_turn(&mut self) -> Result<Completed, Error> {
        let code = ask_model(&self.messages);
        self.messages.push(Message {
            role: "assistant",
            content: code.clone(),
        });
        let done = self.session.run(&code, TurnOptions::default())?;
        self.messages.push(Message {
            role: "user",
            content: reply(&done),
        });
        Ok(done)
    }

    fn last_reply(&self) -> &str {
        self.messages.last().map_or("", |m| m.content.as_str())
    }
}
