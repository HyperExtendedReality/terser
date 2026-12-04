//! Zero-dependency secret/credential redaction matching `runtime/redaction.py`.

const REDACTED: &str = "[REDACTED]";

/// Remove private regions from one complete logical record before persistence.
/// Unclosed regions and incomplete opening markers are discarded to EOF.
pub fn strip_private_regions(text: &str) -> String {
    fn skip_whitespace(text: &str, mut offset: usize) -> usize {
        while let Some(ch) = text[offset..].chars().next() {
            if !ch.is_whitespace() { break; }
            offset += ch.len_utf8();
        }
        offset
    }
    let bytes = text.as_bytes();
    let mut result = String::with_capacity(text.len());
    let mut depth = 0usize;
    let mut pos = 0usize;
    let mut scan = 0usize;
    while scan < bytes.len() {
        let Some(offset) = bytes[scan..].iter().position(|&b| b == b'<') else { break };
        let start = scan + offset;
        let mut i = skip_whitespace(text, start + 1);
        let closing = i < bytes.len() && bytes[i] == b'/';
        if closing {
            i += 1;
            i = skip_whitespace(text, i);
        }
        let name_start = i;
        while i < bytes.len() && bytes[i].is_ascii_alphabetic() { i += 1; }
        let name = &bytes[name_start..i];
        let word_end = i == bytes.len() || !(bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_' || !bytes[i].is_ascii());
        let matches = name.eq_ignore_ascii_case(b"private") && word_end;
        let incomplete = !closing && i == bytes.len() && !name.is_empty()
            && name.len() <= 7 && b"private"[..name.len()].eq_ignore_ascii_case(name);
        if incomplete {
            if depth == 0 { result.push_str(&text[pos..start]); }
            return result;
        }
        if !matches { scan = start + 1; continue; }
        let Some(end_offset) = bytes[i..].iter().position(|&b| b == b'>') else {
            if !closing && depth == 0 { result.push_str(&text[pos..start]); }
            else if closing && depth == 0 { result.push_str(&text[pos..]); }
            return result;
        };
        if depth == 0 { result.push_str(&text[pos..start]); }
        if closing { depth = depth.saturating_sub(1); } else { depth += 1; }
        pos = i + end_offset + 1;
        scan = pos;
    }
    if depth == 0 { result.push_str(&text[pos..]); }
    result
}

fn is_token_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-')
}

fn is_val_char(b: u8) -> bool {
    !b.is_ascii_whitespace() && !matches!(b, b'\'' | b'"' | b',' | b';')
}

/// Redact PEM private keys, Authorization headers, URL credentials, secret KV pairs,
/// and well-known API token prefixes.
pub fn redact(text: &str) -> String {
    redact_with_options(text, false)
}

/// `redact(text, command=True)` parity for command wrappers: also mask password-style
/// command-line options after applying the normal credential redaction.
pub fn redact_with_options(text: &str, command: bool) -> String {
    if text.is_empty() {
        return String::new();
    }
    let step1 = redact_pem(&strip_private_regions(text));
    let mut out = String::with_capacity(step1.len());
    for line in step1.split_inclusive('\n') {
        out.push_str(&redact_line(line));
    }
    if command {
        out = redact_command_options(&out);
    }
    out
}

fn redact_command_options(text: &str) -> String {
    const OPTS: &[&str] = &["password", "passwd", "token", "api-key", "secret", "auth"];
    let bytes = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut i = 0usize;
    while i < bytes.len() {
        // `--password value`, `--token=value`, ... (matches Python _CMD_PASS_RE).
        if bytes[i] == b'-' && i + 3 < bytes.len() && bytes[i + 1] == b'-' {
            let name_start = i + 2;
            let mut name_end = name_start;
            while name_end < bytes.len()
                && (bytes[name_end].is_ascii_alphanumeric() || bytes[name_end] == b'-')
            {
                name_end += 1;
            }
            let name = text[name_start..name_end].to_ascii_lowercase();
            if OPTS.contains(&name.as_str()) && name_end < bytes.len() {
                let mut j = name_end;
                let delimiter = if bytes[j] == b'=' {
                    j += 1;
                    true
                } else if bytes[j].is_ascii_whitespace() {
                    while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                        j += 1;
                    }
                    true
                } else {
                    false
                };
                if delimiter {
                    out.push_str(&text[i..j]);
                    if j < bytes.len() && matches!(bytes[j], b'\'' | b'"') {
                        out.push(bytes[j] as char);
                        j += 1;
                    }
                    out.push_str(REDACTED);
                    while j < bytes.len()
                        && !bytes[j].is_ascii_whitespace()
                        && !matches!(bytes[j], b'\'' | b'"')
                    {
                        j += 1;
                    }
                    i = j;
                    continue;
                }
            }
        }
        // ` -psecret` (the whitespace is part of the Python match).
        if bytes[i].is_ascii_whitespace()
            && i + 2 < bytes.len()
            && bytes[i + 1] == b'-'
            && bytes[i + 2] == b'p'
            && i + 3 < bytes.len()
            && !bytes[i + 3].is_ascii_whitespace()
            && bytes[i + 3] != b'-'
        {
            out.push_str(&text[i..i + 3]);
            out.push_str(REDACTED);
            i += 3;
            while i < bytes.len() && !bytes[i].is_ascii_whitespace() {
                i += 1;
            }
            continue;
        }
        let ch = text[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn contains_private_marker(text: &str) -> bool {
    strip_private_regions(text) != text
}

fn line_starts_file_trace(line: &str) -> bool {
    let s = line.trim_start();
    let Some(rest) = s.strip_prefix("File \"") else {
        return false;
    };
    let Some(after_quote) = rest.find("\", line ") else {
        return false;
    };
    if after_quote == 0 {
        return false;
    }
    rest[after_quote + 8..]
        .chars()
        .next()
        .is_some_and(|c| c.is_ascii_digit())
}

fn starts_keyword_pair(text: &str, first: &[&str], second: &[&str]) -> bool {
    let s = text.trim_start();
    for keyword in first {
        if s.len() >= keyword.len()
            && s.is_char_boundary(keyword.len())
            && s[..keyword.len()].eq_ignore_ascii_case(keyword)
        {
            let rest = s[keyword.len()..].trim_start();
            for object in second {
                if rest.len() >= object.len()
                    && rest.is_char_boundary(object.len())
                    && rest[..object.len()].eq_ignore_ascii_case(object)
                    && rest[object.len()..]
                        .chars()
                        .next()
                        .is_none_or(|c| !(c.is_alphanumeric() || c == '_'))
                {
                    return true;
                }
            }
        }
    }
    false
}

fn has_traceback_or_migration(text: &str) -> (bool, bool) {
    let mut traceback = false;
    let mut migration = false;
    for line in text.split_inclusive('\n') {
        let trimmed = line.trim_start();
        if trimmed
            .get(..33)
            .is_some_and(|p| p.eq_ignore_ascii_case("Traceback (most recent call last):"))
            || line_starts_file_trace(line)
        {
            traceback = true;
        }
        if starts_keyword_pair(
            line,
            &["CREATE", "ALTER", "DROP", "TRUNCATE"],
            &["TABLE", "INDEX", "DATABASE", "SCHEMA", "VIEW", "TRIGGER"],
        ) {
            migration = true;
        }
    }
    // Python's `^\s*` may cross a line break between the DDL verb and object.
    if !migration {
        migration = starts_keyword_pair(
            text,
            &["CREATE", "ALTER", "DROP", "TRUNCATE"],
            &["TABLE", "INDEX", "DATABASE", "SCHEMA", "VIEW", "TRIGGER"],
        );
    }
    (traceback, migration)
}

/// Categories used by Python's `sensitive_kinds`, in the same order.
pub fn sensitive_kinds(text: &str) -> Vec<&'static str> {
    if text.is_empty() {
        return Vec::new();
    }
    let mut kinds = Vec::new();
    if contains_private_marker(text) {
        kinds.push("private");
    }
    if text.contains("-----BEGIN ") && text.contains("PRIVATE KEY-----") {
        kinds.push("pem");
    }
    let stripped = strip_private_regions(text);
    let scrubbed = redact_pem(&stripped);
    if redact_with_options(&scrubbed, true) != scrubbed {
        kinds.push("secret");
    }
    let (traceback, migration) = has_traceback_or_migration(text);
    if traceback {
        kinds.push("traceback");
    }
    if migration {
        kinds.push("migration");
    }
    kinds
}

/// Equivalent of `redaction.blocks_sensitive_persistence` for one raw output string.
/// `enabled` is the already-resolved `sensitive_persistence_guard` config/env value.
pub fn blocks_sensitive_persistence(text: &str, enabled: bool) -> bool {
    enabled && !sensitive_kinds(text).is_empty()
}

fn redact_pem(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(pos) = rest.find("-----BEGIN ") {
        let after_begin = &rest[pos..];
        if let Some(hdr_end) = after_begin.find("PRIVATE KEY-----") {
            out.push_str(&rest[..pos]);
            out.push_str(REDACTED);
            let search_from = hdr_end + "PRIVATE KEY-----".len();
            if let Some(end_pos) = after_begin[search_from..].find("-----END ") {
                let tail = &after_begin[search_from + end_pos..];
                if let Some(end_hdr) = tail.find("PRIVATE KEY-----") {
                    rest = &tail[end_hdr + "PRIVATE KEY-----".len()..];
                    continue;
                }
            }
            return out;
        } else {
            out.push_str(&rest[..pos + 11]);
            rest = &rest[pos + 11..];
        }
    }
    out.push_str(rest);
    out
}

fn redact_line(line: &str) -> String {
    let bytes = line.as_bytes();
    let n = bytes.len();
    let mut out = String::with_capacity(n);
    let mut i = 0;

    while i < n {
        // 1. URL credentials: scheme://user:pass@
        if bytes[i] == b':' && i + 2 < n && bytes[i + 1] == b'/' && bytes[i + 2] == b'/' {
            let mut j = i + 3;
            let mut colon_pos = None;
            while j < n && !bytes[j].is_ascii_whitespace() && bytes[j] != b'/' {
                if bytes[j] == b':' && colon_pos.is_none() {
                    colon_pos = Some(j);
                } else if bytes[j] == b'@' {
                    if let Some(cp) = colon_pos {
                        if cp > i + 3 && j > cp + 1 {
                            out.push_str(&line[i..=cp]);
                            out.push_str(REDACTED);
                            out.push('@');
                            i = j + 1;
                            break;
                        }
                    }
                    break;
                }
                j += 1;
            }
            if i == j + 1 {
                continue;
            }
        }

        // 2. Authorization / Proxy-Authorization header
        if i == 0 || !bytes[i - 1].is_ascii_alphanumeric() {
            let rem_bytes = &bytes[i..];
            let matched_hdr = if rem_bytes.len() >= 19
                && rem_bytes[..19].eq_ignore_ascii_case(b"proxy-authorization")
            {
                Some(19)
            } else if rem_bytes.len() >= 13 && rem_bytes[..13].eq_ignore_ascii_case(b"authorization") {
                Some(13)
            } else {
                None
            };
            if let Some(hlen) = matched_hdr {
                let mut j = i + hlen;
                while j < n && matches!(bytes[j], b' ' | b'\t') {
                    j += 1;
                }
                if j < n && matches!(bytes[j], b':' | b'=') {
                    j += 1;
                    while j < n && matches!(bytes[j], b' ' | b'\t') {
                        j += 1;
                    }
                    let scheme_bytes = &bytes[j..];
                    for scheme in [b"bearer ".as_slice(), b"basic ".as_slice(), b"token ".as_slice()] {
                        if scheme_bytes.len() >= scheme.len()
                            && scheme_bytes[..scheme.len()].eq_ignore_ascii_case(scheme)
                        {
                            j += scheme.len();
                            while j < n && matches!(bytes[j], b' ' | b'\t') {
                                j += 1;
                            }
                            break;
                        }
                    }
                    let vstart = j;
                    while j < n
                        && !bytes[j].is_ascii_whitespace()
                        && !matches!(bytes[j], b'\'' | b'"')
                    {
                        j += 1;
                    }
                    if j > vstart {
                        out.push_str(&line[i..vstart]);
                        out.push_str(REDACTED);
                        i = j;
                        continue;
                    }
                }
            }
        }

        // 3. Known token prefixes (sk-, ghp_, github_pat_, glpat-, AKIA, ASIA, AIza, ya29., xox*, hf_, npm_, SG., eyJ)
        if i == 0 || !is_token_char(bytes[i - 1]) {
            if let Some(tok_end) = match_known_token(line, i) {
                out.push_str(REDACTED);
                i = tok_end;
                continue;
            }
        }

        // 4. Key-value secrets: api_key=..., password: "...", secret=...
        if i == 0 || !(bytes[i - 1].is_ascii_alphanumeric() || bytes[i - 1] == b'_') {
            if let Some((val_start, val_end)) = match_secret_kv(line, i) {
                out.push_str(&line[i..val_start]);
                out.push_str(REDACTED);
                i = val_end;
                continue;
            }
        }

        let ch = line[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn match_known_token(s: &str, i: usize) -> Option<usize> {
    let rem = &s[i..];
    let bytes = rem.as_bytes();
    const PREFIXES: &[(&str, usize)] = &[
        ("sk-ant-", 20),
        ("sk-proj-", 20),
        ("sk-live-", 20),
        ("sk-test-", 20),
        ("sk-", 20),
        ("sk_live_", 16),
        ("sk_test_", 16),
        ("rk_live_", 16),
        ("rk_test_", 16),
        ("pk_live_", 16),
        ("pk_test_", 16),
        ("github_pat_", 20),
        ("ghp_", 20),
        ("gho_", 20),
        ("ghu_", 20),
        ("ghs_", 20),
        ("ghr_", 20),
        ("glpat-", 20),
        ("AKIA", 16),
        ("ASIA", 16),
        ("AIza", 35),
        ("ya29.", 20),
        ("xoxb-", 10),
        ("xoxp-", 10),
        ("xoxa-", 10),
        ("xoxo-", 10),
        ("xoxs-", 10),
        ("xoxr-", 10),
        ("hf_", 30),
        ("npm_", 36),
    ];
    for &(pfx, min_tail) in PREFIXES {
        if rem.starts_with(pfx) {
            let mut j = pfx.len();
            while j < bytes.len() && (is_token_char(bytes[j]) || (pfx == "ya29." && bytes[j] == b'.'))
            {
                j += 1;
            }
            if j - pfx.len() >= min_tail {
                return Some(i + j);
            }
        }
    }
    // JWT: eyJ<8+>.eyJ<8+>.<8+>
    if rem.starts_with("eyJ") {
        let mut j = 3;
        let mut dots = 0;
        let mut seg_len = 3;
        while j < bytes.len() {
            if bytes[j] == b'.' {
                if seg_len < 8 {
                    return None;
                }
                dots += 1;
                seg_len = 0;
            } else if is_token_char(bytes[j]) {
                seg_len += 1;
            } else {
                break;
            }
            j += 1;
        }
        if dots == 2 && seg_len >= 8 {
            return Some(i + j);
        }
    }
    None
}

fn match_secret_kv(s: &str, i: usize) -> Option<(usize, usize)> {
    let bytes = s.as_bytes();
    let n = bytes.len();
    let mut k = i;
    while k < n && (bytes[k].is_ascii_alphanumeric() || matches!(bytes[k], b'_' | b'-' | b'.')) {
        k += 1;
    }
    if k == i || k - i > 64 {
        return None;
    }
    let key_low = s[i..k].to_ascii_lowercase();
    const SECRET_KEYS: &[&str] = &[
        "api_key",
        "apikey",
        "api-key",
        "secret",
        "access_key",
        "auth_token",
        "access_token",
        "refresh_token",
        "client_secret",
        "private_key",
        "password",
        "passwd",
        "pwd",
    ];
    if !SECRET_KEYS.iter().any(|sk| key_low.contains(sk)) {
        return None;
    }
    let mut j = k;
    // Allow optional closing quote for JSON keys: "api_key": "..."
    if j < n && bytes[j] == b'"' {
        j += 1;
    }
    while j < n && matches!(bytes[j], b' ' | b'\t') {
        j += 1;
    }
    if j >= n || !matches!(bytes[j], b':' | b'=') {
        return None;
    }
    j += 1;
    while j < n && matches!(bytes[j], b' ' | b'\t') {
        j += 1;
    }
    if j < n && matches!(bytes[j], b'\'' | b'"') {
        j += 1;
    }
    let vstart = j;
    while j < n && is_val_char(bytes[j]) {
        j += 1;
    }
    if j - vstart >= 4 {
        Some((vstart, j))
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redacts_tokens_headers_urls_and_kv() {
        let s = "Authorization: Bearer supersecret123\nhttps://alice:hunter2@example.com/db\napi_key=sk-proj-1234567890abcdefghij123456\n";
        let out = redact(s);
        assert!(out.contains("Authorization: Bearer [REDACTED]"));
        assert!(out.contains("https://alice:[REDACTED]@example.com/db"));
        assert!(out.contains("api_key=[REDACTED]"));
        assert!(!out.contains("supersecret123"));
        assert!(!out.contains("hunter2"));
        assert!(!out.contains("1234567890abcdefghij"));
    }

    #[test]
    fn redacts_pem_and_jwt() {
        let pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY-----\nok";
        assert_eq!(redact(pem), "[REDACTED]\nok");
        let jwt = "tok eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdef1234567890 end";
        assert_eq!(redact(jwt), "tok [REDACTED] end");
    }

    #[test]
    fn removes_nested_private_sections_before_other_redaction() {
        for (input, expected) in [
            ("before <private>secret</private> after", "before  after"),
            ("前< PRIVATE id=1 >one<private>two</private>three</PRIVATE>後", "前後"),
            ("x<\u{a0}private>secret</private>y", "xy"),
            ("public <private>unfinished", "public "),
            ("public <priv", "public "),
            ("public <private data=unfinished", "public "),
            ("<privateer>visible</privateer>", "<privateer>visible</privateer>"),
            ("x</private>y", "xy"),
        ] {
            assert_eq!(redact(input), expected, "input: {input}");
        }
    }

    #[test]
    fn strict_guard_matches_python_categories() {
        for (input, kinds) in [
            ("Traceback (most recent call last):\n  File \"x.py\", line 4", vec!["traceback"]),
            ("  File \"x.py\", line 4", vec!["traceback"]),
            ("CREATE TABLE clients (name TEXT);", vec!["migration"]),
            ("create\n table clients (id int)", vec!["migration"]),
            ("TRUNCATE foo", vec![]),
            ("-----BEGIN PRIVATE KEY-----\nsecret", vec!["pem"]),
            ("password=supersecret", vec!["secret"]),
            ("mysql -psecret", vec!["secret"]),
            ("--password hunter2", vec!["secret"]),
            ("<private>secret</private>", vec!["private"]),
            ("nothing special", vec![]),
        ] {
            assert_eq!(sensitive_kinds(input), kinds, "input: {input}");
            assert_eq!(blocks_sensitive_persistence(input, true), !kinds.is_empty());
        }
        assert!(!blocks_sensitive_persistence("password=supersecret", false));
    }

    #[test]
    fn command_mode_redacts_password_options() {
        assert_eq!(redact_with_options("mysql -psecret", true), "mysql -p[REDACTED]");
        assert_eq!(
            redact_with_options("--password hunter2 --token=abc123", true),
            "--password [REDACTED] --token=[REDACTED]"
        );
    }
}
