fn turn_the_gate_denies(chat: &mut Conversation) -> Result<(), Error> {
    let done = chat.take_turn()?;
    println!("{}", chat.last_reply());
    // every request the turn made, in order
    for call in done.tools.iter().flat_map(|record| &record.outcomes) {
        let op = call.op.as_deref().unwrap_or("-");
        let tool = call.tool.as_deref().unwrap_or("-");
        println!("{} {op} {tool} {}", call.seq, call.outcome);
    }
    Ok(())
}
