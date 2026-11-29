//! Shell command safety gates matching `runtime/shell_safety.py`.

pub fn has_dangerous_chars(command: &str) -> bool {
    if command.is_empty() {
        return false;
    }
    let b = command.as_bytes();
    for i in 0..b.len() {
        if matches!(b[i], b';' | b'|' | b'&' | b'<' | b'>' | b'`' | b'\n' | b'\r') {
            return true;
        }
        if i + 1 < b.len() {
            let pair = (b[i], b[i + 1]);
            if matches!(pair, (b'$', b'(') | (b'$', b'{') | (b'<', b'(') | (b'>', b'(')) {
                return true;
            }
        }
    }
    false
}

fn split_simple_tokens(command: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    let mut esc = false;
    for ch in command.chars() {
        if esc {
            cur.push(ch);
            esc = false;
            continue;
        }
        if ch == '\\' && quote != Some('\'') {
            esc = true;
            continue;
        }
        if let Some(q) = quote {
            if ch == q {
                quote = None;
            } else {
                cur.push(ch);
            }
            continue;
        }
        if ch == '\'' || ch == '"' {
            quote = Some(ch);
            continue;
        }
        if ch.is_ascii_whitespace() {
            if !cur.is_empty() {
                out.push(std::mem::take(&mut cur));
            }
        } else {
            cur.push(ch);
        }
    }
    if quote.is_some() {
        return Vec::new();
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    if let Some(first) = out.first_mut() {
        let base = first
            .replace('\\', "/")
            .rsplit('/')
            .next()
            .unwrap_or("")
            .to_ascii_lowercase();
        let trimmed = base
            .strip_suffix(".exe")
            .or_else(|| base.strip_suffix(".cmd"))
            .or_else(|| base.strip_suffix(".bat"))
            .unwrap_or(&base);
        *first = trimmed.to_string();
    }
    out
}

fn first_sub<'a>(toks: &'a [String]) -> &'a str {
    let rest = &toks[1..];
    if toks[0] == "git" {
        let mut i = 0;
        while i < rest.len() && rest[i].starts_with('-') {
            i += if matches!(rest[i].as_str(), "-C" | "-c") {
                2
            } else {
                1
            };
        }
        return rest.get(i).map(String::as_str).unwrap_or("");
    }
    rest.first().map(String::as_str).unwrap_or("")
}

pub fn is_whitelisted(command: &str) -> bool {
    if command.trim().is_empty() || has_dangerous_chars(command) {
        return false;
    }
    let toks = split_simple_tokens(command);
    if toks.is_empty() {
        return false;
    }
    let head = toks[0].as_str();
    let rest = &toks[1..];
    for t in rest {
        if matches!(
            t.as_str(),
            "--watch" | "--watchAll" | "--interactive" | "--follow" | "--serve"
        ) {
            return false;
        }
        if t == "-w" && matches!(head, "jest" | "vitest" | "tsc" | "mocha") {
            return false;
        }
        if t == "-f" && matches!(head, "tail" | "docker" | "kubectl") {
            return false;
        }
        if head == "find"
            && matches!(
                t.as_str(),
                "-exec" | "-execdir" | "-delete" | "-ok" | "-okdir" | "-fprint" | "-fprintf" | "-fls"
            )
        {
            return false;
        }
    }
    let sub = first_sub(&toks);
    match head {
        "git" => matches!(
            sub,
            "status"
                | "diff"
                | "log"
                | "show"
                | "branch"
                | "ls-files"
                | "grep"
                | "blame"
                | "fetch"
                | "pull"
                | "push"
                | "remote"
                | "tag"
                | "shortlog"
                | "describe"
                | "rev-parse"
                | "stash"
                | "clone"
                | "cherry"
        ),
        "cargo" => matches!(
            sub,
            "build"
                | "check"
                | "test"
                | "clippy"
                | "fmt"
                | "run"
                | "nextest"
                | "tree"
                | "metadata"
                | "doc"
                | "bench"
        ),
        "go" => matches!(
            sub,
            "build" | "test" | "vet" | "list" | "mod" | "run" | "env" | "version"
        ),
        "npm" | "pnpm" | "yarn" | "bun" => matches!(
            sub,
            "install"
                | "i"
                | "ci"
                | "add"
                | "test"
                | "run"
                | "ls"
                | "list"
                | "outdated"
                | "audit"
                | "build"
                | "view"
                | "pm"
        ),
        "pip" | "pip3" => matches!(
            sub,
            "install" | "list" | "show" | "freeze" | "check" | "download"
        ),
        "uv" => matches!(sub, "pip" | "sync" | "lock" | "run" | "tree" | "build"),
        "python" | "python3" | "py" => {
            sub == "-m"
                && rest.get(1).is_some_and(|m| {
                    matches!(
                        m.as_str(),
                        "pytest"
                            | "unittest"
                            | "mypy"
                            | "ruff"
                            | "pip"
                            | "pyright"
                            | "black"
                            | "flake8"
                            | "compileall"
                    )
                })
        }
        "docker" => matches!(
            sub,
            "build" | "ps" | "images" | "logs" | "inspect" | "compose" | "buildx" | "version" | "info"
        ),
        "kubectl" => matches!(
            sub,
            "get" | "describe" | "logs" | "top" | "version" | "explain"
        ),
        "terraform" => matches!(
            sub,
            "plan" | "validate" | "fmt" | "init" | "show" | "output" | "providers"
        ),
        "helm" => matches!(sub, "list" | "status" | "template" | "lint" | "version"),
        "dotnet" => matches!(
            sub,
            "build" | "test" | "restore" | "list" | "--info" | "--version"
        ),
        "pytest" | "tsc" | "eslint" | "ruff" | "mypy" | "pyright" | "flake8" | "jest"
        | "vitest" | "mocha" | "prettier" | "biome" | "gradle" | "gradlew" | "mvn" | "mvnw"
        | "make" | "cmake" | "ninja" | "msbuild" | "ls" | "dir" | "tree" | "find" | "fd"
        | "rg" | "grep" | "wc" | "du" | "df" | "cat" | "head" | "tail" | "stat" | "godot"
        | "godot4" => true,
        _ => false,
    }
}

pub fn is_auto_approvable(command: &str) -> bool {
    if command.trim().is_empty() || has_dangerous_chars(command) {
        return false;
    }
    let toks = split_simple_tokens(command);
    if toks.is_empty() {
        return false;
    }
    let head = toks[0].as_str();
    let rest = &toks[1..];
    let sub = first_sub(&toks);
    match head {
        "git" => matches!(
            sub,
            "status"
                | "diff"
                | "log"
                | "show"
                | "branch"
                | "tag"
                | "rev-parse"
                | "describe"
                | "blame"
                | "ls-files"
                | "shortlog"
        ),
        "ls" | "dir" | "tree" | "rg" | "grep" | "wc" | "du" | "df" | "cat" | "head" | "tail"
        | "stat" | "fd" | "which" | "where" | "pwd" | "echo" => true,
        "find" => !rest
            .iter()
            .any(|t| matches!(t.as_str(), "-exec" | "-execdir" | "-ok" | "-delete")),
        "cargo" => matches!(sub, "metadata" | "tree" | "pkgid" | "--version"),
        "npm" | "pnpm" | "yarn" => matches!(sub, "ls" | "list" | "outdated" | "view" | "info"),
        "pip" | "pip3" => matches!(sub, "list" | "show" | "freeze"),
        "docker" => matches!(sub, "ps" | "images" | "version" | "info" | "inspect"),
        "kubectl" => matches!(sub, "get" | "describe" | "version" | "explain" | "top"),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn whitelists_safe_commands_and_rejects_dangerous() {
        assert!(is_whitelisted("git status"));
        assert!(is_whitelisted("cargo test --quiet"));
        assert!(is_whitelisted("python -m unittest discover"));
        assert!(!is_whitelisted("echo hello"));
        assert!(!is_whitelisted("git status && rm -rf /"));
        assert!(!is_whitelisted("jest -w"));
    }
}
