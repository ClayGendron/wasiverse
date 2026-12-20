fn main() -> Result<(), Error> {
    std::fs::create_dir_all("data")?;
    std::fs::write("data/invoices.csv", INVOICES)?;
    let wv = Wasiverse::with_options(page_options())?;
    wv.download(&["python"])?;
    let system = tell_the_model(&wv)?;
    let mut chat = Conversation::open(&wv, system)?;
    first_turn(&mut chat)?;
    turn_that_raises(&mut chat)?;
    turn_that_runs_forever(&mut chat)?;
    start_over(&mut chat, &wv)?;
    turn_the_gate_denies(&mut chat)?;
    close(chat);
    Ok(())
}
