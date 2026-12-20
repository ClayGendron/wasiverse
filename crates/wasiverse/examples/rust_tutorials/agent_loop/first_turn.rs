fn first_turn(chat: &mut Conversation) -> Result<(), Error> {
    chat.take_turn()?;
    println!("{}", chat.last_reply());
    Ok(())
}
