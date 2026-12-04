//! Native stand-in for `_extract_python_symbols_and_imports` (which uses `ast`).
//!
//! A logical-line scanner reproduces what the AST visitor reports: top-level and
//! class-body `def`/`class` statements (functions are not descended into), their
//! 1-based start/end lines, first-line docstrings, and import tokens from every
//! import statement. Files with syntax errors take the generic path in Python and
//! are not detected here, so the parity script exercises this module.
use super::extract::{py_splitlines, take_chars, Sym};
use std::collections::BTreeSet;

pub struct Logical {
    pub start: usize,
    pub end: usize,
    pub indent: usize,
    pub raw: String,
    pub masked: String,
}

fn indent_of(line: &str) -> usize {
    let mut col = 0;
    for c in line.chars() {
        match c {
            ' ' => col += 1,
            '\t' => col = (col / 8 + 1) * 8,
            '\u{0c}' => col = 0,
            _ => break,
        }
    }
    col
}

/// Split on `\n`, `\r\n`, `\r` only (the tokenizer's notion of a line).
fn ast_lines(text: &str) -> Vec<&str> {
    let mut out = vec![];
    let b = text.as_bytes();
    let mut start = 0;
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'\n' {
            out.push(&text[start..i]);
            start = i + 1;
        } else if b[i] == b'\r' {
            out.push(&text[start..i]);
            if i + 1 < b.len() && b[i + 1] == b'\n' {
                i += 1;
            }
            start = i + 1;
        }
        i += 1;
    }
    if start < text.len() {
        out.push(&text[start..]);
    }
    out
}

pub fn logical_lines(lines: &[&str]) -> Vec<Logical> {
    let mut out: Vec<Logical> = vec![];
    let mut cur: Option<Logical> = None;
    let mut in_str: Option<(char, bool)> = None;
    let mut depth: i32 = 0;
    for (idx, line) in lines.iter().enumerate() {
        if cur.is_none() {
            let t = line.trim();
            if t.is_empty() || t.starts_with('#') {
                continue;
            }
            cur = Some(Logical { start: idx + 1, end: idx + 1, indent: indent_of(line), raw: String::new(), masked: String::new() });
        } else if let Some(l) = cur.as_mut() {
            l.raw.push('\n');
            l.masked.push('\n');
        }
        let l = cur.as_mut().unwrap();
        let ch: Vec<char> = line.chars().collect();
        let n = ch.len();
        let mut j = 0;
        let mut continued = false;
        while j < n {
            let c = ch[j];
            if let Some((q, triple)) = in_str {
                if c == '\\' {
                    l.raw.push(c);
                    l.masked.push(' ');
                    if j + 1 < n {
                        l.raw.push(ch[j + 1]);
                        l.masked.push(' ');
                        j += 2;
                    } else {
                        j += 1;
                        if !triple {
                            continued = true;
                        }
                    }
                    continue;
                }
                if c == q {
                    if triple {
                        if j + 2 < n && ch[j + 1] == q && ch[j + 2] == q {
                            for _ in 0..3 {
                                l.raw.push(q);
                                l.masked.push(' ');
                            }
                            in_str = None;
                            j += 3;
                            continue;
                        }
                    } else {
                        l.raw.push(c);
                        l.masked.push(' ');
                        in_str = None;
                        j += 1;
                        continue;
                    }
                }
                l.raw.push(c);
                l.masked.push(' ');
                j += 1;
                continue;
            }
            match c {
                '#' => {
                    while j < n {
                        l.raw.push(ch[j]);
                        l.masked.push(' ');
                        j += 1;
                    }
                }
                '\'' | '"' => {
                    if j + 2 < n && ch[j + 1] == c && ch[j + 2] == c {
                        in_str = Some((c, true));
                        for _ in 0..3 {
                            l.raw.push(c);
                            l.masked.push(' ');
                        }
                        j += 3;
                    } else {
                        in_str = Some((c, false));
                        l.raw.push(c);
                        l.masked.push(' ');
                        j += 1;
                    }
                }
                '(' | '[' | '{' => {
                    depth += 1;
                    l.raw.push(c);
                    l.masked.push(c);
                    j += 1;
                }
                ')' | ']' | '}' => {
                    depth = (depth - 1).max(0);
                    l.raw.push(c);
                    l.masked.push(c);
                    j += 1;
                }
                '\\' if j + 1 == n => {
                    continued = true;
                    l.raw.push(c);
                    l.masked.push(' ');
                    j += 1;
                }
                _ => {
                    l.raw.push(c);
                    l.masked.push(c);
                    j += 1;
                }
            }
        }
        if matches!(in_str, Some((_, false))) && !continued {
            in_str = None;
        }
        l.end = idx + 1;
        if in_str.is_none() && depth == 0 && !continued {
            out.push(cur.take().unwrap());
        }
    }
    if let Some(l) = cur {
        out.push(l);
    }
    out
}

/// Byte index of the first `:` outside brackets in masked text.
fn header_colon(masked: &str) -> Option<usize> {
    let mut depth = 0i32;
    for (i, c) in masked.char_indices() {
        match c {
            '(' | '[' | '{' => depth += 1,
            ')' | ']' | '}' => depth -= 1,
            ':' if depth <= 0 => return Some(i),
            _ => {}
        }
    }
    None
}

struct Header {
    is_class: bool,
    name: String,
}

fn parse_header(masked: &str) -> Option<Header> {
    let t = masked.trim_start();
    let (is_class, rest) = if let Some(r) = t.strip_prefix("class") {
        (true, r)
    } else if let Some(r) = t.strip_prefix("async") {
        let r2 = r.trim_start();
        if r.len() == r2.len() {
            return None;
        }
        (false, r2.strip_prefix("def")?)
    } else if let Some(r) = t.strip_prefix("def") {
        (false, r)
    } else {
        return None;
    };
    let after = rest.trim_start();
    if after.len() == rest.len() {
        return None;
    }
    let mut chars = after.chars();
    let first = chars.next()?;
    if !(first.is_alphabetic() || first == '_') {
        return None;
    }
    let name: String = after.chars().take_while(|c| c.is_alphanumeric() || *c == '_').collect();
    Some(Header { is_class, name })
}

fn decode_escapes(s: &str) -> String {
    let c: Vec<char> = s.chars().collect();
    let mut out = String::new();
    let mut i = 0;
    while i < c.len() {
        if c[i] == '\\' && i + 1 < c.len() {
            let n = c[i + 1];
            match n {
                'n' => out.push('\n'),
                't' => out.push('\t'),
                'r' => out.push('\r'),
                '\\' => out.push('\\'),
                '\'' => out.push('\''),
                '"' => out.push('"'),
                '\n' => {}
                '0' => out.push('\0'),
                'x' if i + 3 < c.len() => {
                    let h: String = c[i + 2..(i + 4).min(c.len())].iter().collect();
                    if let Some(ch) = u32::from_str_radix(&h, 16).ok().and_then(char::from_u32) {
                        out.push(ch);
                        i += 4;
                        continue;
                    }
                    out.push('\\');
                    out.push('x');
                }
                'u' if i + 5 < c.len() => {
                    let h: String = c[i + 2..(i + 6).min(c.len())].iter().collect();
                    if let Some(ch) = u32::from_str_radix(&h, 16).ok().and_then(char::from_u32) {
                        out.push(ch);
                        i += 6;
                        continue;
                    }
                    out.push('\\');
                    out.push('u');
                }
                other => {
                    out.push('\\');
                    out.push(other);
                }
            }
            i += 2;
        } else {
            out.push(c[i]);
            i += 1;
        }
    }
    out
}

/// Value of a statement that is only (implicitly concatenated) str literals.
fn string_statement_value(raw: &str) -> Option<String> {
    let c: Vec<char> = raw.chars().collect();
    let n = c.len();
    let mut i = 0;
    let mut value = String::new();
    let mut any = false;
    loop {
        while i < n && (c[i].is_whitespace() || (c[i] == '\\' && i + 1 < n && (c[i + 1] == '\n'))) {
            i += if c[i] == '\\' { 2 } else { 1 };
        }
        if i >= n || c[i] == '#' || c[i] == ';' {
            return if any { Some(value) } else { None };
        }
        let mut raw_prefix = false;
        let mut k = i;
        while k < n && matches!(c[k], 'r' | 'R' | 'u' | 'U' | 'b' | 'B' | 'f' | 'F') {
            if matches!(c[k], 'b' | 'B' | 'f' | 'F') {
                return None;
            }
            if matches!(c[k], 'r' | 'R') {
                raw_prefix = true;
            }
            k += 1;
        }
        if k >= n || (c[k] != '"' && c[k] != '\'') {
            return None;
        }
        let q = c[k];
        let triple = k + 2 < n && c[k + 1] == q && c[k + 2] == q;
        let qlen = if triple { 3 } else { 1 };
        let body_start = k + qlen;
        let mut m = body_start;
        let mut closed = None;
        while m < n {
            if c[m] == '\\' {
                m += 2;
                continue;
            }
            if c[m] == q {
                if !triple {
                    closed = Some(m);
                    break;
                }
                if m + 2 < n && c[m + 1] == q && c[m + 2] == q {
                    closed = Some(m);
                    break;
                }
            }
            m += 1;
        }
        let end = closed?;
        let body: String = c[body_start..end].iter().collect();
        value.push_str(&if raw_prefix { body } else { decode_escapes(&body) });
        any = true;
        i = end + qlen;
    }
}

fn expandtabs(s: &str) -> String {
    let mut out = String::new();
    let mut col = 0;
    for ch in s.chars() {
        if ch == '\t' {
            let n = 8 - (col % 8);
            out.push_str(&" ".repeat(n));
            col += n;
        } else {
            out.push(ch);
            col = if ch == '\n' || ch == '\r' { 0 } else { col + 1 };
        }
    }
    out
}

/// `inspect.cleandoc`, returning the first output line truncated like the index (120 chars).
fn first_doc_line(doc: &str) -> String {
    let text = expandtabs(doc);
    let mut lines: Vec<String> = text.split('\n').map(|s| s.to_string()).collect();
    let mut margin = usize::MAX;
    for l in lines.iter().skip(1) {
        let content = l.trim_start_matches(' ');
        if !content.is_empty() {
            margin = margin.min(l.chars().count() - content.chars().count());
        }
    }
    lines[0] = lines[0].trim_start_matches(' ').to_string();
    if margin < usize::MAX {
        for l in lines.iter_mut().skip(1) {
            *l = l.chars().skip(margin).collect();
        }
    }
    while lines.last().map(|s| s.is_empty()).unwrap_or(false) {
        lines.pop();
    }
    while lines.first().map(|s| s.is_empty()).unwrap_or(false) {
        lines.remove(0);
    }
    let cleaned = lines.join("\n");
    if cleaned.is_empty() {
        return String::new();
    }
    let first = py_splitlines(&cleaned).into_iter().next().unwrap_or("");
    take_chars(first, 120)
}

struct Ctx<'a> {
    rel: &'a str,
    lines: &'a [&'a str], // splitlines() for signatures
    ll: &'a [Logical],
    out: Vec<Sym>,
}

impl Ctx<'_> {
    fn visit(&mut self, lo: usize, hi: usize, indent: usize, prefix: &str) {
        let mut k = lo;
        while k < hi {
            let ln = &self.ll[k];
            if ln.indent != indent {
                k += 1;
                continue;
            }
            let Some(h) = parse_header(&ln.masked) else {
                k += 1;
                continue;
            };
            let mut m = k + 1;
            while m < hi && self.ll[m].indent > indent {
                m += 1;
            }
            let colon = header_colon(&ln.masked);
            let inline_body = colon.map(|ci| !ln.masked[ci + 1..].trim().is_empty()).unwrap_or(false);
            let end_line = if inline_body || m == k + 1 { ln.end } else { self.ll[m - 1].end };
            let doc_src: Option<&str> = if inline_body {
                colon.map(|ci| &ln.raw[ci + 1..])
            } else if m > k + 1 {
                Some(self.ll[k + 1].raw.as_str())
            } else {
                None
            };
            let doc = doc_src
                .and_then(string_statement_value)
                .map(|v| first_doc_line(&v))
                .unwrap_or_default();
            let kind = if h.is_class { "class" } else if prefix.is_empty() { "function" } else { "method" };
            let qual = if prefix.is_empty() { h.name.clone() } else { format!("{prefix}.{}", h.name) };
            let sig = self
                .lines
                .get(ln.start - 1)
                .map(|l| take_chars(l.trim(), 160))
                .unwrap_or_else(|| h.name.clone());
            self.out.push(Sym {
                id: format!("{}::{}", self.rel, qual),
                name: h.name.clone(),
                qualified_name: qual.clone(),
                kind: kind.to_string(),
                file: self.rel.to_string(),
                start_line: ln.start as i64,
                end_line: end_line as i64,
                signature: sig,
                doc,
            });
            if h.is_class && !inline_body && m > k + 1 {
                let body_indent = self.ll[k + 1].indent;
                self.visit(k + 1, m, body_indent, &qual);
            }
            k = m;
        }
    }
}

const COMPOUND: &[&str] = &["if", "elif", "else", "try", "except", "finally", "for", "while", "with", "async", "def", "class"];

fn add_part_tokens(module: &str, out: &mut BTreeSet<String>) {
    for p in module.split('.') {
        if p.chars().count() >= 2 {
            out.insert(p.to_string());
        }
    }
}

fn stmt_imports(stmt: &str, out: &mut BTreeSet<String>) {
    let mut s = stmt.trim();
    // peel `if x:`, `else:`, `try:`, `def f(): ...` headers
    for _ in 0..4 {
        let first: String = s.chars().take_while(|c| c.is_alphanumeric() || *c == '_').collect();
        if COMPOUND.contains(&first.as_str()) {
            if let Some(ci) = header_colon(s) {
                s = s[ci + 1..].trim();
                continue;
            }
        }
        break;
    }
    if let Some(rest) = s.strip_prefix("import") {
        if rest.starts_with(|c: char| c.is_whitespace()) {
            for item in rest.split(',') {
                if let Some(name) = item.split_whitespace().next() {
                    add_part_tokens(name, out);
                }
            }
        }
    } else if let Some(rest) = s.strip_prefix("from") {
        if !(rest.starts_with(|c: char| c.is_whitespace()) || rest.starts_with('.')) {
            return;
        }
        let rest = rest.trim_start();
        let dotted = rest.starts_with('.');
        let after_dots = rest.trim_start_matches('.').trim_start();
        let bare_import = dotted
            && after_dots.starts_with("import")
            && !after_dots["import".len()..].starts_with(|c: char| c.is_alphanumeric() || c == '_' || c == '.');
        let module: String = if bare_import {
            String::new()
        } else {
            after_dots.chars().take_while(|c| c.is_alphanumeric() || *c == '_' || *c == '.').collect()
        };
        let tail = after_dots[module.len()..].trim_start();
        let Some(names) = tail.strip_prefix("import") else { return };
        if !(names.is_empty() || names.starts_with(|c: char| c.is_whitespace() || c == '(' || c == '*')) {
            return;
        }
        add_part_tokens(&module, out);
        let names = names.trim().trim_start_matches('(').trim_end_matches(')');
        for item in names.split(',') {
            if let Some(name) = item.split_whitespace().next() {
                if name != "*" && name.chars().count() >= 2 {
                    out.insert(name.to_string());
                }
            }
        }
    }
}

fn collect_imports(ll: &[Logical]) -> BTreeSet<String> {
    let mut out = BTreeSet::new();
    for l in ll {
        let mut depth = 0i32;
        let mut start = 0;
        let m = &l.masked;
        for (i, c) in m.char_indices() {
            match c {
                '(' | '[' | '{' => depth += 1,
                ')' | ']' | '}' => depth -= 1,
                ';' if depth <= 0 => {
                    stmt_imports(&m[start..i], &mut out);
                    start = i + 1;
                }
                _ => {}
            }
        }
        stmt_imports(&m[start..], &mut out);
    }
    out
}

pub fn extract_python(rel: &str, text: &str) -> (Vec<Sym>, BTreeSet<String>) {
    let al = ast_lines(text);
    let ll = logical_lines(&al);
    let lines = py_splitlines(text);
    let mut ctx = Ctx { rel, lines: &lines, ll: &ll, out: vec![] };
    if !ll.is_empty() {
        ctx.visit(0, ll.len(), 0, "");
    }
    let syms = ctx.out;
    (syms, collect_imports(&ll))
}

#[cfg(test)]
mod tests {
    use super::*;

    const SRC: &str = "\"\"\"mod doc\"\"\"\nimport os, sys.path as sp\nfrom aa.bb import (cc,\n    dd as ee)\nfrom . import zz\n\n\n@dec\nclass A(B):\n    \"\"\"\n    First line.\n    more\n    \"\"\"\n    x = 1\n\n    def m(self, a: int = 1) -> Dict[str, int]:\n        import json\n        return {\"k\": a}\n\n    async def n(self): pass\n\n\ndef top(\n    a,\n    b,\n):\n    '''Top doc.'''\n    if a:\n        def inner(): pass\n    return \"\"\"x\n\"\"\"\n\nif True:\n    def hidden(): pass\n";

    #[test]
    fn symbols_match_ast_shape() {
        let (s, imps) = extract_python("m.py", SRC);
        let ids: Vec<_> = s.iter().map(|x| x.id.as_str()).collect();
        assert_eq!(ids, vec!["m.py::A", "m.py::A.m", "m.py::A.n", "m.py::top"]);
        let a = &s[0];
        assert_eq!((a.kind.as_str(), a.start_line, a.end_line, a.doc.as_str()), ("class", 9, 20, "First line."));
        assert_eq!(a.signature, "class A(B):");
        assert_eq!((s[1].kind.as_str(), s[1].start_line, s[1].end_line), ("method", 16, 18));
        assert_eq!((s[2].start_line, s[2].end_line), (20, 20));
        let t = &s[3];
        assert_eq!((t.start_line, t.end_line, t.doc.as_str()), (23, 31, "Top doc."));
        for want in ["os", "sys", "path", "aa", "bb", "cc", "dd", "zz", "json"] {
            assert!(imps.contains(want), "missing {want}: {imps:?}");
        }
        assert!(!imps.contains("ee") && !imps.contains("sp"));
    }

    #[test]
    fn cleandoc_first_line() {
        assert_eq!(first_doc_line("\n    Foo bar\n    baz\n    "), "Foo bar");
        assert_eq!(first_doc_line("  hi\n  there"), "hi");
        assert_eq!(first_doc_line("   \n  "), "  ");
    }
}
