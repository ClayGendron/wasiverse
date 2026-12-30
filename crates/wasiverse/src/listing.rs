#![forbid(unsafe_code)]
//! The packages a program carries, read without starting a program. Only Python has a listing: its
//! packages are read from the `.dist-info` folders of its standard-library zip.

use crate::error::Error;
use std::io::Read;
use wasiverse_catalog::CatalogManifest;
use wasiverse_store::ArtifactStore;

/// The one program whose files carry a package listing.
pub(crate) const LISTED: &str = "python";

/// The most bytes one `.dist-info` member may hold.
const MEMBER_BYTES: u64 = 1 << 20;

/// One package a program carries: its name and version as its metadata gives them, and the
/// top-level names it can be imported by, sorted.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct Package {
    pub name: String,
    pub version: String,
    pub imports: Vec<String>,
}

/// One line of text: the name and version, then the names it imports as when it has any, as in
/// `scikit-learn 1.7.2 (import sklearn)`. A list of these lines tells a model what it can import.
impl std::fmt::Display for Package {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} {}", self.name, self.version)?;
        if !self.imports.is_empty() {
            write!(f, " (import {})", self.imports.join(", "))?;
        }
        Ok(())
    }
}

/// The packages `program` (a name or an alias) carries, by name, read from the store without
/// writing. An unknown name and a program with no listing are refused before any file is read;
/// a Python set not in the store is [`Error::NotDownloaded`], and one whose standard-library zip
/// does not match its pin is [`Error::Prepare`] at [`crate::PrepareStep::Verify`], as a run says.
pub fn packages(store: &ArtifactStore, program: &str) -> Result<Vec<Package>, Error> {
    check_listed(store.manifest(), program)?;
    let failed = |reason: String| Error::Prepare {
        program: LISTED.to_string(),
        step: crate::PrepareStep::Library,
        reason,
    };
    // The set is found as a run finds it: its guest and its standard-library zip must be in the
    // store, and the zip the listing reads must match its pin.
    let not_installed = || Error::NotDownloaded {
        program: LISTED.to_string(),
    };
    let entry = store
        .manifest()
        .resolve_program(LISTED)
        .ok_or_else(not_installed)?;
    if !crate::program::installed(store, entry) {
        return Err(not_installed());
    }
    let zip_file = entry
        .file_by_role("stdlib")
        .ok_or_else(|| failed("the Python set has no standard-library zip".to_string()))?;
    // The zip is read through the handle its check read, so another file that takes its name
    // meanwhile is never listed.
    let (stdlib, file) = store.open_verified(entry, zip_file).map_err(|e| match e {
        wasiverse_store::Error::Io(e) => Error::from_core(wasiverse_core::error::CoreError::Io(e)),
        e => Error::Prepare {
            program: LISTED.to_string(),
            step: crate::PrepareStep::Verify,
            reason: e.to_string(),
        },
    })?;
    let shown = stdlib.path.display();
    let mut zip =
        zip::ZipArchive::new(file).map_err(|e| failed(format!("{shown} cannot be read ({e})")))?;
    list_packages(&mut zip).map_err(|e| failed(format!("{shown}: {e}")))
}

/// A distribution, and what a program imports to use it.
pub(crate) type Imports = (String, Vec<String>);

/// The text of the Python set's MANIFEST, checked against its pin before a word of it is trusted,
/// or no text for a set that has none.
pub(crate) fn manifest_text(
    store: &ArtifactStore,
    entry: &wasiverse_catalog::ProgramEntry,
) -> Result<String, Error> {
    let file = entry.file_by_role("manifest");
    let Some(file) = file.filter(|f| store.local_path_for(entry, f).exists()) else {
        return Ok(String::new());
    };
    let bytes = store
        .read_verified(entry, file)
        .map_err(Error::from_store)?;
    Ok(String::from_utf8(bytes).unwrap_or_default())
}

/// What a snapshot imports to hold each distribution ready, as the program's own files say, in
/// their order. A large package loads its parts when they are asked for, so these name the parts
/// a caller meets beside the package itself.
pub(crate) fn snapshot_imports(store: &ArtifactStore) -> Result<Vec<Imports>, Error> {
    match store.manifest().resolve_program(LISTED) {
        Some(entry) => Ok(imports_of(&manifest_text(store, entry)?)),
        None => Ok(Vec::new()),
    }
}

fn imports_of(manifest: &str) -> Vec<Imports> {
    let lines = manifest.lines().map(str::split_whitespace);
    lines
        .filter_map(|mut words| {
            (words.next()? == "x-snapshot-package").then_some(())?;
            Some((normalized(words.next()?), words.map(String::from).collect()))
        })
        .collect()
}

/// The code that imports `wanted` (distribution names), or every package for `None`. `starts`
/// says what each distribution is imported by. One it lacks is imported by the names `listing`
/// gives. A name neither has that is a Python identifier is imported as itself, and any other is
/// refused.
pub(crate) fn package_imports(
    listing: &[Package],
    starts: &[Imports],
    wanted: Option<&[&str]>,
) -> Result<String, Error> {
    use crate::options::invalid;
    check_packages(wanted)?;
    let mut available: Vec<(String, &[String])> = starts
        .iter()
        .map(|(name, names)| (name.clone(), names.as_slice()))
        .collect();
    for p in listing {
        let name = normalized(&p.name);
        if !p.imports.is_empty() && !available.iter().any(|(n, _)| *n == name) {
            available.push((name, p.imports.as_slice()));
        }
    }
    if available.is_empty() {
        return Err(invalid("the Python set lists no snapshot packages"));
    }
    let mut imports: Vec<String> = Vec::new();
    let mut add = |names: &[String]| {
        for n in names {
            if !imports.contains(n) {
                imports.push(n.clone());
            }
        }
    };
    match wanted {
        None => available.iter().for_each(|(_, names)| add(names)),
        Some(wanted) => {
            for raw in wanted {
                let found = available.iter().find(|(n, _)| *n == normalized(raw));
                match found {
                    Some((_, names)) => add(names),
                    None if is_identifier(raw) => add(&[raw.to_string()]),
                    None => {
                        return Err(invalid(format!(
                            "unknown package '{raw}' in the program's package listing"
                        )));
                    }
                }
            }
        }
    }
    Ok(imports.iter().map(|n| format!("import {n}\n")).collect())
}

/// Refuse an empty list of packages and a name that is no distribution name, before anything
/// is read.
pub(crate) fn check_packages(wanted: Option<&[&str]>) -> Result<(), Error> {
    use crate::options::invalid;
    let Some(wanted) = wanted else {
        return Ok(());
    };
    if wanted.is_empty() {
        return Err(invalid(
            "packages must not be empty: name at least one, or ask for every package",
        ));
    }
    match wanted.iter().find(|w| !is_distribution(w)) {
        Some(bad) => Err(invalid(format!(
            "invalid package distribution name '{bad}'"
        ))),
        None => Ok(()),
    }
}

/// A distribution name: letters and digits, with `.`, `_` and `-` inside.
fn is_distribution(name: &str) -> bool {
    let alnum = |c: Option<char>| c.is_some_and(|c| c.is_ascii_alphanumeric());
    alnum(name.chars().next())
        && alnum(name.chars().last())
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// An ASCII Python identifier that is not a keyword.
fn is_identifier(name: &str) -> bool {
    let mut chars = name.chars();
    chars
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
        && !crate::tools::is_keyword(name)
}

/// Refuse a name the catalog does not hold, and a program that keeps no package listing.
pub fn check_listed(manifest: &CatalogManifest, program: &str) -> Result<(), Error> {
    let names = manifest.alias_map();
    match names.get(program) {
        None => Err(Error::UnknownProgram {
            name: program.to_string(),
            known: names.keys().map(|k| k.to_string()).collect(),
            listed: crate::error::KnownNames::NamesAndAliases,
        }),
        Some(&canonical) if canonical != LISTED => Err(Error::NotSupported {
            program: program.to_string(),
            feature: crate::error::Feature::Packages,
        }),
        Some(_) => Ok(()),
    }
}

pub(crate) fn list_packages<R: Read + std::io::Seek>(
    zip: &mut zip::ZipArchive<R>,
) -> Result<Vec<Package>, String> {
    let mut folders: Vec<String> = Vec::new();
    for i in 0..zip.len() {
        let entry = zip.by_index_raw(i).map_err(|e| e.to_string())?;
        let member = entry.name().map_err(|e| e.to_string())?;
        if let Some((top, _)) = member.split_once('/')
            && top.ends_with(".dist-info")
        {
            if entry.size() > MEMBER_BYTES {
                return Err(format!("{member} holds {} bytes, over 1 MiB", entry.size()));
            }
            if !folders.iter().any(|f| f == top) {
                folders.push(top.to_string());
            }
        }
    }
    folders.sort();
    let mut found = Vec::new();
    for folder in &folders {
        let metadata = read_member(zip, &format!("{folder}/METADATA"))?
            .ok_or_else(|| format!("{folder} has no METADATA"))?;
        let name = header(&metadata, "Name");
        let version = header(&metadata, "Version");
        let (Some(name), Some(version)) = (name, version) else {
            return Err(format!(
                "{folder} has no Name or no Version in its METADATA"
            ));
        };
        let top_level = read_member(zip, &format!("{folder}/top_level.txt"))?.unwrap_or_default();
        let mut imports: Vec<String> = top_level.split_whitespace().map(str::to_string).collect();
        imports.sort();
        imports.dedup();
        for text in std::iter::once(&name)
            .chain([&version])
            .chain(imports.iter())
        {
            if text.chars().any(is_line_breaker) {
                return Err(format!("{folder}: {text:?} holds a control character"));
            }
        }
        found.push(Package {
            name,
            version,
            imports,
        });
    }
    found.sort_by(|a, b| {
        (normalized(&a.name), &a.name, &a.version).cmp(&(normalized(&b.name), &b.name, &b.version))
    });
    Ok(found)
}

fn read_member<R: Read + std::io::Seek>(
    zip: &mut zip::ZipArchive<R>,
    name: &str,
) -> Result<Option<String>, String> {
    let mut member = match zip.by_name(name) {
        Ok(m) => m,
        Err(zip::result::ZipError::FileNotFound) => return Ok(None),
        Err(e) => return Err(format!("{name}: {e}")),
    };
    let mut text = String::new();
    member
        .by_ref()
        .take(MEMBER_BYTES)
        .read_to_string(&mut text)
        .map_err(|e| format!("{name}: {e}"))?;
    Ok(Some(text))
}

/// The first value of a header in a METADATA file's header block.
fn header(metadata: &str, key: &str) -> Option<String> {
    metadata
        .lines()
        .take_while(|l| !l.is_empty())
        .find_map(|l| {
            let (k, v) = l.split_once(':')?;
            (k.eq_ignore_ascii_case(key)).then(|| v.trim().to_string())
        })
        .filter(|v| !v.is_empty())
}

fn is_line_breaker(c: char) -> bool {
    matches!(c, '\u{00}'..='\u{1f}' | '\u{7f}'..='\u{9f}' | '\u{2028}' | '\u{2029}')
}

fn normalized(name: &str) -> String {
    let mut out = String::new();
    let mut last_sep = false;
    for c in name.chars() {
        if matches!(c, '-' | '_' | '.') {
            if !last_sep {
                out.push('-');
            }
            last_sep = true;
        } else {
            out.extend(c.to_lowercase());
            last_sep = false;
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Cursor, Write};

    fn zip_of(members: &[(&str, &str)]) -> zip::ZipArchive<Cursor<Vec<u8>>> {
        let mut w = zip::ZipWriter::new(Cursor::new(Vec::new()));
        for (name, body) in members {
            w.start_file(*name, zip::write::SimpleFileOptions::default())
                .unwrap();
            w.write_all(body.as_bytes()).unwrap();
        }
        zip::ZipArchive::new(w.finish().unwrap()).unwrap()
    }

    #[test]
    fn packages_are_read_from_dist_info_and_sorted_by_normalized_name() {
        let mut zip = zip_of(&[
            (
                "numpy-2.4.0.dist-info/METADATA",
                "Name: numpy\nVersion: 2.4.0\n\nbody",
            ),
            ("numpy-2.4.0.dist-info/top_level.txt", "numpy\n"),
            (
                "Jinja2-3.1.dist-info/METADATA",
                "Metadata-Version: 2.1\nName: Jinja2\nVersion: 3.1\n",
            ),
            ("Jinja2-3.1.dist-info/top_level.txt", "jinja2\n"),
            (
                "typing_extensions-4.dist-info/METADATA",
                "Name: typing_extensions\nVersion: 4\n",
            ),
            ("numpy/__init__.py", ""),
        ]);
        let found = list_packages(&mut zip).unwrap();
        let names: Vec<&str> = found.iter().map(|p| p.name.as_str()).collect();
        assert_eq!(names, ["Jinja2", "numpy", "typing_extensions"]);
        assert_eq!(found[1].imports, ["numpy"]);
        assert!(found[2].imports.is_empty());
    }

    #[test]
    fn a_package_snapshot_imports_what_the_listing_names() {
        let p = |name: &str, imports: &[&str]| Package {
            name: name.into(),
            version: "1".into(),
            imports: imports.iter().map(|s| s.to_string()).collect(),
        };
        let listing = [
            p("numpy", &["numpy"]),
            p("python-dateutil", &["dateutil"]),
            p("pandas", &["pandas"]),
            p("tzdata", &[]),
        ];
        let code =
            |w: Option<&[&str]>| package_imports(&listing, &[], w).map_err(|e| e.to_string());
        assert_eq!(
            code(None).unwrap(),
            "import numpy\nimport dateutil\nimport pandas\n"
        );
        assert_eq!(
            code(Some(&["Python_Dateutil", "numpy", "json"])).unwrap(),
            "import dateutil\nimport numpy\nimport json\n"
        );
        assert_eq!(
            code(Some(&[])).unwrap_err(),
            "packages must not be empty: name at least one, or ask for every package"
        );
        assert_eq!(
            code(Some(&["-x"])).unwrap_err(),
            "invalid package distribution name '-x'"
        );
        assert_eq!(
            code(Some(&["no-such"])).unwrap_err(),
            "unknown package 'no-such' in the program's package listing"
        );
        assert_eq!(
            code(Some(&["class"])).unwrap_err(),
            "unknown package 'class' in the program's package listing"
        );
    }

    /// The program's own files name the parts of a package a caller meets, and the order to import
    /// the packages in.
    #[test]
    fn a_package_snapshot_follows_the_programs_own_list() {
        let p = |name: &str, imports: &[&str]| Package {
            name: name.into(),
            version: "1".into(),
            imports: imports.iter().map(|s| s.to_string()).collect(),
        };
        let listing = [
            p("extra", &["extra"]),
            p("numpy", &["numpy"]),
            p("Scikit_Learn", &["sklearn"]),
        ];
        let starts = imports_of(
            "python 3.15.3\nx-host-features local-imports\nx-snapshot-package numpy numpy\n\
             x-snapshot-package zlib zlib\n\
             x-snapshot-package scikit-learn sklearn sklearn.linear_model\n",
        );
        let code = |w: Option<&[&str]>| package_imports(&listing, &starts, w).unwrap();
        assert_eq!(
            code(None),
            "import numpy\nimport zlib\nimport sklearn\nimport sklearn.linear_model\nimport extra\n"
        );
        assert_eq!(
            code(Some(&["scikit.learn", "extra"])),
            "import sklearn\nimport sklearn.linear_model\nimport extra\n"
        );
    }

    #[test]
    fn a_dist_info_without_a_version_is_refused() {
        let mut zip = zip_of(&[("x-1.dist-info/METADATA", "Name: x\n")]);
        assert!(list_packages(&mut zip).is_err());
    }

    /// A package prints as one line: its name and version, and the names it imports as when it has
    /// any. The Python library's `str(package)` gives the same line.
    #[test]
    fn a_package_prints_as_one_line_of_text() {
        let package = |imports: &[&str]| Package {
            name: "scikit-learn".to_string(),
            version: "1.7.2".to_string(),
            imports: imports.iter().map(|s| s.to_string()).collect(),
        };
        assert_eq!(package(&[]).to_string(), "scikit-learn 1.7.2");
        assert_eq!(
            package(&["sklearn"]).to_string(),
            "scikit-learn 1.7.2 (import sklearn)"
        );
        assert_eq!(
            format!("{}", package(&["a", "b"])),
            "scikit-learn 1.7.2 (import a, b)"
        );
    }
}
