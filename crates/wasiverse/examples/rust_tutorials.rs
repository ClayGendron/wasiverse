//! The examples of the crate's two Rust tutorials, run by name. `rust_tutorials first_run
//! <step>` prints what one step of the first-run tutorial prints. `rust_tutorials agent_loop`
//! runs the agent-loop tutorial's whole program, whose parts the page shows one at a time.
//!
//! Each file under `rust_tutorials/` is a block as its page shows it, but for one call. The page
//! opens its front door with `Wasiverse::new()`, and the file writes
//! `Wasiverse::with_options(page_options())`, the same front door with the catalog named by
//! `$WASIVERSE_PAGE_CATALOG` in place of the built-in one when it is set. The pages' check holds
//! each file to its block.

use wasiverse::{Catalog, WasiverseOptions};

const USAGE: &str = "usage: rust_tutorials first_run <first_line|folders|refused|fuel|check> \
                     | rust_tutorials agent_loop";

/// The default front door's options, with the catalog `$WASIVERSE_PAGE_CATALOG` names.
fn page_options() -> WasiverseOptions {
    let catalog = std::env::var_os("WASIVERSE_PAGE_CATALOG").map(|path| {
        let text = std::fs::read_to_string(&path).expect("the page's catalog file");
        Catalog::from_toml_str(&text).expect("the page's catalog")
    });
    let mut options = WasiverseOptions::default();
    options.catalog = catalog;
    options
}

/// Each step of the first-run tutorial is a whole program of its own.
mod first_run {
    pub mod first_line {
        use crate::page_options;
        include!("rust_tutorials/first_run/first_line.rs");
        pub fn run() -> Result<(), wasiverse::Error> {
            main()
        }
    }

    pub mod folders {
        use crate::page_options;
        include!("rust_tutorials/first_run/folders.rs");
        pub fn run() -> Result<(), wasiverse::Error> {
            main()
        }
    }

    pub mod refused {
        use crate::page_options;
        include!("rust_tutorials/first_run/refused.rs");
        pub fn run() -> Result<(), wasiverse::Error> {
            main()
        }
    }

    pub mod fuel {
        use crate::page_options;
        include!("rust_tutorials/first_run/fuel.rs");
        pub fn run() -> Result<(), wasiverse::Error> {
            main()
        }
    }

    pub mod check {
        use crate::page_options;
        include!("rust_tutorials/first_run/check.rs");
        pub fn run() -> Result<(), wasiverse::Error> {
            main()
        }
    }
}

/// The agent-loop tutorial's blocks, in the page's order, are the parts of one program.
mod agent_loop {
    use crate::page_options;
    include!("rust_tutorials/agent_loop/tool_and_gate.rs");
    include!("rust_tutorials/agent_loop/tell_the_model.rs");
    include!("rust_tutorials/agent_loop/stand_in.rs");
    include!("rust_tutorials/agent_loop/new_session.rs");
    include!("rust_tutorials/agent_loop/reply.rs");
    include!("rust_tutorials/agent_loop/first_turn.rs");
    include!("rust_tutorials/agent_loop/turn_that_raises.rs");
    include!("rust_tutorials/agent_loop/turn_that_runs_forever.rs");
    include!("rust_tutorials/agent_loop/start_over.rs");
    include!("rust_tutorials/agent_loop/turn_the_gate_denies.rs");
    include!("rust_tutorials/agent_loop/close.rs");
    include!("rust_tutorials/agent_loop/run_the_loop.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

fn main() -> Result<(), wasiverse::Error> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    match args.as_slice() {
        ["first_run", "first_line"] => first_run::first_line::run(),
        ["first_run", "folders"] => first_run::folders::run(),
        ["first_run", "refused"] => first_run::refused::run(),
        ["first_run", "fuel"] => first_run::fuel::run(),
        ["first_run", "check"] => first_run::check::run(),
        ["agent_loop"] => agent_loop::run(),
        _ => {
            eprintln!("{USAGE}");
            std::process::exit(2);
        }
    }
}
