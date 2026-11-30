//! Zero-dependency secret/credential redaction matching `runtime/redaction.py`.

const REDACTED: &str = "[REDACTED]";

fn is_token_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-')
}

fn is_val_char(b: u8) -> bool {
    !b.is_ascii_whitespace() && !matches!(b, b'\'' | b'"' | b',' | b';')
}

/// Redact PEM private keys, Authorization headers, URL credentials, secret KV pairs,
/// and well-known API token prefixes.
pub fn redact(text: &str) -> String {
    if text.is_empty() {
        return String::new();
    }
    let step1 = redact_pem(text);
    let mut out = String::with_capacity(step1.len());
    for line in step1.split_inclusive('\n') {
        out.push_str(&redact_line(line));
    }
    out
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
}
