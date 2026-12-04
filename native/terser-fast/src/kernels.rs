//! Pure, deterministic CPU-hot kernels exposed as `terser-fast kernel <name>`.
//!
//! Protocol: JSON request object on stdin, `{"ok":true,"result":...}` on stdout
//! (`{"ok":false,"error":...}` when the request cannot be served; the Python bridge
//! then falls back to its reference implementation).  Every kernel mirrors the
//! pure-Python implementation in `runtime/native_kernels.py` exactly; keep the two
//! in sync.  Regex uses a hand-rolled Pike VM (linear time, no backtracking).

use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::fs::File;
use std::io::{Read, Write};

#[path = "index_kernels.rs"]
mod index_kernels;
#[path = "estimate.rs"]
mod estimate;
#[path = "archive_kernels.rs"]
mod archive_kernels;

pub const MAX_REGEX_LINE: usize = 4096;
const MAX_PROGRAM: usize = 4000;
const MAX_PATTERN_CHARS: usize = 512;
const MAX_JSON_DEPTH: usize = 200;
const MAX_JSON_BYTES: usize = 8 * 1024 * 1024;
const MAX_CRITICAL: usize = 200;

const KERNELS: [&str; 14] = [
    "split_identifier",
    "rank_bm25",
    "dedupe_log_lines",
    "chunk_by_bytes",
    "apply_filter_pipeline",
    "json_structure_view",
    "critical_tokens",
    "verify_tokens_survive",
    "sha256_files",
    "tokenize_rows",
    "fuzzy_expand",
    "archive_prepare",
    "archive_digests",
    "estimate_tokens",
];

/// Entry point for `terser-fast kernel <name>`; returns the process exit code.
pub fn run_cli(args: &[String]) -> i32 {
    let name = args.first().map(String::as_str).unwrap_or("");
    if name == "ping" {
        let mut so = std::io::stdout().lock();
        let _ = so.write_all(ping_json().to_string().as_bytes());
        let _ = so.flush();
        return 0;
    }
    let mut raw = String::new();
    let _ = std::io::stdin().read_to_string(&mut raw);
    let out = match dispatch(name, &raw) {
        Ok(v) => json!({"ok": true, "result": v}),
        Err(e) => json!({"ok": false, "error": e}),
    };
    let mut so = std::io::stdout().lock();
    let _ = so.write_all(out.to_string().as_bytes());
    let _ = so.flush();
    0
}

pub fn dispatch(name: &str, raw: &str) -> Result<Value, String> {
    let req: Value = serde_json::from_str(if raw.trim().is_empty() { "{}" } else { raw })
        .map_err(|e| format!("bad request: {e}"))?;
    let g = |k: &str| req.get(k).cloned().unwrap_or(Value::Null);
    match name {
        "split_identifier" => Ok(json!(split_identifier(&sget(&req, "name")))),
        "rank_bm25" => {
            let q: Vec<String> = as_str_vec(&g("query_tokens"));
            let docs: Vec<Vec<String>> = g("docs")
                .as_array()
                .map(|a| a.iter().map(as_str_vec).collect())
                .unwrap_or_default();
            let k1 = req.get("k1").and_then(Value::as_f64).unwrap_or(1.2);
            let b = req.get("b").and_then(Value::as_f64).unwrap_or(0.75);
            Ok(json!(rank_bm25(&q, &docs, k1, b)))
        }
        "dedupe_log_lines" => {
            let mr = req.get("min_repeats").and_then(Value::as_i64).unwrap_or(2);
            let pp = req.get("protect_pattern").and_then(Value::as_str);
            let (t, s) = dedupe_log_lines(&sget(&req, "text"), mr, pp);
            Ok(json!([t, s]))
        }
        "chunk_by_bytes" => {
            let ml = req.get("max_lines").and_then(Value::as_i64).unwrap_or(200);
            let mb = req.get("max_bytes").and_then(Value::as_i64).unwrap_or(8192);
            Ok(Value::Array(chunk_by_bytes(&sget(&req, "text"), ml, mb)))
        }
        "apply_filter_pipeline" => {
            let ec = req.get("exit_code").and_then(Value::as_i64);
            let spec = g("spec");
            let (t, i) = apply_filter_pipeline(&sget(&req, "text"), &spec, ec);
            Ok(json!([t, i]))
        }
        "json_structure_view" => {
            let md = req.get("max_depth").and_then(Value::as_i64).unwrap_or(6);
            let mi = req.get("max_items").and_then(Value::as_i64).unwrap_or(8);
            json_structure_view(&sget(&req, "text"), md, mi)
        }
        "critical_tokens" => Ok(Value::Array(
            scan_critical(&sget(&req, "text")).iter().map(Tok::to_json).collect(),
        )),
        "verify_tokens_survive" => {
            let ar = req.get("archive_ref").and_then(Value::as_str);
            Ok(verify(&sget(&req, "original"), &sget(&req, "compressed"), ar))
        }
        "sha256_files" => {
            let paths: Vec<String> = as_str_vec(&g("paths"));
            Ok(json!(sha256_files(&paths)))
        }
        "tokenize_rows" => {
            let rows: Vec<Vec<String>> =
                g("rows").as_array().map(|a| a.iter().map(as_str_vec).collect()).unwrap_or_default();
            let weights: Vec<f64> = g("weights")
                .as_array()
                .map(|a| a.iter().filter_map(Value::as_f64).collect())
                .unwrap_or_default();
            Ok(index_kernels::tokenize_rows(&rows, &weights))
        }
        "fuzzy_expand" => Ok(index_kernels::dispatch_fuzzy(
            &as_str_vec(&g("tokens")),
            &as_str_vec(&g("vocab")),
        )),
        "archive_prepare" => Ok(archive_kernels::archive_prepare(
            &sget(&req, "text"),
            req.get("command").and_then(Value::as_bool).unwrap_or(false),
        )),
        "archive_digests" => Ok(json!(archive_kernels::archive_digests(&as_str_vec(&g("texts"))))),
        "estimate_tokens" => {
            let table = g("table");
            let texts = as_str_vec(&g("texts"));
            Ok(estimate::estimate_batch(&texts, &sget(&req, "model"), &table))
        }
        _ => Err(format!("unknown kernel {name}")),
    }
}

/// Probe response used by the Python bridge (`kernel ping`).
pub fn ping_json() -> Value {
    json!({"ok": true, "kernels": KERNELS, "version": env!("CARGO_PKG_VERSION")})
}

fn sget(req: &Value, k: &str) -> String {
    req.get(k).and_then(Value::as_str).unwrap_or("").to_string()
}

fn as_str_vec(v: &Value) -> Vec<String> {
    v.as_array()
        .map(|a| a.iter().filter_map(|x| x.as_str().map(String::from)).collect())
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// char classes
// ---------------------------------------------------------------------------

fn is_word(c: char) -> bool {
    c == '_' || c.is_ascii_alphanumeric()
}
fn is_digit(c: char) -> bool {
    c.is_ascii_digit()
}
fn is_hex(c: char) -> bool {
    c.is_ascii_hexdigit()
}
fn is_alpha_ascii(c: char) -> bool {
    c.is_ascii_alphabetic()
}
fn ascii_lower(s: &str) -> String {
    s.to_ascii_lowercase()
}

const SIGNALS: [&str; 18] = [
    "error", "fail", "exception", "traceback", "fatal", "panic", "critical", "denied", "warn",
    "assert", "segfault", "timeout", "timed out", "refused", "abort", "unhandled", "exit code",
    "err!",
];

fn is_signal(line: &str) -> bool {
    let low = ascii_lower(line);
    SIGNALS.iter().any(|s| low.contains(s))
}

// ---------------------------------------------------------------------------
// split_identifier
// ---------------------------------------------------------------------------

pub fn split_identifier(name: &str) -> Vec<String> {
    let chars: Vec<char> = name.chars().collect();
    let cls: Vec<u8> = chars
        .iter()
        .map(|&c| {
            if is_digit(c) {
                b'D'
            } else if c.is_alphabetic() {
                if c.is_uppercase() {
                    b'U'
                } else {
                    b'L'
                }
            } else {
                b'-'
            }
        })
        .collect();
    let n = chars.len();
    let mut out: Vec<String> = Vec::new();
    let mut cur = String::new();
    for i in 0..n {
        let c = cls[i];
        if c == b'-' {
            if !cur.is_empty() {
                out.push(std::mem::take(&mut cur));
            }
            continue;
        }
        if !cur.is_empty() {
            let p = cls[i - 1];
            let split = ((p == b'D') != (c == b'D'))
                || (p == b'L' && c == b'U')
                || (p == b'U' && c == b'U' && i + 1 < n && cls[i + 1] == b'L');
            if split {
                out.push(std::mem::take(&mut cur));
            }
        }
        cur.push(chars[i]);
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out.into_iter().map(|t| t.to_lowercase()).collect()
}

// ---------------------------------------------------------------------------
// rank_bm25
// ---------------------------------------------------------------------------

pub fn rank_bm25(query: &[String], docs: &[Vec<String>], k1: f64, b: f64) -> Vec<f64> {
    let n = docs.len();
    if n == 0 {
        return vec![];
    }
    let mut q: Vec<&str> = Vec::new();
    for t in query {
        if !q.contains(&t.as_str()) {
            q.push(t);
        }
    }
    let lens: Vec<usize> = docs.iter().map(|d| d.len()).collect();
    let mut avgdl = lens.iter().sum::<usize>() as f64 / n as f64;
    if avgdl <= 0.0 {
        avgdl = 1.0;
    }
    let qidx: HashMap<&str, usize> = q.iter().enumerate().map(|(i, t)| (*t, i)).collect();
    let mut df = vec![0usize; q.len()];
    let mut tfs: Vec<Vec<usize>> = Vec::with_capacity(n);
    for d in docs {
        let mut tf = vec![0usize; q.len()];
        for tok in d {
            if let Some(&i) = qidx.get(tok.as_str()) {
                tf[i] += 1;
            }
        }
        for (i, &f) in tf.iter().enumerate() {
            if f > 0 {
                df[i] += 1;
            }
        }
        tfs.push(tf);
    }
    let idf: Vec<f64> = df
        .iter()
        .map(|&d| (1.0 + (n as f64 - d as f64 + 0.5) / (d as f64 + 0.5)).ln())
        .collect();
    (0..n)
        .map(|i| {
            let mut s = 0.0f64;
            let norm = k1 * (1.0 - b + b * lens[i] as f64 / avgdl);
            for (qi, &f) in tfs[i].iter().enumerate() {
                if f > 0 {
                    let f = f as f64;
                    s += idf[qi] * (f * (k1 + 1.0)) / (f + norm);
                }
            }
            s
        })
        .collect()
}

// ---------------------------------------------------------------------------
// Safe regex (Pike VM)
// ---------------------------------------------------------------------------

#[derive(Debug)]
pub struct RegexError;

#[derive(Debug, Clone, Copy, PartialEq)]
enum AssertKind {
    Bol,
    Eol,
    WordB,
}

#[derive(Debug, Clone)]
enum Node {
    Char(char),
    Any,
    Set(bool, Vec<(u32, u32)>),
    Assert(AssertKind),
    Empty,
    Cat(Vec<Node>),
    Alt(Vec<Node>),
    Rep(Box<Node>, usize, Option<usize>, bool),
}

#[derive(Debug, Clone)]
enum Ins {
    Char(char),
    Any,
    Set(bool, Vec<(u32, u32)>),
    Split(usize, usize),
    Jmp(usize),
    Assert(AssertKind),
    Match,
}

const MAXCP: u32 = 0x10FFFF;
const DIGIT: [(u32, u32); 1] = [(48, 57)];
const WORD: [(u32, u32); 4] = [(48, 57), (65, 90), (95, 95), (97, 122)];
const SPACE: [(u32, u32); 2] = [(9, 13), (32, 32)];

fn complement(ranges: &[(u32, u32)]) -> Vec<(u32, u32)> {
    let mut rs = ranges.to_vec();
    rs.sort();
    let mut out = Vec::new();
    let mut nxt: u32 = 0;
    for (lo, hi) in rs {
        if lo > nxt {
            out.push((nxt, lo - 1));
        }
        nxt = nxt.max(hi + 1);
    }
    if nxt <= MAXCP {
        out.push((nxt, MAXCP));
    }
    out
}

enum Esc {
    Char(char),
    Ranges(Vec<(u32, u32)>),
    Set(bool, Vec<(u32, u32)>),
    Assert(AssertKind),
}

struct Parser {
    p: Vec<char>,
    i: usize,
    icase: bool,
}

impl Parser {
    fn peek(&self) -> Option<char> {
        self.p.get(self.i).copied()
    }

    fn parse(&mut self) -> Result<Node, RegexError> {
        if self.p.len() > MAX_PATTERN_CHARS {
            return Err(RegexError);
        }
        if self.p.starts_with(&['(', '?', 'i', ')']) {
            self.icase = true;
            self.i = 4;
        }
        let node = self.alt()?;
        if self.i != self.p.len() {
            return Err(RegexError);
        }
        Ok(node)
    }

    fn alt(&mut self) -> Result<Node, RegexError> {
        let mut branches = vec![self.concat()?];
        while self.peek() == Some('|') {
            self.i += 1;
            branches.push(self.concat()?);
        }
        Ok(if branches.len() == 1 { branches.remove(0) } else { Node::Alt(branches) })
    }

    fn concat(&mut self) -> Result<Node, RegexError> {
        let mut items = Vec::new();
        loop {
            match self.peek() {
                None | Some('|') | Some(')') => break,
                _ => items.push(self.repeat()?),
            }
        }
        Ok(match items.len() {
            0 => Node::Empty,
            1 => items.remove(0),
            _ => Node::Cat(items),
        })
    }

    fn repeat(&mut self) -> Result<Node, RegexError> {
        let mut atom = self.atom()?;
        loop {
            let (lo, hi);
            match self.peek() {
                Some('*') => {
                    lo = 0;
                    hi = None;
                    self.i += 1;
                }
                Some('+') => {
                    lo = 1;
                    hi = None;
                    self.i += 1;
                }
                Some('?') => {
                    lo = 0;
                    hi = Some(1);
                    self.i += 1;
                }
                Some('{') => match self.try_braces()? {
                    Some((l, h)) => {
                        lo = l;
                        hi = h;
                        if let Some(h) = hi {
                            if h < lo {
                                return Err(RegexError);
                            }
                        }
                    }
                    None => break,
                },
                _ => break,
            }
            let mut greedy = true;
            if self.peek() == Some('?') {
                self.i += 1;
                greedy = false;
            }
            atom = Node::Rep(Box::new(atom), lo, hi, greedy);
        }
        Ok(atom)
    }

    #[allow(clippy::type_complexity)]
    fn try_braces(&mut self) -> Result<Option<(usize, Option<usize>)>, RegexError> {
        let p = &self.p;
        let j = self.i + 1;
        let mut k = j;
        while k < p.len() && is_digit(p[k]) {
            k += 1;
        }
        if k == j {
            return Ok(None);
        }
        let num = |a: usize, b: usize| -> usize {
            let s: String = p[a..b].iter().collect();
            s.parse::<usize>().unwrap_or(usize::MAX)
        };
        let lo = num(j, k);
        if k < p.len() && p[k] == '}' {
            self.i = k + 1;
            return Ok(Some((lo, Some(lo))));
        }
        if k < p.len() && p[k] == ',' {
            let k2 = k + 1;
            let mut m = k2;
            while m < p.len() && is_digit(p[m]) {
                m += 1;
            }
            if m < p.len() && p[m] == '}' {
                let hi = if m > k2 { Some(num(k2, m)) } else { None };
                self.i = m + 1;
                if lo > 1000 || hi.is_some_and(|h| h > 1000) {
                    return Err(RegexError);
                }
                return Ok(Some((lo, hi)));
            }
        }
        Ok(None)
    }

    fn atom(&mut self) -> Result<Node, RegexError> {
        let c = self.p[self.i];
        self.i += 1;
        match c {
            '(' => {
                if self.p[self.i..].starts_with(&['?', ':']) {
                    self.i += 2;
                } else if self.peek() == Some('?') {
                    return Err(RegexError);
                }
                let node = self.alt()?;
                if self.peek() != Some(')') {
                    return Err(RegexError);
                }
                self.i += 1;
                Ok(node)
            }
            '[' => self.class(),
            '.' => Ok(Node::Any),
            '^' => Ok(Node::Assert(AssertKind::Bol)),
            '$' => Ok(Node::Assert(AssertKind::Eol)),
            '\\' => match self.escape(false)? {
                Esc::Char(c) => Ok(Node::Char(c)),
                Esc::Set(n, r) => Ok(Node::Set(n, r)),
                Esc::Assert(a) => Ok(Node::Assert(a)),
                Esc::Ranges(_) => Err(RegexError),
            },
            '*' | '+' | '?' => Err(RegexError),
            c => Ok(self.lit(c)),
        }
    }

    fn lit(&self, c: char) -> Node {
        if self.icase && is_alpha_ascii(c) {
            let lo = c.to_ascii_lowercase() as u32;
            let up = c.to_ascii_uppercase() as u32;
            return Node::Set(false, vec![(up, up), (lo, lo)]);
        }
        Node::Char(c)
    }

    fn escape(&mut self, in_class: bool) -> Result<Esc, RegexError> {
        if self.i >= self.p.len() {
            return Err(RegexError);
        }
        let c = self.p[self.i];
        self.i += 1;
        let tbl: Option<(&[(u32, u32)], bool)> = match c {
            'd' => Some((&DIGIT, false)),
            'D' => Some((&DIGIT, true)),
            'w' => Some((&WORD, false)),
            'W' => Some((&WORD, true)),
            's' => Some((&SPACE, false)),
            'S' => Some((&SPACE, true)),
            _ => None,
        };
        if let Some((r, neg)) = tbl {
            return Ok(if in_class {
                Esc::Ranges(if neg { complement(r) } else { r.to_vec() })
            } else {
                Esc::Set(neg, r.to_vec())
            });
        }
        if c == 'b' && !in_class {
            return Ok(Esc::Assert(AssertKind::WordB));
        }
        let simple = match c {
            'n' => Some('\n'),
            't' => Some('\t'),
            'r' => Some('\r'),
            'f' => Some('\u{c}'),
            'v' => Some('\u{b}'),
            _ => None,
        };
        if let Some(s) = simple {
            return Ok(Esc::Char(s));
        }
        if is_word(c) {
            return Err(RegexError);
        }
        Ok(Esc::Char(c))
    }

    fn class(&mut self) -> Result<Node, RegexError> {
        let mut neg = false;
        if self.peek() == Some('^') {
            neg = true;
            self.i += 1;
        }
        let mut ranges: Vec<(u32, u32)> = Vec::new();
        let mut first = true;
        loop {
            let c = self.peek().ok_or(RegexError)?;
            if c == ']' && !first {
                self.i += 1;
                break;
            }
            first = false;
            self.i += 1;
            let lo_c;
            if c == '\\' {
                match self.escape(true)? {
                    Esc::Ranges(r) => {
                        ranges.extend(r);
                        continue;
                    }
                    Esc::Char(ch) => lo_c = ch,
                    _ => return Err(RegexError),
                }
            } else {
                lo_c = c;
            }
            if self.peek() == Some('-') && self.i + 1 < self.p.len() && self.p[self.i + 1] != ']' {
                self.i += 1;
                let mut hc = self.p[self.i];
                self.i += 1;
                if hc == '\\' {
                    match self.escape(true)? {
                        Esc::Char(ch) => hc = ch,
                        _ => return Err(RegexError),
                    }
                }
                if (hc as u32) < (lo_c as u32) {
                    return Err(RegexError);
                }
                ranges.push((lo_c as u32, hc as u32));
            } else {
                ranges.push((lo_c as u32, lo_c as u32));
            }
        }
        if self.icase {
            let mut extra = Vec::new();
            for &(lo, hi) in &ranges {
                for (a, z, up) in [(65u32, 90u32, true), (97, 122, false)] {
                    let (l2, h2) = (lo.max(a), hi.min(z));
                    if l2 <= h2 {
                        if up {
                            extra.push((l2 + 32, h2 + 32));
                        } else {
                            extra.push((l2 - 32, h2 - 32));
                        }
                    }
                }
            }
            ranges.extend(extra);
        }
        Ok(Node::Set(neg, ranges))
    }
}

fn emit(node: &Node, ins: &mut Vec<Ins>) -> Result<(), RegexError> {
    if ins.len() > MAX_PROGRAM {
        return Err(RegexError);
    }
    match node {
        Node::Char(c) => ins.push(Ins::Char(*c)),
        Node::Any => ins.push(Ins::Any),
        Node::Set(n, r) => ins.push(Ins::Set(*n, r.clone())),
        Node::Assert(a) => ins.push(Ins::Assert(*a)),
        Node::Empty => {}
        Node::Cat(items) => {
            for s in items {
                emit(s, ins)?;
            }
        }
        Node::Alt(branches) => {
            let mut jumps = Vec::new();
            for (idx, br) in branches.iter().enumerate() {
                if idx + 1 < branches.len() {
                    let split = ins.len();
                    ins.push(Ins::Split(0, 0));
                    emit(br, ins)?;
                    jumps.push(ins.len());
                    ins.push(Ins::Jmp(0));
                    ins[split] = Ins::Split(split + 1, ins.len());
                } else {
                    emit(br, ins)?;
                }
            }
            for j in jumps {
                ins[j] = Ins::Jmp(ins.len());
            }
        }
        Node::Rep(sub, lo, hi, greedy) => {
            for _ in 0..*lo {
                emit(sub, ins)?;
            }
            match hi {
                None => {
                    let split = ins.len();
                    ins.push(Ins::Split(0, 0));
                    emit(sub, ins)?;
                    ins.push(Ins::Jmp(split));
                    let end = ins.len();
                    ins[split] =
                        if *greedy { Ins::Split(split + 1, end) } else { Ins::Split(end, split + 1) };
                }
                Some(h) => {
                    let mut splits = Vec::new();
                    for _ in 0..(h - lo) {
                        splits.push(ins.len());
                        ins.push(Ins::Split(0, 0));
                        emit(sub, ins)?;
                    }
                    let end = ins.len();
                    for s in splits {
                        ins[s] = if *greedy { Ins::Split(s + 1, end) } else { Ins::Split(end, s + 1) };
                    }
                }
            }
        }
    }
    if ins.len() > MAX_PROGRAM {
        return Err(RegexError);
    }
    Ok(())
}

pub struct SafeRegex {
    prog: Vec<Ins>,
}

impl SafeRegex {
    pub fn new(pattern: &str) -> Result<Self, RegexError> {
        let mut p = Parser { p: pattern.chars().collect(), i: 0, icase: false };
        let node = p.parse()?;
        let mut ins = Vec::new();
        emit(&node, &mut ins)?;
        ins.push(Ins::Match);
        Ok(SafeRegex { prog: ins })
    }

    fn add(
        &self,
        lst: &mut Vec<(usize, usize)>,
        seen: &mut [u32],
        gen: u32,
        pc0: usize,
        start: usize,
        chars: &[char],
        pos: usize,
    ) {
        let n = chars.len();
        let mut stack = vec![pc0];
        while let Some(pc) = stack.pop() {
            if seen[pc] == gen {
                continue;
            }
            seen[pc] = gen;
            match &self.prog[pc] {
                Ins::Jmp(t) => stack.push(*t),
                Ins::Split(a, b) => {
                    stack.push(*b);
                    stack.push(*a);
                }
                Ins::Assert(k) => {
                    let ok = match k {
                        AssertKind::Bol => pos == 0,
                        AssertKind::Eol => pos == n,
                        AssertKind::WordB => {
                            let a = pos > 0 && is_word(chars[pos - 1]);
                            let b = pos < n && is_word(chars[pos]);
                            a != b
                        }
                    };
                    if ok {
                        stack.push(pc + 1);
                    }
                }
                _ => lst.push((pc, start)),
            }
        }
    }

    /// Leftmost-first search from `begin`; positions are char indexes.
    pub fn search(&self, chars: &[char], begin: usize) -> Option<(usize, usize)> {
        let n = chars.len();
        let plen = self.prog.len();
        let mut seen_a = vec![0u32; plen];
        let mut seen_b = vec![0u32; plen];
        let mut gen_a = 1u32;
        let mut gen_b = 0u32;
        let mut matched: Option<(usize, usize)> = None;
        let mut clist: Vec<(usize, usize)> = Vec::new();
        let mut pos = begin;
        loop {
            if matched.is_none() {
                self.add(&mut clist, &mut seen_a, gen_a, 0, pos, chars, pos);
            }
            if clist.is_empty() && (matched.is_some() || pos >= n) {
                break;
            }
            let mut nlist: Vec<(usize, usize)> = Vec::new();
            gen_b += 1;
            let c = if pos < n { Some(chars[pos]) } else { None };
            for &(pc, s) in &clist {
                let ok = match &self.prog[pc] {
                    Ins::Match => {
                        matched = Some((s, pos));
                        break;
                    }
                    Ins::Char(x) => c == Some(*x),
                    Ins::Any => c.is_some_and(|ch| ch != '\n'),
                    Ins::Set(neg, rs) => match c {
                        Some(ch) => {
                            let o = ch as u32;
                            rs.iter().any(|&(lo, hi)| lo <= o && o <= hi) != *neg
                        }
                        None => false,
                    },
                    _ => false,
                };
                if ok {
                    self.add(&mut nlist, &mut seen_b, gen_b, pc + 1, s, chars, pos + 1);
                }
            }
            clist = nlist;
            std::mem::swap(&mut seen_a, &mut seen_b);
            std::mem::swap(&mut gen_a, &mut gen_b);
            if pos >= n {
                break;
            }
            pos += 1;
        }
        matched
    }

    pub fn is_match(&self, line: &str) -> bool {
        let chars: Vec<char> = line.chars().collect();
        if chars.len() > MAX_REGEX_LINE {
            return false;
        }
        self.search(&chars, 0).is_some()
    }

    pub fn replace_all(&self, line: &str, repl: &str) -> String {
        let chars: Vec<char> = line.chars().collect();
        let n = chars.len();
        let mut out = String::new();
        let mut last = 0usize;
        let mut i = 0usize;
        while i <= n {
            let Some((s, e)) = self.search(&chars, i) else { break };
            out.extend(&chars[last.min(s)..s]);
            out.push_str(repl);
            if e == s {
                if s < n {
                    out.push(chars[s]);
                }
                last = s + 1;
                i = s + 1;
            } else {
                last = e;
                i = e;
            }
        }
        if last <= n {
            out.extend(&chars[last..]);
        }
        out
    }
}

fn compile(p: &str) -> Option<SafeRegex> {
    SafeRegex::new(p).ok()
}

// The generation-counter trick in `search` swaps two `seen` buffers; gen counters
// stay monotonically distinct per buffer because only `gen_b` is incremented
// before it is written and `gen_a` follows via swap.

// ---------------------------------------------------------------------------
// dedupe_log_lines
// ---------------------------------------------------------------------------

fn digits_at(cs: &[char], i: usize, n: usize) -> bool {
    (0..n).all(|k| i + k < cs.len() && is_digit(cs[i + k]))
}

fn timestamp_len(cs: &[char], i: usize) -> usize {
    let l = cs.len();
    if !(digits_at(cs, i, 4)
        && i + 4 < l
        && cs[i + 4] == '-'
        && digits_at(cs, i + 5, 2)
        && i + 7 < l
        && cs[i + 7] == '-'
        && digits_at(cs, i + 8, 2))
    {
        return 0;
    }
    let mut j = i + 10;
    if j < l && (cs[j] == 'T' || cs[j] == ' ') {
        if digits_at(cs, j + 1, 2)
            && j + 3 < l
            && cs[j + 3] == ':'
            && digits_at(cs, j + 4, 2)
            && j + 6 < l
            && cs[j + 6] == ':'
            && digits_at(cs, j + 7, 2)
        {
            j += 9;
            if j < l && (cs[j] == '.' || cs[j] == ',') {
                let mut k = j + 1;
                while k < l && is_digit(cs[k]) {
                    k += 1;
                }
                if k > j + 1 {
                    j = k;
                }
            }
            if j < l && cs[j] == 'Z' {
                j += 1;
            } else if j < l && (cs[j] == '+' || cs[j] == '-') && digits_at(cs, j + 1, 2) {
                let mut k = j + 3;
                if k < l && cs[k] == ':' {
                    k += 1;
                }
                if digits_at(cs, k, 2) {
                    j = k + 2;
                }
            }
        }
    }
    j - i
}

fn uuid_len(cs: &[char], i: usize) -> usize {
    let groups = [8usize, 4, 4, 4, 12];
    let mut j = i;
    for (gi, g) in groups.iter().enumerate() {
        for _ in 0..*g {
            if j >= cs.len() || !is_hex(cs[j]) {
                return 0;
            }
            j += 1;
        }
        if gi < 4 {
            if j >= cs.len() || cs[j] != '-' {
                return 0;
            }
            j += 1;
        }
    }
    if j < cs.len() && is_word(cs[j]) {
        return 0;
    }
    j - i
}

fn is_ws(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\r' | '\u{b}' | '\u{c}')
}

fn path_len(cs: &[char], i: usize) -> usize {
    let l = cs.len();
    let c = cs[i];
    let ok = if c == '/' {
        true
    } else if is_alpha_ascii(c) && i + 2 < l && cs[i + 1] == ':' && (cs[i + 2] == '\\' || cs[i + 2] == '/') {
        true
    } else {
        c == '.' && i + 1 < l && (cs[i + 1] == '/' || (cs[i + 1] == '.' && i + 2 < l && cs[i + 2] == '/'))
    };
    if !ok {
        return 0;
    }
    let mut j = i;
    let mut seps = 0;
    while j < l && !is_ws(cs[j]) {
        if cs[j] == '/' || cs[j] == '\\' {
            seps += 1;
        }
        j += 1;
    }
    if seps >= 2 {
        j - i
    } else {
        0
    }
}

fn normalize_line(line: &str) -> String {
    let cs: Vec<char> = line.chars().collect();
    let l = cs.len();
    let mut out = String::new();
    let mut i = 0;
    while i < l {
        let boundary = i == 0 || !is_word(cs[i - 1]);
        let c = cs[i];
        if boundary && is_digit(c) {
            let n = timestamp_len(&cs, i);
            if n > 0 {
                out.push_str("<TS>");
                i += n;
                continue;
            }
        }
        if boundary && is_hex(c) {
            let n = uuid_len(&cs, i);
            if n > 0 {
                out.push_str("<UUID>");
                i += n;
                continue;
            }
        }
        if boundary && (c == '/' || c == '.' || is_alpha_ascii(c)) {
            let n = path_len(&cs, i);
            if n > 0 {
                out.push_str("<PATH>");
                i += n;
                continue;
            }
        }
        if boundary && is_word(c) {
            let mut j = i;
            while j < l && is_word(cs[j]) {
                j += 1;
            }
            let tok = &cs[i..j];
            if tok.iter().all(|&x| is_digit(x)) && tok.len() >= 4 {
                out.push_str("<N>");
            } else if tok.len() > 2 && tok[0] == '0' && (tok[1] == 'x' || tok[1] == 'X') && tok[2..].iter().all(|&x| is_hex(x)) {
                out.push_str("<HEX>");
            } else if tok.len() >= 8 && tok.iter().all(|&x| is_hex(x)) {
                out.push_str("<HEX>");
            } else {
                out.extend(tok);
            }
            i = j;
            continue;
        }
        out.push(c);
        i += 1;
    }
    out
}

pub fn dedupe_log_lines(text: &str, min_repeats: i64, protect: Option<&str>) -> (String, Value) {
    let min_repeats = min_repeats.max(2) as usize;
    let rx = protect.filter(|p| !p.is_empty()).and_then(compile);
    let lines: Vec<&str> = text.split('\n').collect();
    let mut protected = 0usize;
    let mut keys: Vec<Option<String>> = Vec::with_capacity(lines.len());
    let mut groups: HashMap<String, [usize; 3]> = HashMap::new();
    for (idx, line) in lines.iter().enumerate() {
        let blank = line.trim().is_empty();
        if blank || is_signal(line) || rx.as_ref().is_some_and(|r| r.is_match(line)) {
            keys.push(None);
            if !blank {
                protected += 1;
            }
            continue;
        }
        let k = normalize_line(line);
        keys.push(Some(k.clone()));
        let g = groups.entry(k).or_insert([idx, 0, idx]);
        g[1] += 1;
        g[2] = idx;
    }
    let collapsed: HashMap<&String, &[usize; 3]> = groups.iter().filter(|(_, g)| g[1] >= min_repeats).collect();
    let mut stats = Map::new();
    stats.insert("lines_in".into(), json!(lines.len()));
    stats.insert("min_repeats".into(), json!(min_repeats));
    stats.insert("protected_lines".into(), json!(protected));
    stats.insert("groups".into(), json!(collapsed.len()));
    stats.insert("bad_protect_pattern".into(), json!(protect.is_some_and(|p| !p.is_empty()) && rx.is_none()));
    if collapsed.is_empty() {
        stats.insert("lines_removed".into(), json!(0));
        stats.insert("lossy".into(), json!(false));
        stats.insert("lines_out".into(), json!(lines.len()));
        return (text.to_string(), Value::Object(stats));
    }
    let mut out: Vec<String> = Vec::new();
    let mut removed = 0usize;
    for (idx, line) in lines.iter().enumerate() {
        let g = keys[idx].as_ref().and_then(|k| collapsed.get(k));
        match g {
            None => out.push((*line).to_string()),
            Some(g) => {
                if g[0] == idx {
                    out.push(format!("{} [x{}, last seen line {}]", line, g[1], g[2] + 1));
                } else {
                    removed += 1;
                }
            }
        }
    }
    stats.insert("lines_removed".into(), json!(removed));
    stats.insert("lossy".into(), json!(removed > 0));
    stats.insert("lines_out".into(), json!(out.len()));
    (out.join("\n"), Value::Object(stats))
}

// ---------------------------------------------------------------------------
// chunk_by_bytes
// ---------------------------------------------------------------------------

struct Chunker {
    chunks: Vec<Value>,
    cur: String,
    cur_lines: usize,
    cur_bytes: usize,
    cur_start_line: usize,
    cur_byte_start: usize,
}

impl Chunker {
    fn flush(&mut self, end_line: usize) {
        if self.cur_lines == 0 {
            return;
        }
        self.chunks.push(json!({
            "start_line": self.cur_start_line, "end_line": end_line,
            "byte_start": self.cur_byte_start, "byte_end": self.cur_byte_start + self.cur_bytes,
            "text": std::mem::take(&mut self.cur),
        }));
        self.cur_lines = 0;
        self.cur_byte_start += self.cur_bytes;
        self.cur_bytes = 0;
    }
}

pub fn chunk_by_bytes(text: &str, max_lines: i64, max_bytes: i64) -> Vec<Value> {
    let max_lines = max_lines.max(1) as usize;
    let max_bytes = max_bytes.max(1) as usize;
    if text.is_empty() {
        return vec![];
    }
    let mut lines: Vec<&str> = text.split_inclusive('\n').collect();
    if lines.is_empty() {
        lines.push(text);
    }
    let mut c = Chunker {
        chunks: vec![],
        cur: String::new(),
        cur_lines: 0,
        cur_bytes: 0,
        cur_start_line: 1,
        cur_byte_start: 0,
    };
    let mut offset = 0usize;
    for (i, line) in lines.iter().enumerate() {
        let ln = i + 1;
        let lb = line.len();
        if lb > max_bytes {
            c.flush(ln - 1);
            let mut piece = String::new();
            let mut pb = 0usize;
            for ch in line.chars() {
                let cb = ch.len_utf8();
                if !piece.is_empty() && pb + cb > max_bytes {
                    c.chunks.push(json!({"start_line": ln, "end_line": ln, "byte_start": offset,
                        "byte_end": offset + pb, "text": std::mem::take(&mut piece)}));
                    offset += pb;
                    pb = 0;
                }
                piece.push(ch);
                pb += cb;
            }
            if !piece.is_empty() {
                c.chunks.push(json!({"start_line": ln, "end_line": ln, "byte_start": offset,
                    "byte_end": offset + pb, "text": piece}));
                offset += pb;
            }
            c.cur_byte_start = offset;
            c.cur_start_line = ln + 1;
            continue;
        }
        if c.cur_lines > 0 && (c.cur_lines >= max_lines || c.cur_bytes + lb > max_bytes) {
            c.flush(ln - 1);
            c.cur_start_line = ln;
        }
        if c.cur_lines == 0 {
            c.cur_start_line = ln;
        }
        c.cur.push_str(line);
        c.cur_lines += 1;
        c.cur_bytes += lb;
        offset += lb;
    }
    let n = lines.len();
    c.flush(n);
    c.chunks
}

// ---------------------------------------------------------------------------
// apply_filter_pipeline
// ---------------------------------------------------------------------------

fn as_list(v: Option<&Value>) -> Vec<Value> {
    match v {
        None | Some(Value::Null) => vec![],
        Some(Value::Array(a)) => a.clone(),
        Some(x) => vec![x.clone()],
    }
}

fn as_int(v: Option<&Value>) -> Option<usize> {
    match v {
        Some(Value::Number(n)) => {
            if let Some(u) = n.as_u64() {
                Some(u as usize)
            } else if let Some(i) = n.as_i64() {
                Some(i.max(0) as usize)
            } else {
                n.as_f64().map(|f| if f.is_finite() && f > 0.0 { f as usize } else { 0 })
            }
        }
        _ => None,
    }
}

fn push_bad(info: &mut Map<String, Value>, pat: Option<&str>) {
    info.get_mut("bad_regex").and_then(Value::as_array_mut).map(|a| a.push(json!(pat.unwrap_or(""))));
}

fn bump(info: &mut Map<String, Value>, key: &str, by: u64) {
    let cur = info.get(key).and_then(Value::as_u64).unwrap_or(0);
    info.insert(key.into(), json!(cur + by));
}

fn applied_push(info: &mut Map<String, Value>, s: String) {
    info.get_mut("applied").and_then(Value::as_array_mut).map(|a| a.push(json!(s)));
}

pub fn apply_filter_pipeline(text: &str, spec: &Value, exit_code: Option<i64>) -> (String, Value) {
    let mut info = Map::new();
    info.insert("short_circuited".into(), json!(false));
    info.insert("applied".into(), json!([]));
    info.insert("bad_regex".into(), json!([]));
    info.insert("regex_skipped_long".into(), json!(0));
    info.insert("omitted_lines".into(), json!(0));
    info.insert("truncated_lines".into(), json!(0));
    let mut lines: Vec<String> = text.split('\n').map(String::from).collect();
    info.insert("lines_in".into(), json!(lines.len()));

    for rule in as_list(spec.get("replace")) {
        let Some(obj) = rule.as_object() else { continue };
        let pat = obj.get("pattern").and_then(Value::as_str);
        let rx = pat.and_then(compile);
        let Some(rx) = rx else {
            push_bad(&mut info, pat);
            continue;
        };
        let repl = obj.get("replacement").and_then(Value::as_str).unwrap_or("");
        let mut changed = false;
        for line in lines.iter_mut() {
            if is_signal(line) {
                continue;
            }
            if line.chars().count() > MAX_REGEX_LINE {
                bump(&mut info, "regex_skipped_long", 1);
                continue;
            }
            let new = rx.replace_all(line, repl);
            if new != *line {
                *line = new;
                changed = true;
            }
        }
        if changed {
            applied_push(&mut info, format!("replace:{}", pat.unwrap_or("")));
        }
    }

    for rule in as_list(spec.get("short_circuit")) {
        let Some(obj) = rule.as_object() else { continue };
        let pat = obj.get("match").and_then(Value::as_str);
        let Some(rx) = pat.and_then(compile) else {
            push_bad(&mut info, pat);
            continue;
        };
        if exit_code != Some(0) {
            info.insert("short_circuit_blocked".into(), json!("exit_code"));
            break;
        }
        if lines.iter().any(|l| is_signal(l)) {
            info.insert("short_circuit_blocked".into(), json!("signal"));
            break;
        }
        let mut blocked = false;
        let mut guards = as_list(obj.get("unless"));
        guards.extend(as_list(spec.get("unless")));
        for g in guards {
            let gp = g.as_str();
            match gp.and_then(compile) {
                None => {
                    push_bad(&mut info, gp);
                    blocked = true;
                }
                Some(urx) => {
                    if lines.iter().any(|l| urx.is_match(l)) {
                        blocked = true;
                    }
                }
            }
        }
        if blocked {
            info.insert("short_circuit_blocked".into(), json!("unless"));
            continue;
        }
        if lines.iter().any(|l| rx.is_match(l)) {
            let msg = obj.get("message").and_then(Value::as_str).unwrap_or("").to_string();
            info.insert("short_circuited".into(), json!(true));
            applied_push(&mut info, format!("short_circuit:{}", pat.unwrap_or("")));
            info.insert("lines_out".into(), json!(1));
            return (msg, Value::Object(info));
        }
    }

    if let Some(mlc) = as_int(spec.get("max_line_chars")).filter(|&m| m > 0) {
        for line in lines.iter_mut() {
            let cc = line.chars().count();
            if cc > mlc && !is_signal(line) {
                let head: String = line.chars().take(mlc).collect();
                *line = format!("{}...[+{} chars]", head, cc - mlc);
                bump(&mut info, "truncated_lines", 1);
            }
        }
    }

    let mut head = as_int(spec.get("head_lines"));
    let tail = as_int(spec.get("tail_lines"));
    let mx = as_int(spec.get("max_lines"));
    if head.is_none() && tail.is_none() && mx.is_some() {
        head = mx;
    }
    if head.is_some() || tail.is_some() {
        let h = head.unwrap_or(0);
        let t = tail.unwrap_or(0);
        let n = lines.len();
        if h + t < n {
            let mid = &lines[h..n - t];
            let kept: Vec<String> = mid.iter().filter(|l| is_signal(l)).cloned().collect();
            let dropped = mid.len() - kept.len();
            let mut nl: Vec<String> = lines[..h].to_vec();
            nl.push(format!("[... {} lines omitted ...]", dropped));
            nl.extend(kept);
            if t > 0 {
                nl.extend_from_slice(&lines[n - t..]);
            }
            lines = nl;
            info.insert("omitted_lines".into(), json!(dropped));
            applied_push(&mut info, "head_tail".into());
        }
    }
    let mut out = lines.join("\n");
    if let Some(oe) = spec.get("on_empty").and_then(Value::as_str) {
        if out.trim().is_empty() {
            out = oe.to_string();
            applied_push(&mut info, "on_empty".into());
        }
    }
    let lo = if out.is_empty() { 0 } else { out.matches('\n').count() + 1 };
    info.insert("lines_out".into(), json!(lo));
    (out, Value::Object(info))
}

// ---------------------------------------------------------------------------
// json_structure_view
// ---------------------------------------------------------------------------

enum J {
    Null,
    Bool,
    Num,
    Str,
    Arr(Vec<J>),
    Obj(Vec<(String, J)>),
}

struct JP<'a> {
    b: &'a [u8],
    i: usize,
    fallback: bool,
}

impl<'a> JP<'a> {
    fn ws(&mut self) {
        while self.i < self.b.len() && matches!(self.b[self.i], b' ' | b'\t' | b'\n' | b'\r') {
            self.i += 1;
        }
    }

    fn value(&mut self, depth: usize) -> Option<J> {
        self.ws();
        let c = *self.b.get(self.i)?;
        match c {
            b'{' => {
                if depth + 1 > MAX_JSON_DEPTH {
                    return None;
                }
                self.i += 1;
                let mut items = Vec::new();
                self.ws();
                if self.b.get(self.i) == Some(&b'}') {
                    self.i += 1;
                    return Some(J::Obj(items));
                }
                loop {
                    self.ws();
                    if self.b.get(self.i) != Some(&b'"') {
                        return None;
                    }
                    let k = self.string()?;
                    self.ws();
                    if self.b.get(self.i) != Some(&b':') {
                        return None;
                    }
                    self.i += 1;
                    let v = self.value(depth + 1)?;
                    items.push((k, v));
                    self.ws();
                    match self.b.get(self.i)? {
                        b',' => self.i += 1,
                        b'}' => {
                            self.i += 1;
                            return Some(J::Obj(items));
                        }
                        _ => return None,
                    }
                }
            }
            b'[' => {
                if depth + 1 > MAX_JSON_DEPTH {
                    return None;
                }
                self.i += 1;
                let mut items = Vec::new();
                self.ws();
                if self.b.get(self.i) == Some(&b']') {
                    self.i += 1;
                    return Some(J::Arr(items));
                }
                loop {
                    items.push(self.value(depth + 1)?);
                    self.ws();
                    match self.b.get(self.i)? {
                        b',' => self.i += 1,
                        b']' => {
                            self.i += 1;
                            return Some(J::Arr(items));
                        }
                        _ => return None,
                    }
                }
            }
            b'"' => {
                self.string()?;
                Some(J::Str)
            }
            b't' => self.lit(b"true", J::Bool),
            b'f' => self.lit(b"false", J::Bool),
            b'n' => self.lit(b"null", J::Null),
            b'-' | b'0'..=b'9' => self.number(),
            _ => None,
        }
    }

    fn lit(&mut self, w: &[u8], v: J) -> Option<J> {
        if self.b[self.i..].starts_with(w) {
            self.i += w.len();
            Some(v)
        } else {
            None
        }
    }

    fn number(&mut self) -> Option<J> {
        let b = self.b;
        if b[self.i] == b'-' {
            self.i += 1;
        }
        match b.get(self.i)? {
            b'0' => self.i += 1,
            b'1'..=b'9' => {
                while self.i < b.len() && b[self.i].is_ascii_digit() {
                    self.i += 1;
                }
            }
            _ => return None,
        }
        if b.get(self.i) == Some(&b'.') && b.get(self.i + 1).is_some_and(u8::is_ascii_digit) {
            self.i += 1;
            while self.i < b.len() && b[self.i].is_ascii_digit() {
                self.i += 1;
            }
        }
        if matches!(b.get(self.i), Some(b'e') | Some(b'E')) {
            let mut j = self.i + 1;
            if matches!(b.get(j), Some(b'+') | Some(b'-')) {
                j += 1;
            }
            if b.get(j).is_some_and(u8::is_ascii_digit) {
                while j < b.len() && b[j].is_ascii_digit() {
                    j += 1;
                }
                self.i = j;
            }
        }
        Some(J::Num)
    }

    fn hex4(&mut self) -> Option<u32> {
        let s = self.b.get(self.i..self.i + 4)?;
        let mut v = 0u32;
        for &c in s {
            v = v * 16 + (c as char).to_digit(16)?;
        }
        self.i += 4;
        Some(v)
    }

    fn string(&mut self) -> Option<String> {
        self.i += 1; // opening quote
        let mut out: Vec<u8> = Vec::new();
        loop {
            let c = *self.b.get(self.i)?;
            self.i += 1;
            match c {
                b'"' => return String::from_utf8(out).ok(),
                0..=0x1f => return None,
                b'\\' => {
                    let e = *self.b.get(self.i)?;
                    self.i += 1;
                    let ch = match e {
                        b'"' => '"',
                        b'\\' => '\\',
                        b'/' => '/',
                        b'b' => '\u{8}',
                        b'f' => '\u{c}',
                        b'n' => '\n',
                        b'r' => '\r',
                        b't' => '\t',
                        b'u' => {
                            let u = self.hex4()?;
                            if (0xD800..0xDC00).contains(&u) {
                                if self.b.get(self.i) == Some(&b'\\') && self.b.get(self.i + 1) == Some(&b'u') {
                                    let save = self.i;
                                    self.i += 2;
                                    match self.hex4() {
                                        Some(lo) if (0xDC00..0xE000).contains(&lo) => {
                                            char::from_u32(0x10000 + ((u - 0xD800) << 10) + (lo - 0xDC00))?
                                        }
                                        _ => {
                                            self.i = save;
                                            self.fallback = true;
                                            return None;
                                        }
                                    }
                                } else {
                                    self.fallback = true;
                                    return None;
                                }
                            } else if (0xDC00..0xE000).contains(&u) {
                                self.fallback = true;
                                return None;
                            } else {
                                char::from_u32(u)?
                            }
                        }
                        _ => return None,
                    };
                    let mut buf = [0u8; 4];
                    out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                }
                _ => out.push(c),
            }
        }
    }
}

fn json_str(s: &str) -> String {
    let mut out = String::from("\"");
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

fn tname(v: &J) -> &'static str {
    match v {
        J::Null => "null",
        J::Bool => "bool",
        J::Num => "number",
        J::Str => "string",
        J::Arr(_) => "array",
        J::Obj(_) => "object",
    }
}

fn summary(v: &J) -> String {
    match v {
        J::Obj(o) => format!("object({} keys)", o.len()),
        J::Arr(a) => {
            if a.is_empty() {
                return "array(0)".into();
            }
            let first = tname(&a[0]);
            let homogeneous = a.iter().all(|x| tname(x) == first);
            format!("array({}) of {}", a.len(), if homogeneous { first } else { "mixed" })
        }
        other => tname(other).into(),
    }
}

fn children(v: &J, level: usize, depth: usize, max_depth: usize, max_items: usize, out: &mut Vec<String>) {
    let ind = "  ".repeat(level);
    match v {
        J::Obj(o) if !o.is_empty() => {
            if depth >= max_depth {
                out.push(format!("{ind}..."));
                return;
            }
            for (k, val) in o.iter().take(max_items) {
                out.push(format!("{}{}: {}", ind, json_str(k), summary(val)));
                children(val, level + 1, depth + 1, max_depth, max_items, out);
            }
            if o.len() > max_items {
                out.push(format!("{}... +{} more keys", ind, o.len() - max_items));
            }
        }
        J::Arr(a) if !a.is_empty() => {
            if depth >= max_depth {
                out.push(format!("{ind}..."));
                return;
            }
            out.push(format!("{}[*]: {}", ind, summary(&a[0])));
            children(&a[0], level + 1, depth + 1, max_depth, max_items, out);
        }
        _ => {}
    }
}

pub fn json_structure_view(text: &str, max_depth: i64, max_items: i64) -> Result<Value, String> {
    if text.chars().count() > MAX_JSON_BYTES {
        return Ok(Value::Null);
    }
    let mut p = JP { b: text.as_bytes(), i: 0, fallback: false };
    let root = p.value(0);
    let Some(root) = root else {
        if p.fallback {
            return Err("lone surrogate: use python".into());
        }
        return Ok(Value::Null);
    };
    p.ws();
    if p.i != p.b.len() || !matches!(root, J::Obj(_) | J::Arr(_)) {
        return Ok(Value::Null);
    }
    let mut out = vec![summary(&root)];
    children(&root, 1, 0, max_depth.max(0) as usize, max_items.max(1) as usize, &mut out);
    Ok(Value::String(out.join("\n")))
}

// ---------------------------------------------------------------------------
// critical_tokens / verify_tokens_survive
// ---------------------------------------------------------------------------

#[derive(Clone)]
struct Tok {
    kind: &'static str,
    value: String,
    label: String,
    line: usize,
    count: usize,
    literal: String,
}

impl Tok {
    fn to_json(&self) -> Value {
        json!({"kind": self.kind, "value": self.value, "label": self.label,
               "line": self.line, "count": self.count, "literal": self.literal})
    }
}

const KV_STOP: &str = " \t\r\n,;)]}\"'";

fn label_before(cs: &[char], i: usize) -> String {
    let mut j = i;
    if j > 0 && cs[j - 1] == '-' {
        j -= 1;
    }
    let mut k = j;
    let mut seen_sep = false;
    while k > 0 && (cs[k - 1] == ':' || cs[k - 1] == ' ') {
        k -= 1;
        seen_sep = true;
    }
    if !seen_sep {
        return String::new();
    }
    let e = k;
    while k > 0 && is_word(cs[k - 1]) {
        k -= 1;
    }
    if k == e || cs[k].is_ascii_digit() {
        return String::new();
    }
    cs[k..e].iter().collect()
}

fn scan_critical(text: &str) -> Vec<Tok> {
    let mut found: Vec<Tok> = Vec::new();
    let mut index: HashMap<(&'static str, String, String), usize> = HashMap::new();
    let mut add = |kind: &'static str, value: String, label: String, line_no: usize, literal: String,
                   found: &mut Vec<Tok>| {
        let key = (kind, value.clone(), label.clone());
        if let Some(&p) = index.get(&key) {
            found[p].count += 1;
            return;
        }
        if found.len() >= MAX_CRITICAL {
            return;
        }
        index.insert(key, found.len());
        found.push(Tok { kind, value, label, line: line_no, count: 1, literal });
    };
    for (li, raw) in text.split('\n').enumerate() {
        let line_no = li + 1;
        let cs: Vec<char> = raw.chars().take(20000).collect();
        let l = cs.len();
        let mut i = 0;
        while i < l {
            let c = cs[i];
            let prev_word = i > 0 && is_word(cs[i - 1]);
            if (is_alpha_ascii(c) || c == '_') && !prev_word {
                let mut j = i;
                while j < l && (is_word(cs[j]) || cs[j] == '.' || cs[j] == '-') {
                    j += 1;
                }
                if j < l && cs[j] == '=' && j + 1 < l && !KV_STOP.contains(cs[j + 1]) {
                    let mut k = j + 1;
                    while k < l && !KV_STOP.contains(cs[k]) {
                        k += 1;
                    }
                    let mut vend = k;
                    while vend > j + 1 && cs[vend - 1] == '.' {
                        vend -= 1;
                    }
                    if vend > j + 1 {
                        let val: String = cs[j + 1..vend].iter().collect();
                        let label: String = cs[i..j].iter().collect();
                        let lit = format!("{label}={val}");
                        add("kv", val, label, line_no, lit, &mut found);
                        i = vend;
                        continue;
                    }
                }
            }
            if is_word(c) && !prev_word {
                let mut j = i;
                while j < l && is_word(cs[j]) {
                    j += 1;
                }
                let tok = &cs[i..j];
                if (7..=64).contains(&tok.len())
                    && tok.iter().all(|&x| is_hex(x))
                    && tok.iter().any(|&x| is_digit(x))
                    && tok.iter().any(|&x| matches!(x, 'a'..='f' | 'A'..='F'))
                {
                    let t: String = tok.iter().collect();
                    add("hash", t.clone(), String::new(), line_no, t, &mut found);
                    i = j;
                    continue;
                }
                if is_digit(c) && !(i > 1 && cs[i - 1] == '.' && is_word(cs[i - 2])) {
                    let mut k = i;
                    while k < l && is_digit(cs[k]) {
                        k += 1;
                    }
                    let mut dotted = false;
                    while k + 1 < l && cs[k] == '.' && is_digit(cs[k + 1]) {
                        dotted = true;
                        k += 1;
                        while k < l && is_digit(cs[k]) {
                            k += 1;
                        }
                    }
                    let end = k;
                    let mut m = end;
                    while m < l && m - end < 4 && is_alpha_ascii(cs[m]) {
                        m += 1;
                    }
                    if m < l && cs[m] == '%' && m == end {
                        m += 1;
                    }
                    let ok = !(m < l && (is_word(cs[m]) || (cs[m] == '.' && m + 1 < l && is_digit(cs[m + 1]))));
                    if ok {
                        let lit: String = cs[i..m].iter().collect();
                        let digits_len = end - i;
                        let label = label_before(&cs, i);
                        let neg = i > 0 && cs[i - 1] == '-' && !(i > 1 && is_word(cs[i - 2]));
                        let value = if neg { format!("-{lit}") } else { lit };
                        if digits_len >= 2 || dotted || !label.is_empty() {
                            add("number", value.clone(), label, line_no, value, &mut found);
                        }
                        i = m;
                        continue;
                    }
                }
                i = j;
                continue;
            }
            i += 1;
        }
    }
    found
}

fn contains_word(hay: &[char], needle: &[char]) -> bool {
    if needle.is_empty() {
        return true;
    }
    let nl = needle.len();
    if hay.len() < nl {
        return false;
    }
    let mut p = 0;
    while p + nl <= hay.len() {
        if hay[p] == needle[0] && hay[p..p + nl] == *needle {
            let before = p > 0 && is_word(hay[p - 1]) && is_word(needle[0]);
            let after = p + nl < hay.len() && is_word(hay[p + nl]) && is_word(needle[nl - 1]);
            if !before && !after {
                return true;
            }
        }
        p += 1;
    }
    false
}

fn contains_str(hay: &str, needle: &str) -> bool {
    hay.contains(needle)
}

fn verify(original: &str, compressed: &str, archive_ref: Option<&str>) -> Value {
    let toks = scan_critical(original);
    let hay: Vec<char> = compressed.chars().collect();
    let mut missing: Vec<&Tok> = Vec::new();
    for t in &toks {
        let present = if t.kind == "kv" {
            contains_str(compressed, &t.literal)
        } else {
            let nd: Vec<char> = t.value.chars().collect();
            contains_word(&hay, &nd)
        };
        if !present {
            missing.push(t);
        }
    }
    let covered = !missing.is_empty()
        && archive_ref.is_some_and(|a| !a.is_empty() && compressed.contains(a));
    let ok = missing.is_empty() || covered;
    json!({
        "ok": ok, "total": toks.len(), "survived": toks.len() - missing.len(),
        "missing": missing.iter().take(50).map(|t| t.to_json()).collect::<Vec<_>>(),
        "missing_count": missing.len(), "archive_covered": covered,
        "passthrough_recommended": !ok,
    })
}

// ---------------------------------------------------------------------------
// sha256_files
// ---------------------------------------------------------------------------

fn sha256_one(path: &str) -> Option<String> {
    let meta = std::fs::metadata(path).ok()?;
    if !meta.is_file() {
        return None;
    }
    let mut f = File::open(path).ok()?;
    let mut h = Sha256::new();
    let mut buf = vec![0u8; 1 << 20];
    loop {
        let n = f.read(&mut buf).ok()?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Some(h.finalize().iter().map(|b| format!("{b:02x}")).collect())
}

pub fn sha256_files(paths: &[String]) -> Vec<Option<String>> {
    let threads = std::thread::available_parallelism().map(|n| n.get()).unwrap_or(1).min(8).min(paths.len().max(1));
    if threads <= 1 || paths.len() < 4 {
        return paths.iter().map(|p| sha256_one(p)).collect();
    }
    let mut out: Vec<Option<String>> = vec![None; paths.len()];
    let per = paths.len().div_ceil(threads);
    std::thread::scope(|s| {
        let handles: Vec<_> = paths
            .chunks(per)
            .map(|chunk| s.spawn(move || chunk.iter().map(|p| sha256_one(p)).collect::<Vec<_>>()))
            .collect();
        let mut idx = 0;
        for h in handles {
            for r in h.join().unwrap_or_default() {
                out[idx] = r;
                idx += 1;
            }
        }
    });
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn identifiers() {
        assert_eq!(split_identifier("parseHTTPResponse2Fast_x"), vec!["parse", "http", "response", "2", "fast", "x"]);
        assert_eq!(split_identifier("snake_case-Name"), vec!["snake", "case", "name"]);
        assert_eq!(split_identifier("caféÜber"), vec!["café", "über"]);
    }

    #[test]
    fn regex_basics_and_redos() {
        let r = SafeRegex::new(r"^(a+)+$").unwrap();
        let long = "a".repeat(3000) + "b";
        assert!(!r.is_match(&long)); // linear time, no catastrophic backtracking
        assert_eq!(SafeRegex::new(r"\s+").unwrap().replace_all("a  b\t c", " "), "a b c");
        assert_eq!(SafeRegex::new(r"(?i)err(or)?").unwrap().replace_all("ERR and error", "X"), "X and X");
        assert!(SafeRegex::new(r"(?=a)").is_err());
        assert!(SafeRegex::new(r"\1").is_err());
        assert_eq!(SafeRegex::new("a|ab").unwrap().search(&"ab".chars().collect::<Vec<_>>(), 0), Some((0, 1)));
        assert_eq!(SafeRegex::new("a+?").unwrap().search(&"aaa".chars().collect::<Vec<_>>(), 0), Some((0, 1)));
    }

    #[test]
    fn chunks_are_lossless_and_utf8_safe() {
        let text = format!("héllo\nabc\n{}\nend", "日本".repeat(5));
        let chunks = chunk_by_bytes(&text, 2, 8);
        let joined: String = chunks.iter().map(|c| c["text"].as_str().unwrap()).collect();
        assert_eq!(joined, text);
        for c in &chunks {
            assert!(c["text"].as_str().unwrap().len() <= 8);
        }
    }

    #[test]
    fn dedupe_keeps_signals_and_counts() {
        let t = "INFO req 12345 ok\nERROR boom 12345\nINFO req 99999 ok\nERROR boom 12345\nINFO req 11111 ok";
        let (out, st) = dedupe_log_lines(t, 2, None);
        assert!(out.contains("[x3, last seen line 5]"));
        assert_eq!(out.matches("ERROR boom").count(), 2);
        assert_eq!(st["lines_removed"], 2);
    }

    #[test]
    fn filter_never_short_circuits_on_failure() {
        let spec = json!({"short_circuit": [{"match": "^ok", "message": "fine"}]});
        assert_eq!(apply_filter_pipeline("ok\n", &spec, Some(0)).0, "fine");
        assert_eq!(apply_filter_pipeline("ok\n", &spec, Some(1)).0, "ok\n");
        assert_eq!(apply_filter_pipeline("ok\n", &spec, None).0, "ok\n");
        assert_eq!(apply_filter_pipeline("ok\nERROR x\n", &spec, Some(0)).0, "ok\nERROR x\n");
    }

    #[test]
    fn filter_preserves_all_complete_signal_lines() {
        let signal = format!("ERROR {}", "x".repeat(80));
        let text = std::iter::repeat(signal.as_str()).take(120).collect::<Vec<_>>().join("\n");
        let spec = json!({"replace": [{"pattern": "ERROR", "replacement": "ok"}],
                          "short_circuit": [{"match": "^ok", "message": "done"}],
                          "max_line_chars": 20, "head_lines": 1});
        let (out, info) = apply_filter_pipeline(&text, &spec, Some(0));
        assert_eq!(out.matches(&signal).count(), 120);
        assert_eq!(info["short_circuited"], false);
    }

    #[test]
    fn json_view() {
        let v = json_structure_view("{\"a\":[{\"b\":1}],\"d\":{}}", 6, 8).unwrap();
        assert_eq!(v.as_str().unwrap(), "object(2 keys)\n  \"a\": array(1) of object\n    [*]: object(1 keys)\n      \"b\": number\n  \"d\": object(0 keys)");
        assert!(json_structure_view("[1,2", 6, 8).unwrap().is_null());
        assert!(json_structure_view("3", 6, 8).unwrap().is_null());
    }

    #[test]
    fn critical_and_verify() {
        let r = verify("status=500 abc1234 took 42ms", "status=500", None);
        assert_eq!(r["ok"], false);
        assert_eq!(r["missing_count"], 2);
        let r = verify("status=500 abc1234", "status=500 [archive:x1]", Some("archive:x1"));
        assert_eq!(r["ok"], true);
    }

    #[test]
    fn bm25_orders() {
        let docs = vec![vec!["a".to_string(), "b".to_string()], vec!["c".to_string()]];
        let s = rank_bm25(&["a".to_string()], &docs, 1.2, 0.75);
        assert!(s[0] > s[1]);
    }
}
