fn turn_that_raises(chat: &mut Conversation) -> Result<(), Error> {
    chat.take_turn()?;
    println!("{}", chat.last_reply());
    println!("session ended: {:?}", chat.session.ended_reason());
    Ok(())
}
