//! The examples of the crate's Rust documentation page, run by name: `rust_page <example>`
//! prints what that example prints.
//!
//! Each file under `rust_page/` is an example as the page shows it, but for one call. The page
//! opens its front door with `Wasiverse::new()`, and the file writes
//! `Wasiverse::with_options(page_options())`. Where the page fills its own options from
//! `WasiverseOptions::default()`, the file starts from `page_options()`. Either is the same
//! front door, with the catalog named by `$WASIVERSE_PAGE_CATALOG` in place of the
//! built-in one when it is set. A machine whose own build of a program differs from the
//! catalog's pins runs the examples against a catalog pinned to its build. The page's check
//! holds each file to its block on the page.

use wasiverse::{Catalog, WasiverseOptions};

const EXAMPLES: [&str; 13] = [
    "download_then_run",
    "standard_input",
    "grants",
    "repeatable",
    "mounts",
    "tools",
    "gate",
    "sessions",
    "many_calls",
    "results",
    "figures",
    "own_store",
    "error_codes",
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

mod download_then_run {
    use super::page_options;
    include!("rust_page/download_then_run.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod standard_input {
    use super::page_options;
    include!("rust_page/standard_input.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod grants {
    use super::page_options;
    include!("rust_page/grants.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod repeatable {
    use super::page_options;
    include!("rust_page/repeatable.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod mounts {
    use super::page_options;
    include!("rust_page/mounts.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod tools {
    use super::page_options;
    include!("rust_page/tools.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod gate {
    use super::page_options;
    include!("rust_page/gate.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod sessions {
    use super::page_options;
    include!("rust_page/sessions.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod many_calls {
    use super::page_options;
    include!("rust_page/many_calls.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod results {
    use super::page_options;
    include!("rust_page/results.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod figures {
    use super::page_options;
    include!("rust_page/figures.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

// The page names `WasiverseOptions` for its default, which the file takes from `page_options`.
#[allow(unused_imports)]
mod own_store {
    use super::page_options;
    include!("rust_page/own_store.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

mod error_codes {
    use super::page_options;
    include!("rust_page/error_codes.rs");
    pub fn run() -> Result<(), wasiverse::Error> {
        main()
    }
}

fn main() -> Result<(), wasiverse::Error> {
    let name = std::env::args().nth(1).unwrap_or_default();
    match name.as_str() {
        "download_then_run" => download_then_run::run(),
        "standard_input" => standard_input::run(),
        "grants" => grants::run(),
        "repeatable" => repeatable::run(),
        "mounts" => mounts::run(),
        "tools" => tools::run(),
        "gate" => gate::run(),
        "sessions" => sessions::run(),
        "many_calls" => many_calls::run(),
        "results" => results::run(),
        "figures" => figures::run(),
        "own_store" => own_store::run(),
        "error_codes" => error_codes::run(),
        _ => {
            eprintln!("usage: rust_page <{}>", EXAMPLES.join("|"));
            std::process::exit(2);
        }
    }
}
