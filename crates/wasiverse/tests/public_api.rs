#![forbid(unsafe_code)]
//! The public API of the `wasiverse` crate is held to its record in `public_api.txt`, as the
//! Python library's is. The record is read from the source: every item the crate's root makes
//! public, by its own definition or by a `pub use`, and every public item of its public
//! modules. For each it keeps the declaration and its attributes, the public fields or the
//! cases, the public methods and constants of the type's own `impl` blocks, and the head of
//! each trait `impl` the type's crate writes for it. A type the root takes from the file layer
//! is read from the file layer's source, so a change there shows here as a change to this
//! crate. The module the bindings use, `internal`, is hidden and promises nothing, so the record
//! names it and does not list it.
//!
//! What the record cannot see: what a macro makes, a trait `impl` written in a crate other than
//! the type's, auto traits such as `Send`, and behaviour. It reads text, so it holds every
//! feature's items at once, each with its `cfg`.
//!
//! `WASIVERSE_WRITE_PUBLIC_API=1 cargo test -p wasiverse --test public_api` writes the record
//! anew after a change made on purpose.

use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::fs;
use std::path::{Path, PathBuf};

const RECORD: &str = "tests/public_api.txt";
/// The attributes the record keeps, by the start of their text.
const KEPT_ATTRIBUTES: [&str; 6] = [
    "derive",
    "non_exhaustive",
    "doc(hidden)",
    "repr",
    "cfg",
    "default",
];

fn crate_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
}

/// The source folder of a crate of this workspace, by the name code uses for it.
fn crate_src(name: &str) -> PathBuf {
    if name == "wasiverse" {
        return crate_dir().join("src");
    }
    crate_dir()
        .join("..")
        .join(name.replace('_', "-"))
        .join("src")
}

/// `source` with its comments removed, each bracket and `;` inside a string made `_`, and each
/// character literal blanked, so that brackets balance and only code is read.
fn code_of(source: &str) -> String {
    let b: Vec<char> = source.chars().collect();
    let mut out = String::with_capacity(source.len());
    let mut i = 0;
    while i < b.len() {
        let c = b[i];
        let next = b.get(i + 1).copied();
        if c == '/' && next == Some('/') {
            while i < b.len() && b[i] != '\n' {
                i += 1;
            }
            continue;
        }
        if c == '/' && next == Some('*') {
            let mut depth = 0;
            while i < b.len() {
                if b[i] == '/' && b.get(i + 1) == Some(&'*') {
                    depth += 1;
                    i += 2;
                } else if b[i] == '*' && b.get(i + 1) == Some(&'/') {
                    depth -= 1;
                    i += 2;
                    if depth == 0 {
                        break;
                    }
                } else {
                    i += 1;
                }
            }
            continue;
        }
        let word_before = i > 0 && (b[i - 1].is_alphanumeric() || b[i - 1] == '_');
        // A raw string: r"..", r#".."#, br"..".
        let raw_at = if c == 'r' && !word_before {
            Some(i + 1)
        } else if c == 'b' && next == Some('r') && !word_before {
            Some(i + 2)
        } else {
            None
        };
        if let Some(mut j) = raw_at {
            let mut hashes = 0;
            while b.get(j) == Some(&'#') {
                hashes += 1;
                j += 1;
            }
            if b.get(j) == Some(&'"') {
                j += 1;
                loop {
                    if b[j] == '"' && (0..hashes).all(|k| b.get(j + 1 + k) == Some(&'#')) {
                        break;
                    }
                    j += 1;
                }
                out.push('"');
                out.extend(b[start_of(&b, i)..j].iter().map(|&c| quiet(c)));
                out.push('"');
                i = j + 1 + hashes;
                continue;
            }
        }
        if c == '"' || (c == 'b' && next == Some('"') && !word_before) {
            let first = if c == 'b' { i + 2 } else { i + 1 };
            let mut j = first;
            while b[j] != '"' {
                j += if b[j] == '\\' { 2 } else { 1 };
            }
            out.push('"');
            out.extend(b[first..j].iter().map(|&c| quiet(c)));
            out.push('"');
            i = j + 1;
            continue;
        }
        if c == '\'' {
            // A character literal, not a lifetime.
            if next == Some('\\') {
                let mut j = i + 2;
                while b[j] != '\'' {
                    j += 1;
                }
                out.push_str("' '");
                i = j + 1;
                continue;
            }
            if b.get(i + 2) == Some(&'\'') {
                out.push_str("' '");
                i += 3;
                continue;
            }
        }
        out.push(c);
        i += 1;
    }
    out
}

/// A character of a string's text, as the scan reads it: a bracket or a `;` is `_`.
fn quiet(c: char) -> char {
    if "{}()[];".contains(c) { '_' } else { c }
}

/// Where the text of the raw string that starts at `at` begins, past its `r`, its `#`s and its
/// quote.
fn start_of(b: &[char], at: usize) -> usize {
    let mut j = at;
    while b[j] != '"' {
        j += 1;
    }
    j + 1
}

/// The index of the bracket that closes the one at `open`.
fn close_of(code: &[char], open: usize) -> usize {
    let mut depth = 0;
    for (i, &c) in code.iter().enumerate().skip(open) {
        match c {
            '{' | '(' | '[' => depth += 1,
            '}' | ')' | ']' => {
                depth -= 1;
                if depth == 0 {
                    return i;
                }
            }
            _ => {}
        }
    }
    panic!("unbalanced brackets");
}

/// One item of a module: its outer attributes, its text up to its body, and its body.
#[derive(Debug, Clone)]
struct Item {
    attrs: Vec<String>,
    head: String,
    body: Option<String>,
}

/// Whitespace made single spaces, with none inside brackets' edges or before a comma.
fn tidy(text: &str) -> String {
    let words = text.split_whitespace().collect::<Vec<_>>().join(" ");
    words
        .replace("( ", "(")
        .replace(" )", ")")
        .replace("< ", "<")
        .replace(" >", ">")
        .replace(" ,", ",")
        .replace(",)", ")")
        .replace(",>", ">")
        .replace(", }", " }")
        .replace(" :: ", "::")
        .replace("& '", "&'")
        .trim_end_matches(',')
        .to_string()
}

/// The items at the top level of `code`, which has no comments.
fn items(code: &str) -> Vec<Item> {
    let b: Vec<char> = code.chars().collect();
    let mut found = Vec::new();
    let mut attrs = Vec::new();
    let mut i = 0;
    while i < b.len() {
        if b[i].is_whitespace() {
            i += 1;
            continue;
        }
        if b[i] == '#' {
            let inner = b.get(i + 1) == Some(&'!');
            let open = i + if inner { 2 } else { 1 };
            let close = close_of(&b, open);
            if !inner {
                attrs.push(tidy(&b[open + 1..close].iter().collect::<String>()));
            }
            i = close + 1;
            continue;
        }
        // The item runs to a `;` at its own level, or to the end of its first `{ }` for the
        // kinds of item that have a body.
        let start = i;
        let mut j = i;
        let mut body = None;
        while j < b.len() {
            match b[j] {
                ';' => break,
                '(' | '[' => j = close_of(&b, j),
                '{' => {
                    let head: String = b[start..j].iter().collect();
                    let words: Vec<&str> = head.split_whitespace().collect();
                    let braced = head.trim_end().ends_with('!')
                        || words.iter().any(|w| {
                            matches!(
                                *w,
                                "fn" | "impl" | "struct" | "enum" | "trait" | "mod" | "union"
                            ) || w.starts_with("impl<")
                                || w.starts_with("macro_rules!")
                        });
                    let valued = words
                        .iter()
                        .any(|w| matches!(*w, "const" | "static" | "use" | "type"));
                    if words.contains(&"fn")
                        || braced && !valued
                        || words.first().is_some_and(|w| *w == "impl")
                    {
                        let close = close_of(&b, j);
                        body = Some(b[j + 1..close].iter().collect::<String>());
                        j = close;
                        break;
                    }
                    j = close_of(&b, j);
                }
                _ => {}
            }
            j += 1;
        }
        let end = j.min(b.len());
        let head_end = if body.is_some() {
            b[start..end]
                .iter()
                .position(|&c| c == '{')
                .map_or(end, |p| start + p)
        } else {
            end
        };
        found.push(Item {
            attrs: std::mem::take(&mut attrs),
            head: tidy(&b[start..head_end].iter().collect::<String>()),
            body,
        });
        i = end + 1;
    }
    found
}

/// The words a declaration starts with, and the name it declares, for a public item.
fn declares(head: &str) -> Option<(&'static str, String)> {
    let rest = head.strip_prefix("pub ")?;
    // A `const fn` is a function.
    let rest = rest
        .strip_prefix("const ")
        .filter(|r| r.starts_with("fn "))
        .unwrap_or(rest);
    for kind in [
        "struct", "enum", "trait", "type", "fn", "const", "static", "mod", "union",
    ] {
        if let Some(after) = rest.strip_prefix(kind).and_then(|r| r.strip_prefix(' ')) {
            let name: String = after
                .chars()
                .take_while(|c| c.is_alphanumeric() || *c == '_')
                .collect();
            return Some((kind, name));
        }
    }
    None
}

/// A module of a crate: the crate's name and the path of its file.
#[derive(Debug, Clone)]
struct Module {
    krate: String,
    file: PathBuf,
}

impl Module {
    fn root(krate: &str) -> Self {
        Self {
            krate: krate.to_string(),
            file: crate_src(krate).join("lib.rs"),
        }
    }

    fn items(&self) -> Vec<Item> {
        let text = fs::read_to_string(&self.file)
            .unwrap_or_else(|e| panic!("{}: {e}", self.file.display()));
        items(&code_of(&text))
    }

    /// The folder this module's own modules are in.
    fn folder(&self) -> PathBuf {
        let dir = self.file.parent().unwrap().to_path_buf();
        match self.file.file_name().and_then(|n| n.to_str()) {
            Some("lib.rs" | "mod.rs") => dir,
            _ => dir.join(self.file.file_stem().unwrap()),
        }
    }

    fn child(&self, name: &str) -> Module {
        let folder = self.folder();
        let file = [
            folder.join(format!("{name}.rs")),
            folder.join(name).join("mod.rs"),
        ]
        .into_iter()
        .find(|f| f.is_file())
        .unwrap_or_else(|| panic!("no module {name} under {}", folder.display()));
        Module {
            krate: self.krate.clone(),
            file,
        }
    }

    /// The module a `use` path's leading segments name, from this module.
    fn walk(&self, segments: &[&str]) -> Module {
        let mut at = self.clone();
        for (n, seg) in segments.iter().enumerate() {
            at = match *seg {
                "crate" => Module::root(&self.krate),
                "self" => at,
                s if n == 0 && s.starts_with("wasiverse") && s != "self" && !self.has_child(s) => {
                    Module::root(s)
                }
                s => at.child(s),
            };
        }
        at
    }

    fn has_child(&self, name: &str) -> bool {
        let folder = self.folder();
        folder.join(format!("{name}.rs")).is_file() || folder.join(name).join("mod.rs").is_file()
    }
}

/// The names a `use` declaration brings in: (path to the module, name, name as used here).
fn use_names(head: &str) -> Vec<(Vec<String>, String, String)> {
    let path = head.trim_start_matches("pub use ").trim_start_matches("::");
    let one = |text: &str, prefix: &[String]| {
        let text = text.trim();
        let (name, alias) = match text.split_once(" as ") {
            Some((n, a)) => (n.trim(), Some(a.trim())),
            None => (text, None),
        };
        let mut segs: Vec<String> = prefix.to_vec();
        segs.extend(name.split("::").map(|s| s.trim().to_string()));
        let last = segs.pop().unwrap();
        let alias = alias.map_or_else(|| last.clone(), str::to_string);
        (segs, last, alias)
    };
    match path.find('{') {
        Some(open) => {
            let prefix: Vec<String> = path[..open]
                .trim()
                .trim_end_matches("::")
                .split("::")
                .map(|s| s.trim().to_string())
                .collect();
            let inner = path[open + 1..].trim_end().trim_end_matches('}');
            inner
                .split(',')
                .filter(|s| !s.trim().is_empty())
                .map(|s| one(s, &prefix))
                .collect()
        }
        None => vec![one(path, &[])],
    }
}

/// Where the item `name` is defined, from `module`: its module and its item.
fn resolve(module: &Module, name: &str) -> (Module, Item) {
    let found = module.items();
    for item in &found {
        if let Some((_, n)) = declares(&item.head)
            && n == name
        {
            return (module.clone(), item.clone());
        }
    }
    for item in &found {
        if item.head.starts_with("pub use ") {
            for (segs, real, alias) in use_names(&item.head) {
                if alias == name {
                    let segs: Vec<&str> = segs.iter().map(String::as_str).collect();
                    return resolve(&module.walk(&segs), &real);
                }
            }
        }
    }
    panic!("{name} is not defined in {}", module.file.display());
}

/// Every `.rs` file under a crate's source folder.
fn sources(dir: &Path, out: &mut Vec<PathBuf>) {
    let mut entries: Vec<PathBuf> = fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap().path())
        .collect();
    entries.sort();
    for p in entries {
        if p.is_dir() {
            sources(&p, out);
        } else if p.extension().is_some_and(|e| e == "rs") {
            out.push(p);
        }
    }
}

/// Every `impl` block at the top level of a crate's files, read once.
fn impls_of(krate: &str) -> std::sync::Arc<Vec<Item>> {
    static READ: std::sync::Mutex<BTreeMap<String, std::sync::Arc<Vec<Item>>>> =
        std::sync::Mutex::new(BTreeMap::new());
    let mut read = READ.lock().unwrap_or_else(|e| e.into_inner());
    read.entry(krate.to_string())
        .or_insert_with(|| {
            let mut files = Vec::new();
            sources(&crate_src(krate), &mut files);
            let blocks = files
                .iter()
                .flat_map(|f| items(&code_of(&fs::read_to_string(f).unwrap())))
                .filter(|b| b.head.starts_with("impl"))
                .collect();
            std::sync::Arc::new(blocks)
        })
        .clone()
}

/// The name an `impl` head is for, and its trait, if any.
fn impl_target(head: &str) -> (String, Option<String>) {
    let mut rest = head.trim_start_matches("impl").trim_start();
    if rest.starts_with('<') {
        let mut depth = 0;
        let mut end = 0;
        for (k, c) in rest.char_indices() {
            match c {
                '<' => depth += 1,
                '>' => {
                    depth -= 1;
                    if depth == 0 {
                        end = k + 1;
                        break;
                    }
                }
                _ => {}
            }
        }
        rest = rest[end..].trim_start();
    }
    let rest = rest.split(" where ").next().unwrap();
    let (trait_, ty) = match rest.split_once(" for ") {
        Some((t, ty)) => (Some(t.to_string()), ty),
        None => (None, rest),
    };
    let ty = ty.split('<').next().unwrap();
    let name = ty.rsplit("::").next().unwrap().trim().to_string();
    (name, trait_)
}

/// The lines a public item is recorded by.
fn render(module: &Module, item: &Item, out: &mut String) {
    let (kind, name) = declares(&item.head).unwrap();
    for a in &item.attrs {
        if KEPT_ATTRIBUTES.iter().any(|k| a.starts_with(k)) {
            let _ = writeln!(out, "  #[{a}]");
        }
    }
    let _ = writeln!(out, "  {}", public_parts(&item.head));
    if let Some(body) = &item.body {
        match kind {
            "struct" => {
                let mut private = false;
                for field in split_top(body) {
                    let (attrs, rest) = take_attrs(&field);
                    if rest.starts_with("pub ") {
                        let _ = writeln!(out, "    {}{}", attrs, rest);
                    } else {
                        private = true;
                    }
                }
                if private {
                    let _ = writeln!(out, "    (private fields)");
                }
            }
            "enum" => {
                for case in split_top(body) {
                    let (attrs, rest) = take_attrs(&case);
                    let _ = writeln!(out, "    {}{}", attrs, rest);
                }
            }
            "trait" => {
                for member in items(body) {
                    let _ = writeln!(out, "    {}{}", kept_attributes(&member), member.head);
                }
            }
            _ => {}
        }
    }
    if !matches!(kind, "struct" | "enum" | "trait") {
        return;
    }
    let mut methods = Vec::new();
    let mut traits = Vec::new();
    for block in impls_of(&module.krate).iter() {
        {
            let (target, trait_) = impl_target(&block.head);
            if target != name {
                continue;
            }
            if trait_.is_some() {
                let cfg: Vec<&String> = block
                    .attrs
                    .iter()
                    .filter(|a| a.starts_with("cfg"))
                    .collect();
                let prefix: String = cfg.iter().map(|a| format!("#[{a}] ")).collect();
                traits.push(format!("{prefix}{}", block.head));
                continue;
            }
            for member in items(block.body.as_deref().unwrap_or_default()) {
                if declares(&member.head).is_none() {
                    continue;
                }
                methods.push(format!("{}{}", kept_attributes(&member), member.head));
            }
        }
    }
    methods.sort();
    traits.sort();
    for m in methods {
        let _ = writeln!(out, "    {m}");
    }
    for t in traits {
        let _ = writeln!(out, "    {t}");
    }
}

/// The attributes of `item` that the record keeps, before its head on one line.
fn kept_attributes(item: &Item) -> String {
    item.attrs
        .iter()
        .filter(|a| KEPT_ATTRIBUTES.iter().any(|k| a.starts_with(k)))
        .map(|a| format!("#[{a}] "))
        .collect()
}

/// A declaration with each private field of a tuple struct written `_`, so that the record
/// names no private type.
fn public_parts(head: &str) -> String {
    let Some(open) = head.find('(').filter(|_| head.starts_with("pub struct ")) else {
        return head.to_string();
    };
    let b: Vec<char> = head.chars().collect();
    let open = head[..open].chars().count();
    let close = close_of(&b, open);
    let inner: String = b[open + 1..close].iter().collect();
    let fields: Vec<String> = split_top(&inner)
        .into_iter()
        .map(|f| {
            let f = take_attrs(&f).1;
            if f.starts_with("pub ") {
                f
            } else {
                "_".to_string()
            }
        })
        .collect();
    let before: String = b[..open].iter().collect();
    let after: String = b[close + 1..].iter().collect();
    format!("{before}({}){after}", fields.join(", "))
}

/// The attributes a field or a case starts with, kept ones only, and the rest of its text.
fn take_attrs(text: &str) -> (String, String) {
    let mut rest = text.trim();
    let mut kept = String::new();
    while rest.starts_with('#') {
        let b: Vec<char> = rest.chars().collect();
        let close = close_of(&b, 1);
        let attr: String = b[2..close].iter().collect();
        let attr = tidy(&attr);
        if KEPT_ATTRIBUTES.iter().any(|k| attr.starts_with(k)) {
            let _ = write!(kept, "#[{attr}] ");
        }
        let skip: usize = b[..=close].iter().map(|c| c.len_utf8()).sum();
        rest = rest[skip..].trim_start();
    }
    (kept, tidy(rest))
}

/// `body` split at the commas of its own level.
fn split_top(body: &str) -> Vec<String> {
    let b: Vec<char> = body.chars().collect();
    let mut parts = Vec::new();
    let (mut start, mut i) = (0, 0);
    let mut angle = 0;
    while i < b.len() {
        match b[i] {
            '{' | '(' | '[' => i = close_of(&b, i),
            '<' => angle += 1,
            '>' if i > 0 && b[i - 1] != '-' && b[i - 1] != '=' => angle -= 1,
            ',' if angle == 0 => {
                parts.push(b[start..i].iter().collect::<String>());
                start = i + 1;
            }
            _ => {}
        }
        i += 1;
    }
    parts.push(b[start..].iter().collect::<String>());
    parts
        .into_iter()
        .map(|p| p.trim().to_string())
        .filter(|p| !p.is_empty())
        .collect()
}

/// The record of a module made public at `path`: each public item, by the path a caller names it
/// by, in name order.
fn record_module(module: &Module, path: &str, out: &mut BTreeMap<String, String>) {
    for item in module.items() {
        let hidden = item.attrs.iter().any(|a| a == "doc(hidden)");
        if item.head.starts_with("pub use ") {
            let cfg: Vec<&String> = item.attrs.iter().filter(|a| a.starts_with("cfg")).collect();
            for (segs, real, alias) in use_names(&item.head) {
                let segs: Vec<&str> = segs.iter().map(String::as_str).collect();
                let from = module.walk(&segs);
                let (at, def) = resolve(&from, &real);
                let mut text = String::new();
                for a in &cfg {
                    let _ = writeln!(text, "  #[{a}]");
                }
                if hidden {
                    text.push_str("  #[doc(hidden)] pub use\n");
                }
                render(&at, &def, &mut text);
                let krate = if at.krate == "wasiverse" {
                    String::new()
                } else {
                    format!(" = {}::{real}", at.krate)
                };
                out.insert(format!("{path}::{alias}{krate}"), text);
            }
            continue;
        }
        let Some((kind, name)) = declares(&item.head) else {
            continue;
        };
        if kind == "mod" {
            if hidden {
                out.insert(
                    format!("{path}::{name}"),
                    "  #[doc(hidden)] pub mod, which promises nothing\n".to_string(),
                );
                continue;
            }
            let child = module.child(&name);
            out.insert(format!("{path}::{name}"), "  pub mod\n".to_string());
            record_module(&child, &format!("{path}::{name}"), out);
            continue;
        }
        let mut text = String::new();
        render(module, &item, &mut text);
        out.insert(format!("{path}::{name}"), text);
    }
}

fn render_public_api() -> String {
    let mut found = BTreeMap::new();
    record_module(&Module::root("wasiverse"), "wasiverse", &mut found);
    let mut out = String::new();
    for (path, text) in found {
        let _ = writeln!(out, "{path}");
        out.push_str(&text);
    }
    out
}

#[test]
fn the_public_api_matches_its_record() {
    let now = render_public_api();
    let record = crate_dir().join(RECORD);
    if std::env::var_os("WASIVERSE_WRITE_PUBLIC_API").is_some() {
        fs::write(&record, &now).unwrap();
    }
    let kept = fs::read_to_string(&record).unwrap_or_default();
    if now != kept {
        let changed: Vec<String> = diff(&kept, &now);
        panic!(
            "the public API differs from its record in {RECORD}; a change made on purpose is \
             written with WASIVERSE_WRITE_PUBLIC_API=1:\n{}",
            changed.join("\n")
        );
    }
}

/// Each entry, by its path, that the two texts hold differently, as it was and as it is.
fn diff(kept: &str, now: &str) -> Vec<String> {
    let entries = |text: &str| {
        let mut by_path: BTreeMap<String, String> = BTreeMap::new();
        let mut path = String::new();
        for line in text.lines() {
            if line.starts_with(' ') {
                let entry = by_path.entry(path.clone()).or_default();
                entry.push_str(line);
                entry.push('\n');
            } else {
                path = line.to_string();
                by_path.entry(path.clone()).or_default();
            }
        }
        by_path
    };
    let (k, n) = (entries(kept), entries(now));
    let mut paths: Vec<&String> = k.keys().chain(n.keys()).collect();
    paths.sort();
    paths.dedup();
    let mut out = Vec::new();
    for path in paths {
        let (was, is) = (k.get(path), n.get(path));
        if was != is {
            out.push(format!(
                "{path}\n  was:\n{}  is:\n{}",
                was.map_or("    (none)\n", |s| s),
                is.map_or("    (none)\n", |s| s)
            ));
        }
    }
    out
}

#[test]
fn the_record_holds_the_file_layers_types_as_the_crates_own() {
    let now = render_public_api();
    for name in [
        "FsRequest",
        "FsReply",
        "FsError",
        "Errno",
        "FileRecord",
        "FileFault",
        "RefusedWrite",
        "AccessMode",
        "DirEntry",
        "DirPage",
        "FdFlags",
        "FileStat",
        "FileType",
        "OpenFlags",
        "OpenedHandle",
        "TimeSpec",
        "WriteTarget",
        "MountId",
        "FsHandle",
    ] {
        let line = format!("wasiverse::{name} = wasiverse_wasi_p1::{name}\n");
        assert!(
            now.contains(&line),
            "{name} is not recorded as the file layer's"
        );
    }
}

#[test]
fn a_changed_field_changes_the_record() {
    let code = code_of("pub struct A {\n    pub x: u8,\n    y: u8,\n}\n");
    let item = items(&code).remove(0);
    let mut out = String::new();
    render(&Module::root("wasiverse"), &item, &mut out);
    assert!(
        out.contains("pub x: u8") && out.contains("(private fields)"),
        "{out}"
    );
}
