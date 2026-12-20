//! Results and figures: Python's last value and its displays, sent through the door.
//!
//! With results on, Python starts with `-Xhost-results` (`-Xhost-results=figures` with figures
//! too) before the program, and sends each display as a `display` frame: one with `"value":
//! true` for the last expression's value, others for `display()` and, with figures, for each
//! figure shown. Wasiverse reads those frames here and keeps what fits; the caller sees no
//! event for them. A run that also serves tools shares the door: a frame that is not a display
//! goes to the tools.
//!
//! The displays of a run or a turn have the room `max_output_bytes` gives, apart from the room of
//! its output streams; a display that does not fit is refused with the room left, and the door's
//! pre-copy cap shrinks as the room does, so a frame far past it is refused from its length
//! before its body is copied. A thousand frames are read at most; after that a display is
//! answered unkept.

use crate::error::Error;
use crate::options::invalid;
use crate::tools::Value;
use crate::tools::json::encode;

/// The MIME types a display may carry; `text/plain` it must.
pub(crate) const MIME_TYPES: [&str; 6] = [
    "text/plain",
    "text/html",
    "text/markdown",
    "image/svg+xml",
    "application/json",
    "image/png",
];
/// The one MIME type whose content is bytes.
const BINARY: &str = "image/png";
/// The frames a run reads before it keeps no more displays.
const RECORDS: usize = 1000;
/// The most bytes one byte of a display may take in a frame: a `\uXXXX` escape.
const ESCAPE: usize = 6;
/// The bytes a frame may take beyond its display's content.
const ENVELOPE: usize = 1024;
/// The most values a display frame may hold outside its strings.
const VALUES: i64 = 64;
/// The protocol's nesting bound, the envelope included.
const NESTING: i64 = 64;
/// The longest message the program is told.
const MESSAGE_CHARS: usize = 4096;
/// The flag that turns results on.
pub(crate) const FLAG: &str = "-Xhost-results";
/// The flag that turns results and figures on.
pub(crate) const FIGURES_FLAG: &str = "-Xhost-results=figures";

/// One display the program sent: its content by MIME type, in the order sent; the types the
/// program cut to fit; and how many bytes of standard output and standard error were written
/// before it.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct Display {
    pub data: Vec<(String, DisplayData)>,
    pub truncated: Vec<String>,
    pub stdout_at: u64,
    pub stderr_at: u64,
}

/// The content of one MIME type: text, or bytes for `image/png`.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub enum DisplayData {
    Text(String),
    Bytes(Vec<u8>),
}

impl Display {
    /// The content of `mime`, if the display carries it.
    pub fn get(&self, mime: &str) -> Option<&DisplayData> {
        self.data.iter().find(|(m, _)| m == mime).map(|(_, d)| d)
    }
}

/// What results a run or a session keeps.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
#[non_exhaustive]
pub enum Results {
    /// None: the door serves only the caller's host or tools.
    #[default]
    Off,
    /// The last expression's value and each `display()`.
    Values,
    /// Those, and each figure shown.
    Figures,
}

impl Results {
    /// The flag Python takes before the program, if any.
    pub(crate) fn flag(self) -> Option<&'static str> {
        match self {
            Results::Off => None,
            Results::Values => Some(FLAG),
            Results::Figures => Some(FIGURES_FLAG),
        }
    }

    pub(crate) fn is_on(self) -> bool {
        self != Results::Off
    }
}

/// Refuse results with a raw host, which takes the import the displays come through.
pub(crate) fn check(results: Results, has_host: bool) -> Result<(), Error> {
    if results.is_on() && has_host {
        return Err(invalid(
            "results and host cannot be used together: the displays come through the import that \
             host hands to your function; pass one",
        ));
    }
    Ok(())
}

/// Refuse a results flag the caller put before Python's program: `results` turns it on.
pub(crate) fn check_args(argv: &[String]) -> Result<(), Error> {
    let mut i = 0;
    while i < argv.len() {
        let a = argv[i].as_str();
        if a == FLAG || a == FIGURES_FLAG {
            return Err(invalid(format!(
                "argv may not pass {a} before the program: pass results= instead"
            )));
        }
        if a == "-c" || a == "-m" || a == "-" || !a.starts_with('-') {
            break;
        }
        i += if a == "-X" { 2 } else { 1 };
    }
    Ok(())
}

/// What the results take of the run's display frames, and the displays kept.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct Kept {
    pub(crate) value: Option<Display>,
    pub(crate) displays: Vec<Display>,
    /// Whether a display was refused, unkept or cut.
    pub(crate) cut: bool,
}

/// Where a frame goes: answered here, or to the tools.
pub(crate) enum Routed {
    Answer(Vec<u8>),
    Tools,
}

/// The display frames of one run or one turn.
pub(crate) struct ResultHost {
    room: Option<usize>,
    tools: bool,
    records: usize,
    kept: Kept,
    stdout_at: u64,
    stderr_at: u64,
}

impl ResultHost {
    /// The frames of a run whose displays have `room` bytes, `None` for no limit, and which
    /// serves tools or not.
    pub(crate) fn new(room: Option<usize>, tools: bool) -> Self {
        Self {
            room,
            tools,
            records: 0,
            kept: Kept::default(),
            stdout_at: 0,
            stderr_at: 0,
        }
    }

    /// The bytes of each output stream written so far, which a display sent now follows.
    pub(crate) fn written(&mut self, stdout: u64, stderr: u64) {
        self.stdout_at = stdout;
        self.stderr_at = stderr;
    }

    pub(crate) fn kept(&self) -> Kept {
        self.kept.clone()
    }

    /// The largest frame the engine copies before it asks: room for the display's every byte
    /// escaped, and the envelope; `tool_cap`, the tool host's own, when that is larger, since a
    /// frame's kind is not known before it is copied and no display that fits its room may be
    /// lost; `None` while displays have no limit, when only the program's memory bounds the copy.
    /// With tools the copy is so bounded by the larger of a display's room and a tool request's
    /// cap of 1 MiB.
    pub(crate) fn pre_copy_cap(&self, tool_cap: Option<usize>) -> Option<usize> {
        let spent = self.records >= RECORDS;
        if self.room.is_none() && !spent {
            return None;
        }
        Some(self.bound(spent).max(tool_cap.unwrap_or(0)))
    }

    fn bound(&self, spent: bool) -> usize {
        match self.room {
            Some(room) if !spent => ESCAPE.saturating_mul(room).saturating_add(ENVELOPE),
            _ => ENVELOPE,
        }
    }

    /// A frame the engine did not copy, by its length alone, in a run without tools: the answer,
    /// or `None` to fail the call. With tools the tool host answers such a frame.
    pub(crate) fn admit(&mut self, length: usize) -> Option<Vec<u8>> {
        let spent = self.records >= RECORDS;
        if self.room.is_none() && !spent {
            // With no room set nothing caps a copy, so no frame comes here uncopied. Were one
            // to, the call fails, and the run says a display was lost.
            self.kept.cut = true;
            return None;
        }
        let bound = self.bound(spent);
        if length <= bound {
            return None;
        }
        self.records += 1;
        self.kept.cut = true;
        if spent {
            return Some(answer(None, true, &[("kept", Value::Bool(false))]));
        }
        let said = format!("the frame is {length} bytes; a display has room for");
        Some(self.too_large(None, &said, true))
    }

    /// The tool host's answer to a frame too large to copy, in a run with tools: the frame may be
    /// a display, so the run's displays count as cut, and the answer names the room left, by
    /// which the program sends the display once more cut to fit. A tool client reads no room.
    pub(crate) fn note_uncopied(&mut self, answer: &mut Vec<u8>) {
        if !answer
            .windows(br#""kind":"too_large""#.len())
            .any(|w| w == br#""kind":"too_large""#)
        {
            return;
        }
        self.kept.cut = true;
        if let Some(room) = self.room
            && answer.last() == Some(&b'}')
        {
            answer.pop();
            answer.extend_from_slice(format!(",\"room\":{room}}}").as_bytes());
        }
    }

    /// A frame the engine copied: a display's answer, a refusal, or the tools' to answer.
    pub(crate) fn frame(&mut self, frame: &[u8]) -> Routed {
        let (depth, values, text) = shape(frame, VALUES);
        if values <= VALUES
            && let Some(room) = self.room.filter(|r| *r > 0)
            && text > most_text(room)
            && !self.tools
        {
            self.records += 1;
            self.kept.cut = true;
            let said = format!("the frame's strings hold at least {text} bytes; there is room for");
            return Routed::Answer(self.too_large(None, &said, true));
        }
        let refused = if depth > NESTING {
            Err(format!("the frame nests deeper than {NESTING} levels"))
        } else if values > VALUES {
            Err(format!(
                "the frame holds more than {VALUES} values outside its strings"
            ))
        } else {
            crate::tools::json::parse_frame(frame)
                .map(Value::Object)
                .map_err(|r| String::from_utf16_lossy(&r.0))
        };
        let request = match refused {
            Ok(r) => r,
            Err(_) if self.tools => return Routed::Tools,
            Err(message) => {
                self.records += 1;
                return Routed::Answer(refusal_answer(None, &message));
            }
        };
        if request.get("op") != Some(&Value::from("display")) && self.tools {
            return Routed::Tools;
        }
        Routed::Answer(self.display(&request))
    }

    fn display(&mut self, request: &Value) -> Vec<u8> {
        let frame_id = match request.get("id") {
            Some(Value::Int(i)) if (0..=(1i64 << 53) - 1).contains(i) => Some(*i),
            _ => None,
        };
        self.records += 1;
        if request.get("v") != Some(&Value::Int(1)) {
            return refusal_answer(frame_id, "this host serves protocol version 1");
        }
        match request.get("op") {
            Some(Value::String(op)) if op == "list" || op == "call" => {
                return refusal_answer(frame_id, "this run has no tools: the embedder passed none");
            }
            Some(Value::String(op)) if op == "display" => {}
            _ => return refusal_answer(frame_id, "unknown operation; this host serves display"),
        }
        if let Some(message) = refused(request) {
            return refusal_answer(frame_id, &message);
        }
        self.keep(frame_id, request)
    }

    fn keep(&mut self, frame_id: Option<i64>, request: &Value) -> Vec<u8> {
        let Some(Value::Object(data)) = request.get("data") else {
            return refusal_answer(
                frame_id,
                "a display's \"data\" is an object with \"text/plain\"",
            );
        };
        let size: usize = data
            .iter()
            .map(|(_, v)| match v {
                Value::Bytes(b) => b.len(),
                Value::String(s) => s.len(),
                _ => 0,
            })
            .sum();
        if self.records > RECORDS || self.room == Some(0) {
            self.kept.cut = true;
            return answer(frame_id, true, &[("kept", Value::Bool(false))]);
        }
        if let Some(room) = self.room {
            if size > room {
                self.kept.cut = true;
                let said = format!("the display is {size} bytes; there is room for");
                return self.too_large(frame_id, &said, true);
            }
            self.room = Some(room - size);
        }
        let mut truncated: Vec<String> = Vec::new();
        if let Some(Value::Array(items)) = request.get("truncated") {
            for item in items {
                if let Value::String(t) = item
                    && !truncated.contains(t)
                {
                    truncated.push(t.clone());
                }
            }
        }
        self.kept.cut |= !truncated.is_empty();
        let data = data
            .iter()
            .map(|(m, v)| {
                let content = match v {
                    Value::Bytes(b) => DisplayData::Bytes(b.clone()),
                    Value::String(t) => DisplayData::Text(t.clone()),
                    _ => DisplayData::Text(String::new()),
                };
                (m.clone(), content)
            })
            .collect();
        let record = Display {
            data,
            truncated,
            stdout_at: self.stdout_at,
            stderr_at: self.stderr_at,
        };
        if request.get("value") == Some(&Value::Bool(true)) {
            self.kept.value = Some(record);
        } else {
            self.kept.displays.push(record);
        }
        answer(frame_id, true, &[("kept", Value::Bool(true))])
    }

    fn too_large(&self, frame_id: Option<i64>, said: &str, room_said: bool) -> Vec<u8> {
        let room = self.room.unwrap_or(0);
        let message = if room_said {
            format!("{said} {room}")
        } else {
            said.to_string()
        };
        let error = Value::Object(vec![
            ("kind".into(), Value::from("too_large")),
            ("message".into(), Value::String(message)),
        ]);
        answer(
            frame_id,
            false,
            &[("error", error), ("room", Value::Int(room as i64))],
        )
    }
}

/// The most bytes a display's strings may hold in a frame for `room` bytes of display: its
/// bytes as base64, and the envelope.
fn most_text(room: usize) -> i64 {
    let room = room as i64;
    (4 * room + 8) / 3 + ENVELOPE as i64
}

/// `{"v":1,"id":..,"ok":..,...}`.
fn answer(frame_id: Option<i64>, ok: bool, rest: &[(&str, Value)]) -> Vec<u8> {
    let mut pairs = vec![
        ("v".to_string(), Value::Int(1)),
        ("id".to_string(), frame_id.map_or(Value::Null, Value::Int)),
        ("ok".to_string(), Value::Bool(ok)),
    ];
    pairs.extend(rest.iter().map(|(k, v)| (k.to_string(), v.clone())));
    let mut out = Vec::new();
    encode(&mut out, &Value::Object(pairs));
    out
}

/// A `protocol` refusal, its message cut to 4096 characters.
fn refusal_answer(frame_id: Option<i64>, message: &str) -> Vec<u8> {
    let bounded: String = message.chars().take(MESSAGE_CHARS).collect();
    let error = Value::Object(vec![
        ("kind".into(), Value::from("protocol")),
        ("message".into(), Value::String(bounded)),
    ]);
    answer(frame_id, false, &[("error", error)])
}

/// Why a display request is refused, if it is: its `value`, its `data` and its `truncated`.
fn refused(request: &Value) -> Option<String> {
    if !matches!(request.get("value"), Some(Value::Bool(_))) {
        return Some("a display says with \"value\" true or false whether it is the value".into());
    }
    let data = match request.get("data") {
        Some(Value::Object(d)) if d.iter().any(|(k, _)| k == "text/plain") => d,
        _ => return Some("a display's \"data\" is an object with \"text/plain\"".into()),
    };
    for (mime, content) in data {
        if !MIME_TYPES.contains(&mime.as_str()) {
            let cut: String = mime.chars().take(64).collect();
            return Some(format!(
                "a display may carry {}; not {}",
                MIME_TYPES.join(", "),
                py_repr(&cut)
            ));
        }
        let fits = if mime == BINARY {
            matches!(content, Value::Bytes(_))
        } else {
            matches!(content, Value::String(_))
        };
        if !fits {
            let kind = if mime == BINARY {
                "{\"$bytes\": \"<base64>\"}"
            } else {
                "a string"
            };
            return Some(format!("{mime} must be {kind}"));
        }
    }
    match request.get("truncated") {
        None => None,
        Some(Value::Array(items))
            if items
                .iter()
                .all(|t| matches!(t, Value::String(s) if MIME_TYPES.contains(&s.as_str()))) =>
        {
            None
        }
        Some(_) => Some("\"truncated\" is a list of the six MIME types".into()),
    }
}

/// A frame's shape in one pass over its bytes, as the reference host reads it: the deepest
/// nesting of arrays and objects, the values outside strings (each array, object and comma
/// opening one), and the bytes inside strings less what each escape adds. The pass stops once
/// the values pass `most` or the nesting passes its bound.
fn shape(frame: &[u8], most: i64) -> (i64, i64, i64) {
    let (mut depth, mut deepest, mut count, mut text) = (0i64, 0i64, 0i64, 0i64);
    let mut opened: Option<usize> = None;
    let mut i = 0;
    while i < frame.len() {
        let b = frame[i];
        if b == b'\\' && i + 1 < frame.len() {
            if opened.is_some() {
                text -= if frame[i + 1] == b'u' { 5 } else { 1 };
            }
            i += 2;
            continue;
        }
        match (opened, b) {
            (Some(start), b'"') => {
                text += (i - start - 1) as i64;
                opened = None;
            }
            (Some(_), _) => {}
            (None, b'"') => opened = Some(i),
            (None, b']' | b'}') => depth -= 1,
            (None, b'[' | b'{' | b',') => {
                count += 1;
                if count > most {
                    break;
                }
                if b != b',' {
                    depth += 1;
                    if depth > deepest {
                        deepest = depth;
                        if deepest > NESTING {
                            break;
                        }
                    }
                }
            }
            _ => {}
        }
        i += 1;
    }
    (deepest, count, text)
}

/// A string as Python's `repr` writes it: in single quotes unless it holds one and no double
/// quote, with backslashes, its quote, and characters that do not print escaped.
fn py_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::new();
    out.push(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if prints(c) => out.push(c),
            c if (c as u32) < 0x100 => out.push_str(&format!("\\x{:02x}", c as u32)),
            c if (c as u32) < 0x10000 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push_str(&format!("\\U{:08x}", c as u32)),
        }
    }
    out.push(quote);
    out
}

/// Whether Python prints a character as itself in a `repr`: not a control, a format character,
/// a separator other than the space, or a private-use character.
fn prints(c: char) -> bool {
    let u = c as u32;
    if c == ' ' {
        return true;
    }
    !(c.is_control()
        || matches!(u,
            0xA0 | 0xAD | 0x600..=0x605 | 0x61C | 0x6DD | 0x70F | 0x890..=0x891 | 0x8E2
            | 0x1680 | 0x180E | 0x2000..=0x200F | 0x2028..=0x202F | 0x205F..=0x2064
            | 0x2066..=0x206F | 0x3000 | 0xE000..=0xF8FF | 0xFEFF | 0xFFF9..=0xFFFB
            | 0x110BD | 0x110CD | 0x13430..=0x1343F | 0x1BCA0..=0x1BCA3 | 0x1D173..=0x1D17A
            | 0xE0001 | 0xE0020..=0xE007F | 0xF0000..=0x10FFFF))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text(answer: &[u8]) -> String {
        String::from_utf8(answer.to_vec()).unwrap()
    }

    fn routed(r: Routed) -> String {
        match r {
            Routed::Answer(a) => text(&a),
            Routed::Tools => "tools".into(),
        }
    }

    #[test]
    fn a_display_that_fits_is_kept_with_where_it_fell_in_the_output() {
        let mut host = ResultHost::new(Some(100), false);
        host.written(7, 2);
        let frame = br#"{"v":1,"id":3,"op":"display","value":false,"data":{"text/plain":"hi"}}"#;
        assert_eq!(
            routed(host.frame(frame)),
            r#"{"v":1,"id":3,"ok":true,"kept":true}"#
        );
        let kept = host.kept();
        assert_eq!(kept.displays.len(), 1);
        assert_eq!(kept.displays[0].stdout_at, 7);
        assert_eq!(kept.displays[0].stderr_at, 2);
        assert_eq!(host.pre_copy_cap(None), Some(6 * 98 + 1024));
        assert!(!kept.cut);
    }

    #[test]
    fn a_display_past_the_room_is_refused_with_the_room_left() {
        let mut host = ResultHost::new(Some(3), false);
        let frame = br#"{"v":1,"id":1,"op":"display","value":true,"data":{"text/plain":"long"}}"#;
        assert_eq!(
            routed(host.frame(frame)),
            r#"{"v":1,"id":1,"ok":false,"error":{"kind":"too_large","message":"the display is 4 bytes; there is room for 3"},"room":3}"#
        );
        assert!(host.kept().cut);
        assert_eq!(host.kept().value, None);
    }

    #[test]
    fn a_frame_past_the_cap_is_refused_from_its_length() {
        let mut host = ResultHost::new(Some(10), false);
        assert_eq!(host.pre_copy_cap(None), Some(1084));
        assert_eq!(
            text(&host.admit(5000).unwrap()),
            r#"{"v":1,"id":null,"ok":false,"error":{"kind":"too_large","message":"the frame is 5000 bytes; a display has room for 10"},"room":10}"#
        );
        let both = ResultHost::new(Some(10), true);
        assert_eq!(both.pre_copy_cap(Some(1 << 20)), Some(1 << 20));
        assert_eq!(both.pre_copy_cap(Some(0)), Some(1084));
    }

    #[test]
    fn a_frame_that_is_not_a_display_goes_to_the_tools_when_there_are_any() {
        let mut host = ResultHost::new(None, true);
        assert!(matches!(
            host.frame(br#"{"v":1,"id":1,"op":"list"}"#),
            Routed::Tools
        ));
        assert!(matches!(host.frame(b"not json"), Routed::Tools));
        let mut alone = ResultHost::new(None, false);
        assert_eq!(
            routed(alone.frame(br#"{"v":1,"id":1,"op":"list"}"#)),
            r#"{"v":1,"id":1,"ok":false,"error":{"kind":"protocol","message":"this run has no tools: the embedder passed none"}}"#
        );
    }

    #[test]
    fn a_frame_refused_uncopied_with_no_room_set_counts_as_a_display_cut() {
        let mut host = ResultHost::new(None, false);
        assert_eq!(host.pre_copy_cap(None), None);
        assert!(host.admit(5000).is_none());
        assert!(host.kept().cut);
    }

    #[test]
    fn a_display_of_an_unknown_type_is_named_as_python_names_it() {
        let mut host = ResultHost::new(None, false);
        let frame = br#"{"v":1,"op":"display","value":false,"data":{"text/plain":"x","it's":"y"}}"#;
        let said = routed(host.frame(frame));
        assert!(said.contains(r#"not \"it's\""}"#), "{said}");
        assert_eq!(py_repr("a\u{7}b"), "'a\\x07b'");
        assert_eq!(py_repr("caf\u{e9}"), "'caf\u{e9}'");
    }

    #[test]
    fn a_results_flag_before_the_program_is_refused() {
        let args = |a: &[&str]| a.iter().map(|s| s.to_string()).collect::<Vec<_>>();
        assert!(check_args(&args(&["-X", "dev", FLAG])).is_err());
        assert!(check_args(&args(&["-c", "pass", FLAG])).is_ok());
        assert!(check_args(&args(&["script.py", FIGURES_FLAG])).is_ok());
    }
}
