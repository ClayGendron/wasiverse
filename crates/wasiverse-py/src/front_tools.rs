#![deny(unsafe_code)]
//! Tools at the front door, bound for Python. The front door reads each frame, checks it against
//! the tool's schema and its budgets, and keeps the record; Python runs the gate and the tool,
//! with its own threads and event loop, and answers each call with its value or how it ended.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{
    PyBool, PyByteArray, PyBytes, PyDict, PyFloat, PyInt, PyList, PyMemoryView, PyString, PyTuple,
};
use std::time::Duration;
use wasiverse::tools::{RunningCalls, Tool, ToolCall, ToolRecord, Value};
use wasiverse::{Answer, Error};

/// Each of the caller's tools, from the descriptors Python's layer builds. The front door never
/// calls the function a tool holds here: a stepped run hands every call to Python.
pub(crate) fn tools_from_py(list: Option<Bound<'_, PyList>>) -> PyResult<Vec<Tool>> {
    let Some(list) = list else {
        return Ok(Vec::new());
    };
    let mut out = Vec::new();
    for item in list.iter() {
        let d = item.cast::<PyDict>()?;
        let text = |key: &str| -> PyResult<Option<String>> {
            match d.get_item(key)? {
                Some(v) if !v.is_none() => Ok(Some(v.extract()?)),
                _ => Ok(None),
            }
        };
        let parse =
            |json: String| Value::parse(&json).map_err(|e| PyValueError::new_err(e.to_string()));
        let name = text("name")?.unwrap_or_default();
        let schema = parse(text("input_schema")?.unwrap_or_default())?;
        let hints: [bool; 4] = d
            .get_item("hints")?
            .map(|h| h.extract())
            .transpose()?
            .unwrap_or([false; 4]);
        let mut b = Tool::builder(
            name,
            text("description")?.unwrap_or_default(),
            schema,
            |_| {
                Err(Error::Invalid {
                    message: "a Python tool runs in Python".to_string(),
                })
            },
        )
        .validates_input(
            d.get_item("validates_input")?
                .map(|v| v.extract())
                .transpose()?
                .unwrap_or(false),
        )
        .read_only(hints[0])
        .destructive(hints[1])
        .idempotent(hints[2])
        .open_world(hints[3]);
        if let Some(out_schema) = text("output_schema")? {
            b = b.output_schema(parse(out_schema)?);
        }
        if let Some(Ok(secs)) = d
            .get_item("timeout_s")?
            .filter(|v| !v.is_none())
            .map(|v| v.extract::<f64>())
        {
            b = b.timeout(crate::front::seconds_of("timeout_s", secs)?);
        }
        out.push(
            b.build()
                .map_err(|e| PyValueError::new_err(e.to_string()))?,
        );
    }
    Ok(out)
}

/// A call as Python reads it: its number, its tool's name, its arguments as Python objects and
/// its size.
pub(crate) fn call_to_py(py: Python<'_>, d: &Bound<'_, PyDict>, call: &ToolCall) -> PyResult<()> {
    d.set_item("seq", call.seq)?;
    d.set_item("tool", call.tool.name())?;
    d.set_item("request_bytes", call.request_bytes)?;
    // Arguments Python cannot hold (an integer past its digit limit) are the program's own
    // mistake: the call is answered as invalid, and the run goes on.
    match value_to_py(py, &call.arguments) {
        Ok(arguments) => d.set_item("arguments", arguments),
        Err(e) => {
            d.set_item("arguments", PyDict::new(py))?;
            d.set_item("unreadable", e.value(py).str()?)
        }
    }
}

/// A value the front door read from a frame, as the Python object a tool takes.
fn value_to_py(py: Python<'_>, v: &Value) -> PyResult<Py<PyAny>> {
    Ok(match v {
        Value::Null => py.None(),
        Value::Bool(b) => b.into_pyobject(py)?.to_owned().into_any().unbind(),
        Value::Int(i) => i.into_pyobject(py)?.into_any().unbind(),
        Value::BigInt(text) => py.get_type::<PyInt>().call1((text.as_str(),))?.unbind(),
        Value::Float(f) => f.into_pyobject(py)?.into_any().unbind(),
        Value::String(s) => s.into_pyobject(py)?.into_any().unbind(),
        Value::Bytes(b) => PyBytes::new(py, b).into_any().unbind(),
        Value::Array(items) => {
            let list = PyList::empty(py);
            for i in items {
                list.append(value_to_py(py, i)?)?;
            }
            list.into_any().unbind()
        }
        Value::Object(pairs) => {
            let d = PyDict::new(py);
            for (k, i) in pairs {
                d.set_item(k, value_to_py(py, i)?)?;
            }
            d.into_any().unbind()
        }
    })
}

/// The tool's value for the call that waits: None, a bool, an int, a float, a str, bytes, a
/// list or tuple, or a dict with str keys. A value with no JSON form fails the call as an internal
/// error, the reason kept in the record.
pub(crate) fn value_answer(value: &Bound<'_, PyAny>) -> Answer {
    Answer::Tool(value_of(value, 0).map_err(|why| Error::Invalid {
        message: format!("_NotJSON: {why}"),
    }))
}

/// How deep a value may nest before it is refused here; the front door refuses shallower ones
/// with its own words, and this bound only keeps the conversion off the stack's end.
const VALUE_DEPTH: usize = 1000;

fn value_of(v: &Bound<'_, PyAny>, depth: usize) -> Result<Value, String> {
    if depth > VALUE_DEPTH {
        return Err(format!("the value nests deeper than {VALUE_DEPTH} levels"));
    }
    let text = |e: PyErr| e.to_string();
    if v.is_none() {
        return Ok(Value::Null);
    }
    if let Ok(b) = v.cast::<PyBool>() {
        return Ok(Value::Bool(b.is_true()));
    }
    let integer = |i: &Bound<'_, PyAny>| -> Result<Value, String> {
        Ok(match i.extract::<i64>() {
            Ok(n) => Value::Int(n),
            Err(_) => Value::BigInt(i.str().map_err(text)?.to_string()),
        })
    };
    if v.is_instance_of::<PyInt>() {
        return integer(v);
    }
    if let Ok(f) = v.cast::<PyFloat>() {
        return Ok(Value::Float(f.value()));
    }
    if let Ok(s) = v.cast::<PyString>() {
        return Ok(Value::String(s.to_str().map_err(text)?.to_string()));
    }
    if let Ok(b) = v.cast::<PyBytes>() {
        return Ok(Value::Bytes(b.as_bytes().to_vec()));
    }
    if v.is_instance_of::<PyByteArray>() || v.is_instance_of::<PyMemoryView>() {
        let py = v.py();
        let bytes = py
            .get_type::<PyBytes>()
            .call1((v,))
            .map_err(text)?
            .extract::<Vec<u8>>()
            .map_err(text)?;
        return Ok(Value::Bytes(bytes));
    }
    if v.is_instance_of::<PyList>() || v.is_instance_of::<PyTuple>() {
        let mut items = Vec::new();
        for i in v.try_iter().map_err(text)? {
            items.push(value_of(&i.map_err(text)?, depth + 1)?);
        }
        return Ok(Value::Array(items));
    }
    if let Ok(d) = v.cast::<PyDict>() {
        let mut pairs = Vec::with_capacity(d.len());
        for (k, i) in d.iter() {
            let Ok(key) = k.cast::<PyString>() else {
                let kind = k.get_type().name().map_err(text)?;
                return Err(format!("a dict key of type {kind}, not str"));
            };
            pairs.push((
                key.to_str().map_err(text)?.to_string(),
                value_of(&i, depth + 1)?,
            ));
        }
        return Ok(Value::Object(pairs));
    }
    // A number of another type (a NumPy scalar, a Fraction) by the protocols Python's own
    // numbers keep: an integer by `__index__`, a real by `__float__`.
    let py = v.py();
    let numbers = py.import("numbers").map_err(text)?;
    if v.is_instance(&numbers.getattr("Integral").map_err(text)?)
        .map_err(text)?
    {
        let operator = py.import("operator").map_err(text)?;
        return integer(&operator.call_method1("index", (v,)).map_err(text)?);
    }
    if v.is_instance(&numbers.getattr("Real").map_err(text)?)
        .map_err(text)?
    {
        let f: f64 = py
            .get_type::<PyFloat>()
            .call1((v,))
            .map_err(text)?
            .extract()
            .map_err(text)?;
        return Ok(Value::Float(f));
    }
    let kind = v.get_type().name().map_err(text)?;
    Err(format!("a {kind} has no JSON form"))
}

/// The gate's verdict for the call that waits: allowed or refused, refused with the message a
/// `ToolError` gave, or failed closed with the fault kept in the record.
pub(crate) fn gate_answer(allowed: bool, message: Option<String>, fault: Option<String>) -> Answer {
    Answer::Gate(match (message, fault) {
        (Some(message), _) => Err(Error::ToolDenied { message }),
        (None, Some(fault)) => Err(Error::Invalid { message: fault }),
        (None, None) => Ok(allowed),
    })
}

/// The tool's failure for the call that waits: refused or failed with the message a
/// `ToolDenied` or `ToolError` gave, or an internal error with the fault kept in the record.
pub(crate) fn tool_failed(denied: bool, message: Option<String>, fault: Option<String>) -> Answer {
    Answer::Tool(Err(match message {
        Some(message) if denied => Error::ToolDenied { message },
        Some(message) => Error::ToolError { message },
        None => Error::Invalid {
            message: fault.unwrap_or_default(),
        },
    }))
}

/// The tool calls a run or a session answered without waiting for and that are still running.
/// Python says here when each one ends, from the thread or the task it ran on.
#[pyclass(name = "NativeRunningCalls", module = "wasiverse._native", frozen)]
pub struct NativeRunningCalls(pub(crate) RunningCalls);

#[pymethods]
impl NativeRunningCalls {
    /// The calls left running now.
    fn count(&self) -> usize {
        self.0.count()
    }

    /// Say that one call left running has ended.
    fn ended(&self) {
        self.0.ended();
    }
}

/// How long Python may wait on the gate or the tool the last step handed out, in seconds.
pub(crate) fn seconds(limit: Option<Duration>) -> Option<f64> {
    limit.map(|d| d.as_secs_f64())
}

/// The call that waits, ended before its tool is asked: a keyword a bound function fixes, which
/// an open schema let through, is refused as an unknown argument.
pub(crate) fn ended_answer(
    kind: String,
    message: String,
    fault: Option<String>,
    abandoned: bool,
) -> Answer {
    Answer::Ended {
        kind,
        message,
        fault,
        abandoned,
    }
}

/// The record of a run's tool frames, for Python's `ToolRecord`.
pub(crate) fn record_to_py(py: Python<'_>, record: Option<ToolRecord>) -> PyResult<Py<PyAny>> {
    let Some(r) = record else {
        return Ok(py.None());
    };
    let d = PyDict::new(py);
    d.set_item("requests", r.requests)?;
    d.set_item("unlisted", r.unlisted)?;
    d.set_item("abandoned", r.abandoned)?;
    let outcomes = PyList::empty(py);
    for o in r.outcomes {
        let od = PyDict::new(py);
        od.set_item("seq", o.seq)?;
        od.set_item("op", o.op)?;
        od.set_item("tool", o.tool)?;
        od.set_item("outcome", o.outcome)?;
        od.set_item("message", o.message)?;
        od.set_item("request_bytes", o.request_bytes)?;
        od.set_item("response_bytes", o.response_bytes)?;
        od.set_item("fault", o.fault)?;
        od.set_item("abandoned", o.abandoned)?;
        outcomes.append(od)?;
    }
    d.set_item("outcomes", outcomes)?;
    Ok(d.into_any().unbind())
}
