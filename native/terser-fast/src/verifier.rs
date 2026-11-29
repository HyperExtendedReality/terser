//! Post-compression safety verifier matching `runtime/compression_verifier.py`.

use serde_json::Value;

pub struct VerifyResult {
    pub ok: bool,
    #[allow(dead_code)]
    pub confidence: f64,
}

fn is_error_line(line: &str) -> bool {
    let trimmed = line.trim_start();
    let low = trimmed.to_ascii_lowercase();
    for pfx in ["failed", "error", "fatal", "panic"] {
        if low.starts_with(pfx) {
            let after = trimmed.as_bytes().get(pfx.len()).copied();
            if after.map_or(true, |b| !b.is_ascii_alphanumeric() && b != b'_') {
                return true;
            }
        }
    }
    if trimmed.starts_with("E ") && trimmed.len() > 2 && !trimmed.as_bytes()[2].is_ascii_whitespace()
    {
        return true;
    }
    if low.contains("error[e") && low.contains("]:") {
        return true;
    }
    if trimmed.contains("Traceback (most recent call last)") {
        return true;
    }
    for marker in ["erreur", "fehler", "errore", "ошибка", "エラー", "错误", "錯誤", "오류"] {
        if low.contains(marker) {
            return true;
        }
    }
    false
}

fn is_benign_zero_line(line: &str) -> bool {
    let low = line.to_ascii_lowercase();
    low.contains("0 errors")
        || low.contains("0 error")
        || low.contains("0 failures")
        || low.contains("0 failed")
        || low.contains("errors: 0")
        || low.contains("failed: 0")
        || low.contains("no errors")
}

pub fn drops_error_lines(raw: &str, compressed: &str) -> bool {
    if raw.is_empty() || compressed.len() >= raw.len() {
        return false;
    }
    let critical: Vec<&str> = raw
        .lines()
        .map(str::trim)
        .filter(|ln| !is_benign_zero_line(ln) && is_error_line(ln))
        .collect();
    if critical.is_empty() {
        return false;
    }
    let mut sample: Vec<&str> = Vec::new();
    for ln in critical.iter().take(4).chain(critical.iter().rev().take(4)) {
        if !sample.contains(ln) {
            sample.push(ln);
        }
    }
    let hits = sample
        .iter()
        .filter(|ln| {
            let needle: String = ln.chars().take(60).collect();
            compressed.contains(&needle)
        })
        .count();
    hits < ((sample.len() + 1) / 2).max(1)
}

pub fn drops_protected_lines(raw: &str, compressed: &str) -> bool {
    if raw.is_empty() || compressed.len() >= raw.len() {
        return false;
    }
    for ln in raw.lines() {
        let up = ln.to_ascii_uppercase();
        let protected = (up.contains("-----BEGIN ") && up.contains("KEY-----"))
            || up.contains("ALTER TABLE")
            || up.contains("DROP TABLE")
            || up.contains("CREATE TABLE")
            || up.contains("MIGRATION")
            || ln.contains("AKIA");
        if protected {
            let needle: String = ln.trim().chars().take(48).collect();
            if !needle.is_empty() && !compressed.contains(&needle) {
                return true;
            }
        }
    }
    let hunks: Vec<&str> = raw
        .lines()
        .filter(|ln| ln.starts_with("@@ -") && ln.contains(" @@"))
        .take(8)
        .collect();
    if !hunks.is_empty() {
        let kept = hunks.iter().filter(|h| compressed.contains(**h)).count();
        if kept < (hunks.len() / 2).max(1) {
            return true;
        }
    }
    let rs = raw.trim_start();
    let cs = compressed.trim_start();
    if rs.starts_with('{') && cs.starts_with('{') {
        if let (Ok(Value::Object(robj)), Ok(Value::Object(cobj))) =
            (serde_json::from_str::<Value>(raw), serde_json::from_str::<Value>(compressed))
        {
            if !robj.is_empty() {
                let kept = robj.keys().filter(|k| cobj.contains_key(*k)).count();
                if kept * 2 < robj.len() {
                    return true;
                }
            }
        }
    }
    false
}

pub fn verify_compression(raw: &str, compressed: &str, returncode: i32) -> VerifyResult {
    if raw.is_empty() || compressed.is_empty() {
        let ok = !compressed.is_empty() || raw.is_empty();
        return VerifyResult {
            ok,
            confidence: if ok { 1.0 } else { 0.0 },
        };
    }
    if compressed.len() >= raw.len() {
        return VerifyResult {
            ok: true,
            confidence: 1.0,
        };
    }
    let mut score = 1.0_f64;
    let dropped_err = drops_error_lines(raw, compressed);
    if dropped_err {
        score -= if returncode != 0 { 0.65 } else { 0.45 };
    }
    let dropped_prot = drops_protected_lines(raw, compressed);
    if dropped_prot {
        score -= 0.50;
    }
    score = score.max(0.0);
    let ok = score >= 0.6 && !dropped_prot && !(returncode != 0 && dropped_err);
    VerifyResult {
        ok,
        confidence: score,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_dropped_error_and_protected_lines() {
        let raw = "ok line 1\nFAILED tests/test_a.py::test_x\nTraceback (most recent call last):\n  boom\n";
        let bad = "ok line 1\n[omitted]\n";
        assert!(!verify_compression(raw, bad, 1).ok);
        let good = "FAILED tests/test_a.py::test_x\nTraceback (most recent call last):\n";
        assert!(verify_compression(raw, good, 1).ok);
    }
}
