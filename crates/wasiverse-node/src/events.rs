#![deny(unsafe_code)]
//! A step's event as JavaScript reads it, JavaScript's answer as the library takes it, and how
//! a run ended.

use crate::convert::{MAX_JS_SAFE_INTEGER, b64_decode, invalid, js_count, text};
use napi::bindgen_prelude::{Buffer, FromNapiValue};
use napi::{Env, JsObject};
use serde_json::{Value, json};
use wasiverse::results::{Display, DisplayData};
use wasiverse::tools::{ToolCall, ToolRecord, Value as ToolValue};
use wasiverse::{
    Answer, Completed, Errno, Error, Event, FsError, FsReply, FsRequest, Next, OutputStream,
};

fn stream_name(s: OutputStream) -> &'static str {
    match s {
        OutputStream::Stdout => "stdout",
        OutputStream::Stderr => "stderr",
    }
}

fn call_json(call: &ToolCall) -> Value {
    json!({
        "seq": call.seq,
        "tool": call.tool.name(),
        "argumentsJson": tagged(&call.arguments).to_json(),
        "requestBytes": call.request_bytes,
    })
}

/// The keys a one-key object takes as a tag between the layers: a program's or a caller's own
/// object of that shape is escaped as `{"$object": [[key, value]]}`, so data never reads as a tag.
const TAGS: [&str; 3] = ["$bigint", "$bytes", "$object"];

fn is_tag_shaped(pairs: &[(String, ToolValue)]) -> bool {
    pairs.len() == 1 && TAGS.contains(&pairs[0].0.as_str())
}

/// The value as JavaScript reads it: an integer JavaScript cannot hold exactly is
/// `{"$bigint": "<digits>"}`, as bytes are `{"$bytes": "<base64>"}`, and an object of the
/// program's own with one of those keys alone is escaped.
fn tagged(v: &ToolValue) -> ToolValue {
    let big =
        |digits: String| ToolValue::Object(vec![("$bigint".into(), ToolValue::String(digits))]);
    match v {
        ToolValue::Int(i) if i.unsigned_abs() > MAX_JS_SAFE_INTEGER => big(i.to_string()),
        ToolValue::BigInt(digits) => big(digits.clone()),
        ToolValue::Array(items) => ToolValue::Array(items.iter().map(tagged).collect()),
        ToolValue::Object(pairs) if is_tag_shaped(pairs) => {
            let (key, value) = &pairs[0];
            let pair = ToolValue::Array(vec![ToolValue::from(key.as_str()), tagged(value)]);
            ToolValue::Object(vec![("$object".into(), ToolValue::Array(vec![pair]))])
        }
        ToolValue::Object(pairs) => {
            ToolValue::Object(pairs.iter().map(|(k, v)| (k.clone(), tagged(v))).collect())
        }
        other => other.clone(),
    }
}

fn shape(what: &str) -> Error {
    Error::Invalid {
        message: format!("a {what} tag is malformed"),
    }
}

/// A value JavaScript wrote in [`tagged`]'s form, read back. A tag's text is checked: a
/// `$bigint` holds an integer's digits and a `$bytes` strict base64.
fn untagged(v: ToolValue) -> Result<ToolValue, Error> {
    Ok(match v {
        ToolValue::Object(mut pairs) if is_tag_shaped(&pairs) => {
            let (key, value) = pairs.remove(0);
            match (key.as_str(), value) {
                ("$bigint", ToolValue::String(digits)) => match digits.parse::<i64>() {
                    Ok(i) => ToolValue::Int(i),
                    Err(_) => ToolValue::big_int(digits)?,
                },
                ("$bytes", ToolValue::String(b64)) => {
                    ToolValue::Bytes(b64_decode(&b64).map_err(|e| Error::Invalid {
                        message: e.reason.clone(),
                    })?)
                }
                ("$object", ToolValue::Array(items)) => {
                    let mut out = Vec::with_capacity(items.len());
                    for item in items {
                        let ToolValue::Array(kv) = item else {
                            return Err(shape("$object"));
                        };
                        let [ToolValue::String(k), v] =
                            <[ToolValue; 2]>::try_from(kv).map_err(|_| shape("$object"))?
                        else {
                            return Err(shape("$object"));
                        };
                        out.push((k, untagged(v)?));
                    }
                    ToolValue::Object(out)
                }
                (key, _) => return Err(shape(key)),
            }
        }
        ToolValue::Array(items) => {
            ToolValue::Array(items.into_iter().map(untagged).collect::<Result<_, _>>()?)
        }
        ToolValue::Object(pairs) => ToolValue::Object(
            pairs
                .into_iter()
                .map(|(k, v)| untagged(v).map(|v| (k, v)))
                .collect::<Result<_, _>>()?,
        ),
        other => other,
    })
}

/// What a step came to, on its way to JavaScript: its fields, and its bytes beside them, each a
/// Buffer there. A file write's go into its request. Any other field that holds bytes names them
/// by their place in the event's `buffers`.
pub struct Message {
    pub fields: Value,
    pub write: Option<Vec<u8>>,
    pub buffers: Vec<Vec<u8>>,
}

/// Keep `bytes` beside the fields, and give their place.
fn beside(buffers: &mut Vec<Vec<u8>>, bytes: Vec<u8>) -> usize {
    buffers.push(bytes);
    buffers.len() - 1
}

/// A Buffer with memory of its own that holds `bytes`. One over this memory would be freed by a
/// callback of Node's event loop, which a blocking run never lets turn.
fn own_buffer(env: &Env, bytes: Vec<u8>) -> napi::Result<Buffer> {
    if bytes.is_empty() {
        return Ok(Buffer::from(bytes));
    }
    Buffer::from_unknown(env.create_buffer_copy(bytes)?.into_unknown())
}

impl Message {
    fn of(fields: Value, buffers: Vec<Vec<u8>>) -> Self {
        Self {
            fields,
            write: None,
            buffers,
        }
    }

    /// The object JavaScript is handed.
    pub fn into_object(self, env: &Env) -> napi::Result<JsObject> {
        let mut holder = env.create_object()?;
        holder.set("event", self.fields)?;
        let mut event: JsObject = holder.get_named_property("event")?;
        if !self.buffers.is_empty() {
            let buffers = self.buffers.into_iter().map(|b| own_buffer(env, b));
            event.set("buffers", buffers.collect::<napi::Result<Vec<_>>>()?)?;
        }
        if let Some(data) = self.write {
            let request: JsObject = event.get_named_property("request")?;
            let mut write: JsObject = request.get_named_property("Write")?;
            write.set("data", own_buffer(env, data)?)?;
        }
        Ok(event)
    }
}

/// A file event as JavaScript reads it: the mount's name and the request.
pub fn file_event(mount: &str, mut request: FsRequest) -> Message {
    let write = match &mut request {
        FsRequest::Write { data, .. } => Some(std::mem::take(data)),
        _ => None,
    };
    let request = serde_json::to_value(&request).unwrap_or(Value::Null);
    let fields = json!({
        "kind": "file",
        "mount": mount,
        "request": one_type_a_field(request, false),
    });
    Message {
        fields,
        write,
        buffers: Vec::new(),
    }
}

/// A count as `{"$bigint": "<digits>"}`, which JavaScript reads as a BigInt.
fn big(n: u64) -> Value {
    json!({ "$bigint": n.to_string() })
}

/// `v` with each field of one type whatever its size. A time in nanoseconds, the value of a
/// `TimestampNs`, is always tagged as a BigInt. Any other count is a number up to 2^53 - 1, held
/// as a float past 2^32 - 1, which the bridge always makes a number, and tagged past 2^53 - 1,
/// which JavaScript refuses before a provider sees it.
fn one_type_a_field(v: Value, time: bool) -> Value {
    match v {
        Value::Number(n) => match n.as_u64() {
            Some(u) if time || u > MAX_JS_SAFE_INTEGER => big(u),
            Some(u) if u > u64::from(u32::MAX) => {
                serde_json::Number::from_f64(u as f64).map_or(Value::Number(n), Value::Number)
            }
            _ => Value::Number(n),
        },
        Value::Array(items) => Value::Array(
            items
                .into_iter()
                .map(|v| one_type_a_field(v, false))
                .collect(),
        ),
        Value::Object(map) => Value::Object(
            map.into_iter()
                .map(|(k, v)| {
                    let time = k == "TimestampNs";
                    (k, one_type_a_field(v, time))
                })
                .collect(),
        ),
        other => other,
    }
}

/// What a step came to, for JavaScript.
pub fn message_of(next: Next) -> Message {
    let mut buffers = Vec::new();
    let fields = match next {
        Next::Done(done) => {
            json!({ "kind": "done", "result": completed_json(done, &mut buffers) })
        }
        Next::Event(Event::File { mount, request, .. }) => return file_event(&mount, request),
        Next::Event(event) => event_json(event, &mut buffers),
    };
    Message::of(fields, buffers)
}

fn event_json(event: Event, buffers: &mut Vec<Vec<u8>>) -> Value {
    match event {
        Event::Output(chunk) => json!({
            "kind": "output",
            "stream": stream_name(chunk.stream),
            "bytes": beside(buffers, chunk.data),
            "truncated": chunk.truncated,
        }),
        Event::HostCall { request, .. } => {
            json!({ "kind": "raw", "request": beside(buffers, request) })
        }
        Event::Gate { call, .. } => json!({ "kind": "gate", "call": call_json(&call) }),
        Event::Tool { call, .. } => json!({ "kind": "tool", "call": call_json(&call) }),
        Event::Sleep { duration, .. } => {
            json!({ "kind": "sleep", "ms": duration.as_secs_f64() * 1000.0 })
        }
        _ => json!({ "kind": "unknown" }),
    }
}

/// A refusal JavaScript gave: `ToolError` and `ToolDenied` keep their kind and message; any
/// other error reaches the program as an internal error, its text kept as the record's fault.
fn refusal(e: &Value) -> Error {
    let message = text(e, "message").unwrap_or_default().to_string();
    match text(e, "kind") {
        Some("tool_error") => Error::ToolError { message },
        Some("denied") => Error::ToolDenied { message },
        _ => Error::Invalid { message },
    }
}

/// `v` with each number a file reply may hold read as an integer. Every number in a reply is a
/// count from 0 to 2^64 - 1. A whole JavaScript number up to
/// 2^53 - 1 is exact, and the bridge reads one past 32 bits as a float, so it is made an integer
/// here. A larger count comes as a BigInt, which the library sends as `{"$bigint": "<digits>"}`.
/// Anything else, a fraction, a number past 2^53 - 1, a negative, or digits past 2^64 - 1, is
/// left as it is, and the reply then fails to read as one, which makes it a fault.
fn whole_numbers(v: Value) -> Value {
    match v {
        Value::Number(n) => match n.as_f64() {
            Some(f)
                if !n.is_i64()
                    && !n.is_u64()
                    && f.fract() == 0.0
                    && f.abs() <= MAX_JS_SAFE_INTEGER as f64 =>
            {
                Value::from(f as i64)
            }
            _ => Value::Number(n),
        },
        Value::Array(items) => Value::Array(items.into_iter().map(whole_numbers).collect()),
        Value::Object(map) => {
            if let (1, Some(Value::String(digits))) = (map.len(), map.get("$bigint"))
                && let Ok(n) = digits.parse::<u64>()
            {
                return Value::from(n);
            }
            Value::Object(
                map.into_iter()
                    .map(|(k, v)| (k, whole_numbers(v)))
                    .collect(),
            )
        }
        other => other,
    }
}

/// An open's reply whose handle a JavaScript number holds exactly, up to 2^53 - 1. Every later
/// request names the file by that handle, as a number, so a larger one is the mount's fault.
fn handle_a_number_holds(reply: FsReply) -> Result<FsReply, FsError> {
    match &reply {
        FsReply::Opened(opened) if opened.handle > MAX_JS_SAFE_INTEGER => Err(FsError::fault(
            Errno::Io,
            format!(
                "bad answer: the handle {} is past 2^53 - 1, which a number cannot hold",
                opened.handle
            ),
        )),
        _ => Ok(reply),
    }
}

/// JavaScript's answer to the event that waits.
pub fn answer_of(a: &Value) -> napi::Result<Answer> {
    match text(a, "kind") {
        // An answer with bytes comes as them alone, so one in text says there are none.
        Some("raw") => Ok(Answer::HostCall(None)),
        Some("file") => {
            if let Some(err) = a.get("error").filter(|v| !v.is_null()) {
                // A mount's answer that cannot be read is the mount's fault. It ends the call it
                // answered with EIO, and the run or the session goes on.
                let e = serde_json::from_value::<FsError>(err.clone())
                    .unwrap_or_else(|e| FsError::fault(Errno::Io, format!("bad answer: {e}")));
                return Ok(Answer::File(Err(e)));
            }
            let raw = a.get("reply").cloned().unwrap_or(Value::Null);
            // Every later request names the file by its handle as a number, so a provider that
            // keeps its table by the BigInt it gave would never find the file. A BigInt handle,
            // however small, is the mount's fault, never taken as the number it equals.
            if raw.pointer("/Opened/handle").is_some_and(Value::is_object) {
                return Ok(Answer::File(Err(FsError::fault(
                    Errno::Io,
                    "bad answer: an open's handle must be a number, not a BigInt",
                ))));
            }
            let reply = serde_json::from_value::<FsReply>(whole_numbers(raw))
                .map_err(|e| FsError::fault(Errno::Io, format!("bad answer: {e}")))
                .and_then(handle_a_number_holds);
            Ok(Answer::File(reply))
        }
        Some("gate") => Ok(Answer::Gate(
            match a.get("error").filter(|v| !v.is_null()) {
                Some(e) => Err(refusal(e)),
                None => Ok(a.get("allow").and_then(Value::as_bool).unwrap_or(false)),
            },
        )),
        Some("tool") => Ok(Answer::Tool(
            match a.get("error").filter(|v| !v.is_null()) {
                Some(e) => Err(refusal(e)),
                None => {
                    let body = text(a, "valueJson").unwrap_or("null");
                    ToolValue::parse(body).and_then(untagged)
                }
            },
        )),
        Some("timeout") => Ok(Answer::Timeout),
        Some("cancelled") => Ok(Answer::Cancelled),
        other => Err(invalid(format!("unknown answer kind {other:?}"))),
    }
}

fn record_json(r: &ToolRecord) -> Value {
    let outcomes: Vec<Value> = r
        .outcomes
        .iter()
        .map(|o| {
            json!({
                "seq": o.seq,
                "op": o.op,
                "tool": o.tool,
                "outcome": o.outcome,
                "message": o.message,
                "requestBytes": o.request_bytes,
                "responseBytes": o.response_bytes,
                "fault": o.fault,
                "abandoned": o.abandoned,
            })
        })
        .collect();
    json!({
        "requests": r.requests,
        "outcomes": outcomes,
        "unlisted": r.unlisted,
        "abandoned": r.abandoned,
    })
}

/// A display as JavaScript builds its `Display` from, `image/png` as bytes.
fn display_json(d: Display, buffers: &mut Vec<Vec<u8>>) -> Value {
    let data: Vec<Value> = d
        .data
        .into_iter()
        // A kind of content this binding does not know yet is left out.
        .filter_map(|(mime, content)| match content {
            DisplayData::Text(t) => Some(json!([mime, { "text": t }])),
            DisplayData::Bytes(b) => Some(json!([mime, { "bytes": beside(buffers, b) }])),
            _ => None,
        })
        .collect();
    json!({
        "data": data,
        "truncated": d.truncated,
        "stdoutAt": js_count(d.stdout_at),
        "stderrAt": js_count(d.stderr_at),
    })
}

/// How a run or a turn ended, for JavaScript.
pub fn completed_json(c: Completed, buffers: &mut Vec<Vec<u8>>) -> Value {
    let displays: Vec<Value> = c
        .displays
        .into_iter()
        .map(|d| display_json(d, buffers))
        .collect();
    let truncated: Vec<&str> = c.truncated.iter().map(|s| stream_name(*s)).collect();
    json!({
        "exitCode": c.exit_code,
        "stopped": c.stopped.as_ref().map(wasiverse::StopReason::as_str),
        "stdout": beside(buffers, c.stdout),
        "stderr": beside(buffers, c.stderr),
        "fuelUsed": c.fuel_used.map(js_count),
        "truncated": truncated,
        "snapshotMemorySha256": c.snapshot_memory_sha256,
        "files": serde_json::to_value(&c.files).unwrap_or(Value::Null),
        "tools": c.tools.as_ref().map(record_json),
        "value": c.value.map(|d| display_json(d, buffers)),
        "displays": displays,
        "displaysTruncated": c.displays_truncated,
        "peakMemoryBytes": js_count(c.peak_memory_bytes as u64),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn close_of(handle: u64) -> FsRequest {
        serde_json::from_value(json!({"Close": {"mount_id": 0, "handle": handle, "commit": true}}))
            .unwrap()
    }

    fn file_event_json(mount: &str, request: &FsRequest) -> Value {
        file_event(mount, request.clone()).fields
    }

    /// A count from 2^32 to 2^53 - 1 is a float in a file event, which the bridge always makes a
    /// number. A smaller one is an integer, which is a number too, and a larger one is tagged,
    /// which JavaScript reads as a BigInt.
    #[test]
    fn a_count_past_32_bits_that_a_number_holds_is_a_float_in_a_file_event() {
        let cases = [
            (7, false),
            (u64::from(u32::MAX), false),
            (1 << 32, true),
            (MAX_JS_SAFE_INTEGER, true),
        ];
        for (handle, float) in cases {
            let event = file_event_json("/m", &close_of(handle));
            let n = &event["request"]["Close"]["handle"];
            assert_eq!(n.is_f64(), float, "{handle}");
            assert_eq!(n.as_u64().or(n.as_f64().map(|f| f as u64)), Some(handle));
        }
        for handle in [MAX_JS_SAFE_INTEGER + 1, u64::MAX] {
            let event = file_event_json("/m", &close_of(handle));
            assert_eq!(event["request"]["Close"]["handle"], big(handle), "{handle}");
        }
    }

    fn request(v: Value) -> FsRequest {
        serde_json::from_value(v).unwrap()
    }

    /// A time is tagged as a BigInt at every size, 0 and 5 among them, so one request never
    /// carries a time as a number beside another as a BigInt. An offset or a size is a number up
    /// to 2^53 - 1 and tagged past it, at every place a request carries one.
    #[test]
    fn a_time_is_always_tagged_and_a_count_only_past_2_53() {
        let times = request(
            json!({"SetTimes": {"mount_id": 0, "path": null, "handle": 3,
            "follow_symlinks": true, "atim": {"TimestampNs": 5}, "mtim": {"TimestampNs": 1u64 << 62}}}),
        );
        let event = file_event_json("/m", &times);
        let p = &event["request"]["SetTimes"];
        assert_eq!(p["atim"]["TimestampNs"], big(5));
        assert_eq!(p["mtim"]["TimestampNs"], big(1 << 62));
        assert_eq!(p["handle"], json!(3));
        for t in [json!("Now"), json!("Omit")] {
            let event = file_event_json(
                "/m",
                &request(json!({"SetTimes": {"mount_id": 0,
                "path": "f", "handle": null, "follow_symlinks": false, "atim": t, "mtim": {"TimestampNs": 0}}})),
            );
            assert_eq!(event["request"]["SetTimes"]["atim"], t);
            assert_eq!(event["request"]["SetTimes"]["mtim"]["TimestampNs"], big(0));
        }
        let past = MAX_JS_SAFE_INTEGER + 1;
        let cases = [
            (
                json!({"ReadAt": {"mount_id": 0, "handle": 1, "offset": past, "max_bytes": 4}}),
                "/ReadAt/offset",
            ),
            (
                json!({"Write": {"mount_id": 0, "handle": 1, "target": {"At": past}, "data": [1]}}),
                "/Write/target/At",
            ),
            (
                json!({"SetSize": {"mount_id": 0, "handle": 1, "size": past}}),
                "/SetSize/size",
            ),
        ];
        for (req, at) in cases {
            let event = file_event_json("/m", &request(req.clone()));
            assert_eq!(event["request"].pointer(at), Some(&big(past)), "{at}");
            let mut under = req;
            *under.pointer_mut(at).unwrap() = json!(MAX_JS_SAFE_INTEGER);
            let event = file_event_json("/m", &request(under));
            assert!(event["request"].pointer(at).unwrap().is_f64(), "{at}");
        }
    }

    /// A write's bytes go beside its other fields, never as an array of numbers, and no other
    /// request has any.
    #[test]
    fn a_write_s_bytes_go_beside_its_fields() {
        let write = request(json!({"Write": {"mount_id": 0, "handle": 1,
            "target": "Append", "data": [0, 255]}}));
        let event = file_event("/m", write);
        assert_eq!(event.write, Some(vec![0, 255]));
        let fields = &event.fields["request"]["Write"];
        assert_eq!(fields["data"], json!([]));
        assert_eq!(fields["target"], json!("Append"));
        assert_eq!(file_event("/m", close_of(1)).write, None);
    }

    /// An open answered with a BigInt handle is the mount's fault, however small, and the reason
    /// says a handle is a number.
    #[test]
    fn an_open_answered_with_a_bigint_handle_is_the_mount_s_fault() {
        let stat = json!({"dev": 1, "ino": 2, "file_type": "RegularFile", "nlink": 1, "size": 0,
            "atim_ns": 0, "mtim_ns": 0, "ctim_ns": 0});
        let answer = json!({"kind": "file", "reply": {"Opened": {"handle": {"$bigint": "5"}, "stat": stat}}});
        let Answer::File(Err(err)) = answer_of(&answer).unwrap() else {
            panic!("a BigInt handle was taken");
        };
        assert!(err.is_fault);
        assert_eq!(err.errno, Errno::Io);
        assert!(
            err.message.contains("handle must be a number"),
            "{}",
            err.message
        );
        let number = json!({"kind": "file", "reply": {"Opened": {"handle": 5, "stat": stat}}});
        assert!(
            matches!(answer_of(&number).unwrap(), Answer::File(Ok(FsReply::Opened(o))) if o.handle == 5)
        );
    }

    /// An open's handle past 2^53 - 1 is the mount's fault, since later requests carry it as a
    /// number. One up to 2^53 - 1 is taken.
    #[test]
    fn an_open_whose_handle_a_number_cannot_hold_is_the_mount_s_fault() {
        let stat = json!({"dev": 1, "ino": 2, "file_type": "RegularFile", "nlink": 1, "size": 0,
            "atim_ns": 0, "mtim_ns": 0, "ctim_ns": 0});
        let opened = |handle: Value| {
            let answer =
                json!({"kind": "file", "reply": {"Opened": {"handle": handle, "stat": stat}}});
            match answer_of(&answer).unwrap() {
                Answer::File(reply) => reply,
                _ => panic!("not a file's answer"),
            }
        };
        let taken = opened(json!(MAX_JS_SAFE_INTEGER)).unwrap();
        assert!(matches!(taken, FsReply::Opened(o) if o.handle == MAX_JS_SAFE_INTEGER));
        for digits in ["9007199254740992", "18446744073709551615"] {
            let err = opened(json!({"$bigint": digits})).unwrap_err();
            assert_eq!(err.errno, Errno::Io, "{digits}");
            assert!(err.is_fault, "{digits}");
        }
    }
}
