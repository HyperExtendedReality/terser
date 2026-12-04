//! Small Linux CPU pressure probe for Terser-owned background work.
#[cfg(any(target_os = "linux", test))]
fn avg10(input: &str) -> Option<f64> {
    let line = input.lines().find(|line| line.split_whitespace().next() == Some("some"))?;
    let value: f64 = line.split_whitespace().find_map(|part| part.strip_prefix("avg10="))?.parse().ok()?;
    (value.is_finite() && (0.0..=100.0).contains(&value)).then_some(value)
}

fn main() {
    #[cfg(target_os = "linux")]
    let pressure = std::fs::read_to_string("/proc/pressure/cpu").ok().and_then(|s| avg10(&s));
    #[cfg(not(target_os = "linux"))]
    let pressure: Option<f64> = None;
    // Unknown is distinct from low pressure; the caller chooses a portable fallback.
    match pressure {
        Some(value) if value > 40.0 => println!("high"),
        Some(_) => println!("normal"),
        None => println!("unknown"),
    }
}

#[cfg(test)]
mod tests {
    use super::avg10;
    #[test]
    fn parses_only_valid_some_avg10() {
        assert_eq!(avg10("some avg10=40.01 avg60=9.0 total=4\nfull avg10=0.00"), Some(40.01));
        assert_eq!(avg10("some avg10=40.00"), Some(40.0));
        assert_eq!(avg10("full avg10=99.0"), None);
        assert_eq!(avg10("some avg10=NaN"), None);
        assert_eq!(avg10("some avg10=inf"), None);
        assert_eq!(avg10("some avg10=-1"), None);
        assert_eq!(avg10("some avg10=101"), None);
        assert_eq!(avg10("some avg10=broken avg10=90"), None);
        assert_eq!(avg10("some avg60=90"), None);
    }
}
