//! Byte-compatible re-implementation of Python's `json.dumps` for the option
//! combinations the MCP server uses. Key order is insertion order (serde_json
//! `preserve_order`), matching Python dicts.
use serde_json::Value;

#[derive(Clone, Copy)]
pub struct Opts {
    /// `separators=(",", ":")` when true, Python default `(", ", ": ")` otherwise.
    pub compact: bool,
    /// Python's `ensure_ascii` (default True).
    pub ensure_ascii: bool,
}

/// `json.dumps(v)` (default separators, ensure_ascii=True): the JSON-RPC wire form.
pub const WIRE: Opts = Opts { compact: false, ensure_ascii: true };
/// `json.dumps(v, separators=(",", ":"))`.
pub const COMPACT: Opts = Opts { compact: true, ensure_ascii: true };
/// `json.dumps(v, separators=(",", ":"), ensure_ascii=False)`.
pub const COMPACT_UTF8: Opts = Opts { compact: true, ensure_ascii: false };
/// `json.dumps(v, ensure_ascii=False)` (default separators).
pub const SPACED_UTF8: Opts = Opts { compact: false, ensure_ascii: false };

pub fn dumps(v: &Value, o: Opts) -> String {
    let mut out = String::new();
    write(v, o, &mut out);
    out
}

pub fn write_str(s: &str, ensure_ascii: bool, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c if ensure_ascii && (c as u32) > 0x7e => {
                let mut buf = [0u16; 2];
                for unit in c.encode_utf16(&mut buf) {
                    out.push_str(&format!("\\u{:04x}", unit));
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn write(v: &Value, o: Opts, out: &mut String) {
    let (item_sep, key_sep) = if o.compact { (",", ":") } else { (", ", ": ") };
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => out.push_str(&n.to_string()),
        Value::String(s) => write_str(s, o.ensure_ascii, out),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(item_sep);
                }
                write(x, o, out);
            }
            out.push(']');
        }
        Value::Object(m) => {
            out.push('{');
            for (i, (k, x)) in m.iter().enumerate() {
                if i > 0 {
                    out.push_str(item_sep);
                }
                write_str(k, o.ensure_ascii, out);
                out.push_str(key_sep);
                write(x, o, out);
            }
            out.push('}');
        }
    }
}

/// Python `str(value)` for JSON scalars as used in f-strings (`{x}`).
/// Lists/dicts use Python repr, approximated only for the shapes we print.
pub fn py_str(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True".into() } else { "False".into() },
        Value::Number(n) => n.to_string(),
        Value::String(s) => s.clone(),
        Value::Array(a) => {
            let items: Vec<String> = a.iter().map(py_repr).collect();
            format!("[{}]", items.join(", "))
        }
        Value::Object(m) => {
            let items: Vec<String> =
                m.iter().map(|(k, x)| format!("{}: {}", py_repr(&Value::String(k.clone())), py_repr(x))).collect();
            format!("{{{}}}", items.join(", "))
        }
    }
}

/// Python `repr(value)` of a JSON-derived value.
pub fn py_repr(v: &Value) -> String {
    match v {
        Value::String(s) => {
            let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
            let mut o = String::new();
            o.push(quote);
            for c in s.chars() {
                match c {
                    '\\' => o.push_str("\\\\"),
                    '\n' => o.push_str("\\n"),
                    '\r' => o.push_str("\\r"),
                    '\t' => o.push_str("\\t"),
                    c if c == quote => {
                        o.push('\\');
                        o.push(c);
                    }
                    c if (c as u32) < 0x20 || c as u32 == 0x7f => o.push_str(&format!("\\x{:02x}", c as u32)),
                    c => o.push(c),
                }
            }
            o.push(quote);
            o
        }
        other => py_str(other),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn wire_matches_python_defaults() {
        let v = json!({"a": [1, 2], "b": "é\u{1F600}\n", "c": null});
        assert_eq!(dumps(&v, WIRE), r#"{"a": [1, 2], "b": "\u00e9\ud83d\ude00\n", "c": null}"#);
        assert_eq!(dumps(&v, COMPACT_UTF8), "{\"a\":[1,2],\"b\":\"é\u{1F600}\\n\",\"c\":null}");
    }

    #[test]
    fn repr_quotes_like_python() {
        assert_eq!(py_repr(&json!("it's")), "\"it's\"");
        assert_eq!(py_repr(&json!("a")), "'a'");
        assert_eq!(py_str(&json!(["a", 1, true])), "['a', 1, True]");
    }
}
