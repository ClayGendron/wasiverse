#![forbid(unsafe_code)]
//! Tools: functions of the caller's own that a program calls through the tool protocol, one
//! compact JSON frame each way through the program's host import.
//!
//! The protocol is written here once: the frames a run admits and its limits, the strict parse
//! of a request, the schema subset its arguments are checked against, the `list` and `call`
//! operations, the encoding of each answer, the record of every frame, and what a call that runs
//! out of time or is cancelled answers. A blocking run calls the gate and the tools itself; a
//! run stepped by hand hands each out as [`crate::Event::Gate`] and [`crate::Event::Tool`].
//!
//! ```no_run
//! use wasiverse::tools::{Tool, Value};
//! use wasiverse::{RunOptions, Wasiverse};
//!
//! let schema = Value::parse(
//!     r#"{"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}"#,
//! )?;
//! let region = Tool::new("lookup_region", "The region of a country code.", schema, |args| {
//!     let code = args.get("code").and_then(Value::as_str).unwrap_or_default();
//!     Ok(Value::from(if code == "FR" { "EMEA" } else { "other" }))
//! })?;
//! let wv = Wasiverse::new()?;
//! let mut opts = RunOptions::default();
//! opts.tools = vec![region];
//! let code = "from host import tools\nprint(tools.lookup_region(code='FR'))";
//! let done = wv.run("python", &["-c", code], opts)?;
//! assert_eq!(done.stdout, b"EMEA\n");
//! # Ok::<(), wasiverse::Error>(())
//! ```

mod bound;
mod host;
pub(crate) mod json;
mod schema;

pub use bound::RunningCalls;
pub(crate) use bound::{Bound, Ran};
pub(crate) use host::{Step, ToolHost};
pub use json::Value;
pub(crate) use schema::is_keyword;

use crate::error::Error;
use crate::options::invalid;
use std::fmt;
use std::sync::Arc;
use std::time::Duration;

/// The version of the protocol this library speaks.
pub const PROTOCOL_VERSION: u32 = 1;

/// The function a [`Tool`] calls with the checked arguments.
pub(crate) type ToolFn = dyn Fn(Value) -> Result<Value, Error> + Send + Sync;

/// A function of the caller's own the program may call, with the schema its arguments must fit.
///
/// The function fails with a message the program reads by returning [`Error::ToolError`], and
/// refuses with one by returning [`Error::ToolDenied`]; any other error reaches the program only
/// as "(internal error)", and its text is kept in the record as the call's `fault`. A tool is
/// cheap to clone: every clone calls the same function.
#[derive(Clone)]
pub struct Tool(Arc<ToolInner>);

struct ToolInner {
    name: String,
    description: String,
    input_schema: Value,
    output_schema: Option<Value>,
    validates_input: bool,
    timeout: Option<Duration>,
    hints: [bool; 4],
    f: Box<ToolFn>,
}

const HINTS: [&str; 4] = [
    "readOnlyHint",
    "destructiveHint",
    "idempotentHint",
    "openWorldHint",
];

impl fmt::Debug for Tool {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Tool")
            .field("name", &self.0.name)
            .field("timeout", &self.0.timeout)
            .finish_non_exhaustive()
    }
}

impl Tool {
    /// A tool named `name` (a letter, then up to 63 letters, digits or underscores), described to
    /// the program by `description`, whose arguments must fit `input_schema`, an object schema in
    /// the protocol's subset. The schema is vetted here; one outside the subset is refused.
    pub fn new(
        name: impl Into<String>,
        description: impl Into<String>,
        input_schema: impl Into<Value>,
        f: impl Fn(Value) -> Result<Value, Error> + Send + Sync + 'static,
    ) -> Result<Tool, Error> {
        Tool::builder(name, description, input_schema, f).build()
    }

    /// A tool with more than [`Tool::new`] sets: a time limit, an output schema, the hints shown
    /// to the program, and whether the function checks its own input.
    pub fn builder(
        name: impl Into<String>,
        description: impl Into<String>,
        input_schema: impl Into<Value>,
        f: impl Fn(Value) -> Result<Value, Error> + Send + Sync + 'static,
    ) -> ToolBuilder {
        ToolBuilder(ToolInner {
            name: name.into(),
            description: description.into(),
            input_schema: input_schema.into(),
            output_schema: None,
            validates_input: false,
            timeout: None,
            hints: [false; 4],
            f: Box::new(f),
        })
    }

    pub fn name(&self) -> &str {
        &self.0.name
    }

    pub fn description(&self) -> &str {
        &self.0.description
    }

    pub fn input_schema(&self) -> &Value {
        &self.0.input_schema
    }

    pub fn output_schema(&self) -> Option<&Value> {
        self.0.output_schema.as_ref()
    }

    /// The longest one call may run, or `None` for no bound beyond the run's own.
    pub fn timeout(&self) -> Option<Duration> {
        self.0.timeout
    }

    /// The tool as the `list` answer describes it, in the Model Context Protocol's field names:
    /// `name`, `description`, `inputSchema`, and `outputSchema` and `annotations` when it has
    /// them.
    pub fn descriptor(&self) -> Value {
        let mut d = vec![
            ("name".to_string(), Value::from(self.0.name.as_str())),
            (
                "description".to_string(),
                Value::from(self.0.description.as_str()),
            ),
            ("inputSchema".to_string(), self.0.input_schema.clone()),
        ];
        if let Some(out) = &self.0.output_schema {
            d.push(("outputSchema".to_string(), out.clone()));
        }
        let hints: Vec<(String, Value)> = HINTS
            .iter()
            .zip(self.0.hints)
            .filter(|(_, on)| *on)
            .map(|(name, _)| (name.to_string(), Value::Bool(true)))
            .collect();
        if !hints.is_empty() {
            d.push(("annotations".to_string(), Value::Object(hints)));
        }
        Value::Object(d)
    }

    /// Call the function with `arguments`, on this thread, unchecked.
    pub fn call(&self, arguments: Value) -> Result<Value, Error> {
        (self.0.f)(arguments)
    }
}

/// A [`Tool`] being described; [`ToolBuilder::build`] vets it.
pub struct ToolBuilder(ToolInner);

impl ToolBuilder {
    /// The longest one call may run. A call past it is answered `timeout`.
    pub fn timeout(mut self, limit: Duration) -> Self {
        self.0.timeout = Some(limit);
        self
    }

    /// A schema of what the tool returns, shown to the program and never checked.
    pub fn output_schema(mut self, schema: impl Into<Value>) -> Self {
        self.0.output_schema = Some(schema.into());
        self
    }

    /// Let schema keywords outside the protocol's subset through, unchecked, for a function that
    /// checks its own input.
    pub fn validates_input(mut self, yes: bool) -> Self {
        self.0.validates_input = yes;
        self
    }

    /// Shown to the program as the Model Context Protocol's `readOnlyHint`; it grants nothing.
    pub fn read_only(mut self, yes: bool) -> Self {
        self.0.hints[0] = yes;
        self
    }

    /// Shown as `destructiveHint`; it grants nothing.
    pub fn destructive(mut self, yes: bool) -> Self {
        self.0.hints[1] = yes;
        self
    }

    /// Shown as `idempotentHint`; it grants nothing.
    pub fn idempotent(mut self, yes: bool) -> Self {
        self.0.hints[2] = yes;
        self
    }

    /// Shown as `openWorldHint`; it grants nothing.
    pub fn open_world(mut self, yes: bool) -> Self {
        self.0.hints[3] = yes;
        self
    }

    /// The tool, with its name and schema vetted.
    pub fn build(self) -> Result<Tool, Error> {
        let t = self.0;
        let name = &t.name;
        let shaped = name.len() <= 64
            && name.chars().next().is_some_and(|c| c.is_ascii_alphabetic())
            && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_');
        if !shaped || schema::is_keyword(name) {
            return Err(invalid(format!(
                "the tool name '{name}' must be a letter, then up to 63 letters, digits or \
                 underscores, and not a keyword"
            )));
        }
        if t.timeout == Some(Duration::ZERO) {
            return Err(invalid(format!("{name}: timeout must be above 0, or None")));
        }
        schema::vet(name, &t.input_schema, t.validates_input).map_err(invalid)?;
        Ok(Tool(Arc::new(t)))
    }
}

/// One tool call, as the gate sees it and as a run stepped by hand hands it out.
#[derive(Debug, Clone)]
#[non_exhaustive]
pub struct ToolCall {
    /// The frame's number in this run or turn, from 1.
    pub seq: u64,
    /// The tool the program called.
    pub tool: Tool,
    /// The arguments, checked against the tool's input schema and decoded.
    pub arguments: Value,
    /// The frame's length in bytes.
    pub request_bytes: usize,
}

impl ToolCall {
    /// Call the tool with the call's arguments.
    pub fn run(&self) -> Result<Value, Error> {
        self.tool.call(self.arguments.clone())
    }
}

/// The function that allows or refuses each call before its tool runs: `Ok(true)` allows it,
/// `Ok(false)` refuses it, and [`Error::ToolDenied`] or [`Error::ToolError`] refuses it with
/// that message. Any other error refuses it too, its text kept in the record as the `fault`.
#[derive(Clone)]
pub struct Gate(pub(crate) Arc<GateFn>);

/// The function a [`Gate`] holds.
pub(crate) type GateFn = dyn Fn(&ToolCall) -> Result<bool, Error> + Send + Sync;

impl Gate {
    /// The gate `f`.
    pub fn new(f: impl Fn(&ToolCall) -> Result<bool, Error> + Send + Sync + 'static) -> Self {
        Self(Arc::new(f))
    }
}

impl fmt::Debug for Gate {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("Gate(..)")
    }
}

/// One frame, as the record lists it. Nothing in it measures time.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct ToolOutcome {
    /// The frame's number in this run or turn, from 1.
    pub seq: u64,
    /// `"list"`, `"call"`, or `None` when the frame was not read.
    pub op: Option<String>,
    /// The tool's name, or the name the program gave, cut to 64 characters.
    pub tool: Option<String>,
    /// `"ok"`, or the kind of failure the program was told.
    pub outcome: String,
    /// What the program was told on a failure.
    pub message: Option<String>,
    pub request_bytes: usize,
    pub response_bytes: usize,
    /// An error not meant for the program: its first line.
    pub fault: Option<String>,
    /// Whether the tool still ran when the program was answered.
    pub abandoned: bool,
}

/// Every frame of a run or a turn counted, the first 1,000 listed.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct ToolRecord {
    /// Every frame the program sent.
    pub requests: u64,
    /// The first 1,000 frames.
    pub outcomes: Vec<ToolOutcome>,
    /// How many frames are counted and not listed.
    pub unlisted: u64,
    /// Every call answered while its tool ran on, listed or not.
    pub abandoned: u64,
}
