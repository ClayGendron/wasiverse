fn turn_that_runs_forever(chat: &mut Conversation) -> Result<(), Error> {
    let done = chat.take_turn()?;
    println!("{}", chat.last_reply());
    println!("exit code: {:?}", done.exit_code);
    println!("session ended: {:?}", chat.session.ended_reason());
    // any later turn on this session is refused
    if let Err(error) = chat
        .session
        .run("print(len(invoices))", TurnOptions::default())
    {
        println!("{error}");
    }
    Ok(())
}
