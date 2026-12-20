fn close(chat: Conversation) {
    chat.session.close();
    println!("{:?}", chat.session.ended_reason());
}
