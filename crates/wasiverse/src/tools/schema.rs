#![forbid(unsafe_code)]
//! The protocol's subset of JSON Schema: a tool's input schema vetted when the tool is made, and
//! each call's arguments checked against it within a limit of steps, so that an answer is the
//! same on every host. No coercion: an integer is never a boolean or a float, and bytes are
//! accepted only where the schema says `{"type": "string", "contentEncoding": "base64"}`.

use super::json::{Value, echo, float_repr, kind_of, shown};
use std::collections::{HashMap, HashSet};

/// Schema nodes visited and item keys made, per frame.
pub(crate) const VALIDATION_STEPS: usize = 100_000;
/// The most schema nodes a `$ref`, `anyOf` or `oneOf` chain passes on one value.
const SAME_VALUE_CHAIN: usize = 8;
const TOO_COMPLEX: &str = "the arguments are too complex to check";
const JSON_TYPES: [&str; 7] = [
    "string", "integer", "number", "boolean", "null", "array", "object",
];
const CHECKED: [&str; 26] = [
    "type",
    "enum",
    "const",
    "properties",
    "required",
    "additionalProperties",
    "minProperties",
    "maxProperties",
    "items",
    "prefixItems",
    "minItems",
    "maxItems",
    "uniqueItems",
    "anyOf",
    "oneOf",
    "$ref",
    "$defs",
    "definitions",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "contentEncoding",
];
const IGNORED: [&str; 13] = [
    "title",
    "description",
    "default",
    "examples",
    "format",
    "deprecated",
    "readOnly",
    "writeOnly",
    "contentMediaType",
    "discriminator",
    "$schema",
    "$id",
    "$comment",
];
const DELEGATES: [&str; 3] = ["$ref", "anyOf", "oneOf"];
const OBJECT_WORDS: [&str; 5] = [
    "properties",
    "additionalProperties",
    "required",
    "minProperties",
    "maxProperties",
];
const ARRAY_WORDS: [&str; 5] = [
    "items",
    "prefixItems",
    "minItems",
    "maxItems",
    "uniqueItems",
];
const KEYWORDS: [&str; 35] = [
    "False", "None", "True", "and", "as", "assert", "async", "await", "break", "class", "continue",
    "def", "del", "elif", "else", "except", "finally", "for", "from", "global", "if", "import",
    "in", "is", "lambda", "nonlocal", "not", "or", "pass", "raise", "return", "try", "while",
    "with", "yield",
];

/// Whether `name` is a keyword of the program's language, which it could not pass as an
/// argument's name.
pub(crate) fn is_keyword(name: &str) -> bool {
    KEYWORDS.contains(&name)
}

fn is_identifier(name: &str) -> bool {
    let mut chars = name.chars();
    chars.next().is_some_and(|c| c == '_' || c.is_alphabetic())
        && chars.all(|c| c == '_' || c.is_alphanumeric())
}

fn has(s: &Value, key: &str) -> bool {
    s.get(key).is_some()
}

fn node_id(v: &Value) -> usize {
    std::ptr::from_ref(v) as usize
}

/// A local `$ref` into `$defs` or `definitions`, or `None`.
fn resolve<'a>(root: &'a Value, reference: &Value) -> Option<&'a Value> {
    let r = reference.as_str()?;
    if !(r.starts_with("#/$defs/") || r.starts_with("#/definitions/")) {
        return None;
    }
    let mut node = root;
    for part in r[2..].split('/') {
        let part = part.replace("~1", "/").replace("~0", "~");
        node = node.get(&part)?;
    }
    matches!(node, Value::Object(_) | Value::Bool(_)).then_some(node)
}

/// The subschemas the validator visits from `s`, and whether each descends into the value.
fn children(s: &Value) -> Vec<(String, &Value, bool)> {
    let mut out = Vec::new();
    if let Some(Value::Object(props)) = s.get("properties") {
        out.extend(
            props
                .iter()
                .map(|(k, v)| (format!("properties/{k}"), v, true)),
        );
    }
    for key in ["additionalProperties", "items"] {
        if let Some(v @ Value::Object(_)) = s.get(key) {
            out.push((key.to_string(), v, true));
        }
    }
    if let Some(Value::Array(prefix)) = s.get("prefixItems") {
        for (i, v) in prefix.iter().enumerate() {
            if matches!(v, Value::Object(_)) {
                out.push((format!("prefixItems/{i}"), v, true));
            }
        }
    }
    for key in ["anyOf", "oneOf"] {
        if let Some(Value::Array(branches)) = s.get(key) {
            for (i, v) in branches.iter().enumerate() {
                if matches!(v, Value::Object(_)) {
                    out.push((format!("{key}/{i}"), v, false));
                }
            }
        }
    }
    out
}

fn count(v: &Value) -> bool {
    matches!(v, Value::Int(i) if *i >= 0)
}

fn number(v: &Value) -> bool {
    matches!(v, Value::Int(_) | Value::Float(_) | Value::BigInt(_))
}

fn schema_list(v: &Value) -> bool {
    matches!(v, Value::Array(a) if a.iter().all(|x| matches!(x, Value::Object(_) | Value::Bool(_))))
}

/// The value of a keyword as a message shows it.
fn written(v: &Value) -> String {
    match v {
        Value::String(s) => format!("'{s}'"),
        Value::Float(f) => float_repr(*f),
        other => other.to_json(),
    }
}

/// Why a checked keyword's value is not one the validator can check, or `None`.
fn malformed(key: &str, value: &Value) -> Option<String> {
    let bad = |m: &str| Some(m.to_string());
    match key {
        "type" => {
            let names: Vec<&Value> = match value {
                Value::Array(a) => a.iter().collect(),
                other => vec![other],
            };
            let ok = !names.is_empty()
                && names
                    .iter()
                    .all(|n| n.as_str().is_some_and(|n| JSON_TYPES.contains(&n)));
            (!ok).then(|| {
                format!(
                    "must name JSON types ({}); got {}",
                    JSON_TYPES.join(", "),
                    written(value)
                )
            })
        }
        "enum" if !matches!(value, Value::Array(_)) => bad("must be a list"),
        "properties" | "$defs" | "definitions" if !matches!(value, Value::Object(_)) => {
            bad("must be an object")
        }
        "required" if !matches!(value, Value::Array(a) if a.iter().all(|r| r.as_str().is_some())) => {
            bad("must be a list of names")
        }
        "items" if !matches!(value, Value::Object(_) | Value::Bool(_)) => {
            bad("must be one schema (the array form of items is draft 4's tuple: use prefixItems)")
        }
        "additionalProperties" if !matches!(value, Value::Object(_) | Value::Bool(_)) => {
            bad("must be a schema or a boolean")
        }
        "prefixItems" if !schema_list(value) => bad("must be a list of schemas"),
        "anyOf" | "oneOf"
            if !schema_list(value) || matches!(value, Value::Array(a) if a.is_empty()) =>
        {
            bad("must be a list of schemas")
        }
        "$ref" if value.as_str().is_none() => bad("must be a string"),
        "minProperties" | "maxProperties" | "minItems" | "maxItems" | "minLength" | "maxLength"
            if !count(value) =>
        {
            bad("must be an integer from 0")
        }
        "uniqueItems" if !matches!(value, Value::Bool(_)) => bad("must be true or false"),
        "minimum" | "maximum" | "exclusiveMinimum" | "exclusiveMaximum" if !number(value) => {
            bad("must be a number")
        }
        "multipleOf" if !matches!(value, Value::Int(i) if *i > 0) => {
            bad("must be a positive integer for the runner to check it")
        }
        "contentEncoding" if value.as_str() != Some("base64") => {
            bad("must be base64 for the runner to check it")
        }
        _ => None,
    }
}

/// Vet a tool's input schema: its root an object whose properties are names the program can
/// pass, every node reachable using only keywords the validator knows (unless the tool checks
/// its own input), every `$ref` local and resolving, and no chain on one value too long or
/// circular.
pub(crate) fn vet(name: &str, root: &Value, validates_input: bool) -> Result<(), String> {
    let at = format!("{name}: input schema");
    if root.get("type").and_then(Value::as_str) != Some("object") || !root.is_object() {
        return Err(format!(
            "{at}: its root must be {{\"type\": \"object\", ...}}"
        ));
    }
    let props: &[(String, Value)] = match root.get("properties") {
        None => &[],
        Some(Value::Object(p)) => p,
        Some(_) => return Err(format!("{at}: properties must be an object")),
    };
    for (prop, _) in props {
        if !is_identifier(prop) || is_keyword(prop) {
            return Err(format!(
                "{at}: the property '{prop}' is not a Python identifier, or is a keyword; the \
                 program calls the tool with it as a keyword argument (rename it and map it back)"
            ));
        }
    }
    if let Some(Value::Array(required)) = root.get("required") {
        for r in required {
            if let Some(r) = r.as_str()
                && !props.iter().any(|(k, _)| k == r)
            {
                return Err(format!(
                    "{at}: required names '{r}', which is not in properties"
                ));
            }
        }
    }
    Vetting {
        at: &at,
        root,
        lax: validates_input,
    }
    .run()
}

impl Value {
    fn is_object(&self) -> bool {
        matches!(self, Value::Object(_))
    }
}

struct Vetting<'a> {
    at: &'a str,
    root: &'a Value,
    lax: bool,
}

impl<'a> Vetting<'a> {
    fn run(&self) -> Result<(), String> {
        let mut todo: Vec<(String, &'a Value)> = vec![("#".into(), self.root)];
        for container in ["$defs", "definitions"] {
            if let Some(Value::Object(defs)) = self.root.get(container) {
                todo.extend(defs.iter().map(|(k, v)| (format!("#/{container}/{k}"), v)));
            }
        }
        let mut seen = HashSet::new();
        let mut nodes = Vec::new();
        while let Some((path, node)) = todo.pop() {
            if !seen.insert(node_id(node)) {
                continue;
            }
            nodes.push(node);
            todo.extend(self.node(&path, node)?);
        }
        self.no_cycle(&nodes)
    }

    fn node(&self, path: &str, s: &'a Value) -> Result<Vec<(String, &'a Value)>, String> {
        let fail = |what: String| Err(format!("{}: {path}: {what}", self.at));
        let pairs = match s {
            Value::Bool(_) => return Ok(Vec::new()),
            Value::Object(pairs) => pairs,
            _ => return fail("a schema must be an object or a boolean".into()),
        };
        for (key, value) in pairs {
            if IGNORED.contains(&key.as_str()) {
                continue;
            }
            if !CHECKED.contains(&key.as_str()) {
                if self.lax {
                    continue;
                }
                let why = if key == "pattern" {
                    " (pattern stays refused: a regular expression run on a program's text can \
                     backtrack without end)"
                } else {
                    ""
                };
                return fail(format!(
                    "the keyword '{key}' is outside the subset the runner checks; pass \
                     validates_input=True if the tool checks its own input{why}"
                ));
            }
            if let Some(problem) = malformed(key, value) {
                if key == "multipleOf" || key == "contentEncoding" {
                    if self.lax {
                        continue;
                    }
                    return fail(format!(
                        "{key} {problem}; pass validates_input=True if the tool checks it"
                    ));
                }
                return fail(format!("{key} {problem}"));
            }
            if key == "$ref" && resolve(self.root, value).is_none() {
                return fail(format!(
                    "$ref {} is not a local reference into $defs or definitions that resolves",
                    written(value)
                ));
            }
        }
        let mut out: Vec<(String, &'a Value)> = children(s)
            .into_iter()
            .map(|(k, child, _)| (format!("{path}/{k}"), child))
            .collect();
        if let Some(r) = s.get("$ref")
            && let Some(target) = resolve(self.root, r)
        {
            out.push((r.as_str().unwrap_or_default().to_string(), target));
        }
        Ok(out)
    }

    fn same_value(&self, s: &'a Value) -> Vec<&'a Value> {
        let mut out: Vec<&'a Value> = children(s)
            .into_iter()
            .filter(|(_, _, descends)| !descends)
            .map(|(_, c, _)| c)
            .collect();
        if let Some(target) = s.get("$ref").and_then(|r| resolve(self.root, r))
            && target.is_object()
        {
            out.push(target);
        }
        out
    }

    /// No walk along `anyOf`, `oneOf` and `$ref` alone comes back to where it began, and none
    /// passes more than eight nodes, so the validator's recursion is bounded by the value's
    /// depth.
    fn no_cycle(&self, nodes: &[&'a Value]) -> Result<(), String> {
        let mut longest: HashMap<usize, usize> = HashMap::new();
        for start in nodes {
            let mut path = Vec::new();
            self.walk(start, &mut path, &mut longest)?;
        }
        Ok(())
    }

    fn walk(
        &self,
        node: &'a Value,
        path: &mut Vec<usize>,
        longest: &mut HashMap<usize, usize>,
    ) -> Result<usize, String> {
        let id = node_id(node);
        if let Some(n) = longest.get(&id) {
            return Ok(*n);
        }
        if path.contains(&id) {
            return Err(format!(
                "{}: a $ref cycle that does not descend into the value (through properties, \
                 additionalProperties, items or prefixItems) would never end",
                self.at
            ));
        }
        let chain = || {
            format!(
                "{}: a chain of more than {SAME_VALUE_CHAIN} $ref, anyOf or oneOf steps on one \
                 value; shorten it",
                self.at
            )
        };
        if path.len() >= SAME_VALUE_CHAIN {
            return Err(chain());
        }
        path.push(id);
        let mut below = 0;
        for child in self.same_value(node) {
            below = below.max(self.walk(child, path, longest)?);
        }
        path.pop();
        let n = below + 1;
        if n > SAME_VALUE_CHAIN {
            return Err(chain());
        }
        longest.insert(id, n);
        Ok(n)
    }
}

// -------------------------------------------------------------------------------------------
// The validator.

enum Stop {
    TooComplex,
    Invalid(String),
}

/// A key for a value, tagged by type at every level: two values have equal keys exactly when
/// they are equal as JSON with no coercion (true is never 1, 1.0 is never 1).
#[derive(PartialEq, Eq, Hash)]
enum Key {
    N,
    B(bool),
    I(i64),
    Big(String),
    F(u64),
    S(String),
    Y(Vec<u8>),
    L(Vec<Key>),
    D(Vec<(String, Key)>),
}

fn key(v: &Value, charge: &mut dyn FnMut() -> Result<(), Stop>) -> Result<Key, Stop> {
    Ok(match v {
        Value::Null => Key::N,
        Value::Bool(b) => Key::B(*b),
        Value::Int(i) => Key::I(*i),
        Value::BigInt(t) => Key::Big(t.clone()),
        Value::Float(f) => Key::F(if *f == 0.0 { 0 } else { f.to_bits() }),
        Value::String(s) => Key::S(s.clone()),
        Value::Bytes(b) => Key::Y(b.clone()),
        Value::Array(items) => {
            let mut keys = Vec::with_capacity(items.len());
            for item in items {
                charge()?;
                keys.push(key(item, charge)?);
            }
            Key::L(keys)
        }
        Value::Object(pairs) => {
            let mut keys = Vec::with_capacity(pairs.len());
            for (k, item) in pairs {
                charge()?;
                keys.push((k.clone(), key(item, charge)?));
            }
            keys.sort_by(|a, b| a.0.cmp(&b.0));
            Key::D(keys)
        }
    })
}

fn free(_: ()) -> impl FnMut() -> Result<(), Stop> {
    || Ok(())
}

/// Where a value sits in the arguments, as links to its parent, rendered only for a message.
struct At<'p> {
    parent: Option<&'p At<'p>>,
    segment: String,
}

fn place(at: Option<&At<'_>>) -> String {
    let mut parts = Vec::new();
    let mut link = at;
    while let Some(a) = link {
        parts.push(a.segment.as_str());
        link = a.parent;
    }
    parts.reverse();
    let path = parts.concat();
    let path = path.trim_start_matches('.');
    if path.is_empty() {
        "the arguments".into()
    } else {
        format!("argument {path}")
    }
}

fn is_type(name: &str, v: &Value, s: &Value) -> bool {
    match name {
        "string" if s.get("contentEncoding").and_then(Value::as_str) == Some("base64") => {
            matches!(v, Value::Bytes(_))
        }
        "string" => matches!(v, Value::String(_)),
        "integer" => matches!(v, Value::Int(_) | Value::BigInt(_)),
        "number" => matches!(v, Value::Int(_) | Value::BigInt(_) | Value::Float(_)),
        "boolean" => matches!(v, Value::Bool(_)),
        "null" => matches!(v, Value::Null),
        "array" => matches!(v, Value::Array(_)),
        _ => matches!(v, Value::Object(_)),
    }
}

fn type_name<'n>(name: &'n str, s: &Value) -> &'n str {
    if name == "string" && s.get("contentEncoding").and_then(Value::as_str) == Some("base64") {
        "bytes"
    } else {
        name
    }
}

/// How `x` compares with `b`, exactly, whatever mix of integers and floats they are.
fn compare(x: &Value, b: &Value) -> std::cmp::Ordering {
    use std::cmp::Ordering;
    let as_int = |v: &Value| match v {
        Value::BigInt(t) => t.parse().map(Value::Int).ok(),
        _ => None,
    };
    if let Some(x) = as_int(x) {
        return compare(&x, b);
    }
    if let Some(b) = as_int(b) {
        return compare(x, &b);
    }
    match (x, b) {
        (Value::Int(a), Value::Int(c)) => a.cmp(c),
        (Value::Int(a), Value::Float(f)) => int_vs_float(*a, *f),
        (Value::Float(f), Value::Int(c)) => int_vs_float(*c, *f).reverse(),
        (Value::Float(a), Value::Float(c)) => a.partial_cmp(c).unwrap_or(Ordering::Equal),
        (Value::Float(f), _) if f.is_infinite() => f.total_cmp(&0.0),
        (_, Value::Float(f)) if f.is_infinite() => 0.0_f64.total_cmp(f),
        // One side is a `BigInt`, which is past the range of an `Int`. A float that large has no
        // fraction, so whole digits decide.
        _ => by_digits(&digits(x), &digits(b)),
    }
}

/// A finite number's sign and whole digits.
fn digits(v: &Value) -> String {
    match v {
        Value::Int(i) => i.to_string(),
        Value::BigInt(t) => t.clone(),
        Value::Float(f) => format!("{:.0}", f.trunc()),
        _ => "0".to_owned(),
    }
}

fn by_digits(x: &str, b: &str) -> std::cmp::Ordering {
    fn split(t: &str) -> (bool, &str) {
        let (negative, digits) = t.strip_prefix('-').map_or((false, t), |d| (true, d));
        let digits = digits.trim_start_matches('0');
        (negative && !digits.is_empty(), digits)
    }
    let ((x_negative, x), (b_negative, b)) = (split(x), split(b));
    let size = x.len().cmp(&b.len()).then_with(|| x.cmp(b));
    match (x_negative, b_negative) {
        (false, false) => size,
        (true, true) => size.reverse(),
        (true, false) => std::cmp::Ordering::Less,
        (false, true) => std::cmp::Ordering::Greater,
    }
}

fn int_vs_float(i: i64, f: f64) -> std::cmp::Ordering {
    use std::cmp::Ordering;
    if f >= 9.223_372_036_854_776e18 {
        return Ordering::Less;
    }
    if f < -9.223_372_036_854_776e18 {
        return Ordering::Greater;
    }
    let whole = f.trunc();
    match i.cmp(&(whole as i64)) {
        Ordering::Equal if f > whole => Ordering::Less,
        Ordering::Equal if f < whole => Ordering::Greater,
        other => other,
    }
}

/// Whether `x` is not a multiple of `m`, exactly.
fn not_multiple(x: &Value, m: i64) -> bool {
    match x {
        Value::Int(i) => i.rem_euclid(m) != 0,
        Value::Float(f) => f % (m as f64) != 0.0,
        Value::BigInt(t) => {
            let mut rest: i128 = 0;
            for d in t.trim_start_matches('-').bytes() {
                rest = (rest * 10 + i128::from(d - b'0')) % i128::from(m);
            }
            rest != 0
        }
        _ => false,
    }
}

/// Checks a decoded value against a vetted schema, counting its work: one step for each schema
/// node a value is checked against, and for each value below one a key is made for.
pub(crate) struct Validator<'a> {
    root: &'a Value,
    budget: usize,
    steps: usize,
    keysets: HashMap<(usize, bool), HashSet<Key>>,
}

impl<'a> Validator<'a> {
    pub(crate) fn new(root: &'a Value) -> Self {
        Self {
            root,
            budget: VALIDATION_STEPS,
            steps: 0,
            keysets: HashMap::new(),
        }
    }

    /// `None`, or what is wrong with `value`.
    pub(crate) fn check(&mut self, value: &Value) -> Option<String> {
        match self.visit(self.root, value, None) {
            Ok(()) => None,
            Err(Stop::TooComplex) => Some(TOO_COMPLEX.into()),
            Err(Stop::Invalid(m)) => Some(m),
        }
    }

    fn step(&mut self) -> Result<(), Stop> {
        if self.steps >= self.budget {
            return Err(Stop::TooComplex);
        }
        self.steps += 1;
        Ok(())
    }

    fn value_key(&mut self, v: &Value) -> Result<Key, Stop> {
        let (budget, mut steps) = (self.budget, self.steps);
        let mut charge = || {
            if steps >= budget {
                return Err(Stop::TooComplex);
            }
            steps += 1;
            Ok(())
        };
        let k = key(v, &mut charge);
        self.steps = steps;
        k
    }

    fn allowed(&mut self, s: &Value, is_enum: bool, k: &Key) -> bool {
        let set = self
            .keysets
            .entry((node_id(s), is_enum))
            .or_insert_with(|| {
                let list: Vec<&Value> = if is_enum {
                    match s.get("enum") {
                        Some(Value::Array(a)) => a.iter().collect(),
                        _ => Vec::new(),
                    }
                } else {
                    s.get("const").into_iter().collect()
                };
                list.into_iter()
                    .filter_map(|e| key(e, &mut free(())).ok())
                    .collect()
            });
        set.contains(k)
    }

    fn visit(&mut self, s: &Value, value: &Value, at: Option<&At<'_>>) -> Result<(), Stop> {
        self.step()?;
        let invalid = |m: String| Err(Stop::Invalid(format!("{}: {m}", place(at))));
        let empty = Value::Object(Vec::new());
        let s = match s {
            Value::Bool(false) => return invalid("no value is allowed here".into()),
            Value::Bool(true) => &empty,
            other => other,
        };
        let delegates = DELEGATES.iter().any(|k| has(s, k));
        if matches!(value, Value::Bytes(_)) && !has(s, "type") && !delegates {
            return invalid(
                "bytes are accepted only where the schema says {\"type\": \"string\", \
                 \"contentEncoding\": \"base64\"}"
                    .into(),
            );
        }
        if let Some(r) = s.get("$ref")
            && let Some(target) = resolve(self.root, r)
        {
            self.visit(target, value, at)?;
        }
        if let Some(t) = s.get("type") {
            let names: Vec<&str> = match t {
                Value::Array(a) => a.iter().filter_map(Value::as_str).collect(),
                other => other.as_str().into_iter().collect(),
            };
            if !names.iter().any(|n| is_type(n, value, s)) {
                let want: Vec<&str> = names.iter().map(|n| type_name(n, s)).collect();
                return invalid(format!(
                    "expected {}, got {}",
                    want.join(" or "),
                    kind_of(value)
                ));
            }
        }
        if has(s, "enum") || has(s, "const") {
            let k = self.value_key(value)?;
            if has(s, "enum") && !self.allowed(s, true, &k) {
                return invalid(format!("{} is not one of the allowed values", shown(value)));
            }
            if has(s, "const") && !self.allowed(s, false, &k) {
                return invalid(format!("{} is not the allowed value", shown(value)));
            }
        }
        let words = |list: &[&str]| list.iter().any(|k| has(s, k));
        match value {
            Value::Object(pairs) if !delegates || words(&OBJECT_WORDS) => {
                self.object(s, pairs, at)?
            }
            Value::Array(items) if !delegates || words(&ARRAY_WORDS) => self.array(s, items, at)?,
            Value::String(text) => length(s, text.chars().count(), at, "characters")?,
            Value::Bytes(b) => length(s, b.len(), at, "bytes")?,
            Value::Int(_) | Value::Float(_) | Value::BigInt(_) => bounds(s, value, at)?,
            _ => {}
        }
        self.branches(s, value, at)
    }

    fn branches(&mut self, s: &Value, value: &Value, at: Option<&At<'_>>) -> Result<(), Stop> {
        if let Some(Value::Array(branches)) = s.get("anyOf") {
            let mut first: Option<String> = None;
            let mut matched = false;
            for branch in branches {
                match self.visit(branch, value, at) {
                    Ok(()) => {
                        matched = true;
                        break;
                    }
                    Err(Stop::Invalid(e)) => {
                        first.get_or_insert(e);
                    }
                    Err(stop) => return Err(stop),
                }
            }
            if !matched {
                return Err(Stop::Invalid(format!(
                    "{}: matches none of anyOf ({})",
                    place(at),
                    first.unwrap_or_default()
                )));
            }
        }
        if let Some(Value::Array(branches)) = s.get("oneOf") {
            let mut matched = 0;
            let mut first = String::new();
            for branch in branches {
                match self.visit(branch, value, at) {
                    Ok(()) => matched += 1,
                    Err(Stop::Invalid(e)) => {
                        if first.is_empty() {
                            first = e;
                        }
                    }
                    Err(stop) => return Err(stop),
                }
            }
            if matched != 1 {
                let why = if matched == 0 {
                    format!("none ({first})")
                } else {
                    matched.to_string()
                };
                return Err(Stop::Invalid(format!(
                    "{}: must match exactly one of oneOf; it matches {why}",
                    place(at)
                )));
            }
        }
        Ok(())
    }

    fn object(
        &mut self,
        s: &Value,
        pairs: &[(String, Value)],
        at: Option<&At<'_>>,
    ) -> Result<(), Stop> {
        let invalid = |m: String| Err(Stop::Invalid(format!("{}: {m}", place(at))));
        let props: &[(String, Value)] = match s.get("properties") {
            Some(Value::Object(p)) => p,
            _ => &[],
        };
        if let Some(Value::Array(required)) = s.get("required") {
            for name in required.iter().filter_map(Value::as_str) {
                if !pairs.iter().any(|(k, _)| k == name) {
                    return invalid(format!("missing the required argument {}", echo(name)));
                }
            }
        }
        let n = pairs.len();
        if let Some(Value::Int(m)) = s.get("minProperties")
            && (n as i64) < *m
        {
            return invalid(format!("at least {m} keys, got {n}"));
        }
        if let Some(Value::Int(m)) = s.get("maxProperties")
            && (n as i64) > *m
        {
            return invalid(format!("at most {m} keys, got {n}"));
        }
        let closed = Value::Bool(!has(s, "properties"));
        let extra = s.get("additionalProperties").unwrap_or(&closed);
        for (k, v) in pairs {
            if let Some((_, schema)) = props.iter().find(|(p, _)| p == k) {
                let here = At {
                    parent: at,
                    segment: format!(".{k}"),
                };
                self.visit(schema, v, Some(&here))?;
            } else if matches!(extra, Value::Bool(false)) {
                return invalid(format!("unknown argument {}", echo(k)));
            } else {
                let here = At {
                    parent: at,
                    segment: format!(".{}", echo(k)),
                };
                self.visit(extra, v, Some(&here))?;
            }
        }
        Ok(())
    }

    fn array(&mut self, s: &Value, items: &[Value], at: Option<&At<'_>>) -> Result<(), Stop> {
        let invalid = |m: String| Err(Stop::Invalid(format!("{}: {m}", place(at))));
        let n = items.len();
        if let Some(Value::Int(m)) = s.get("minItems")
            && (n as i64) < *m
        {
            return invalid(format!("at least {m} items, got {n}"));
        }
        if let Some(Value::Int(m)) = s.get("maxItems")
            && (n as i64) > *m
        {
            return invalid(format!("at most {m} items, got {n}"));
        }
        if s.get("uniqueItems") == Some(&Value::Bool(true)) {
            let mut seen = HashSet::new();
            for (i, item) in items.iter().enumerate() {
                self.step()?;
                let k = self.value_key(item)?;
                if !seen.insert(k) {
                    return invalid(format!("the items must be unique; item {i} repeats one"));
                }
            }
        }
        let prefix: &[Value] = match s.get("prefixItems") {
            Some(Value::Array(p)) => p,
            _ => &[],
        };
        let open = Value::Bool(true);
        let rest = s.get("items").unwrap_or(&open);
        for (i, item) in items.iter().enumerate() {
            let here = At {
                parent: at,
                segment: format!("[{i}]"),
            };
            self.visit(prefix.get(i).unwrap_or(rest), item, Some(&here))?;
        }
        Ok(())
    }
}

fn length(s: &Value, n: usize, at: Option<&At<'_>>, unit: &str) -> Result<(), Stop> {
    let invalid = |m: String| Err(Stop::Invalid(format!("{}: {m}", place(at))));
    if let Some(Value::Int(m)) = s.get("minLength")
        && (n as i64) < *m
    {
        return invalid(format!("at least {m} {unit}, got {n}"));
    }
    if let Some(Value::Int(m)) = s.get("maxLength")
        && (n as i64) > *m
    {
        return invalid(format!("at most {m} {unit}, got {n}"));
    }
    Ok(())
}

fn bounds(s: &Value, x: &Value, at: Option<&At<'_>>) -> Result<(), Stop> {
    use std::cmp::Ordering::{Greater, Less};
    let checks: [(&str, &str, &[std::cmp::Ordering]); 4] = [
        ("minimum", "must be at least", &[Less]),
        ("maximum", "must be at most", &[Greater]),
        (
            "exclusiveMinimum",
            "must be above",
            &[Less, std::cmp::Ordering::Equal],
        ),
        (
            "exclusiveMaximum",
            "must be below",
            &[Greater, std::cmp::Ordering::Equal],
        ),
    ];
    for (word, says, failing) in checks {
        if let Some(b) = s.get(word).filter(|b| number(b))
            && failing.contains(&compare(x, b))
        {
            return Err(Stop::Invalid(format!(
                "{}: {says} {}, got {}",
                place(at),
                written(b),
                shown(x)
            )));
        }
    }
    if let Some(Value::Int(m)) = s.get("multipleOf")
        && *m > 0
        && not_multiple(x, *m)
    {
        return Err(Stop::Invalid(format!(
            "{}: must be a multiple of {m}, got {}",
            place(at),
            shown(x)
        )));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn schema(text: &str) -> Value {
        Value::parse(text).unwrap()
    }

    #[test]
    fn arguments_are_checked_with_no_coercion() {
        let s = schema(
            r#"{"type":"object","properties":{"n":{"type":"integer","minimum":1},
                "tags":{"type":"array","items":{"type":"string"},"uniqueItems":true}},
                "required":["n"],"additionalProperties":false}"#,
        );
        vet("t", &s, false).unwrap();
        let check = |v: &str| Validator::new(&s).check(&Value::parse(v).unwrap());
        assert_eq!(check(r#"{"n":2}"#), None);
        assert_eq!(
            check(r#"{"n":true}"#).unwrap(),
            "argument n: expected integer, got boolean"
        );
        assert_eq!(
            check(r#"{"n":0}"#).unwrap(),
            "argument n: must be at least 1, got 0"
        );
        assert_eq!(
            check(r#"{}"#).unwrap(),
            "the arguments: missing the required argument 'n'"
        );
        assert_eq!(
            check(r#"{"n":1,"x":1}"#).unwrap(),
            "the arguments: unknown argument 'x'"
        );
        assert_eq!(
            check(r#"{"n":1,"tags":["a","a"]}"#).unwrap(),
            "argument tags: the items must be unique; item 1 repeats one"
        );
    }

    #[test]
    fn a_bound_holds_exactly_past_what_a_float_can_tell_apart() {
        let refused = |keyword: &str, bound: &str, value: &str| {
            let s = schema(&format!(
                r#"{{"type":"object","properties":{{"n":{{"type":"number","{keyword}":{bound}}}}}}}"#
            ));
            let args = Value::parse(&format!(r#"{{"n":{value}}}"#)).unwrap();
            Validator::new(&s).check(&args).is_some()
        };
        let most = "9223372036854775807";
        let above = "9223372036854775808";
        assert!(!refused("maximum", most, most));
        assert!(refused("maximum", most, above));
        assert!(refused("minimum", above, most));
        assert!(refused(
            "minimum",
            "-9223372036854775808",
            "-9223372036854775809"
        ));
        assert!(!refused("maximum", above, above));
        assert!(refused("exclusiveMaximum", above, above));
        assert!(refused(
            "maximum",
            "18446744073709551616",
            "18446744073709551617"
        ));
        assert!(refused(
            "maximum",
            "-18446744073709551617",
            "-18446744073709551616"
        ));
        assert!(refused(
            "maximum",
            "18446744073709551616",
            "100000000000000000000"
        ));
        let infinite = Value::Float(f64::INFINITY);
        let long = Value::BigInt("9".repeat(400));
        assert!(compare(&infinite, &long).is_gt() && compare(&long, &infinite).is_lt());
        let least = Value::Float(f64::NEG_INFINITY);
        assert!(compare(&least, &long).is_lt() && compare(&long, &least).is_gt());
        // The float 1.8446744073709552e19 is 2 to the 64th, exactly.
        assert!(!refused(
            "maximum",
            "1.8446744073709552e19",
            "18446744073709551616"
        ));
        assert!(refused(
            "maximum",
            "1.8446744073709552e19",
            "18446744073709551617"
        ));
        assert!(refused(
            "minimum",
            "18446744073709551617",
            "1.8446744073709552e19"
        ));
        assert!(!refused("maximum", "1e300", "18446744073709551617"));
        // A Rust caller can write a small number as a `BigInt`.
        let five = Value::big_int("5").unwrap();
        let halfway = Value::Float(5.5);
        assert!(compare(&five, &halfway).is_lt() && compare(&halfway, &five).is_gt());
        assert!(compare(&Value::big_int("-5").unwrap(), &Value::Float(-5.5)).is_gt());
    }

    #[test]
    fn a_schema_outside_the_subset_is_refused() {
        let s = schema(r#"{"type":"object","properties":{"q":{"type":"string","pattern":"a"}}}"#);
        assert!(
            vet("t", &s, false)
                .unwrap_err()
                .contains("pattern stays refused")
        );
        assert!(vet("t", &s, true).is_ok());
        let cyc = schema(r##"{"type":"object","$defs":{"a":{"$ref":"#/$defs/a"}}}"##);
        assert!(vet("t", &cyc, false).unwrap_err().contains("cycle"));
    }
}
