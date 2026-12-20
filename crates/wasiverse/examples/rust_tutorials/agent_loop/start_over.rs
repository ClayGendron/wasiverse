fn start_over(chat: &mut Conversation, wv: &Wasiverse) -> Result<(), Error> {
    chat.session = new_session(wv)?;
    if let Some(last) = chat.messages.last_mut() {
        last.content += "\nThe session was restarted. Nothing is loaded.";
    }
    Ok(())
}
