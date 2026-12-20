//! The README's examples after its first program, as a reader writes them in Rust, run by
//! name: `readme_examples <example>` prints what that example prints.
//!
//! Each file under `readme_examples/` is the README's Python example written with this crate's
//! public names, but for one call. It opens its front door with
//! `Wasiverse::with_options(page_options())` where a reader writes `Wasiverse::new()`. That is
//! the same front door, with the catalog named by `$WASIVERSE_PAGE_CATALOG` in place of the
//! built-in one when it is set. The README's check runs each file and holds what it prints to
//! the README's output. A file this runner leaves out does not compile yet, and the check
//! names what it waits on.

use wasiverse::{Catalog, WasiverseOptions};

const EXAMPLES: [&str; 7] = [
    "scientific_stack",
    "packages",
    "files_and_network",
    "limits",
    "tools",
    "sessions",
    "fork",
];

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

mod scientific_stack {
    use super::page_options;
    include!("readme_examples/scientific_stack.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod packages {
    use super::page_options;
    include!("readme_examples/packages.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod files_and_network {
    use super::page_options;
    include!("readme_examples/files_and_network.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod limits {
    use super::page_options;
    include!("readme_examples/limits.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod tools {
    use super::page_options;
    include!("readme_examples/tools.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod sessions {
    use super::page_options;
    include!("readme_examples/sessions.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod fork {
    use super::page_options;
    include!("readme_examples/fork.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

fn main() -> Result<(), wasiverse::Error> {
    let name = std::env::args().nth(1).unwrap_or_default();
    match name.as_str() {
        "scientific_stack" => scientific_stack::run(),
        "packages" => packages::run(),
        "files_and_network" => files_and_network::run(),
        "limits" => limits::run(),
        "tools" => tools::run(),
        "sessions" => sessions::run(),
        "fork" => fork::run(),
        _ => {
            eprintln!("usage: readme_examples <{}>", EXAMPLES.join("|"));
            std::process::exit(2);
        }
    }
}
